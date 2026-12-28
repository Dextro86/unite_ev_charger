"""The Unite EV Charger integration."""
from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store

from .const import (
    CONF_HOST,
    CONF_PORT,
    CONF_UNIT_ID,
    DEFAULT_PORT,
    DEFAULT_UNIT_ID,
    DOMAIN,
    PLATFORMS,
)
from .controller import ChargeControl
from .coordinator import WebastoCoordinator
from .modbus import WebastoModbus, WebastoModbusError

_LOGGER = logging.getLogger(__name__)


def _baseline_store(hass: HomeAssistant, entry: ConfigEntry) -> Store:
    return Store(hass, 1, f"{DOMAIN}_baseline_{entry.entry_id}")


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Unite EV Charger from a config entry."""
    client = WebastoModbus(
        host=entry.data[CONF_HOST],
        port=entry.data.get(CONF_PORT, DEFAULT_PORT),
        unit_id=entry.data.get(CONF_UNIT_ID, DEFAULT_UNIT_ID),
    )
    coordinator = WebastoCoordinator(hass, entry, client)

    try:
        await coordinator.async_read_device_info()
    except WebastoModbusError as err:
        await client.async_close()
        raise ConfigEntryNotReady(f"Could not reach the charger: {err}") from err

    coordinator.controller = ChargeControl(hass, entry, coordinator)
    # Opt-in evcc watchdog (external mode only, off by default): never fails setup.
    try:
        await coordinator.async_start_evcc_watchdog(async_get_clientsession(hass))
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Could not start the evcc watchdog", exc_info=True)
    await coordinator.async_config_entry_first_refresh()

    # Tell the user when DLB lacks a phase sensor their installation requires
    # (legacy configs keep the old calculation). Never fails setup.
    try:
        await coordinator.async_check_dlb_config()
    except Exception:  # noqa: BLE001 - support UX only
        _LOGGER.debug("Could not check DLB sensor configuration", exc_info=True)

    await _async_maybe_repair_unique_id(hass, entry, coordinator)

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # Inventory the JSON config fields once (best effort): known keys let
    # config writes skip a doomed JSON attempt and go straight to webconfig.
    try:
        await coordinator.async_read_config_fields_once()
    except Exception:  # noqa: BLE001 - luxury measurement, never fails setup
        pass
    # Read the lockable-cable installation setting once in the background; the
    # switch stays unavailable until it is known (or when no web UI login set).
    hass.async_create_task(coordinator.async_refresh_lockable_cable())
    entry.async_on_unload(entry.add_update_listener(_async_reload_on_update))

    async def _async_restore_on_stop(_event) -> None:
        coord: WebastoCoordinator | None = hass.data.get(DOMAIN, {}).get(entry.entry_id)
        if coord is not None:
            try:
                await coord.async_restore_baseline_on_exit()
            except Exception:  # noqa: BLE001 - shutdown must never hang on this
                _LOGGER.exception("Baseline restore on shutdown failed")

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _async_restore_on_stop)
    )
    return True


async def _async_maybe_repair_unique_id(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: WebastoCoordinator
) -> None:
    """One-time repair for entries created while the serial was unreadable.

    Those carry "host:port" as unique_id, so a retried setup (with the real
    serial) slips past the duplicate check and spawns a second entry/device
    polling the same charger. Straighten to the serial once known; if the
    serial entry already exists this one is the duplicate and the user is
    told to remove one.
    """
    legacy = f"{entry.data[CONF_HOST]}:{entry.data.get(CONF_PORT, DEFAULT_PORT)}"
    if entry.unique_id != legacy:
        return
    serial = str(coordinator.device.serial_number or "").strip()
    if not serial or serial == legacy:
        return
    clash = [
        e
        for e in hass.config_entries.async_entries(DOMAIN)
        if e.entry_id != entry.entry_id and e.unique_id == serial
    ]
    if clash:
        _LOGGER.warning(
            "Two integration entries point at the same charger (serial %s); "
            "remove one under Settings -> Devices & Services",
            serial,
        )
        return
    hass.config_entries.async_update_entry(entry, unique_id=serial)
    _LOGGER.info("Repaired integration entry to use the charger serial")


async def _async_reload_on_update(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        coordinator: WebastoCoordinator = hass.data[DOMAIN].pop(entry.entry_id)
        try:
            await coordinator.async_stop_evcc_watchdog()
        except Exception:  # noqa: BLE001 - unload must still close the client
            _LOGGER.debug("Could not stop the evcc watchdog", exc_info=True)
        if coordinator.controller is not None:
            await coordinator.controller.async_shutdown()
        try:
            await coordinator.async_restore_baseline_on_exit()
        except Exception:  # noqa: BLE001 - unload must still close the client
            _LOGGER.exception("Baseline restore on unload failed")
        await coordinator.client.async_close()
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove a config entry; drop its stored register baseline."""
    try:
        await _baseline_store(hass, entry).async_remove()
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Could not remove the stored register baseline", exc_info=True)
