"""Which phases does the car actually charge on? (DLB active-phase support)

Pure, Home Assistant-free state machine used by the DLB (main-fuse) limit.
The charger reports its own per-channel charging current (``current_l1_a`` ..
``current_l3_a``). A channel in use carries at least the IEC minimum (6 A); an
unused channel reads ~0 A.

Safety rules:

* unknown (session start, unconfirmed/failed phase switch, invalid readings)
  -> every configured phase counts (conservative);
* a phase joins the set as soon as its channel shows current (safe direction);
* a phase only leaves after a confirmed transition: the same lower pattern
  observed for ``confirm_polls`` consecutive settled charging polls;
* while a 405 phase switch is pending, old and target phases count together
  until the measurements confirm the new state; if that does not happen in
  time, the set falls back to unknown (all configured phases);
* nothing is learned while the controller itself commands 0 A or during phase
  recovery: those zero readings are our own doing, not the car's choice.

With correct one-to-one wiring and trustworthy measurements this lets DLB
limit on the phases the car really draws on. It cannot protect a phase that
the house alone already overloads without the car.
"""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from math import isfinite
from time import monotonic

from .const import GRID_PHASES_1

PHASE_USAGE_THRESHOLD_A = 2.0  # well below the 6 A IEC minimum
PHASE_USAGE_CONFIRM_POLLS = 3  # consecutive stable lower patterns to confirm
PHASE_USAGE_SWITCH_SETTLE_S = 30.0  # min. time after a 405 write before confirming
PHASE_USAGE_SWITCH_TIMEOUT_S = 300.0  # unconfirmed switch -> unknown (all phases)


def required_dlb_phases(grid_phases: str | None) -> tuple[int, ...]:
    """Phases that need a grid-current sensor when DLB is enabled.

    Tied to the installation's phase configuration, not to what the car uses:
    every physical phase must stay measurable for the moments the used set is
    unknown or changing, and for a later three-phase car.
    """
    return (1,) if grid_phases == GRID_PHASES_1 else (1, 2, 3)


def missing_dlb_phases(
    grid_phases: str | None,
    l1: str | None,
    l2: str | None,
    l3: str | None,
) -> list[int]:
    """The required DLB phases that have no sensor configured."""
    sensors = {1: l1, 2: l2, 3: l3}
    return [p for p in required_dlb_phases(grid_phases) if not sensors.get(p)]


def dlb_config_complete(
    grid_phases: str | None,
    l1: str | None,
    l2: str | None,
    l3: str | None,
) -> bool:
    return not missing_dlb_phases(grid_phases, l1, l2, l3)


@dataclass
class PhaseUsage:
    threshold_a: float = PHASE_USAGE_THRESHOLD_A
    confirm_polls: int = PHASE_USAGE_CONFIRM_POLLS
    switch_settle_s: float = PHASE_USAGE_SWITCH_SETTLE_S
    switch_timeout_s: float = PHASE_USAGE_SWITCH_TIMEOUT_S

    _used: frozenset[int] | None = field(default=None, init=False)
    _pending: frozenset[int] | None = field(default=None, init=False)
    _pending_since: float | None = field(default=None, init=False)
    _candidate: frozenset[int] | None = field(default=None, init=False)
    _candidate_polls: int = field(default=0, init=False)

    @property
    def used(self) -> frozenset[int] | None:
        """Confirmed phases in use; None = unknown."""
        return self._used

    @property
    def switch_pending(self) -> bool:
        return self._pending is not None

    def reset(self) -> None:
        """New session: forget everything learned."""
        self._used = None
        self._pending = None
        self._pending_since = None
        self._reset_candidate()

    def note_switch(self, phases: int, now: float | None = None) -> None:
        """Record that the phase setting (405) is being changed to 1 or 3."""
        self._pending = frozenset({1, 2, 3}) if phases >= 3 else frozenset({1})
        self._pending_since = monotonic() if now is None else now
        self._reset_candidate()

    def expire_switch(self, now: float | None = None) -> None:
        """An unconfirmed phase switch falls back to unknown (all phases)."""
        if self._pending is None or self._pending_since is None:
            return
        now = monotonic() if now is None else now
        if now - self._pending_since >= self.switch_timeout_s:
            self._pending = None
            self._pending_since = None
            self._used = None
            self._reset_candidate()

    def observe(
        self,
        currents: Sequence[float],
        *,
        charging: bool,
        commanded_a: float | None,
        recovery: bool,
        now: float | None = None,
    ) -> None:
        """Feed one poll. Only settled charging with a real command teaches."""
        now = monotonic() if now is None else now
        self.expire_switch(now)
        if recovery or not charging or commanded_a is None or commanded_a <= 0:
            self._reset_candidate()
            return
        pattern = self._pattern(currents)
        if pattern is None:
            self._reset_candidate()
            return

        if self._pending is not None:
            # A switch is under way: old and target phases count together until
            # the measurements confirm it. Only the requested state confirms:
            # a different stable pattern (for example a car that uses two of
            # the three phases) must not end the switch early. After the
            # timeout the set falls back to unknown (all phases) and ordinary
            # learning can narrow it again. A timeout never assumes the target
            # applied.
            if self._pending_since is None or now - self._pending_since < self.switch_settle_s:
                return
            if pattern != self._pending:
                self._reset_candidate()
                return
            if self._advance_candidate(pattern):
                self._used = pattern
                self._pending = None
                self._pending_since = None
                self._reset_candidate()
            return

        if self._used is None:
            # Learn from a stable pattern; a single poll does not decide.
            if self._advance_candidate(pattern):
                self._used = pattern
                self._reset_candidate()
            return

        # Known set: a newly used phase counts immediately (safe direction).
        extra = pattern - self._used
        if extra:
            self._used = self._used | extra
            self._candidate = pattern
            self._candidate_polls = 1
            return

        if pattern == self._used:
            self._reset_candidate()
            return

        # Narrowing needs a confirmed, stable lower pattern.
        if self._advance_candidate(pattern) and pattern <= self._used:
            self._used = pattern
            self._reset_candidate()

    def phases_for_cap(
        self, configured: Iterable[int], now: float | None = None
    ) -> frozenset[int]:
        """The phases whose grid-current headroom may limit the car right now."""
        now = monotonic() if now is None else now
        self.expire_switch(now)
        conf = frozenset(configured)
        if self._used is None:
            return conf
        active = self._used
        if self._pending is not None:
            active = active | self._pending
        return active & conf

    # -- internals -----------------------------------------------------------
    def _pattern(self, currents: Sequence[float]) -> frozenset[int] | None:
        pattern: set[int] = set()
        for idx, value in enumerate(currents[:3], start=1):
            if value is None:
                return None
            try:
                amps = float(value)
            except (TypeError, ValueError):
                return None
            if not isfinite(amps) or amps < 0:
                return None
            if amps >= self.threshold_a:
                pattern.add(idx)
        # No channel carrying current is not a usable observation.
        return frozenset(pattern) if pattern else None

    def _advance_candidate(self, pattern: frozenset[int]) -> bool:
        """Count consecutive identical patterns; True once confirmed."""
        if pattern == self._candidate:
            self._candidate_polls += 1
        else:
            self._candidate = pattern
            self._candidate_polls = 1
        return self._candidate_polls >= self.confirm_polls

    def _reset_candidate(self) -> None:
        self._candidate = None
        self._candidate_polls = 0
