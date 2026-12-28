"""Unit tests for the active-phase DLB state machine (pure, no HA).

Covers: installations' required sensors, conservative unknown, learning from
stable patterns, immediate additions, confirmed removals only, frozen
measurements during our own 0 A / recovery, pending phase switches (union,
confirmation, timeout fallback) and session reset.
"""
from __future__ import annotations

from uec.phase_usage import (
    PhaseUsage,
    dlb_config_complete,
    missing_dlb_phases,
    required_dlb_phases,
)

ALL = frozenset({1, 2, 3})


def _obs(u: PhaseUsage, currents, t: float, *, charging=True, commanded=16.0, recovery=False):
    u.observe(currents, charging=charging, commanded_a=commanded, recovery=recovery, now=t)


def _learn(u: PhaseUsage, pattern, *, start=0.0, commanded=16.0) -> float:
    """Feed three identical polls and return the next timestamp."""
    t = start
    for _ in range(3):
        _obs(u, pattern, t, commanded=commanded)
        t += 10.0
    return t


# -- required inputs ---------------------------------------------------------
def test_required_dlb_sensors_follow_the_installation_phases():
    assert required_dlb_phases("1") == (1,)
    assert required_dlb_phases("3") == (1, 2, 3)
    assert required_dlb_phases(None) == (1, 2, 3)  # unknown -> strict
    assert missing_dlb_phases("3", "l1", None, "l3") == [2]
    assert missing_dlb_phases("1", "l1", None, None) == []
    assert dlb_config_complete("3", "a", "b", "c")
    assert not dlb_config_complete("3", "a", "b", None)


# -- unknown / learning ------------------------------------------------------
def test_unknown_counts_all_configured_phases():
    u = PhaseUsage()
    assert u.used is None
    assert u.phases_for_cap(ALL) == ALL
    assert u.phases_for_cap({1}) == frozenset({1})


def test_learning_waits_for_a_confirming_pattern():
    u = PhaseUsage()
    _obs(u, (16, 16, 0), 0)
    _obs(u, (16, 16, 0), 10)
    assert u.used is None  # two polls are not a confirmed state
    assert u.phases_for_cap(ALL) == ALL
    _obs(u, (16, 16, 0), 20)
    assert u.used == frozenset({1, 2})
    assert u.phases_for_cap(ALL) == frozenset({1, 2})


def test_a_phase_that_starts_drawing_counts_immediately():
    u = PhaseUsage()
    t = _learn(u, (16, 16, 0))
    _obs(u, (16, 16, 16), t)  # one poll: 3 draws current
    assert 3 in u.phases_for_cap(ALL)


def test_a_phase_only_leaves_after_a_confirmed_lower_pattern():
    u = PhaseUsage()
    t = _learn(u, (16, 16, 16))
    assert u.used == ALL

    _obs(u, (16, 16, 0), t)
    _obs(u, (16, 16, 0), t + 10)
    assert 3 in u.phases_for_cap(ALL)  # not yet confirmed
    _obs(u, (16, 16, 0), t + 20)
    assert u.used == frozenset({1, 2})
    assert u.phases_for_cap(ALL) == frozenset({1, 2})


def test_a_short_drop_does_not_remove_a_phase():
    u = PhaseUsage()
    t = _learn(u, (16, 16, 0))
    _obs(u, (16, 0, 0), t)
    _obs(u, (16, 0, 0), t + 10)
    _obs(u, (16, 16, 0), t + 20)  # L2 is back before the third low poll
    assert u.used == frozenset({1, 2})
    assert u.phases_for_cap(ALL) == frozenset({1, 2})


# -- frozen measurements -----------------------------------------------------
def test_our_own_zero_command_teaches_nothing():
    u = PhaseUsage()
    t = _learn(u, (16, 16, 0))
    for _ in range(5):
        _obs(u, (0, 0, 0), t, charging=False, commanded=0.0)
        t += 10
    assert u.used == frozenset({1, 2})
    assert u.phases_for_cap(ALL) == frozenset({1, 2})
    # Resuming with a normal command does not demote anything either.
    _obs(u, (16, 16, 0), t)
    assert u.phases_for_cap(ALL) == frozenset({1, 2})


def test_recovery_and_invalid_readings_are_ignored():
    u = PhaseUsage()
    t = _learn(u, (16, 16, 0))
    for _ in range(4):
        _obs(u, (16, 16, 0), t, recovery=True)
        _obs(u, (16, float("nan"), 0), t + 5)
        _obs(u, (16, None, 0), t + 6)
        t += 10
    assert u.used == frozenset({1, 2})
    assert u.phases_for_cap(ALL) == frozenset({1, 2})


