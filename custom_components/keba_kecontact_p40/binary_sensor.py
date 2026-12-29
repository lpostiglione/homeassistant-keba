"""Support for KEBA charging station binary sensors."""

from collections.abc import Mapping
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import KebaBaseEntity
from .p40_charging_station import P40ChargingStation

SENSOR_TYPES = [
    # default
    BinarySensorEntityDescription(
        key="Plug_EV",
        name="Plugged on EV",
        device_class=BinarySensorDeviceClass.PLUG,
    ),
    BinarySensorEntityDescription(
        key="State_on",
        name="Charging",
        device_class=BinarySensorDeviceClass.POWER,
    ),
    # optional
    BinarySensorEntityDescription(
        key="Plug_charging_station",
        name="Cable plugged on charging station",
        device_class=BinarySensorDeviceClass.PLUG,
        entity_registry_enabled_default=False,
    ),
    BinarySensorEntityDescription(
        key="Plug_locked",
        name="Cable locked",
        device_class=BinarySensorDeviceClass.LOCK,
        entity_registry_enabled_default=False,
    ),
    BinarySensorEntityDescription(
        key="Authreq",
        name="Authreq",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    BinarySensorEntityDescription(
        key="AuthON",
        name="AuthON",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    BinarySensorEntityDescription(
        key="X2 phaseSwitch",
        name="X2 Phase Switch",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
]

# P40-specific binary sensors
P40_BINARY_SENSOR_TYPES = [
    BinarySensorEntityDescription(
        key="Session Active",
        name="Session Active",
        device_class=BinarySensorDeviceClass.RUNNING,
    ),
]


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the KEBA P40 binary sensors from config entry."""
    charging_station = config_entry.runtime_data
    sensor_types = SENSOR_TYPES + P40_BINARY_SENSOR_TYPES

    entities: list[KebaBinarySensor] = []
    entities.extend(
        [
            KebaBinarySensor(charging_station, description)
            for description in sensor_types
        ]
    )
    async_add_entities(entities, True)


class KebaBinarySensor(KebaBaseEntity, BinarySensorEntity):
    """The entity class for KEBA charging stations sensors."""

    def __init__(
        self,
        charging_station: P40ChargingStation,
        description: BinarySensorEntityDescription,
    ) -> None:
        """Initialize the KEBA Sensor."""
        super().__init__(charging_station, description)
        self._attributes: dict[str, str] = {}

    @property
    def extra_state_attributes(self) -> Mapping[str, Any] | None:
        """Return the state attributes of the binary sensor."""
        return self._attributes

    async def async_update(self) -> None:
        """Get latest cached states from the device."""
        self._attr_is_on = self._charging_station.get_value(
            self.entity_description.key
        )
