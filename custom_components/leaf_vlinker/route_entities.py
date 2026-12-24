"""Route planner: sensors and buttons (device "Routenplaner")."""

from __future__ import annotations

from typing import Any

from homeassistant.components.button import ButtonEntity
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import PERCENTAGE, UnitOfLength
from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .route_const import ROUTE_STATES, ROUTE_UNIQUE_ID, SIGNAL_ROUTE_UPDATE
from .route_manager import RouteManager


class RouteEntity(Entity):
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, manager: RouteManager, key: str) -> None:
        self.manager = manager
        self._attr_unique_id = f"{ROUTE_UNIQUE_ID}_{key}"
        self._attr_translation_key = f"route_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, ROUTE_UNIQUE_ID)},
            name="Routenplaner",
            manufacturer="leaf_vlinker",
            model="Routen- und Ladeplanung Leaf/MG4",
            entry_type=DeviceEntryType.SERVICE,
        )

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(self.hass, SIGNAL_ROUTE_UPDATE, self._update)
        )

    @callback
    def _update(self) -> None:
        self.async_write_ha_state()


class RouteStatusSensor(RouteEntity, SensorEntity):
    """State of the planner; the whole plan is in the attributes (not recorded)."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ROUTE_STATES
    _attr_icon = "mdi:map-marker-path"
    _unrecorded_attributes = frozenset(
        {
            "plan",
            "fahrt",
            "letzte_ziele",
            "fahrzeuge",
            "verbrauchsfaktoren",
            "fehler",
            "routenplaner",
        }
    )

    def __init__(self, manager: RouteManager) -> None:
        super().__init__(manager, "status")

    @property
    def native_value(self) -> str:
        return self.manager.state

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self.manager.attributes()


def _live_or_plan(m: RouteManager, live_key: str, plan_key: str | None = None) -> Any:
    if m.trip and m.live.get(live_key) is not None:
        return m.live.get(live_key)
    if plan_key and m.plan:
        return m.plan.get(plan_key)
    return None


class RouteValueSensor(RouteEntity, SensorEntity):
    def __init__(
        self,
        manager: RouteManager,
        key: str,
        icon: str,
        unit: str | None = None,
        device_class: SensorDeviceClass | None = None,
    ) -> None:
        super().__init__(manager, key)
        self._key = key
        self._attr_icon = icon
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = device_class
        if unit == PERCENTAGE or unit == UnitOfLength.KILOMETERS:
            self._attr_suggested_display_precision = 0

    @property
    def native_value(self) -> Any:
        m = self.manager
        if self._key == "arrival_soc":
            return _live_or_plan(m, "soc_ziel", "soc_ziel")
        if self._key == "arrival_time":
            v = _live_or_plan(m, "ankunft", "ankunft")
            return dt_util.parse_datetime(v) if v else None
        if self._key == "remaining_km":
            return _live_or_plan(m, "rest_km", "km")
        if self._key == "next_stop":
            if m.trip:
                return (
                    m.live.get("an_ladesaeule")
                    or m.live.get("naechster_stopp")
                    or "kein Stopp mehr"
                )
            if m.plan:
                return (
                    m.plan["stopps"][0]["name"]
                    if m.plan["stopps"]
                    else "kein Ladestopp"
                )
            return None
        if self._key == "next_stop_soc":
            if m.trip:
                return m.live.get("soc_naechster_stopp")
            if m.plan and m.plan["stopps"]:
                return m.plan["stopps"][0]["soc_ankunft"]
            return None
        if self._key == "stops":
            return len(m.plan["stopps"]) if m.plan else None
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        m = self.manager
        if self._key == "next_stop":
            stp = None
            if m.plan and m.plan["stopps"]:
                name = self.native_value
                stp = next(
                    (s for s in m.plan["stopps"] if s["name"] == name),
                    m.plan["stopps"][0],
                )
            if stp:
                return {
                    "km": stp["km"],
                    "leistung_kw": stp["leistung_kw"],
                    "laden_bis": stp["soc_abfahrt"],
                    "lade_min": stp["lade_min"],
                    "apple_maps": stp["apple_maps"],
                }
        return None


def route_sensors(manager: RouteManager) -> list[SensorEntity]:
    return [
        RouteStatusSensor(manager),
        RouteValueSensor(manager, "arrival_soc", "mdi:battery-arrow-down", PERCENTAGE),
        RouteValueSensor(
            manager,
            "arrival_time",
            "mdi:flag-checkered",
            None,
            SensorDeviceClass.TIMESTAMP,
        ),
        RouteValueSensor(
            manager,
            "remaining_km",
            "mdi:map-marker-distance",
            UnitOfLength.KILOMETERS,
            SensorDeviceClass.DISTANCE,
        ),
        RouteValueSensor(manager, "next_stop", "mdi:ev-station"),
        RouteValueSensor(
            manager, "next_stop_soc", "mdi:battery-charging-outline", PERCENTAGE
        ),
        RouteValueSensor(manager, "stops", "mdi:counter"),
    ]


class RouteButton(RouteEntity, ButtonEntity):
    def __init__(self, manager: RouteManager, key: str, icon: str) -> None:
        super().__init__(manager, key)
        self._key = key
        self._attr_icon = icon

    async def async_press(self) -> None:
        m = self.manager
        if self._key == "start":
            await m.async_start_trip()
        elif self._key == "stop":
            await m.async_stop_trip()
        elif self._key == "replan":
            if m.trip:
                await m._replan(
                    "Neu planen gedrückt", [], True, m.soc(m.trip["vehicle"])[0]
                )
            elif m.request:
                await m.async_plan(m.request)


def route_buttons(manager: RouteManager) -> list[ButtonEntity]:
    return [
        RouteButton(manager, "start", "mdi:play"),
        RouteButton(manager, "stop", "mdi:stop"),
        RouteButton(manager, "replan", "mdi:refresh"),
    ]
