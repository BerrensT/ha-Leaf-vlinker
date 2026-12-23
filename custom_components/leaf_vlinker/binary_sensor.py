"""Binary sensors for Leaf Akku (vLinker)."""

from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import LeafConfigEntry
from .coordinator import LeafCoordinator
from .entity import LeafEntity


async def async_setup_entry(
    hass: HomeAssistant, entry: LeafConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    c = entry.runtime_data
    async_add_entities([LeafConnected(c), LeafAwake(c), LeafProblem(c), LeafHot(c), LeafFlag(c, "trip_active", "mdi:car-arrow-right"), LeafFlag(c, "charge_active", "mdi:ev-station"),
                        LeafFlag(c, "ac_on", "mdi:air-conditioner"), LeafFlag(c, "rear_heater", "mdi:car-defrost-rear"),
                        LeafFlag(c, "eco_mode", "mdi:leaf"), LeafFlag(c, "e_pedal", "mdi:car-brake-low-pressure"),
                        LeafDtc(c), LeafInsulation(c), LeafTyreLeak(c)])


class LeafConnected(LeafEntity, BinarySensorEntity):
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: LeafCoordinator) -> None:
        super().__init__(coordinator, "connected")

    @property
    def is_on(self) -> bool:
        return self.coordinator.connected


class LeafAwake(LeafEntity, BinarySensorEntity):
    """Whether the gate (12 V sensor) says the car is awake on its own."""

    _attr_icon = "mdi:car-electric"

    def __init__(self, coordinator: LeafCoordinator) -> None:
        super().__init__(coordinator, "awake")

    @property
    def is_on(self) -> bool:
        return self.coordinator.gate_open(keep=self.coordinator.connected)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        entities = [self.coordinator.voltage_entity]
        if self.coordinator.extra_entity:
            entities.append(self.coordinator.extra_entity)
        self.async_on_remove(
            async_track_state_change_event(self.hass, entities, self._on_gate_change)
        )

    @callback
    def _on_gate_change(self, _event: Event[EventStateChangedData]) -> None:
        self.async_write_ha_state()


class LeafProblem(LeafEntity, BinarySensorEntity):
    """On when the diagnosis rates the battery 'auffällig' or 'kritisch'."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator: LeafCoordinator) -> None:
        super().__init__(coordinator, "battery_problem")

    @property
    def is_on(self) -> bool | None:
        rating = self.coordinator.data.get("health_rating")
        if rating is None:
            return None
        return rating in ("auffaellig", "kritisch")

    @property
    def extra_state_attributes(self) -> dict:
        return {"befund": self.coordinator.data.get("health_reasons")}


class LeafHot(LeafEntity, BinarySensorEntity):
    """Pack temperature at or above 40 °C."""

    _attr_device_class = BinarySensorDeviceClass.HEAT

    def __init__(self, coordinator: LeafCoordinator) -> None:
        super().__init__(coordinator, "battery_hot")

    @property
    def is_on(self) -> bool | None:
        t = self.coordinator.data.get("temp_max")
        return None if t is None else t >= 40


class LeafFlag(LeafEntity, BinarySensorEntity):
    """Trip / charging session in progress (as seen by the integration)."""

    def __init__(self, coordinator: LeafCoordinator, key: str, icon: str) -> None:
        super().__init__(coordinator, key)
        self._key = key
        self._attr_icon = icon

    @property
    def is_on(self) -> bool:
        return bool(self.coordinator.data.get(self._key))


class LeafDtc(LeafEntity, BinarySensorEntity):
    """On when the last full read-out found stored fault codes in any control unit."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator: LeafCoordinator) -> None:
        super().__init__(coordinator, "dtc_present")

    @property
    def is_on(self) -> bool | None:
        n = self.coordinator.data.get("dtc_count")
        return None if n is None else n > 0

    @property
    def extra_state_attributes(self) -> dict:
        return {"fehlercodes": [f"{c['steuergeraet']}: {c['code']}" for c in self.coordinator.data.get("dtc_codes") or []]}


class LeafInsulation(LeafEntity, BinarySensorEntity):
    """On when the isolation reading drops clearly below its own long-term median."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_icon = "mdi:shield-alert-outline"

    def __init__(self, coordinator: LeafCoordinator) -> None:
        super().__init__(coordinator, "insulation_warning")

    @property
    def is_on(self) -> bool | None:
        return self.coordinator.data.get("insulation_warning")

    @property
    def extra_state_attributes(self) -> dict:
        return {"isolationswert": self.coordinator.data.get("insulation_raw"), **(self.coordinator.data.get("insulation_attrs") or {})}


class LeafTyreLeak(LeafEntity, BinarySensorEntity):
    """On when one tyre slowly loses air compared with the other three (trip averages at 20 °C)."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_icon = "mdi:car-tire-alert"

    def __init__(self, coordinator: LeafCoordinator) -> None:
        super().__init__(coordinator, "tyre_leak")

    @property
    def is_on(self) -> bool | None:
        return self.coordinator.data.get("tyre_leak")

    @property
    def extra_state_attributes(self) -> dict:
        return {k: v for k, v in (self.coordinator.data.get("tyre_check") or {}).items() if v is not None}
