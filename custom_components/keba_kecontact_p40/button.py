"""Support for KEBA button entities."""

import logging
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Any

from homeassistant.components.button import (
    ButtonDeviceClass,
    ButtonEntity,
    ButtonEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_RFID
from .entity import KebaBaseEntity
from .p40_charging_station import P40ChargingStation

_LOGGER = logging.getLogger(__name__)


def _is_socket_version(model: str) -> bool:
    """Check if the P40 model is a socket version (S0, R0) vs cable version (C6).

    Model code pattern: KC-P40-[Leistung][Region]-[Anschluss][Phasen][Zähler]-...
    - C6 = Cable attached (no socket unlock)
    - S0 = Socket, R0 = socket with shutter (have the socket unlock feature)
    """
    if not model:
        return False
    # Look for S0 in the connection type position (after the power/region code)
    # Example: KC-P40-16EU0-S0S1AM00-... (socket version)
    # Example: KC-P40-16EU0-C6S3AE00-... (cable version)
    parts = model.split("-")
    if len(parts) >= 4:
        connection_part = parts[3]  # e.g., "S0S1AM00" or "C6S3AE00"
        return connection_part.startswith(("S0", "R0"))
    return False


@dataclass(frozen=True)
class KebaButtonEntityDescription(ButtonEntityDescription):
    """Class describing Keba button entities."""

    remote_function: Callable[[P40ChargingStation], Coroutine[Any, Any, Any]] | None = None


BUTTON_TYPES: tuple[KebaButtonEntityDescription, ...] = (
    # Like the stop button of the KEBA app. The start button needs the entry's RFID tag and
    # is made in async_setup_entry.
    KebaButtonEntityDescription(
        key="stop_charging",
        icon="mdi:stop",
        name="Stop charging",
        remote_function=lambda charging_station: charging_station.stop(),
    ),
    KebaButtonEntityDescription(
        key="request_data",
        icon="mdi:refresh",
        name="Request data",
        entity_category=EntityCategory.DIAGNOSTIC,
        remote_function=lambda charging_station: charging_station.request_data(),
    ),
    KebaButtonEntityDescription(
        key="restart",
        name="Restart",
        device_class=ButtonDeviceClass.RESTART,
        entity_category=EntityCategory.CONFIG,
        remote_function=lambda charging_station: charging_station.restart(),
    ),
)

# Socket unlock button - only for socket versions
UNLOCK_SOCKET_BUTTON = KebaButtonEntityDescription(
    key="unlock_socket",
    icon="mdi:ev-plug-type2",
    name="Unlock Socket",
    remote_function=lambda charging_station: charging_station.unlock_socket(),
)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the KEBA P40 buttons from config entry."""
    charging_station = config_entry.runtime_data
    rfid = config_entry.options.get(CONF_RFID)
    start = KebaButtonEntityDescription(
        key="start_charging",
        icon="mdi:play",
        name="Start charging",
        remote_function=lambda charging_station: charging_station.start(rfid),
    )
    button_types = [start, *BUTTON_TYPES]
    model = charging_station.get_value("Model") or ""
    if _is_socket_version(model):
        _LOGGER.debug("P40 model %s is a socket version, adding unlock button", model)
        button_types.append(UNLOCK_SOCKET_BUTTON)

    entities: list[KebaButton] = []
    entities.extend(
        [KebaButton(charging_station, description) for description in button_types]
    )
    async_add_entities(entities, True)


class KebaButton(KebaBaseEntity, ButtonEntity):
    """Representation of a keba button."""

    entity_description: KebaButtonEntityDescription

    def __init__(
        self,
        charging_station: P40ChargingStation,
        description: KebaButtonEntityDescription,
    ) -> None:
        """Initialize keba button."""
        super().__init__(charging_station, description)

    @property
    def available(self) -> bool:
        """Buttons trigger actions: keep them pressable even while polling fails."""
        return True

    async def async_press(self) -> None:
        """Process the button press."""
        if self.entity_description.remote_function:
            await self.entity_description.remote_function(self._charging_station)
