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

from .route_entities import route_sensors
from . import LeafConfigEntry, is_route_entry, derived, insights
from .const import STATUSES
from .coordinator import LeafCoordinator
from .entity import LeafEntity
from .leaf import NUM_CELLS

MV = UnitOfElectricPotential.MILLIVOLT


@dataclass(frozen=True, kw_only=True)
class LeafSensorDescription(SensorEntityDescription):
    attrs: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    value_fn: Callable[[dict[str, Any]], Any] | None = None
    keep_last: bool = True  # False: unknown instead of the last value (live-only values)


def _d(key: str, **kw: Any) -> LeafSensorDescription:
    return LeafSensorDescription(key=key, translation_key=key, **kw)


M = SensorStateClass.MEASUREMENT
DIAG = EntityCategory.DIAGNOSTIC
C = UnitOfTemperature.CELSIUS
KWH = UnitOfEnergy.KILO_WATT_HOUR
RATING = ["sehr_gut", "gut", "befriedigend", "auffaellig", "kritisch"]


def _temp(key: str, **kw: Any) -> LeafSensorDescription:
    return _d(key, native_unit_of_measurement=C, device_class=SensorDeviceClass.TEMPERATURE, state_class=M, **kw)


def _mv(key: str, **kw: Any) -> LeafSensorDescription:
    return _d(key, native_unit_of_measurement=MV, device_class=SensorDeviceClass.VOLTAGE, state_class=M, **kw)


def _tyre(key: str) -> LeafSensorDescription:
    return _d(key, native_unit_of_measurement=UnitOfPressure.BAR, device_class=SensorDeviceClass.PRESSURE, state_class=M,
              suggested_display_precision=2, icon="mdi:tire")


def _watt(key: str, **kw: Any) -> LeafSensorDescription:
    return _d(key, native_unit_of_measurement=UnitOfPower.WATT, device_class=SensorDeviceClass.POWER, state_class=M, **kw)


