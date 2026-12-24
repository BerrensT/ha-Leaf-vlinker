"""Button: poll now (only when the car is awake anyway)."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .route_entities import route_buttons
from . import LeafConfigEntry, is_route_entry
from .coordinator import LeafCoordinator
from .entity import LeafEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: LeafConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    if is_route_entry(entry):
        async_add_entities(route_buttons(entry.runtime_data))  # type: ignore[arg-type]
        return
    async_add_entities([LeafPollButton(entry.runtime_data), LeafScanButton(entry.runtime_data)])


class LeafPollButton(LeafEntity, ButtonEntity):
    _attr_icon = "mdi:refresh"

    def __init__(self, coordinator: LeafCoordinator) -> None:
        super().__init__(coordinator, "poll_now")

    async def async_press(self) -> None:
        if not await self.coordinator.async_request_poll():
            raise HomeAssistantError(
                "Der Leaf schläft – es wird nichts abgefragt, damit er nicht geweckt wird."
            )


class LeafScanButton(LeafEntity, ButtonEntity):
    """Full read-out incl. fault codes of all control units (never wakes the car)."""

    _attr_icon = "mdi:car-wrench"

    def __init__(self, coordinator: LeafCoordinator) -> None:
        super().__init__(coordinator, "full_scan")

    async def async_press(self) -> None:
        if not await self.coordinator.async_request_scan():
            raise HomeAssistantError(
                "Der Leaf schläft – es wird nichts ausgelesen, damit er nicht geweckt wird."
            )
