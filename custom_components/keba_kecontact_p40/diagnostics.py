"""Diagnostics for a KEBA P40 charging station."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_HOST, CONF_PASSWORD
from homeassistant.core import HomeAssistant

from .const import CONF_RFID

# The secrets, and what identifies this wallbox: its address and the RFID tag of the charging
# session. The entry's title, unique ID (the serial number) and discovery keys are left out.
TO_REDACT = {CONF_HOST, CONF_PASSWORD, CONF_RFID, "RFID tag"}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return the entry's settings and, once it is set up, the values last read."""
    report: dict[str, Any] = {
        "state": entry.state.value,
        "data": async_redact_data(dict(entry.data), TO_REDACT),
        "options": async_redact_data(dict(entry.options), TO_REDACT),
    }
    if entry.state is ConfigEntryState.LOADED:  # else there is no wallbox object to ask
        station = entry.runtime_data
        report |= {
            "model": station.device_info.model,
            "software_package": station.package_version,
            "rest_api": station.device_info.api_version,
            "last_poll_ok": station.coordinator.last_update_success,
            "values": async_redact_data(station._state_cache, TO_REDACT),
        }
    return report