# Main values first (shown under "Sensoren"), technical details under "Diagnose".
SENSORS: tuple[LeafSensorDescription, ...] = (
    # ---- battery: charge state and energy
    _d("soc", native_unit_of_measurement=PERCENTAGE, device_class=SensorDeviceClass.BATTERY, state_class=M, suggested_display_precision=1),
    _d("soc_dash", native_unit_of_measurement=PERCENTAGE, device_class=SensorDeviceClass.BATTERY, state_class=M,
       attrs=derived.dash_soc_attrs),
    _d("energy_kwh", native_unit_of_measurement=KWH, device_class=SensorDeviceClass.ENERGY_STORAGE, state_class=M, suggested_display_precision=1),
    _d("range_gom", native_unit_of_measurement="km", device_class=SensorDeviceClass.DISTANCE, state_class=M, icon="mdi:map-marker-path"),
    _d("range_today", native_unit_of_measurement="km", device_class=SensorDeviceClass.DISTANCE, icon="mdi:weather-partly-snowy",
       value_fn=lambda d: insights.range_today(d.get("range_model"), d.get("soc_dash")),
       attrs=lambda d: {**(d.get("range_model") or {}), "ladestand_tacho": d.get("soc_dash")}),
    _d("range_own", native_unit_of_measurement="km", device_class=SensorDeviceClass.DISTANCE, state_class=M, icon="mdi:map-marker-path",
       attrs=lambda d: {**(d.get("range_own_attrs") or {}), "messungen": d.get("consumption_samples")}),
    _d("hv_voltage", native_unit_of_measurement=UnitOfElectricPotential.VOLT, device_class=SensorDeviceClass.VOLTAGE, state_class=M, suggested_display_precision=1),
    _d("hv_current", native_unit_of_measurement=UnitOfElectricCurrent.AMPERE, device_class=SensorDeviceClass.CURRENT, state_class=M, suggested_display_precision=1,
       attrs=lambda d: {"hinweis": "positiv = Laden/Rekuperation", "strom_1_bms": d.get("hv_current_1"),
                        "strom_vcm": d.get("hv_current_vcm"), "strom_can": d.get("hv_current_can")}),
    _d("hv_power", native_unit_of_measurement=UnitOfPower.KILO_WATT, device_class=SensorDeviceClass.POWER, state_class=M, suggested_display_precision=2),
    _temp("temp_avg", attrs=lambda d: {"sensoren": d.get("temps")}),
    # ---- battery: health
    _d("health_rating", device_class=SensorDeviceClass.ENUM, options=RATING, icon="mdi:battery-heart",
       attrs=lambda d: {"bewertung_teile": d.get("health_parts"), "befund": d.get("health_reasons"), "neu_kapazitaet_ah": d.get("new_ah")}),
    _d("soh", native_unit_of_measurement=PERCENTAGE, state_class=M, suggested_display_precision=2, icon="mdi:battery-heart-variant",
       attrs=lambda d: {"soh_ungefiltert": d.get("soh_raw"), "kapazitaet_bms_ah": d.get("capacity_ah_61")}),
    _d("hx", native_unit_of_measurement=PERCENTAGE, state_class=M, suggested_display_precision=2, icon="mdi:battery-heart-outline",
       attrs=lambda d: {"hx_gesundheitsblock": d.get("hx_61")}),
    _d("capacity_ah", native_unit_of_measurement="Ah", state_class=M, suggested_display_precision=2, icon="mdi:battery-high"),
    _d("capacity_kwh", native_unit_of_measurement=KWH, device_class=SensorDeviceClass.ENERGY_STORAGE, state_class=M, suggested_display_precision=1),
    _d("capacity_measured_kwh", native_unit_of_measurement=KWH, device_class=SensorDeviceClass.ENERGY_STORAGE, state_class=M,
       suggested_display_precision=1, icon="mdi:battery-check",
       attrs=lambda d: {"messungen": d.get("capacity_measurements")}),
    _d("capacity_bars", state_class=M, icon="mdi:signal-cellular-3",
       attrs=lambda d: {"quelle": "BMS" if d.get("bars_bms") is not None else "aus SOH berechnet",
                        "berechnet": d.get("capacity_bars_calc")}),
    _d("cell_delta_mv", native_unit_of_measurement=MV, device_class=SensorDeviceClass.VOLTAGE, state_class=M, icon="mdi:align-vertical-distribute",
       attrs=lambda d: {
           "zellen_mv": d.get("cells_mv"),
           "niedrigste_zelle": d.get("cell_min_no"),
           "hoechste_zelle": d.get("cell_max_no"),
           "balancing_zellen": d.get("shunts_active"),
       }),
    _d("balance_rating", device_class=SensorDeviceClass.ENUM, options=RATING, icon="mdi:scale-balance"),
    _d("weak_cells_count", state_class=M, icon="mdi:battery-alert-variant-outline", attrs=lambda d: {"zellen": d.get("weak_cells")}),
    _d("suspicious_cells_count", state_class=M, icon="mdi:battery-alert",
       attrs=lambda d: {"zellen": d.get("suspicious_cells"), "messungen": d.get("cell_stats_samples")}),
    _d("internal_resistance", native_unit_of_measurement="mΩ", state_class=M, suggested_display_precision=0, icon="mdi:omega"),
    _d("soh_trend_year", native_unit_of_measurement=PERCENTAGE, state_class=M, suggested_display_precision=2, icon="mdi:chart-line-variant",
       attrs=lambda d: {"tage_ausgewertet": d.get("trend_days"), "ah_pro_jahr": d.get("ah_trend_year")}),
    _d("soh_loss_10k", native_unit_of_measurement=PERCENTAGE, state_class=M, suggested_display_precision=2, icon="mdi:chart-line-variant",
       attrs=lambda d: {"grundlage": "Lebensdurchschnitt (100 % − SOH) je 10.000 km", "trend_aus_verlauf": d.get("soh_loss_10k_trend")}),
    _d("soh_forecast_70", device_class=SensorDeviceClass.DATE, icon="mdi:calendar-clock"),
    _d("full_cycles", state_class=M, icon="mdi:battery-sync", attrs=lambda d: d.get("full_cycles_attrs") or {}),
    _d("full_charges", state_class=SensorStateClass.TOTAL_INCREASING, icon="mdi:battery-charging-100",
       attrs=lambda d: {"histogramme": d.get("lifetime_histograms"), "ac_ladungen_bms": d.get("lbc_ac_count"),
                        "dc_ladungen_bms": d.get("lbc_qc_count"),
                        "hinweis": "Zuordnung vorläufig (Battery-Emulator, LBC history guide)" if d.get("lifetime_histograms") else None}),
    _d("turtle_count", state_class=SensorStateClass.TOTAL_INCREASING, icon="mdi:tortoise"),
    _d("qc_count", state_class=SensorStateClass.TOTAL_INCREASING, icon="mdi:ev-plug-chademo"),
    _d("l1l2_count", state_class=SensorStateClass.TOTAL_INCREASING, icon="mdi:ev-plug-type1"),
    # ---- charging
    _d("plug_state", device_class=SensorDeviceClass.ENUM, options=["nicht_gesteckt", "teilweise", "gesteckt", "unbekannt"], icon="mdi:power-plug"),
    _d("charge_mode", device_class=SensorDeviceClass.ENUM, options=["keine", "ac_l1", "ac_l2", "dc_schnell", "unbekannt"], icon="mdi:ev-station"),
    _watt("obc_power"),
    _d("charge_full_at", device_class=SensorDeviceClass.TIMESTAMP, icon="mdi:battery-clock", keep_last=False,
       attrs=lambda d: d.get("charge_full_attrs") or {}),
    _d("charge_efficiency", native_unit_of_measurement=PERCENTAGE, state_class=M, icon="mdi:transmission-tower-import", keep_last=False,
       attrs=lambda d: {"wallbox_kw": d.get("wallbox_kw"), "akku_kw": d.get("hv_power")}),
    _d("charge_kwh", native_unit_of_measurement=KWH, device_class=SensorDeviceClass.ENERGY, suggested_display_precision=2, icon="mdi:battery-charging",
       attrs=lambda d: {"ladung": d.get("last_charge")}),
    _d("charge_loss_last", native_unit_of_measurement=PERCENTAGE, state_class=M, icon="mdi:transmission-tower-off",
       value_fn=lambda d: (d.get("last_charge") or {}).get("verlust_prozent"),
       attrs=lambda d: {k: (d.get("last_charge") or {}).get(k) for k in ("kwh_wallbox", "kwh_akku", "kwh_akku_gemessen", "verlust_kwh", "start", "ende")}),
    # ---- trips / driving
    _d("odometer", native_unit_of_measurement="km", device_class=SensorDeviceClass.DISTANCE, state_class=SensorStateClass.TOTAL_INCREASING, icon="mdi:counter"),
    _d("trip_km", native_unit_of_measurement="km", device_class=SensorDeviceClass.DISTANCE, state_class=M, icon="mdi:map-marker-distance",
       attrs=lambda d: {"fahrt": d.get("last_trip")}),
    _d("trip_kwh", native_unit_of_measurement=KWH, device_class=SensorDeviceClass.ENERGY, suggested_display_precision=2),
    _d("trip_kwh_100km", native_unit_of_measurement="kWh/100km", state_class=M, suggested_display_precision=1, icon="mdi:speedometer"),
    _d("driving_style", device_class=SensorDeviceClass.ENUM, options=["sanft", "normal", "sportlich"], icon="mdi:steering",
       attrs=lambda d: {k: (d.get("last_trip") or {}).get(k) for k in (
           "rekuperation_prozent", "beschleunigungen_stark", "beschleunigungen_je_10km", "bremsungen_stark",
           "max_kw", "max_rekuperation_kw", "km", "kwh_100km", "start", "ende")}),
    _d("gear", device_class=SensorDeviceClass.ENUM, options=["parken", "rueckwaerts", "neutral", "fahren", "eco", "unbekannt"], icon="mdi:car-shift-pattern"),
    _d("speed", native_unit_of_measurement="km/h", device_class=SensorDeviceClass.SPEED, state_class=M, suggested_display_precision=0,
       attrs=lambda d: {"rad_vl": d.get("wheel_fl"), "rad_vr": d.get("wheel_fr"), "rad_hl": d.get("wheel_rl"), "rad_hr": d.get("wheel_rr")}),
    _watt("motor_power", icon="mdi:engine-outline"),
    _temp("motor_temp", icon="mdi:engine"),
    _temp("cabin_temp", icon="mdi:car-seat-heater",
          attrs=lambda d: {"verdampfer": d.get("evaporator_temp"), "aussen_klima": d.get("hvac_ambient"), "sonne": d.get("sunload"),
                           "geblaese_an": d.get("blower_on"), "geblaese_volt": d.get("blower_voltage"),
                           "klima_an": d.get("hvac_ac_on"), "kompressor_u_min": d.get("compressor_rpm")}),
    _temp("ambient_temp"),
    _watt("ac_power", icon="mdi:air-conditioner"),
    _watt("aux_power"),
    _tyre("tyre_fl"),
    _tyre("tyre_fr"),
    _tyre("tyre_rl"),
    _tyre("tyre_rr"),
    # ---- long-term evaluations (ESP logger: trips, fast charges, load captures)
    _d("consumption_avg", native_unit_of_measurement="kWh/100km", state_class=M, suggested_display_precision=1, icon="mdi:chart-bar",
       attrs=lambda d: {k: (d.get("consumption_stats") or {}).get(k) for k in
                        ("fahrten", "km", "nach_temperatur", "nach_geschwindigkeit", "heizung_klima_anteil_prozent")}),
    _d("range_winter", native_unit_of_measurement="km", device_class=SensorDeviceClass.DISTANCE, state_class=M, icon="mdi:snowflake",
       attrs=lambda d: (d.get("consumption_stats") or {}).get("winter") or {}),
    _d("dc_charges_count", state_class=SensorStateClass.TOTAL_INCREASING, icon="mdi:ev-station",
       attrs=lambda d: {"letzte": (d.get("dc_charges") or [None])[-1], "liste": d.get("dc_charges"),
                        "kurve_letzte": d.get("dc_curve"), "kurve_spalten": ["minute", "soc", "kw", "temp"] if d.get("dc_curve") else None}),
    _d("dc_forecast_kw", native_unit_of_measurement=UnitOfPower.KILO_WATT, device_class=SensorDeviceClass.POWER, state_class=M,
       icon="mdi:ev-station", value_fn=lambda d: (d.get("dc_forecast") or {}).get("kw"), attrs=lambda d: d.get("dc_forecast") or {}),
    _d("v12_logger", native_unit_of_measurement="V", device_class=SensorDeviceClass.VOLTAGE, state_class=M,
       suggested_display_precision=2, icon="mdi:car-battery", entity_category=DIAG,
       attrs=lambda d: {"strom_a": d.get("v12_logger_a"), "ladestand_prozent": d.get("v12_logger_soc"),
                        "gemessen": d.get("v12_logger_at")}),
    _d("trip_cost", native_unit_of_measurement="EUR", device_class=SensorDeviceClass.MONETARY, suggested_display_precision=2,
       icon="mdi:cash", attrs=lambda d: {"kosten_100km": (d.get("last_trip") or {}).get("kosten_100km"),
                                          "preis_kwh_im_akku": d.get("energy_price"),
                                          "fahrer": (d.get("last_trip") or {}).get("fahrer")}),
    _d("cost_month", native_unit_of_measurement="EUR", device_class=SensorDeviceClass.MONETARY, suggested_display_precision=2,
       icon="mdi:cash-multiple", value_fn=lambda d: (d.get("cost_month") or {}).get("laden_eur"),
       attrs=lambda d: {**(d.get("cost_month") or {}), "preis_kwh_im_akku": d.get("energy_price"), "monate": d.get("cost_months")}),
    _d("battery_lifetime", native_unit_of_measurement="km", icon="mdi:battery-clock-outline",
       value_fn=lambda d: (d.get("battery_lifetime") or {}).get("km_bei_70"), attrs=lambda d: d.get("battery_lifetime") or {}),
    _d("load_spread_mv", native_unit_of_measurement=MV, device_class=SensorDeviceClass.VOLTAGE, state_class=M,
       icon="mdi:battery-arrow-down-outline",
       attrs=lambda d: {**(d.get("load_last") or {}), "verlauf": d.get("load_history"), "messungen": d.get("load_captures")}),
    _d("load_weak_cells_count", state_class=M, icon="mdi:battery-alert-variant",
       attrs=lambda d: {"zellen": d.get("load_weak_cells"), "messungen": d.get("load_captures"),
                        "hinweis": "Zellen mit mindestens 0,3 mΩ mehr Widerstand als der Durchschnitt, ab 5 Messungen"}),
    # ---- fault codes
    _d("dtc_count", state_class=M, icon="mdi:car-wrench",
       attrs=lambda d: {"fehlercodes": (d.get("dtc_codes") or [])[:60] if d.get("dtc_codes") is not None else None, "steuergeraete": d.get("dtc_units"),
                        "ausgelesen": d.get("dtc_scan_time"), "kennungen": d.get("ecu_ident"),
                        "bewertung": d.get("dtc_assessment"), "fuer_werkstatt": d.get("dtc_workshop")}),
    # ---- diagnosis / technical
    _d("soh_calc", native_unit_of_measurement=PERCENTAGE, state_class=M, suggested_display_precision=1, icon="mdi:battery-heart-variant", entity_category=DIAG),
    _d("insulation_raw", state_class=M, icon="mdi:shield-check-outline", entity_category=DIAG,
       attrs=lambda d: {**(d.get("insulation_attrs") or {}), "hinweis": "Rohwert des Isolationswächters, Bedeutung nicht offiziell"}),
    _d("gids", state_class=M, icon="mdi:battery-50", entity_category=DIAG,
       value_fn=lambda d: d.get("gids_can") if d.get("gids_can") is not None else d.get("gids"),
       attrs=lambda d: {"quelle": "CAN 0x5BC" if d.get("gids_can") is not None else "geschätzt (77,5 Wh je GID)",
                        "gids_max": d.get("gids_max")}),
    _mv("cell_min_mv", entity_category=DIAG),
    _mv("cell_max_mv", entity_category=DIAG),
    _mv("cell_avg_mv", suggested_display_precision=0, entity_category=DIAG),
    _d("shunts_count", state_class=M, icon="mdi:scale-balance", entity_category=DIAG),
    _temp("temp_min", entity_category=DIAG),
    _temp("temp_max", entity_category=DIAG),
    _d("motor_rpm", native_unit_of_measurement="U/min", state_class=M, icon="mdi:rotate-right", entity_category=DIAG, keep_last=False),
    _d("motor_torque", native_unit_of_measurement="Nm", state_class=M, icon="mdi:axis-z-rotate-clockwise", entity_category=DIAG,
       attrs=lambda d: {"soll": d.get("motor_torque_request"), "inverter": d.get("inverter_torque")}),
    _d("pedal", native_unit_of_measurement=PERCENTAGE, state_class=M, icon="mdi:foot-print", entity_category=DIAG),
    _d("steering_angle", native_unit_of_measurement="°", state_class=M, icon="mdi:steering", entity_category=DIAG),
    _d("brake_pressure", state_class=M, icon="mdi:car-brake-alert", entity_category=DIAG),
    _d("lights", device_class=SensorDeviceClass.ENUM, options=["abblendlicht", "standlicht", "auto", "aus", "unbekannt"],
       icon="mdi:car-light-dimmed", entity_category=DIAG, attrs=lambda d: d.get("stalks") or {}),
    _watt("est_ac_power", entity_category=DIAG),
    _watt("est_ptc_power", entity_category=DIAG),
    _d("aux_12v_voltage", native_unit_of_measurement=UnitOfElectricPotential.VOLT, device_class=SensorDeviceClass.VOLTAGE, state_class=M,
       suggested_display_precision=2, entity_category=DIAG),
    _d("aux_12v_current", native_unit_of_measurement=UnitOfElectricCurrent.AMPERE, device_class=SensorDeviceClass.CURRENT, state_class=M,
       entity_category=DIAG, entity_registry_enabled_default=False),
    _d("obd_voltage", native_unit_of_measurement=UnitOfElectricPotential.VOLT, device_class=SensorDeviceClass.VOLTAGE, state_class=M, entity_category=DIAG),
    _d("vin", icon="mdi:card-account-details-outline", entity_category=DIAG),
    _d("battery_serial", icon="mdi:barcode", entity_category=DIAG, attrs=lambda d: {"teilenummer": d.get("battery_part_no")}),
    _d("lbc_counter", state_class=SensorStateClass.TOTAL_INCREASING, icon="mdi:counter", entity_category=DIAG,
       attrs=lambda d: {"hinweis": "OBDb: Distanzzähler des Akku-Steuergeräts, Einheit unbekannt"}),
    _d("can_broadcasts", state_class=M, icon="mdi:access-point-network", entity_category=DIAG,
       attrs=lambda d: {"ids": d.get("can_broadcast_list"), "leistungsgrenze_entladen_kw": d.get("power_limit_out_kw"),
                        "leistungsgrenze_laden_kw": d.get("power_limit_in_kw"), "ladestand_can": d.get("soc_can"),
                        "spannung_can": d.get("hv_voltage_can")}),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: LeafConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    if is_route_entry(entry):
        async_add_entities(route_sensors(entry.runtime_data))  # type: ignore[arg-type]
        return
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
        desc = self.entity_description
        data = self.coordinator.data
        value = desc.value_fn(data) if desc.value_fn else data.get(desc.key)
        if value is None and desc.keep_last:
            value = self._restored
        if isinstance(value, str) and desc.device_class in (SensorDeviceClass.DATE, SensorDeviceClass.TIMESTAMP):
            try:
                if desc.device_class == SensorDeviceClass.DATE:
                    return date.fromisoformat(value)
                return datetime.fromisoformat(value)
            except ValueError:
                return None
        return value

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if self.entity_description.attrs is None:
            return None
        attrs = {k: v for k, v in self.entity_description.attrs(self.coordinator.data).items() if v is not None}
        if not self.entity_description.keep_last:
            return attrs or None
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
            "quelle": ("ESPHome-Logger über iPhone-Hotspot" if c.esp_via == "hotspot" else "ESPHome-Logger")
            if c.source == "esp" else "vLinker (Bluetooth)",
            "zuletzt_live_unterwegs": c.esp_live_at.isoformat(timespec="seconds") if c.esp_live_at else None,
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
