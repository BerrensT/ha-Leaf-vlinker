"""Leaf Akku (vLinker): Nissan Leaf battery data via an ELM327 BLE dongle.

A second kind of config entry, "Routenplaner", plans trips with charging stops for the
Leaf (CHAdeMO) and the MG4 (CCS) and watches the trip.
"""

from __future__ import annotations

from pathlib import Path

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN
from .coordinator import LeafCoordinator
from .route_const import ENTRY_KIND, KIND_ROUTE
from .route_manager import RouteManager
from .route_services import async_register_services

PLATFORMS = [Platform.SENSOR, Platform.BINARY_SENSOR, Platform.BUTTON, Platform.DEVICE_TRACKER]
ROUTE_PLATFORMS = [Platform.SENSOR, Platform.BUTTON]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type LeafConfigEntry = ConfigEntry[LeafCoordinator]


def is_route_entry(entry: ConfigEntry) -> bool:
    return entry.data.get(ENTRY_KIND) == KIND_ROUTE


STATIC_URL = "/leaf_vlinker_static"


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    async_register_services(hass)
    # route planner card + Leaflet map library, served by Home Assistant itself
    if getattr(hass, "http", None) is not None:
        from homeassistant.components.http import StaticPathConfig  # noqa: PLC0415

        await hass.http.async_register_static_paths(
            [StaticPathConfig(STATIC_URL, str(Path(__file__).parent / "www"), cache_headers=False)]
        )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: LeafConfigEntry) -> bool:
    if is_route_entry(entry):
        manager = RouteManager(hass, entry)
        entry.runtime_data = manager  # type: ignore[assignment]
        await manager.async_start()
        await hass.config_entries.async_forward_entry_setups(entry, ROUTE_PLATFORMS)
        entry.async_on_unload(entry.add_update_listener(_reload))
        return True
    coordinator = LeafCoordinator(hass, entry)
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await coordinator.async_start()
    entry.async_on_unload(entry.add_update_listener(_reload))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: LeafConfigEntry) -> bool:
    await entry.runtime_data.async_stop()
    return await hass.config_entries.async_unload_platforms(entry, ROUTE_PLATFORMS if is_route_entry(entry) else PLATFORMS)


async def _reload(hass: HomeAssistant, entry: LeafConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
