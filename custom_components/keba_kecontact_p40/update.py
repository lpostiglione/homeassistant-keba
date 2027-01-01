"""The software update of a KEBA P40: what KEBA's portal offers, and installing it."""

from typing import Any

from homeassistant.components.update import (
    UpdateDeviceClass,
    UpdateEntity,
    UpdateEntityDescription,
    UpdateEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import KebaBaseEntity

FIRMWARE = UpdateEntityDescription(
    key="Firmware", name="Firmware", device_class=UpdateDeviceClass.FIRMWARE
)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the KEBA P40 update entity from config entry."""
    async_add_entities([KebaFirmwareUpdate(config_entry.runtime_data, FIRMWARE)], True)


class KebaFirmwareUpdate(KebaBaseEntity, UpdateEntity):
    """The installed software package and the one the wallbox found at KEBA's portal."""

    _attr_supported_features = UpdateEntityFeature.INSTALL | UpdateEntityFeature.PROGRESS

    async def async_update(self) -> None:
        """Get the latest cached state: unknown until the first check has answered."""
        get = self._charging_station.get_value
        self._attr_installed_version = get("Package version")
        self._attr_latest_version = get("Update version")
        self._attr_release_summary = get("Update notes")
        self._attr_in_progress = bool(get("Update in progress"))
        self._attr_update_percentage = get("Update percent")
        if self._charging_station.update_running and not super().available:
            # The wallbox restarts to finish the update: still in progress, how far unknown
            self._attr_in_progress, self._attr_update_percentage = True, None

    @property
    def available(self) -> bool:
        """Also while the wallbox is away to install the update: that is progress, not a fault."""
        return super().available or self._charging_station.update_running

    async def async_added_to_hass(self) -> None:
        """While this entity is enabled, the wallbox asks KEBA's portal once a day."""
        await super().async_added_to_hass()
        self._charging_station.check_updates = True

    async def async_will_remove_from_hass(self) -> None:
        """Disabled or removed: no more checks."""
        self._charging_station.check_updates = False
        await super().async_will_remove_from_hass()

    async def async_install(self, version: str | None, backup: bool, **kwargs: Any) -> None:
        """Have the wallbox download and install the offered update; it restarts."""
        await self._charging_station.install_update()
