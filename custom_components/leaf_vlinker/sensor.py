"""Sensors for Leaf Akku (vLinker)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfPressure,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import LeafConfigEntry
from .const import STATUSES
from .coordinator import LeafCoordinator
from .entity import LeafEntity
from .leaf import NUM_CELLS

MV = UnitOfElectricPotential.MILLIVOLT


@dataclass(frozen=True, kw_only=True)
class LeafSensorDescription(SensorEntityDescription):
    attrs: Callable[[dict[str, Any]], dict[str, Any]] | None = None


def _d(key: str, **kw: Any) -> LeafSensorDescription:
    return LeafSensorDescription(key=key, translation_key=key, **kw)


M = SensorStateClass.MEASUREMENT
DIAG = EntityCategory.DIAGNOSTIC

SENSORS: tuple[LeafSensorDescription, ...] = (
    _d("soc", native_unit_of_measurement=PERCENTAGE, device_class=SensorDeviceClass.BATTERY, state_class=M, suggested_display_precision=1),
    _d("soh", native_unit_of_measurement=PERCENTAGE, state_class=M, suggested_display_precision=2, icon="mdi:battery-heart-variant"),
    _d("hx", native_unit_of_measurement=PERCENTAGE, state_class=M, suggested_display_precision=2, icon="mdi:battery-heart-outline"),
    _d("capacity_ah", native_unit_of_measurement="Ah", state_class=M, suggested_display_precision=2, icon="mdi:battery-high"),
    _d("capacity_kwh", native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR, device_class=SensorDeviceClass.ENERGY_STORAGE, state_class=M, suggested_display_precision=1),
    _d("energy_kwh", native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR, device_class=SensorDeviceClass.ENERGY_STORAGE, state_class=M, suggested_display_precision=1),
    _d("hv_voltage", native_unit_of_measurement=UnitOfElectricPotential.VOLT, device_class=SensorDeviceClass.VOLTAGE, state_class=M, suggested_display_precision=1),
    _d("hv_current", native_unit_of_measurement=UnitOfElectricCurrent.AMPERE, device_class=SensorDeviceClass.CURRENT, state_class=M, suggested_display_precision=1),
    _d("hv_power", native_unit_of_measurement=UnitOfPower.KILO_WATT, device_class=SensorDeviceClass.POWER, state_class=M, suggested_display_precision=2),
    _d("obc_power", native_unit_of_measurement=UnitOfPower.WATT, device_class=SensorDeviceClass.POWER, state_class=M),
    _d(
        "cell_delta_mv", native_unit_of_measurement=MV, device_class=SensorDeviceClass.VOLTAGE, state_class=M, icon="mdi:align-vertical-distribute",
        attrs=lambda d: {
            "zellen_mv": d.get("cells_mv"),
            "niedrigste_zelle": d.get("cell_min_no"),
            "hoechste_zelle": d.get("cell_max_no"),
            "balancing_zellen": d.get("shunts_active"),
        },
    ),
    _d("cell_min_mv", native_unit_of_measurement=MV, device_class=SensorDeviceClass.VOLTAGE, state_class=M),
    _d("cell_max_mv", native_unit_of_measurement=MV, device_class=SensorDeviceClass.VOLTAGE, state_class=M),
    _d("cell_avg_mv", native_unit_of_measurement=MV, device_class=SensorDeviceClass.VOLTAGE, state_class=M, suggested_display_precision=0),
    _d("shunts_count", state_class=M, icon="mdi:scale-balance", entity_category=DIAG),
    _d("temp_avg", native_unit_of_measurement=UnitOfTemperature.CELSIUS, device_class=SensorDeviceClass.TEMPERATURE, state_class=M,
       attrs=lambda d: {"sensoren": d.get("temps")}),
    _d("temp_min", native_unit_of_measurement=UnitOfTemperature.CELSIUS, device_class=SensorDeviceClass.TEMPERATURE, state_class=M),
    _d("temp_max", native_unit_of_measurement=UnitOfTemperature.CELSIUS, device_class=SensorDeviceClass.TEMPERATURE, state_class=M),
    _d("qc_count", state_class=SensorStateClass.TOTAL_INCREASING, icon="mdi:ev-plug-chademo"),
    _d("l1l2_count", state_class=SensorStateClass.TOTAL_INCREASING, icon="mdi:ev-plug-type1"),
    _d("aux_12v_current", native_unit_of_measurement=UnitOfElectricCurrent.AMPERE, device_class=SensorDeviceClass.CURRENT, state_class=M, entity_category=DIAG, entity_registry_enabled_default=False),
    _d("obd_voltage", native_unit_of_measurement=UnitOfElectricPotential.VOLT, device_class=SensorDeviceClass.VOLTAGE, state_class=M, entity_category=DIAG),
    # ---- car
    _d("odometer", native_unit_of_measurement="km", device_class=SensorDeviceClass.DISTANCE, state_class=SensorStateClass.TOTAL_INCREASING, icon="mdi:counter"),
    _d("tyre_fl", native_unit_of_measurement=UnitOfPressure.BAR, device_class=SensorDeviceClass.PRESSURE, state_class=M, suggested_display_precision=2, icon="mdi:tire"),
    _d("tyre_fr", native_unit_of_measurement=UnitOfPressure.BAR, device_class=SensorDeviceClass.PRESSURE, state_class=M, suggested_display_precision=2, icon="mdi:tire"),
    _d("tyre_rl", native_unit_of_measurement=UnitOfPressure.BAR, device_class=SensorDeviceClass.PRESSURE, state_class=M, suggested_display_precision=2, icon="mdi:tire"),
    _d("tyre_rr", native_unit_of_measurement=UnitOfPressure.BAR, device_class=SensorDeviceClass.PRESSURE, state_class=M, suggested_display_precision=2, icon="mdi:tire"),
    _d("ambient_temp", native_unit_of_measurement=UnitOfTemperature.CELSIUS, device_class=SensorDeviceClass.TEMPERATURE, state_class=M),
    # ---- trips / charging
    _d("trip_km", native_unit_of_measurement="km", device_class=SensorDeviceClass.DISTANCE, state_class=M, icon="mdi:map-marker-distance",
       attrs=lambda d: {"fahrt": d.get("last_trip")}),
    _d("trip_kwh", native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR, device_class=SensorDeviceClass.ENERGY, suggested_display_precision=2),
    _d("trip_kwh_100km", native_unit_of_measurement="kWh/100km", state_class=M, suggested_display_precision=1, icon="mdi:speedometer"),
    _d("charge_kwh", native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR, device_class=SensorDeviceClass.ENERGY, suggested_display_precision=2, icon="mdi:battery-charging",
       attrs=lambda d: {"ladung": d.get("last_charge")}),
    _d("suspicious_cells_count", state_class=M, icon="mdi:battery-alert",
       attrs=lambda d: {"zellen": d.get("suspicious_cells"), "messungen": d.get("cell_stats_samples")}),
    # ---- diagnosis
    _d("health_rating", device_class=SensorDeviceClass.ENUM, options=["sehr_gut", "gut", "befriedigend", "auffaellig", "kritisch"], icon="mdi:battery-heart",
       attrs=lambda d: {"bewertung_teile": d.get("health_parts"), "befund": d.get("health_reasons"), "neu_kapazitaet_ah": d.get("new_ah")}),
    _d("soh_calc", native_unit_of_measurement=PERCENTAGE, state_class=M, suggested_display_precision=1, icon="mdi:battery-heart-variant"),
    _d("capacity_bars", state_class=M, icon="mdi:signal-cellular-3"),
    _d("balance_rating", device_class=SensorDeviceClass.ENUM, options=["sehr_gut", "gut", "befriedigend", "auffaellig", "kritisch"], icon="mdi:scale-balance"),
    _d("weak_cells_count", state_class=M, icon="mdi:battery-alert-variant-outline", attrs=lambda d: {"zellen": d.get("weak_cells")}),
    _d("internal_resistance", native_unit_of_measurement="mΩ", state_class=M, suggested_display_precision=0, icon="mdi:omega"),
    _d("soh_trend_year", native_unit_of_measurement=PERCENTAGE, state_class=M, suggested_display_precision=2, icon="mdi:chart-line-variant",
       attrs=lambda d: {"tage_ausgewertet": d.get("trend_days"), "ah_pro_jahr": d.get("ah_trend_year")}),
    _d("soh_forecast_70", device_class=SensorDeviceClass.DATE, icon="mdi:calendar-clock"),
    _d("plug_state", device_class=SensorDeviceClass.ENUM, options=["nicht_gesteckt", "teilweise", "gesteckt", "unbekannt"], icon="mdi:power-plug"),
    _d("charge_mode", device_class=SensorDeviceClass.ENUM, options=["keine", "ac_l1", "ac_l2", "dc_schnell", "unbekannt"], icon="mdi:ev-station"),
    # ---- driving / climate (VCM)
    _d("gear", device_class=SensorDeviceClass.ENUM, options=["parken", "rueckwaerts", "neutral", "fahren", "eco", "unbekannt"], icon="mdi:car-shift-pattern"),
    _d("speed", native_unit_of_measurement="km/h", device_class=SensorDeviceClass.SPEED, state_class=M, suggested_display_precision=0),
    _d("motor_power", native_unit_of_measurement=UnitOfPower.WATT, device_class=SensorDeviceClass.POWER, state_class=M, icon="mdi:engine-outline"),
    _d("motor_rpm", native_unit_of_measurement="U/min", state_class=M, icon="mdi:rotate-right", entity_category=DIAG),
    _d("aux_power", native_unit_of_measurement=UnitOfPower.WATT, device_class=SensorDeviceClass.POWER, state_class=M),
    _d("ac_power", native_unit_of_measurement=UnitOfPower.WATT, device_class=SensorDeviceClass.POWER, state_class=M, icon="mdi:air-conditioner"),
    _d("est_ac_power", native_unit_of_measurement=UnitOfPower.WATT, device_class=SensorDeviceClass.POWER, state_class=M, entity_category=DIAG),
    _d("est_ptc_power", native_unit_of_measurement=UnitOfPower.WATT, device_class=SensorDeviceClass.POWER, state_class=M, entity_category=DIAG),
    _d("aux_12v_voltage", native_unit_of_measurement=UnitOfElectricPotential.VOLT, device_class=SensorDeviceClass.VOLTAGE, state_class=M, suggested_display_precision=2, entity_category=DIAG),
    # ---- full read-out
    _d("dtc_count", state_class=M, icon="mdi:car-wrench",
       attrs=lambda d: {"fehlercodes": d.get("dtc_codes"), "steuergeraete": d.get("dtc_units"),
                        "ausgelesen": d.get("dtc_scan_time"), "kennungen": d.get("ecu_ident")}),
    _d("vin", icon="mdi:card-account-details-outline", entity_category=DIAG),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: LeafConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    entities: list[SensorEntity] = [LeafSensor(coordinator, d) for d in SENSORS]
    entities += [LeafCellSensor(coordinator, i) for i in range(1, NUM_CELLS + 1)]
    entities += [LeafStatusSensor(coordinator), LeafLastUpdateSensor(coordinator)]
    async_add_entities(entities)


class LeafSensor(LeafEntity, RestoreSensor):
    """A value read from the car; keeps the last value while the car sleeps."""

    entity_description: LeafSensorDescription

    def __init__(self, coordinator: LeafCoordinator, description: LeafSensorDescription) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description
        self._restored: Any = None
        self._restored_attrs: dict[str, Any] = {}

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_sensor_data()) is not None:
            self._restored = last.native_value
        if (state := await self.async_get_last_state()) is not None and self.entity_description.attrs:
            self._restored_attrs = {
                k: v for k, v in state.attributes.items() if k in self.entity_description.attrs({})
            }

    @property
    def native_value(self) -> Any:
        value = self.coordinator.data.get(self.entity_description.key)
        value = self._restored if value is None else value
        if self.entity_description.device_class == SensorDeviceClass.DATE and isinstance(value, str):
            try:
                return date.fromisoformat(value)
            except ValueError:
                return None
        return value

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self.entity_description.attrs is None:
            return None
        attrs = {k: v for k, v in self.entity_description.attrs(self.coordinator.data).items() if v is not None}
        return attrs or self._restored_attrs or None

    @property
    def available(self) -> bool:
        return True  # last known value stays visible while the car sleeps


class LeafCellSensor(LeafEntity, RestoreSensor):
    """One of the 96 cell voltages (disabled by default)."""

    _attr_native_unit_of_measurement = MV
    _attr_device_class = SensorDeviceClass.VOLTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_registry_enabled_default = False
    _attr_entity_category = DIAG

    def __init__(self, coordinator: LeafCoordinator, number: int) -> None:
        super().__init__(coordinator, f"cell_{number:02d}")
        self._attr_translation_key = "cell"
        self._attr_translation_placeholders = {"n": f"{number:02d}"}
        self._index = number - 1
        self._restored: Any = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_sensor_data()) is not None:
            self._restored = last.native_value

    @property
    def native_value(self) -> Any:
        cells = self.coordinator.data.get("cells_mv")
        if cells and cells[self._index] is not None:
            return cells[self._index]
        return self._restored

    @property
    def available(self) -> bool:
        return True


class LeafStatusSensor(LeafEntity, SensorEntity):
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = STATUSES
    _attr_icon = "mdi:car-connected"
    _attr_entity_category = DIAG

    def __init__(self, coordinator: LeafCoordinator) -> None:
        super().__init__(coordinator, "status")

    @property
    def native_value(self) -> str:
        return self.coordinator.status

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        c = self.coordinator
        return {
            "letzter_fehler": c.last_error,
            "wach_sensor": c.voltage_entity,
            "zusatz_sensor": c.extra_entity,
            "fahrzeug_generation": c.data.get("generation"),
            "dongle": c.gatt_info.get("elm"),
            "quelle": "ESPHome-Logger" if c.source == "esp" else "vLinker (Bluetooth)",
        }

    @callback
    def _handle_coordinator_update(self) -> None:
        self.async_write_ha_state()


class LeafLastUpdateSensor(LeafEntity, RestoreSensor):
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:clock-check-outline"

    def __init__(self, coordinator: LeafCoordinator) -> None:
        super().__init__(coordinator, "last_update")
        self._restored: datetime | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_sensor_data()) is not None and isinstance(last.native_value, datetime):
            self._restored = last.native_value

    @property
    def native_value(self) -> datetime | None:
        return self.coordinator.last_success or self._restored
