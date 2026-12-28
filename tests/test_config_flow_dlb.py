"""DLB grid-sensor requirement: options flow, charge step and Repair notice.

Danny's question: does DLB require L1 on a 1-phase installation and L1+L2+L3
on a 3-phase installation, only when DLB is switched on? This file exercises
the rules where the user meets them: the dlb step, the charge step (changing
the installation phases while DLB is on) and the Repair check for existing
entries.
"""
from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("voluptuous", reason="config_flow tests need voluptuous")

from uec.const import (
    CONF_DLB_CURRENT_L1,
    CONF_DLB_CURRENT_L2,
    CONF_DLB_CURRENT_L3,
    CONF_DLB_ENABLED,
    CONF_DLB_MARGIN_A,
    CONF_GRID_PHASES,
    CONF_MAIN_FUSE_A,
    CONF_MAX_CURRENT,
    CONF_MIN_CURRENT,
    DOMAIN,
    GRID_PHASES_1,
    GRID_PHASES_3,
)

PKG_DIR = Path(__file__).resolve().parents[1] / "custom_components" / "unite_ev_charger"

# -- Home Assistant stubs needed to import config_flow ----------------------
_ce = sys.modules["homeassistant.config_entries"]


class _ConfigFlow:
    def __init_subclass__(cls, **kwargs) -> None:
        super().__init_subclass__()


class _OptionsFlow:
    def async_show_form(self, *, step_id, data_schema=None, errors=None, **kwargs):
        return {"type": "form", "step_id": step_id, "errors": dict(errors or {})}

    def async_show_menu(self, *, step_id, menu_options=None):
        return {"type": "menu", "step_id": step_id, "menu_options": list(menu_options or [])}

    def add_suggested_values_to_schema(self, schema, values):
        return schema


_ce.ConfigFlow = _ConfigFlow
_ce.OptionsFlow = _OptionsFlow
_ce.ConfigFlowResult = dict

_ha_const = sys.modules.setdefault("homeassistant.const", types.ModuleType("homeassistant.const"))
_ha_const.CONF_NAME = "name"

sys.modules["homeassistant.core"].callback = lambda func: func


class _SelConfig:
    def __init__(self, *args, **kwargs) -> None:
        self.args = args
        self.kwargs = kwargs


class _Sel:
    def __init__(self, *args, **kwargs) -> None:
        self.args = args
        self.kwargs = kwargs

    def __call__(self, value):
        return value


class _SelectSelectorMode:
    DROPDOWN = "dropdown"
    LIST = "list"


class _NumberSelectorMode:
    BOX = "box"


class _TextSelectorType:
    TEXT = "text"
    PASSWORD = "password"


_sel = types.ModuleType("homeassistant.helpers.selector")
for _n in ("EntitySelector", "NumberSelector", "SelectSelector", "TextSelector"):
    setattr(_sel, _n, type(_n, (_Sel,), {}))
for _n in ("EntitySelectorConfig", "NumberSelectorConfig", "SelectSelectorConfig", "TextSelectorConfig"):
    setattr(_sel, _n, type(_n, (_SelConfig,), {}))
_sel.SelectSelectorMode = _SelectSelectorMode
_sel.NumberSelectorMode = _NumberSelectorMode
_sel.TextSelectorType = _TextSelectorType
sys.modules["homeassistant.helpers.selector"] = _sel
sys.modules["homeassistant.helpers"].selector = _sel  # type: ignore[attr-defined]

# Issue registry stub for the Repair check.
_IR_CALLS: list[tuple] = []


class _IssueSeverity:
    WARNING = "warning"
    ERROR = "error"


def _ir_create(hass, domain, issue_id, **kwargs) -> None:
    _IR_CALLS.append(("create", domain, issue_id, kwargs))


def _ir_delete(hass, domain, issue_id) -> None:
    _IR_CALLS.append(("delete", domain, issue_id, {}))


_ir = types.ModuleType("homeassistant.helpers.issue_registry")
_ir.IssueSeverity = _IssueSeverity
_ir.async_create_issue = _ir_create
_ir.async_delete_issue = _ir_delete
sys.modules["homeassistant.helpers.issue_registry"] = _ir

if "uec.config_flow" not in sys.modules:
    _spec = importlib.util.spec_from_file_location("uec.config_flow", PKG_DIR / "config_flow.py")
    _mod = importlib.util.module_from_spec(_spec)
    sys.modules["uec.config_flow"] = _mod
    _spec.loader.exec_module(_mod)

cf = sys.modules["uec.config_flow"]

from uec.coordinator import WebastoCoordinator  # noqa: E402


def _flow(options: dict | None = None):
    entry = SimpleNamespace(entry_id="e1", options=dict(options or {}), data={"host": "192.0.2.1"})
    flow = cf.UniteOptionsFlow(entry)
    flow.hass = SimpleNamespace(data={})
    return flow


def _charge_input(grid: str) -> dict:
    return {
        CONF_MIN_CURRENT: 6,
        CONF_MAX_CURRENT: 16,
        CONF_GRID_PHASES: grid,
    }


