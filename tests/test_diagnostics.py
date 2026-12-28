"""Diagnostics use Home Assistant's version, not a blocking manifest read."""
from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from pathlib import Path
from types import SimpleNamespace

from uec.const import DOMAIN
from uec.eventlog import EventLog
from uec.models import DeviceInfo
from uec.modbus import ModbusStats

PKG_DIR = Path(__file__).resolve().parents[1] / "custom_components" / "unite_ev_charger"


def _redact(data, keys):
    return {k: ("**REDACTED**" if k in keys else v) for k, v in data.items()}


if "homeassistant.components.diagnostics" not in sys.modules:
    components = sys.modules.setdefault(
        "homeassistant.components", types.ModuleType("homeassistant.components")
    )
    ha_diag = types.ModuleType("homeassistant.components.diagnostics")
    ha_diag.async_redact_data = _redact
    sys.modules["homeassistant.components.diagnostics"] = ha_diag
    components.diagnostics = ha_diag  # type: ignore[attr-defined]

_LOADER_CALLS: list[tuple] = []


async def _fake_get_integration(hass, domain):
    _LOADER_CALLS.append((hass, domain))
    return SimpleNamespace(version="9.9.9-test")


if "homeassistant.loader" not in sys.modules:
    _loader = types.ModuleType("homeassistant.loader")
    _loader.async_get_integration = _fake_get_integration  # type: ignore[attr-defined]
    sys.modules["homeassistant.loader"] = _loader

if "uec.diagnostics" not in sys.modules:
    _spec = importlib.util.spec_from_file_location("uec.diagnostics", PKG_DIR / "diagnostics.py")
    _mod = importlib.util.module_from_spec(_spec)
    sys.modules["uec.diagnostics"] = _mod
    _spec.loader.exec_module(_mod)

diag = sys.modules["uec.diagnostics"]


def _coordinator() -> SimpleNamespace:
    return SimpleNamespace(
        controller=None,
        data=None,
        device=DeviceInfo(),
        client=SimpleNamespace(stats=ModbusStats()),
        event_log=EventLog(),
        last_update_success=True,
        rest_last_restart_at=None,
        rest_last_restart_result=None,
        evcc_watchdog=None,
        evcc_throttled=False,
        rest_restart_until=None,
    )


def test_diagnostics_reads_the_version_from_home_assistant() -> None:
    coord = _coordinator()
    entry = SimpleNamespace(entry_id="e1", data={"host": "192.0.2.1"}, options={})
    hass = SimpleNamespace(data={DOMAIN: {"e1": coord}})
    _LOADER_CALLS.clear()

    out = asyncio.run(diag.async_get_config_entry_diagnostics(hass, entry))

    assert out["version"] == "9.9.9-test"
    assert _LOADER_CALLS == [(hass, DOMAIN)]
    assert out["entry"]["data"]["host"] == "**REDACTED**"
