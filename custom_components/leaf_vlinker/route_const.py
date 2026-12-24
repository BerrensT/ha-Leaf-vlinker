"""Route planner: configuration keys and defaults (Thomas' Home Assistant)."""

from __future__ import annotations

ENTRY_KIND = "kind"
KIND_ROUTE = "routenplaner"
ROUTE_UNIQUE_ID = "routenplaner"
SIGNAL_ROUTE_UPDATE = "leaf_vlinker_route_update"
STORE_KEY = "leaf_vlinker_routenplaner"
CHARGER_DB_STORE_KEY = "leaf_vlinker_ladesaeulen"
DB_FIRST_DELAY_S = 90
DB_RETRY_PAUSES_S = (60, 180, 600, 1800, 3600)
DB_COUNTRY_PAUSE_S = 15

CONF_LEAF_SOC = "leaf_soc_entity"
CONF_LEAF_SOC_FALLBACK = "leaf_soc_fallback_entity"
CONF_LEAF_CAPACITY = "leaf_capacity_entity"
CONF_LEAF_BATT_TEMP = "leaf_batt_temp_entity"
CONF_LEAF_POSITION = "leaf_position_entity"
CONF_LEAF_POSITION_DRIVING = "leaf_position_driving_entity"
CONF_LEAF_CHARGING = "leaf_charging_entity"
CONF_MG4_SOC = "mg4_soc_entity"
CONF_MG4_CAPACITY_KWH = "mg4_capacity_kwh"
CONF_MG4_POSITION = "mg4_position_entity"
CONF_MG4_CHARGING = "mg4_charging_entity"
CONF_NOTIFY = "notify_service"
CONF_LIVE_ACTIVITY = "live_activity"
CONF_PRICE_AWAY = "price_away_entity"
CONF_WEATHER = "weather_entity"
CONF_OCM_KEY = "ocm_api_key"

DEFAULTS = {
    CONF_LEAF_SOC: "sensor.leaf_akku_ladestand_bms",
    CONF_LEAF_SOC_FALLBACK: "sensor.leaf_ladestand_live",
    CONF_LEAF_CAPACITY: "sensor.leaf_akku_kapazitat_geschatzt",
    CONF_LEAF_BATT_TEMP: "sensor.leaf_akku_akkutemperatur",
    CONF_LEAF_POSITION: "device_tracker.leaf_standort",
    CONF_LEAF_POSITION_DRIVING: "device_tracker.thomas_iphone_pro_max",
    CONF_LEAF_CHARGING: "sensor.leaf_akku_lademodus",
    CONF_MG4_SOC: "sensor.lsjwh4098pn196435_soc",
    CONF_MG4_CAPACITY_KWH: 61.7,
    CONF_MG4_POSITION: "device_tracker.lsjwh4098pn196435_vehicle_position",
    CONF_MG4_CHARGING: "binary_sensor.lsjwh4098pn196435_battery_charging",
    CONF_NOTIFY: "notify.mobile_app_thomas_iphone_pro_max",
    CONF_LIVE_ACTIVITY: True,
    CONF_PRICE_AWAY: "input_number.strompreis_laden_unterwegs",
    CONF_WEATHER: "weather.forecast_zuhause",
    CONF_OCM_KEY: "",
}

# states of the planner
ST_IDLE = "bereit"
ST_PLANNING = "plant"
ST_PLANNED = "geplant"
ST_DRIVING = "unterwegs"
ST_CHARGING = "laedt"
ST_ARRIVED = "angekommen"
ST_ERROR = "fehler"
ROUTE_STATES = [
    ST_IDLE,
    ST_PLANNING,
    ST_PLANNED,
    ST_DRIVING,
    ST_CHARGING,
    ST_ARRIVED,
    ST_ERROR,
]

# trip monitoring
TICK_S = 30
SOC_FRESH_S = 600
REPLAN_MIN_GAP_S = 240
OFF_ROUTE_KM = 1.5
AT_STOP_KM = 0.6
ARRIVED_KM = 0.4
LIVE_ACTIVITY_GAP_S = 110
LIVE_TAG = "routenplaner_live"
