"""End-to-end DLB scenarios against the behavioural Modbus simulator.

Runs the real ChargeControl + WebastoCoordinator + WebastoModbus client against
tools/unite_simulator.py over TCP. The simulator models the wallbox registers
and a car (max current, number of phases); it does not model the ci

Real timing (settle/timeout windows) is shortened per test where needed.
"""
from __future__ import annotations

import asyncio
import pathlib
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

TOOLS = pathlib.Path(__file__).resolve().parents[1] / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

import unite_simulator as sim  # noqa: E402

from uec.const import PHASE_1P, PHASE_3P  # noqa: E402
from uec.controller import ChargeControl  # noqa: E402
from uec.coordinator import WebastoCoordinator  # noqa: E402
from uec.modbus import WebastoModbus  # noqa: E402

OPTIONS = {
    "control_mode": "internal",
    "default_mode": "fast",
    "min_current": 6,
    "max_current": 16,
    "dlb_enabled": True,
    "main_fuse_a": 25,
    "dlb_margin_a": 2,
    "dlb_current_l1": "sensor.l1",
    "dlb_current_l2": "sensor.l2",
    "dlb_current_l3": "sensor.l3",
    "grid_phases": "3",
    "meter_model": "none",
    "phase_switching": True,
    "phase_switch_settle_s": 30,
    "poll_interval": 10,
    "failsafe_current": 6,
    "failsafe_timeout": 30,
}


class MutableStates:
    """hass.states stand-in backed by a mutable dict of phase currents."""

    def __init__(self) -> None:
        self.values: dict[str, float] = {}

    def set_phase(self, phase: int, amps: float) -> None:
        self.values[f"sensor.l{phase}"] = amps

    def get(self, entity_id: str):
        if entity_id not in self.values:
            return None
        now = datetime.now(timezone.utc)
        return SimpleNamespace(
            state=f"{self.values[entity_id]:.3f}",
            attributes={"unit_of_measurement": "A"},
            last_updated=now,
            last_reported=now,
        )


class FakeHass:
    def __init__(self, states: MutableStates) -> None:
        self.states = states

    def async_create_task(self, coro):
        return asyncio.ensure_future(coro)


def _car_currents(state: sim.UniteState) -> tuple[float, float, float]:
    return (
        state.input.get(1008, 0) / 1000.0,
        state.input.get(1010, 0) / 1000.0,
        state.input.get(1012, 0) / 1000.0,
    )


async def _open(car_phases: int):
    state, scn = sim.UniteState(), sim.Scenario()
    scn.plugged = True
    scn.car_max_current = 16
    scn.car_max_phases = car_phases
    server, _ = await sim.start(state, scn, "127.0.0.1", 0, with_tick=False)
    port = server.sockets[0].getsockname()[1]
    states = MutableStates()
    hass = FakeHass(states)
    entry = SimpleNamespace(entry_id="sim", options=dict(OPTIONS), data={"host": "127.0.0.1"})
    client = WebastoModbus("127.0.0.1", port, unit_id=255)
    coord = WebastoCoordinator(hass, entry, client)
    coord.controller = ChargeControl(hass, entry, coord)
    return server, client, state, scn, states, coord


async def _poll(coord, state, scn, states, base):
    """One poll cycle: simulator tick, P1 meters = base load + car draw, poll."""
    state.tick(scn)
    for i, amps in enumerate(_car_currents(state), start=1):
        states.set_phase(i, base[i - 1] + amps)
    return await coord._async_update_data()


async def _close(server, client) -> None:
    await client.async_close()
    server.close()
    await server.wait_closed()