# -- the rule itself: DLB off needs nothing, DLB on follows the installation --


def test_dlb_off_requires_no_grid_sensor_on_any_installation():
    flow = _flow()
    assert flow._dlb_sensors_missing(GRID_PHASES_1, {CONF_DLB_ENABLED: False}) == []
    assert flow._dlb_sensors_missing(GRID_PHASES_3, {CONF_DLB_ENABLED: False}) == []
    # no value at all counts as off
    assert flow._dlb_sensors_missing(GRID_PHASES_3, {}) == []


def test_dlb_on_one_phase_requires_only_l1():
    flow = _flow()
    base = {CONF_DLB_ENABLED: True}
    assert flow._dlb_sensors_missing(GRID_PHASES_1, base) == [1]
    assert flow._dlb_sensors_missing(GRID_PHASES_1, {**base, CONF_DLB_CURRENT_L1: "sensor.l1"}) == []
    # a 1-phase installation never needs L2/L3
    filled = {**base, CONF_DLB_CURRENT_L1: "sensor.l1", CONF_DLB_CURRENT_L2: "", CONF_DLB_CURRENT_L3: ""}
    assert flow._dlb_sensors_missing(GRID_PHASES_1, filled) == []


def test_dlb_on_three_phases_requires_l1_l2_and_l3():
    flow = _flow()
    base = {CONF_DLB_ENABLED: True}
    assert flow._dlb_sensors_missing(GRID_PHASES_3, base) == [1, 2, 3]
    assert flow._dlb_sensors_missing(GRID_PHASES_3, {**base, CONF_DLB_CURRENT_L1: "s1"}) == [2, 3]
    assert (
        flow._dlb_sensors_missing(
            GRID_PHASES_3, {**base, CONF_DLB_CURRENT_L1: "s1", CONF_DLB_CURRENT_L2: "s2"}
        )
        == [3]
    )
    # a gap in the middle is reported too (the first missing phase wins)
    assert (
        flow._dlb_sensors_missing(
            GRID_PHASES_3, {**base, CONF_DLB_CURRENT_L1: "s1", CONF_DLB_CURRENT_L3: "s3"}
        )
        == [2]
    )
    complete = {
        **base,
        CONF_DLB_CURRENT_L1: "s1",
        CONF_DLB_CURRENT_L2: "s2",
        CONF_DLB_CURRENT_L3: "s3",
    }
    assert flow._dlb_sensors_missing(GRID_PHASES_3, complete) == []


# -- the DLB options step: rejects and stores nothing; accepts complete -------


def test_dlb_step_rejects_a_three_phase_installation_missing_l2_or_l3():
    flow = _flow({CONF_GRID_PHASES: GRID_PHASES_3})
    result = asyncio.run(
        flow.async_step_dlb(
            {
                CONF_DLB_ENABLED: True,
                CONF_MAIN_FUSE_A: 25,
                CONF_DLB_MARGIN_A: 2,
                CONF_DLB_CURRENT_L1: "sensor.l1",
            }
        )
    )
    assert result["type"] == "form"
    assert result["step_id"] == "dlb"
    assert result["errors"] == {"base": "dlb_needs_l2"}
    assert CONF_DLB_ENABLED not in flow.options  # nothing stored on the error path

    result = asyncio.run(
        flow.async_step_dlb(
            {
                CONF_DLB_ENABLED: True,
                CONF_MAIN_FUSE_A: 25,
                CONF_DLB_MARGIN_A: 2,
                CONF_DLB_CURRENT_L1: "sensor.l1",
                CONF_DLB_CURRENT_L2: "sensor.l2",
            }
        )
    )
    assert result["errors"] == {"base": "dlb_needs_l3"}


def test_dlb_step_accepts_complete_sets_and_off_without_sensors():
    flow = _flow({CONF_GRID_PHASES: GRID_PHASES_3})
    ok = asyncio.run(
        flow.async_step_dlb(
            {
                CONF_DLB_ENABLED: True,
                CONF_MAIN_FUSE_A: 25,
                CONF_DLB_MARGIN_A: 2,
                CONF_DLB_CURRENT_L1: "s1",
                CONF_DLB_CURRENT_L2: "s2",
                CONF_DLB_CURRENT_L3: "s3",
            }
        )
    )
    assert ok["type"] == "menu"
    assert flow.options[CONF_DLB_ENABLED] is True

    flow_off = _flow({CONF_GRID_PHASES: GRID_PHASES_3})
    off = asyncio.run(
        flow_off.async_step_dlb(
            {CONF_DLB_ENABLED: False, CONF_MAIN_FUSE_A: 25, CONF_DLB_MARGIN_A: 2}
        )
    )
    assert off["type"] == "menu"
    assert flow_off.options[CONF_DLB_ENABLED] is False


