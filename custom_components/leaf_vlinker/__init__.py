"""Leaf Akku (vLinker): Nissan Leaf battery data via an ELM327 BLE dongle."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .coordinator import LeafCoordinator

PLATFORMS = [Platform.SENSOR, Platform.BINARY_SENSOR, Platform.BUTTON, Platform.DEVICE_TRACKER]

type LeafConfigEntry = ConfigEntry[LeafCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: LeafConfigEntry) -> bool:
    coordinator = LeafCoordinator(hass, entry)
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await coordinator.async_start()
    entry.async_on_unload(entry.add_update_listener(_reload))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: LeafConfigEntry) -> bool:
    await entry.runtime_data.async_stop()
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _reload(hass: HomeAssistant, entry: LeafConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