def test_sim_two_phase_car_with_loaded_third_phase_learns_and_keeps_16a() -> None:
    """The reported case: car on L1+L2, heavy house load on the unused L3."""

    async def main() -> None:
        server, client, state, scn, states, coord = await _open(car_phases=2)
        base = (2.0, 2.0, 12.0)
        try:
            for _ in range(6):
                await _poll(coord, state, scn, states, base)

            ctl = coord.controller
            assert ctl._phase_usage.used == frozenset({1, 2})
            assert ctl.dlb_phases_in_use == [1, 2]
            assert state.holding[5004] == 16
            assert state.input[1000] == 2  # charging

            # The unused L3 rises to 22 A: the learned set no longer includes it,
            # so the charge stays at 16 A instead of being throttled or stopped.
            heavy = (2.0, 2.0, 22.0)
            for _ in range(4):
                await _poll(coord, state, scn, states, heavy)

            assert state.holding[5004] == 16
            assert state.input[1000] == 2
            assert ctl.dlb_phases_in_use == [1, 2]
        finally:
            await _close(server, client)

    asyncio.run(main())


def test_sim_switch_1_to_3_with_two_phase_car_stays_open_then_relearns() -> None:
    """A 3-phase request that the car only fills with two phases never
    confirms the switch: the cap keeps all phases until the timeout, then the
    set falls back to unknown and re-learns from the measurement."""

    async def main() -> None:
        server, client, state, scn, states, coord = await _open(car_phases=2)
        base = (2.0, 2.0, 5.0)
        ctl = coord.controller
        ctl._phase_usage.switch_settle_s = 0.0
        ctl._phase_usage.switch_timeout_s = 0.15
        try:
            # Start on 1 phase: the car draws on L1 only.
            ctl.phase_preference = PHASE_1P
            for _ in range(6):
                await _poll(coord, state, scn, states, base)
                ctl._last_switch = None  # bypass the 20 s setpoint quiet window
            assert state.holding[405] == 0
            assert ctl._phase_usage.used == frozenset({1})
            assert ctl.dlb_phases_in_use == [1]

            # Ask for 3 phases. The car keeps drawing on L1+L2: not the target.
            ctl.phase_preference = PHASE_3P
            await _poll(coord, state, scn, states, base)
            ctl._last_switch = None
            assert state.holding[405] == 1
            assert ctl._phase_usage.switch_pending

            for _ in range(4):
                await _poll(coord, state, scn, states, base)
            # Strict confirmation: the pending switch stays open and all three
            # phases keep counting.
            assert ctl._phase_usage.switch_pending
            assert ctl.dlb_phases_in_use == [1, 2, 3]

            await asyncio.sleep(0.2)
            await _poll(coord, state, scn, states, base)
            assert ctl._phase_usage.used is None
            assert not ctl._phase_usage.switch_pending

            for _ in range(4):
                await _poll(coord, state, scn, states, base)
            assert ctl._phase_usage.used == frozenset({1, 2})
            assert ctl.dlb_phases_in_use == [1, 2]
        finally:
            await _close(server, client)

    asyncio.run(main())


def test_sim_dlb_pause_keeps_learned_phases_and_resumes_at_16a() -> None:
    """A DLB pause (setpoint 0) must not unlearn the phase set; when the load
    falls away the charge resumes at the learned two phases."""

    async def main() -> None:
        server, client, state, scn, states, coord = await _open(car_phases=2)
        base = (2.0, 2.0, 5.0)
        ctl = coord.controller
        try:
            for _ in range(6):
                await _poll(coord, state, scn, states, base)
            assert state.holding[5004] == 16
            assert ctl._phase_usage.used == frozenset({1, 2})

            # Heavy load on L1: room for the charger drops below 6 A.
            paused = (20.0, 2.0, 5.0)
            await _poll(coord, state, scn, states, paused)
            assert state.holding[5004] == 0

            for _ in range(4):
                await _poll(coord, state, scn, states, paused)
                assert state.holding[5004] == 0
            assert ctl._phase_usage.used == frozenset({1, 2})
            assert ctl.dlb_phases_in_use == [1, 2]

            # Load falls away: resumes at 16 A on the learned two phases.
            for _ in range(2):
                await _poll(coord, state, scn, states, base)
            assert state.holding[5004] == 16
            assert state.input[1000] == 2
            assert ctl._phase_usage.used == frozenset({1, 2})
        finally:
            await _close(server, client)

    asyncio.run(main())
