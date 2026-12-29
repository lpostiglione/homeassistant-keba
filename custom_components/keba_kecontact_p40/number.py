"""Number entities for keba."""

from homeassistant.components.number import NumberEntity, NumberEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfElectricCurrent
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import KebaBaseEntity
from .p40_charging_station import P40ChargingStation


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the KEBA P40 number from config entry."""
    charging_station = config_entry.runtime_data

    entities: list[KebaNumber] = []
    number_description = NumberEntityDescription(
        key="Curr user",
        name="Charging current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        native_min_value=6,  # technical minimum
        native_max_value=32,  # the highest P40 rating, until the wallbox reports its own
        native_step=1,  # technically possible step
    )
    entities.extend([KebaNumber(charging_station, number_description)])
    async_add_entities(entities, True)


class KebaNumber(KebaBaseEntity, NumberEntity):
    """Representation of a keba Number entity."""

    def __init__(
        self,
        charging_station: P40ChargingStation,
        description: NumberEntityDescription,
    ) -> None:
        """Initialize the number entity."""
        super().__init__(charging_station, description)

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