def test_dlb_step_accepts_l1_only_on_a_one_phase_installation():
    flow = _flow({CONF_GRID_PHASES: GRID_PHASES_1})
    result = asyncio.run(
        flow.async_step_dlb(
            {
                CONF_DLB_ENABLED: True,
                CONF_MAIN_FUSE_A: 25,
                CONF_DLB_MARGIN_A: 2,
                CONF_DLB_CURRENT_L1: "sensor.l1",
            }
        )
    )
    assert result["type"] == "menu"
    assert flow.options[CONF_DLB_ENABLED] is True


def test_dlb_step_rejects_a_one_phase_installation_without_l1():
    flow = _flow({CONF_GRID_PHASES: GRID_PHASES_1})
    result = asyncio.run(
        flow.async_step_dlb(
            {CONF_DLB_ENABLED: True, CONF_MAIN_FUSE_A: 25, CONF_DLB_MARGIN_A: 2}
        )
    )
    assert result["errors"] == {"base": "dlb_needs_l1"}


# -- the charge step: changing the installation phases while DLB is on -------


def test_charge_step_refuses_three_phases_while_dlb_is_on_with_only_l1():
    flow = _flow(
        {
            CONF_DLB_ENABLED: True,
            CONF_DLB_CURRENT_L1: "sensor.l1",
            CONF_GRID_PHASES: GRID_PHASES_1,
        }
    )
    result = asyncio.run(flow.async_step_charge(_charge_input(GRID_PHASES_3)))
    assert result["type"] == "form"
    assert result["step_id"] == "charge"
    assert result["errors"] == {"base": "dlb_needs_l2"}
    assert flow.options[CONF_GRID_PHASES] == GRID_PHASES_1  # not stored

    # 1 phase with that same single L1 sensor is fine
    result = asyncio.run(flow.async_step_charge(_charge_input(GRID_PHASES_1)))
    assert result["type"] == "menu"


def test_charge_step_allows_any_phases_when_dlb_is_off():
    flow = _flow({CONF_DLB_ENABLED: False})
    result = asyncio.run(flow.async_step_charge(_charge_input(GRID_PHASES_3)))
    assert result["type"] == "menu"
    assert flow.options[CONF_GRID_PHASES] == GRID_PHASES_3


def test_charge_step_allows_three_phases_with_dlb_on_when_all_sensors_exist():
    flow = _flow(
        {
            CONF_DLB_ENABLED: True,
            CONF_DLB_CURRENT_L1: "s1",
            CONF_DLB_CURRENT_L2: "s2",
            CONF_DLB_CURRENT_L3: "s3",
            CONF_GRID_PHASES: GRID_PHASES_1,
        }
    )
    result = asyncio.run(flow.async_step_charge(_charge_input(GRID_PHASES_3)))
    assert result["type"] == "menu"
    assert flow.options[CONF_GRID_PHASES] == GRID_PHASES_3


# -- existing entries: Repair notice, never a control change ------------------


def _coord(options: dict) -> WebastoCoordinator:
    coord = WebastoCoordinator.__new__(WebastoCoordinator)
    coord.hass = SimpleNamespace(async_create_task=lambda coro: coro.close())
    coord.entry = SimpleNamespace(entry_id="e1", options=options, data={})
    return coord


def test_repair_notice_for_existing_three_phase_entry_missing_sensors():
    _IR_CALLS.clear()
    asyncio.run(
        _coord(
            {
                CONF_DLB_ENABLED: True,
                CONF_GRID_PHASES: GRID_PHASES_3,
                CONF_DLB_CURRENT_L1: "sensor.l1",
            }
        ).async_check_dlb_config()
    )
    assert _IR_CALLS == [
        (
            "create",
            DOMAIN,
            "e1_dlb_incomplete",
            {"is_fixable": False, "severity": "warning", "translation_key": "dlb_incomplete"},
        )
    ]


def test_repair_notice_uses_three_phases_when_the_option_is_missing():
    _IR_CALLS.clear()
    asyncio.run(
        _coord({CONF_DLB_ENABLED: True, CONF_DLB_CURRENT_L1: "sensor.l1"}).async_check_dlb_config()
    )
    assert [c[0] for c in _IR_CALLS] == ["create"]


def test_repair_notice_cleared_when_complete_or_dlb_off_or_one_phase():
    cases = [
        {
            CONF_DLB_ENABLED: True,
            CONF_GRID_PHASES: GRID_PHASES_3,
            CONF_DLB_CURRENT_L1: "s1",
            CONF_DLB_CURRENT_L2: "s2",
            CONF_DLB_CURRENT_L3: "s3",
        },
        {CONF_DLB_ENABLED: True, CONF_GRID_PHASES: GRID_PHASES_1, CONF_DLB_CURRENT_L1: "s1"},
        {CONF_DLB_ENABLED: False, CONF_GRID_PHASES: GRID_PHASES_3},
    ]
    for options in cases:
        _IR_CALLS.clear()
        asyncio.run(_coord(options).async_check_dlb_config())
        assert _IR_CALLS == [("delete", DOMAIN, "e1_dlb_incomplete", {})], options
