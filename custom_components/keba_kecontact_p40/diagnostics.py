"""Diagnostics for a KEBA P40 charging station."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PASSWORD
from homeassistant.core import HomeAssistant

from .const import CONF_RFID

# The secrets, and what identifies this wallbox: its address, its serial number (the unique
# ID) and the RFID tag of the charging session
TO_REDACT = {CONF_HOST, CONF_PASSWORD, CONF_RFID, "unique_id", "RFID tag"}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return the entry and the values last read from the wallbox."""
    station = entry.runtime_data
    return {
        "entry": async_redact_data(entry.as_dict(), TO_REDACT),
        "model": station.device_info.model,
        "rest_api": station.device_info.sw_version,
        "last_poll_ok": station.coordinator.last_update_success,
        "values": async_redact_data(station._state_cache, TO_REDACT),
    }
