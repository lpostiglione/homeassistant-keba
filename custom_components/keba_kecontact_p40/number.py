"""Number entities for keba."""

import math

from homeassistant.components.number import (
    NumberDeviceClass,
    NumberEntity,
    NumberEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, UnitOfElectricCurrent, UnitOfPower
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import MAX_CURRENT, MIN_CURRENT
from .entity import KebaBaseEntity


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the KEBA P40 numbers from config entry."""
    charging_station = config_entry.runtime_data
    # Two views of one setting, the installation's maximum available current: changing one
    # moves the other. The power is the control, as in the KEBA app. The current is a
    # configuration entity (an action on the wallbox as a device never sends one value to
    # both) and off in new setups; where the entity registry knows it already, it stays on.
    current = NumberEntityDescription(
        key="Curr user",
        name="Charging current limit",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        entity_category=EntityCategory.CONFIG,
        entity_registry_enabled_default=False,
        native_min_value=MIN_CURRENT,
        native_max_value=MAX_CURRENT,  # until the wallbox reports its own
        native_step=1,  # technically possible step
    )
    power = NumberEntityDescription(
        key="Power limit",
        name="Charging power limit",
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        device_class=NumberDeviceClass.POWER,
    )
    async_add_entities(
        [KebaNumber(charging_station, current), KebaPowerLimit(charging_station, power)], True
    )


class KebaNumber(KebaBaseEntity, NumberEntity):
    """The charging current limit, in A."""

    async def async_update(self) -> None:
        """Update the number with latest cached states from the device."""
        value = self._charging_station.get_value("Curr HW")
        if value:  # not while the wallbox reports no (or no usable) hardware limit
            self._attr_native_max_value = int(value)
        self._attr_native_value = self._charging_station.get_value(
            self.entity_description.key
        )

    async def async_set_native_value(self, value: float) -> None:
        """Set a new value."""
        await self._charging_station.set_current_max_permanent(current=value)


class KebaPowerLimit(KebaBaseEntity, NumberEntity):
    """The same limit as a power in kW to one decimal place, as the KEBA app shows it."""

    _attr_native_step = 0.1
    _max_current = MAX_CURRENT  # A, until the wallbox reports its own

    async def async_update(self) -> None:
        """Update value and range: both follow the voltage and the phases in use."""
        get = self._charging_station.get_value
        if value := get("Curr HW"):  # as the current number: a limit once known stays
            self._max_current = int(value)
        if per_ampere := get("kW per A"):
            # To a tenth like the value, and outwards: the exact powers of 6 A and of the
            # wallbox's own limit (1.38 and 11.04 kW, the bounds up to 5.5.0) stay in range.
            # Setting either bound sets 6 A or that limit, never more than the limit.
            self._attr_native_min_value = math.floor(round(MIN_CURRENT * per_ampere * 10, 6)) / 10
            self._attr_native_max_value = (
                math.ceil(round(self._max_current * per_ampere * 10, 6)) / 10
            )
        self._attr_native_value = get(self.entity_description.key)

    async def async_set_native_value(self, value: float) -> None:
        """Set the whole amperes that stay within this power."""
        await self._charging_station.set_power_max_permanent(value)
