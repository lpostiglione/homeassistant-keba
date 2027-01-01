"""Base for all KEBA P40 entities."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity, EntityDescription

from .const import DOMAIN
from .p40_charging_station import P40ChargingStation


class KebaBaseEntity(Entity):
    """Common base for Keba charging station entities."""

    _attr_should_poll = False
    _attr_has_entity_name = True

    def __init__(
        self,
        charging_station: P40ChargingStation,
        description: EntityDescription,
    ) -> None:
        """Initialize sensor."""
        self._charging_station = charging_station
        self.entity_description = description

        cs_info = self._charging_station.device_info

        self._attr_name = f"{description.name}"
        self._attr_unique_id = f"{DOMAIN}-{cs_info.device_id}-{description.key}"

        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, cs_info.device_id)},
            manufacturer=cs_info.manufacturer,
            model=cs_info.model,
            name=f"{cs_info.manufacturer} {cs_info.model}",
            # The software package, as the KEBA app shows it; the REST API version and the
            # boards' firmware are diagnostic sensors
            sw_version=self._charging_station.package_version,
            configuration_url=cs_info.webconfigurl,
        )

    @property
    def available(self) -> bool:
        """Unavailable while the last poll failed, instead of showing frozen values."""
        return self._charging_station.coordinator.last_update_success

    def update_callback(self, *args) -> None:
        """Schedule a state update."""
        self.schedule_update_ha_state(True)

    async def async_added_to_hass(self) -> None:
        """Add callback after being added to hass.

        Show latest data after startup.
        """
        self._charging_station.add_callback(self.update_callback)

    async def async_will_remove_from_hass(self) -> None:
        """Stop receiving updates."""
        self._charging_station.remove_callback(self.update_callback)
