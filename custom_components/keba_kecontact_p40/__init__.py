"""Support for KEBA KeContact P40 charging stations."""

import logging

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PASSWORD, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr, entity_registry as er

from .const import DOMAIN, OLD_DOMAIN
from .p40_api import P40ApiClient
from .p40_charging_station import P40ChargingStation

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.LOCK,
    Platform.NUMBER,
    Platform.SENSOR,
]


async def _async_take_over_old_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Move this wallbox's device and entities here from the old combined `keba` integration.

    Keeps entity IDs, names, areas and history, and stops the old entry polling the wallbox.
    """
    old = next(
        (
            old_entry
            for old_entry in hass.config_entries.async_entries(OLD_DOMAIN)
            if old_entry.unique_id == entry.unique_id
            and old_entry.data.get("device_type") == "p40"
            and not old_entry.disabled_by  # a disabled entry stays as its owner left it
        ),
        None,
    )
    if old is None:
        return

    dev_reg, ent_reg = dr.async_get(hass), er.async_get(hass)
    if dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
        # Set up on its own before (the old entry was disabled then); nothing to move.
        _LOGGER.warning(
            "%s is also set up in the old Keba integration; remove it there", old.title
        )
        return

    _LOGGER.info("Taking over %s from the old Keba integration", old.title)
    if old.state is ConfigEntryState.LOADED:
        if not await hass.config_entries.async_unload(old.entry_id):
            raise ConfigEntryNotReady(f"Could not unload the old Keba entry {old.title}")
    elif not old.state.recoverable:  # being set up or unloaded right now
        raise ConfigEntryNotReady(f"The old Keba entry {old.title} is busy")

    hass.config_entries.async_update_entry(
        entry,
        pref_disable_new_entities=old.pref_disable_new_entities,
        pref_disable_polling=old.pref_disable_polling,
    )
    for entity in er.async_entries_for_config_entry(ent_reg, old.entry_id):
        unique_id = entity.unique_id.replace(f"{OLD_DOMAIN}-", f"{DOMAIN}-", 1)
        if ent_reg.async_get_entity_id(entity.domain, DOMAIN, unique_id):
            continue  # already here; the old one is dropped with its entry
        # An unloaded entity leaves an "unavailable" state behind, which blocks the move.
        hass.states.async_remove(entity.entity_id)
        ent_reg.async_update_entity_platform(
            entity.entity_id,
            DOMAIN,
            new_config_entry_id=entry.entry_id,
            new_unique_id=unique_id,
        )
    # Entities first: moving a device removes the entities its old entry still owns.
    for device in dr.async_entries_for_config_entry(dev_reg, old.entry_id):
        dev_reg.async_update_device(
            device.id,
            new_config_entry_id=entry.entry_id,
            new_identifiers={
                (DOMAIN, ident[1]) for ident in device.identifiers if ident[0] == OLD_DOMAIN
            },
        )

    try:
        await hass.config_entries.async_remove(old.entry_id)
    except Exception:  # noqa: BLE001 - the old integration's code may no longer load
        _LOGGER.warning(
            "Could not remove the old Keba entry %s; remove it under Devices & services",
            old.title,
        )


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up a KEBA P40 charging station from a config entry."""
    host = entry.data[CONF_HOST]

    api_client = P40ApiClient(host)
    try:
        if not await api_client.is_p40():  # before the password goes to it
            raise ConfigEntryNotReady(f"{host} does not answer like a P40")
        if not await api_client.login(password=entry.data.get(CONF_PASSWORD, "")):
            raise ConfigEntryNotReady(f"Failed to authenticate with P40 at {host}")

        # Get device info to find serial number
        device_info = await api_client.get_device_info()
        if not device_info:
            raise ConfigEntryNotReady(f"Failed to get device info from P40 at {host}")
        if device_info.device_id != entry.unique_id:
            raise ConfigEntryNotReady(
                f"{host} is wallbox {device_info.device_id}, not {entry.unique_id}"
            )

        wallbox = await api_client.get_wallbox(prefer=device_info.device_id)
        if not wallbox:
            raise ConfigEntryNotReady(f"No wallbox found on P40 at {host}")
        serial_number = wallbox.get("serialNumber", device_info.device_id)

        # Only now that the login works and this is the same wallbox, and before the
        # first poll, so that two integrations never poll it side by side.
        await _async_take_over_old_entry(hass, entry)

        charging_station = P40ChargingStation(hass, entry, api_client, serial_number)
        await charging_station.initialize(device_info)
    except Exception as exc:
        _LOGGER.error(
            "Exception during P40 setup for %s: %s (type: %s)",
            host, str(exc), type(exc).__name__, exc_info=True,
        )
        await api_client.close()
        raise ConfigEntryNotReady(f"{host} not reachable") from exc

    entry.runtime_data = charging_station
    entry.async_on_unload(entry.add_update_listener(update_listener))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        charging_station: P40ChargingStation = entry.runtime_data
        await charging_station.close()
        await charging_station._api.close()
    return unload_ok


async def update_listener(hass: HomeAssistant, config_entry: ConfigEntry) -> None:
    """Handle options update."""
    await hass.config_entries.async_reload(config_entry.entry_id)
