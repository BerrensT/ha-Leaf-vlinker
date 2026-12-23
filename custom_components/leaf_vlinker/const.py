"""Constants for Leaf Akku (vLinker)."""

from __future__ import annotations

DOMAIN = "leaf_vlinker"

CONF_ADDRESS = "address"
CONF_GATE_VOLTAGE_ENTITY = "gate_voltage_entity"
CONF_GATE_VOLTAGE_ON = "gate_voltage_on"
CONF_GATE_VOLTAGE_OFF = "gate_voltage_off"
CONF_GATE_EXTRA_ENTITY = "gate_extra_entity"
CONF_START_DELAY = "start_delay"
CONF_INTERVAL = "interval"
CONF_NOMINAL_VOLTAGE = "nominal_voltage"
CONF_NEW_AH = "new_ah"
CONF_GATE_CURRENT_ENTITY = "gate_current_entity"
CONF_WALLBOX_ENERGY_ENTITY = "wallbox_energy_entity"
CONF_WALLBOX_POWER_ENTITY = "wallbox_power_entity"

DEFAULT_GATE_VOLTAGE_ENTITY = "sensor.leaf_12v_spannung"
DEFAULT_GATE_VOLTAGE_ON = 13.2
DEFAULT_GATE_VOLTAGE_OFF = 12.9
# after switch-off / arrival: one more read-out within this window, only while the
# 12 V current shows the car is still awake on its own (never wakes a sleeping car)
DEFAULT_GATE_CURRENT_ENTITY = "sensor.leaf_12v_strom"
AFTERRUN_WINDOW = 300  # s
GATE_CHARGE_CURRENT = 0.3  # A into the 12 V battery = DC/DC running = car on (READY/charging)
AFTERRUN_AWAKE_CURRENT = -0.1  # A; a sleeping Leaf draws < 0.1 A (shunt shows 0.0)
AFTERRUN_DELAY = 10  # s
# wallbox (evcc) for charging losses and charger efficiency; only used while the Leaf
# itself reports AC charging on Type 2 (the wallbox is shared with another car)
DEFAULT_WALLBOX_ENERGY_ENTITY = "sensor.evcc_wallbox_charged_energy"
DEFAULT_WALLBOX_POWER_ENTITY = "sensor.evcc_wallbox_charge_power"
# "Leaf zu Hause": ESP logger status (ESPHome binary_sensor "Verbunden") and how long the
# Victron battery monitor may stay silent before the car counts as away
CONF_ESP_STATUS_ENTITY = "esp_status_entity"
DEFAULT_ESP_STATUS_ENTITY = "binary_sensor.leaf_obd_verbunden"
CONF_ESP_MOVING_ENTITY = "esp_moving_entity"
DEFAULT_ESP_MOVING_ENTITY = "binary_sensor.leaf_obd_fahrt"
HOME_STALE_S = 300
# costs: live price at home (evcc, EUR/kWh incl. the solar share) and the price away (DC / public)
CONF_PRICE_HOME_ENTITY = "price_home_entity"
DEFAULT_PRICE_HOME_ENTITY = "sensor.evcc_tariff_price_loadpoints"
CONF_PRICE_AWAY_ENTITY = "price_away_entity"
DEFAULT_PRICE_AWAY_ENTITY = "input_number.strompreis_laden_unterwegs"
CONF_WEATHER_ENTITY = "weather_entity"
DEFAULT_WEATHER_ENTITY = "weather.forecast_zuhause"
DEFAULT_START_DELAY = 30  # s after the car woke up
DEFAULT_INTERVAL = 60  # s between battery reads while awake
DEFAULT_NOMINAL_VOLTAGE = 360.0  # 96s NMC pack, used for kWh estimates

# every n-th cycle the heavy groups are read (cells, temps, shunts)
HEAVY_EVERY = 5
# counters + SOH once per session and then every n cycles
RARE_EVERY = 60

# BLE names of ELM327 dongles that are offered in the config flow
# GATT services of ELM327 BLE dongles (vLinker MC+ advertises 18F0 without a name)
SERVICE_HINTS = ("000018f0-0000-1000-8000-00805f9b34fb", "e7810a71-73ae-499d-8c15-faa9aef0c3f2")
NAME_HINTS = ("vlink", "obd", "elm", "ios-vlink", "vgate", "lelink", "veepeak", "icar")

STATUS_SLEEPING = "schlaeft"
STATUS_WAITING = "wartet"
STATUS_CONNECTING = "verbindet"
STATUS_ACTIVE = "aktiv"
STATUS_LOCKED = "gesperrt"
STATUS_ERROR = "fehler"
STATUSES = [
    STATUS_SLEEPING,
    STATUS_WAITING,
    STATUS_CONNECTING,
    STATUS_ACTIVE,
    STATUS_LOCKED,
    STATUS_ERROR,
]
