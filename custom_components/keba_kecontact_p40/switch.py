"""The switch that puts a KEBA P40 in or out of service."""

from typing import Any

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import KebaBaseEntity

# A setting that stays as it is left, unlike the start, pause and stop buttons: off, nobody
# can start a charging session until it is switched on again.
IN_SERVICE = SwitchEntityDescription(
    key="In service",
    name="In service",
    icon="mdi:ev-station",
    entity_category=EntityCategory.CONFIG,
)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the KEBA P40 switch from config entry."""
    async_add_entities([KebaInServiceSwitch(config_entry.runtime_data, IN_SERVICE)], True)


class KebaInServiceSwitch(KebaBaseEntity, SwitchEntity):
    """On while the wallbox is in service, off while it is out of it."""

    async def async_update(self) -> None:
        """Get the latest cached state: unknown in an error or offline state."""
        self._attr_is_on = self._charging_station.get_value(self.entity_description.key)

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Put the wallbox in service."""
        await self._charging_station.set_in_service(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Take the wallbox out of service."""
        await self._charging_station.set_in_service(False)