def test_all_channels_below_the_threshold_change_nothing():
    u = PhaseUsage()
    t = _learn(u, (16, 16, 0))
    for _ in range(5):
        _obs(u, (0.3, 0.2, 0.0), t)  # noise while charging: not a state
        t += 10
    assert u.used == frozenset({1, 2})


# -- phase switches ----------------------------------------------------------
def test_a_switch_counts_old_and_target_phases_until_confirmed():
    u = PhaseUsage(switch_settle_s=30.0, switch_timeout_s=300.0)
    _learn(u, (16, 0, 0))
    assert u.used == frozenset({1})
    u.note_switch(3, now=100.0)
    assert u.phases_for_cap(ALL, now=101.0) == ALL  # old {1} + target {1,2,3}

    # Inside the settle window nothing is confirmed.
    _obs(u, (16, 16, 16), 110.0)
    assert u.used == frozenset({1})
    assert u.switch_pending

    # After the settle window, a stable pattern confirms the new state.
    _obs(u, (16, 16, 16), 131.0)
    _obs(u, (16, 16, 16), 141.0)
    _obs(u, (16, 16, 16), 151.0)
    assert u.used == ALL
    assert not u.switch_pending
    assert u.phases_for_cap(ALL, now=160.0) == ALL


def test_a_confirmed_switch_to_a_smaller_set_removes_the_old_phases():
    u = PhaseUsage(switch_settle_s=30.0, switch_timeout_s=300.0)
    _learn(u, (16, 16, 16))
    u.note_switch(1, now=100.0)
    assert u.phases_for_cap(ALL, now=101.0) == ALL  # {1,2,3} + target {1}
    for t in (131.0, 141.0, 151.0):
        _obs(u, (16, 0, 0), t)
    assert u.used == frozenset({1})
    assert u.phases_for_cap(ALL, now=160.0) == frozenset({1})


def test_an_unconfirmed_switch_falls_back_to_all_phases_after_the_timeout():
    u = PhaseUsage(switch_settle_s=30.0, switch_timeout_s=300.0)
    _learn(u, (16, 16, 0))
    u.note_switch(3, now=100.0)
    # The car never resumes charging: nothing confirms the switch.
    assert u.phases_for_cap(ALL, now=400.0) == ALL
    assert u.used is None
    assert not u.switch_pending


def test_reset_forgets_everything_for_the_next_session():
    u = PhaseUsage()
    _learn(u, (16, 16, 0))
    u.note_switch(3, now=100.0)
    assert u.used is not None
    u.reset()
    assert u.used is None
    assert not u.switch_pending
    assert u.phases_for_cap(ALL) == ALL


def test_a_switch_is_only_confirmed_by_the_target_phases():
    """A two-phase car under a 3-phase request must not end the switch early."""
    u = PhaseUsage(switch_settle_s=30.0, switch_timeout_s=120.0)
    _learn(u, (16, 16, 0))  # the car is known to use L1+L2
    u.note_switch(3, now=100.0)
    # After the settle window the car keeps drawing on two phases: not the target.
    for t in (131.0, 141.0, 151.0, 161.0, 171.0):
        _obs(u, (16, 16, 0), t)
    assert u.switch_pending
    assert u.phases_for_cap(ALL, now=175.0) == ALL

    # The timeout falls back to unknown = all phases; then ordinary learning
    # narrows again from a stable, charging pattern.
    assert u.phases_for_cap(ALL, now=230.0) == ALL
    assert u.used is None
    assert not u.switch_pending
    for t in (240.0, 250.0, 260.0):
        _obs(u, (16, 16, 0), t)
    assert u.used == frozenset({1, 2})
    assert u.phases_for_cap(ALL, now=270.0) == frozenset({1, 2})


def test_a_third_phase_arriving_after_the_settle_still_confirms_the_switch():
    u = PhaseUsage(switch_settle_s=30.0, switch_timeout_s=300.0)
    _learn(u, (16, 0, 0))
    u.note_switch(3, now=100.0)
    _obs(u, (16, 16, 0), 131.0)  # two phases first: not the target yet
    assert u.switch_pending
    for t in (140.0, 150.0, 160.0):
        _obs(u, (16, 16, 16), t)  # the third phase arrives
    assert u.used == ALL
    assert not u.switch_pending


def test_a_pause_during_a_pending_switch_changes_nothing_and_expires():
    u = PhaseUsage(switch_settle_s=10.0, switch_timeout_s=60.0)
    _learn(u, (16, 16, 0))
    u.note_switch(3, now=100.0)
    for t in (110.0, 120.0, 130.0):
        _obs(u, (0, 0, 0), t, charging=False, commanded=0.0)
    assert u.switch_pending
    assert u.phases_for_cap(ALL, now=131.0) == ALL  # still union with target
    assert u.phases_for_cap(ALL, now=170.0) == ALL  # timed out -> unknown
    assert u.used is None and not u.switch_pending
