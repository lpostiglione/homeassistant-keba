"""The lock of earlier versions: unlocking starts a charging session, locking stops it.

The start and stop buttons do the same under their own names. The lock stays for setups that
have it, is off in new ones, and goes with version 6.
"""

from typing import Any

from homeassistant.components.lock import LockEntity, LockEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_RFID
from .entity import KebaBaseEntity
from .p40_charging_station import P40ChargingStation


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the KEBA P40 lock from config entry."""
    charging_station = entry.runtime_data
    entities: list[KebaLock] = []
    lock_description = LockEntityDescription(
        key="Authreq",
        name="Authentication",
        # Stays on where the entity registry knows it already: it has automations there
        entity_registry_enabled_default=False,
    )

    additional_args = {}
    if entry.options.get(CONF_RFID):
        additional_args[CONF_RFID] = entry.options[CONF_RFID]

    lock = KebaLock(charging_station, lock_description, additional_args)
    entities.append(lock)
    async_add_entities(entities, True)


class KebaLock(KebaBaseEntity, LockEntity):
    """The entity class for KEBA charging stations sensors."""

    def __init__(
        self,
        charging_station: P40ChargingStation,
        description: LockEntityDescription,
        additional_args=None,
    ) -> None:
        """Initialize the KEBA Sensor."""
        super().__init__(charging_station, description)
        self._additional_args = additional_args if additional_args is not None else {}

    async def async_update(self) -> None:
        """Get latest cached states from the device."""
        value = self._charging_station.get_value(self.entity_description.key)
        self._attr_is_locked = None if value is None else value == 1

    async def async_lock(self, **kwargs: Any) -> None:
        """Lock charging station."""
        await self._charging_station.stop(**self._additional_args)

    async def async_unlock(self, **kwargs: Any) -> None:
        """Unlock charging station."""
        await self._charging_station.start(**self._additional_args)
