"""Diagnostics for the Unite EV Charger."""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime
from time import monotonic
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.loader import async_get_integration

from . import control as ctrl
from .const import (
    CONF_HOST,
    CONF_REST_PASSWORD,
    CONF_REST_USERNAME,
    DOMAIN,
    PHASE_1P,
    PHASE_3P,
)
from .coordinator import WebastoCoordinator

# Never leak the wallbox address, serial, or the web-UI credentials in a
# downloadable diagnostics file.
TO_REDACT = {CONF_HOST, CONF_REST_USERNAME, CONF_REST_PASSWORD, "serial_number", "session_rfid"}


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt is not None else None


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    coordinator: WebastoCoordinator = hass.data[DOMAIN][entry.entry_id]
    controller = coordinator.controller
    data = coordinator.data
    integration = await async_get_integration(hass, DOMAIN)

    out: dict[str, Any] = {
        "version": integration.version,
        "entry": {
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": async_redact_data(dict(entry.options), TO_REDACT),
        },
        "device": async_redact_data(asdict(coordinator.device), TO_REDACT),
        "modbus_stats": asdict(coordinator.client.stats),
        "event_log": coordinator.event_log.as_list(),
        "wallbox": asdict(data) if data is not None else None,
        "last_update_success": coordinator.last_update_success,
        "rest": {
            "last_restart_at": _iso(coordinator.rest_last_restart_at),
            "last_restart_result": coordinator.rest_last_restart_result,
        },
        "evcc_watchdog": (
            None
            if coordinator.evcc_watchdog is None
            else {
                "mode": coordinator.evcc_watchdog.mode,
                "source": coordinator.evcc_watchdog.source,
                "timeout_s": coordinator.evcc_watchdog.timeout_s,
                "throttled": coordinator.evcc_throttled,
                "seconds_since_seen": round(coordinator.evcc_watchdog.seconds_since_seen(), 1),
                "last_error": coordinator.evcc_watchdog.last_error,
            }
        ),
    }

    if controller is not None:
        out["controller"] = {
            "mode": controller.mode,
            "charging_enabled": controller.charging_enabled,
            "manual_current": controller.manual_current,
            "computed_setpoint": controller.computed_setpoint,
            "available_surplus_w": controller.available_surplus_w,
            "requested_phase": controller.requested_phase,
            "dlb_block_reason": controller._dlb_block_reason,
            "dlb_phases_in_use": controller.dlb_phases_in_use,
            "dlb_phases_learned": (
                sorted(controller._phase_usage.used)
                if controller._phase_usage.used is not None
                else None
            ),
            "recovery_status": controller.recovery_status,
            "recovery_active": controller.recovery_active,
            "recovery_remaining_s": controller.recovery_remaining_s,
            "last_recovery_at": _iso(controller.last_recovery_at),
            "last_recovery_result": controller.last_recovery_result,
        }

    # Interpreted state (the State Inspector), so a bug report reads on its own.
    if data is not None:
        requested_3p = controller is not None and controller.requested_phase == PHASE_3P
        requested_1p = controller is not None and controller.requested_phase == PHASE_1P
        mismatch = ctrl.mismatch_direction(
            data.charging, requested_3p, requested_1p,
            data.current_l1_a, data.current_l2_a, data.current_l3_a,
        ) is not None
        restarting = (
            coordinator.rest_restart_until is not None
            and monotonic() < coordinator.rest_restart_until
        )
        out["interpreted"] = {
            "charger_state": ctrl.derive_charger_state(
                connection_ok=coordinator.last_update_success,
                restarting=restarting,
                faulted=data.faulted,
                vehicle_connected=data.vehicle_connected,
                charging=data.charging,
                phase_mismatch=mismatch,
                recovery_active=controller.recovery_active if controller is not None else False,
            ),
            "phase_mismatch": mismatch,
        }

    return out
