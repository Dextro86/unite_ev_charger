"""Controller-level DLB tests for a car that uses fewer phases than installed.

Issue #11: a car charging on two of three phases used to be capped by house
load on the unused phase. These tests drive the real ChargeControl: feed the
charger's channel currents through ``_observe_phase_usage`` and read the
resulting ``_dlb_cap`` + setpoint.

The earlier baseline ("before") version of these tests is kept in the scratch
folder (dlb_phase_usage_baseline_tests.py.txt).
"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from uec import control
from uec.controller import ChargeControl
from uec.models import WallboxData
from uec.phase_usage import PhaseUsage

OPTIONS = {
    "dlb_enabled": True,
    "main_fuse_a": 25,
    "dlb_margin_a": 2,
    "dlb_current_l1": "sensor.l1",
    "dlb_current_l2": "sensor.l2",
    "dlb_current_l3": "sensor.l3",
    "min_current": 6,
    "max_current": 16,
    "control_mode": "internal",
    "default_mode": "manual",
    "meter_model": "none",
    "grid_phases": "3",
}


class FakeStates:
    def __init__(self, values: dict[str, object], age_s: float = 1.0) -> None:
        self._values = values
        self._age_s = age_s

    def get(self, entity_id: str):
        if entity_id not in self._values:
            return None
        return SimpleNamespace(
            state=self._values[entity_id],
            attributes={"unit_of_measurement": "A"},
            last_reported=datetime.now(timezone.utc) - timedelta(seconds=self._age_s),
            last_updated=datetime.now(timezone.utc) - timedelta(seconds=self._age_s),
        )


class FakeClient:
    def __init__(self) -> None:
        self.writes: list[tuple[str, int]] = []

    async def write_register(self, reg, value) -> None:
        self.writes.append((reg.name, value))


class FakeCoordinator:
    def __init__(self) -> None:
        self.client = FakeClient()
        self.device = SimpleNamespace(phases_supported=3, max_current_a=16, min_current_a=6)
        self.data = None

    def async_update_listeners(self) -> None:
        pass

    async def async_request_refresh(self) -> None:
        pass


def _control(values: dict[str, object], options: dict | None = None):
    hass = SimpleNamespace(states=FakeStates(values))
    coord = FakeCoordinator()
    ctl = ChargeControl(hass, SimpleNamespace(options=options or OPTIONS), coord)
    return ctl, coord


def _charging_on(l1: float, l2: float, l3: float) -> WallboxData:
    """A car in state C (charging) drawing the given current per channel."""
    d = WallboxData()
    d.charge_point_state_raw = 2  # ChargePointState.CHARGING
    d.cable_state_raw = 2  # vehicle connected
    d.current_l1_a, d.current_l2_a, d.current_l3_a = l1, l2, l3
    return d


def _learn(ctl: ChargeControl, data: WallboxData, polls: int = 3, commanded: int = 16) -> None:
    """Feed `polls` identical charging polls with a real command behind them."""
    ctl._last_setpoint = commanded
    for _ in range(polls):
        ctl._observe_phase_usage(data)


def _evaluate(ctl: ChargeControl, data: WallboxData) -> tuple[float, int]:
    cap = ctl._dlb_cap(data)
    setpoint = control.finalize_a(
        16,
        dlb_cap=cap,
        limits=ctl.limits,
        charging_enabled=True,
        vehicle_connected=True,
    )
    return cap, setpoint


# -- the reported two-phase case --------------------------------------------
def test_start_is_conservative_until_the_used_phases_are_confirmed():
    """Before a pattern is confirmed, every configured phase counts (as before)."""
    ctl, _ = _control({"sensor.l1": "18", "sensor.l2": "18", "sensor.l3": "22"})
    data = _charging_on(16, 16, 0)
    assert data.phases_in_use == 2
    assert _evaluate(ctl, data) == (1.0, 0)  # L3 house load still caps: 25-2-22

    _learn(ctl, data, polls=2)
    assert ctl._phase_usage.used is None  # not yet confirmed
    assert ctl._dlb_cap(data) == 1.0

    _learn(ctl, data, polls=1)
    assert ctl._phase_usage.used == frozenset({1, 2})
    assert ctl.dlb_phases_in_use == [1, 2]
    cap, setpoint = _evaluate(ctl, data)
    assert cap == 21.0  # L1/L2 room = 25-2-(18-16) = 21
    assert setpoint == 16


def test_two_phase_car_with_loaded_third_phase_charges_at_max_after_learning():
    ctl, _ = _control({"sensor.l1": "18", "sensor.l2": "18", "sensor.l3": "22"})
    data = _charging_on(16, 16, 0)
    _learn(ctl, data)
    assert _evaluate(ctl, data) == (21.0, 16)


def test_three_phase_car_is_unchanged():
    ctl, _ = _control({"sensor.l1": "18", "sensor.l2": "18", "sensor.l3": "18"})
    data = _charging_on(16, 16, 16)
    _learn(ctl, data)
    assert ctl._phase_usage.used == frozenset({1, 2, 3})
    assert _evaluate(ctl, data) == (21.0, 16)


def test_one_phase_car_in_three_phase_config_is_freed_after_learning():
    ctl, _ = _control({"sensor.l1": "18", "sensor.l2": "22", "sensor.l3": "22"})
    data = _charging_on(16, 0, 0)
    assert data.phases_in_use == 1
    assert _evaluate(ctl, data) == (1.0, 0)  # conservative before learning
    _learn(ctl, data)
    assert ctl.dlb_phases_in_use == [1]
    assert _evaluate(ctl, data) == (21.0, 16)


def test_unused_phase_house_load_no_longer_steers_the_cap():
    """L3 load no longer changes the limit once only L1/L2 are in use."""
    data = _charging_on(16, 16, 0)
    for l3_house in ("8", "12", "22"):
        ctl, _ = _control({"sensor.l1": "18", "sensor.l2": "18", "sensor.l3": l3_house})
        _learn(ctl, data)
        assert ctl._dlb_cap(data) == 21.0


def test_dlb_pause_keeps_the_learned_phases():
    """Our own 0 A makes every channel read 0; that must not forget the car."""
    ctl, _ = _control({"sensor.l1": "18", "sensor.l2": "18", "sensor.l3": "22"})
    data = _charging_on(16, 16, 0)
    _learn(ctl, data)
    ctl._last_setpoint = 0  # the DLB cap paused the session
    paused = _charging_on(0, 0, 0)
    for _ in range(5):
        ctl._observe_phase_usage(paused)
    assert ctl._phase_usage.used == frozenset({1, 2})
    assert ctl.dlb_phases_in_use == [1, 2]
    # Resuming with the same phases keeps the learned set.
    ctl._last_setpoint = 16
    ctl._observe_phase_usage(data)
    assert ctl._dlb_cap(data) == 21.0


def test_incomplete_legacy_config_keeps_the_old_calculation():
    """An existing entry without L3 keeps working exactly as before."""
    opts = {**OPTIONS, "dlb_current_l3": None}
    ctl, _ = _control({"sensor.l1": "18", "sensor.l2": "22"}, opts)
    data = _charging_on(16, 16, 0)
    assert ctl._dlb_phases_complete is False
    _learn(ctl, data, polls=5)
    assert ctl._phase_usage.used is None  # active-phase logic stays off
    cap, setpoint = _evaluate(ctl, data)
    # Old calculation over the configured sensors: L1 21, L2 25-2-(22-16)=17.
    assert cap == 17.0
    assert setpoint == 16


# -- phase switching ---------------------------------------------------------
def test_a_switch_adds_the_target_phases_before_the_car_draws_there():
    ctl, coord = _control({"sensor.l1": "18", "sensor.l2": "18", "sensor.l3": "22"})
    ctl._phase_usage = PhaseUsage(switch_settle_s=0.0, switch_timeout_s=300.0)
    data = _charging_on(16, 16, 0)
    _learn(ctl, data)
    assert ctl.dlb_phases_in_use == [1, 2]

    asyncio.run(ctl._write_phase(3))  # 405 = three phases
    assert ctl._phase_usage.switch_pending
    assert coord.client.writes[-1][0] == "phase_switch"
    # While the switch is pending, the target phase already counts.
    assert ctl.dlb_phases_in_use == [1, 2, 3]
    assert ctl._dlb_cap(data) == 1.0  # L3 (22 A house) counts again

    # The car starts drawing on all three: after the confirming polls the
    # measured set wins and the switch is done.
    three = _charging_on(16, 16, 16)
    _learn(ctl, three)
    assert ctl._phase_usage.used == frozenset({1, 2, 3})
    assert not ctl._phase_usage.switch_pending


def test_a_switch_that_never_confirms_falls_back_to_all_phases():
    ctl, _ = _control({"sensor.l1": "18", "sensor.l2": "18", "sensor.l3": "22"})
    ctl._phase_usage = PhaseUsage(switch_settle_s=0.0, switch_timeout_s=0.05)
    data = _charging_on(16, 16, 0)
    _learn(ctl, data)
    assert ctl.dlb_phases_in_use == [1, 2]

    asyncio.run(ctl._write_phase(3))
    time.sleep(0.08)  # no confirming measurements arrive
    assert ctl.dlb_phases_in_use == [1, 2, 3]  # querying expires the switch
    assert ctl._phase_usage.used is None
    assert not ctl._phase_usage.switch_pending
    assert ctl._dlb_cap(data) == 1.0


# -- session lifecycle -------------------------------------------------------
def test_disconnect_resets_the_learned_phases_for_the_next_session():
    ctl, _ = _control({"sensor.l1": "18", "sensor.l2": "18", "sensor.l3": "22"})
    data = _charging_on(16, 16, 0)
    _learn(ctl, data)
    assert ctl._phase_usage.used == frozenset({1, 2})

    unplugged = WallboxData()
    unplugged.cable_state_raw = 0
    unplugged.charge_point_state_raw = 0
    ctl._was_connected = True
    asyncio.run(ctl.async_apply(unplugged))
    assert ctl._phase_usage.used is None
    assert ctl.dlb_phases_in_use == [1, 2, 3]
