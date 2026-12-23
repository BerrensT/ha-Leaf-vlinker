"""ESPHome external component: Nissan Leaf OBD logger (read-only).

Polls the Leaf's diagnostic requests over CAN (ISO-TP), keeps every cycle on the
TF card (sd_card: true; without a usable card in a flash ring buffer) and sends the
raw replies to Home Assistant (event esphome.leaf_obd_record) while the API is
connected. A record is removed only after the integration leaf_vlinker, which does
the decoding, confirmed it through the API action "record_ack" (see leaf-obd.yaml).
The board is powered from OBD pin 8 (switched +12 V), so it only runs while the
car is switched on and can never wake it.

Extras: tyre pressures every cycle while driving, short cycles while DC fast
charging, cell voltages under load (records of kind "last"), driving-style
counters (key "f" of the cycle records), a transmit lock after CAN faults
(e.g. CAN-High/Low swapped), optionally every CAN frame in candump format on
the TF card, 12 V values of a Victron SmartShunt (key "v", Bluetooth without the
Bluedroid stack) and, with upload_url, live upload over a phone hotspot: HTTPS POST
of each record to a Home Assistant webhook while the API is not connected.
"""

import esphome.codegen as cg
from esphome.components import canbus, ota, time
from esphome.components.esp32 import (
    add_idf_sdkconfig_option,
    add_partition,
    include_builtin_idf_component,
    request_bluetooth,
    request_software_coexistence,
)
import esphome.config_validation as cv
from esphome.const import (
    CONF_EAP,
    CONF_HIDDEN,
    CONF_ID,
    CONF_MAC_ADDRESS,
    CONF_MANUAL_IP,
    CONF_NETWORKS,
    CONF_OTA,
    CONF_PASSWORD,
    CONF_POWER_SAVE_MODE,
    CONF_PRIORITY,
    CONF_SSID,
    CONF_TIME_ID,
    CONF_WIFI,
)
from esphome.core import CORE
import esphome.final_validate as fv

try:  # HTTPS client + root certificates (ESPHome 2026.x)
    from esphome.components.esp32 import request_http_client, require_certificate_bundle
except ImportError:  # older releases

    def request_http_client():
        include_builtin_idf_component("esp_http_client")

    def require_certificate_bundle():
        pass


try:  # ESPHome 2026.12+: also sets the FATFS/VFS options
    from esphome.components.esp32 import require_fatfs, require_vfs_dir
except ImportError:  # older releases: including the IDF component is enough

    def require_fatfs():
        include_builtin_idf_component("fatfs")

    def require_vfs_dir():
        pass


CODEOWNERS = ["@BerrensT"]
DEPENDENCIES = ["canbus"]
AUTO_LOAD = []

CONF_CANBUS_ID = "canbus_id"
CONF_INTERVAL = "poll_interval"
CONF_PARTITION = "partition"
CONF_PARTITION_SIZE = "partition_size"
CONF_FAST_INTERVAL = "fast_interval"
CONF_LOAD_THRESHOLD = "load_threshold"
CONF_SD_CARD = "sd_card"
CONF_UPLOAD_URL = "upload_url"
CONF_VICTRON = "victron"
CONF_BINDKEY = "bindkey"
CONF_HOME_SSID = "home_ssid"


def _bindkey(value):
    value = cv.string_strict(value).strip().replace(" ", "").lower()
    if len(value) != 32 or any(c not in "0123456789abcdef" for c in value):
        raise cv.Invalid("bindkey must be 32 hex characters")
    return value


def _https_url(value):
    value = cv.string_strict(value)
    if not value.startswith("https://") or len(value) < 20:
        raise cv.Invalid("upload_url must be a full https:// address")
    return value


leaf_obd_ns = cg.esphome_ns.namespace("leaf_obd")
LeafObd = leaf_obd_ns.class_("LeafObd", cg.Component)
LeafVictron = leaf_obd_ns.class_("LeafVictron", cg.Component)

CONFIG_SCHEMA = cv.Schema(
    {
        cv.GenerateID(): cv.declare_id(LeafObd),
        cv.Required(CONF_CANBUS_ID): cv.use_id(canbus.CanbusComponent),
        cv.Optional(CONF_TIME_ID): cv.use_id(time.RealTimeClock),
        cv.Optional(CONF_INTERVAL, default="60s"): cv.positive_time_period_milliseconds,
        cv.Optional(CONF_PARTITION, default="leaflog"): cv.string_strict,
        cv.Optional(CONF_PARTITION_SIZE, default=0xC0000): cv.int_range(min=0x10000, max=0x200000),
        # short cycles (state, 21 01, 21 03, 21 04) while the car DC fast charges
        cv.Optional(CONF_FAST_INTERVAL, default="15s"): cv.All(
            cv.positive_time_period_milliseconds,
            cv.Range(min=cv.TimePeriod(seconds=5)),
        ),
        # discharge current (A) from which the 96 cells are read under load
        cv.Optional(CONF_LOAD_THRESHOLD, default=120): cv.float_range(min=30, max=400),
        # records (folder LEAFQ) and raw CAN log on the TF card (SPI: SCLK 14, MISO 2, MOSI 15, CS 13 on the T-CAN485)
        cv.Optional(CONF_SD_CARD, default=False): cv.boolean,
        # https://<nabu casa address>/api/webhook/<id>: records go there while the API is not connected
        cv.Optional(CONF_UPLOAD_URL): _https_url,
        # name of the Wi-Fi at home: there the records wait for the API and never take the webhook
        cv.Optional(CONF_HOME_SSID): cv.string_strict,
        # Victron SmartShunt at the 12 V battery: BLE instant readout, listen only
        cv.Optional(CONF_VICTRON): cv.Schema(
            {
                cv.GenerateID(): cv.declare_id(LeafVictron),
                cv.Required(CONF_MAC_ADDRESS): cv.mac_address,
                cv.Required(CONF_BINDKEY): _bindkey,
            }
        ),
    }
).extend(cv.COMPONENT_SCHEMA)


def _final_validate(config):
    if CONF_VICTRON not in config:
        return config
    full = fv.full_config.get()
    if "esp32_ble" in full:
        raise cv.Invalid(
            "victron: talks to the Bluetooth controller directly and cannot share it - "
            "please remove esp32_ble_tracker / esp32_ble"
        )
    # Wi-Fi and Bluetooth share one radio: without modem sleep the Wi-Fi driver of the ESP32 aborts
    if str(full.get(CONF_WIFI, {}).get(CONF_POWER_SAVE_MODE, "")).upper() == "NONE":
        raise cv.Invalid("victron: needs wifi: power_save_mode: light (Bluetooth and Wi-Fi share the radio)")
    return config


FINAL_VALIDATE_SCHEMA = _final_validate


async def to_code(config):
    var = cg.new_Pvariable(config[CONF_ID])
    await cg.register_component(var, config)
    bus = await cg.get_variable(config[CONF_CANBUS_ID])
    cg.add(var.set_canbus(bus))
    if CONF_TIME_ID in config:
        clock = await cg.get_variable(config[CONF_TIME_ID])
        cg.add(var.set_time(clock))
    cg.add(var.set_interval(config[CONF_INTERVAL]))
    cg.add(var.set_partition(config[CONF_PARTITION]))
    cg.add(var.set_fast_interval(config[CONF_FAST_INTERVAL]))
    cg.add(var.set_load_threshold(config[CONF_LOAD_THRESHOLD]))
    if config[CONF_SD_CARD]:
        cg.add(var.set_sd_card(True))
        cg.add_define("USE_LEAF_OBD_SD")
        require_fatfs()
        require_vfs_dir()
        for name in ("sdmmc", "esp_driver_sdmmc", "esp_driver_sdspi", "wear_levelling", "nvs_flash"):
            include_builtin_idf_component(name)
        # SD cards have 512-byte sectors: with the default of 4096 every file slot costs 4 kB of RAM
        add_idf_sdkconfig_option("CONFIG_FATFS_SECTOR_512", True)
        add_idf_sdkconfig_option("CONFIG_FATFS_SECTOR_4096", False)
        # only 8.3 names are used (CAN00001.LOG, LEAFQ/Q0000001.REC)
        add_idf_sdkconfig_option("CONFIG_FATFS_LFN_NONE", True)
        add_idf_sdkconfig_option("CONFIG_FATFS_LFN_STACK", False)
        add_idf_sdkconfig_option("CONFIG_FATFS_VOLUME_COUNT", 1)
    if CONF_UPLOAD_URL in config:
        cg.add(var.set_upload_url(config[CONF_UPLOAD_URL]))
        if CONF_HOME_SSID in config:
            cg.add(var.set_home_ssid(config[CONF_HOME_SSID]))
            # the hotspot test takes the home network out for a while and puts all of them back
            networks = CORE.config.get(CONF_WIFI, {}).get(CONF_NETWORKS, [])
            if not any(CONF_MANUAL_IP in n or CONF_EAP in n or n.get(CONF_HIDDEN) for n in networks):
                for n in networks:
                    cg.add(var.add_network(n[CONF_SSID], n.get(CONF_PASSWORD, ""), int(n.get(CONF_PRIORITY, 0))))
        cg.add_define("USE_LEAF_OBD_UPLOAD")
        request_http_client()
        require_certificate_bundle()
    if "api" in CORE.config:
        cg.add_define("USE_API_HOMEASSISTANT_SERVICES")  # sends the records as Home Assistant events
    if CONF_VICTRON in config:
        conf = config[CONF_VICTRON]
        cg.add_define("USE_LEAF_OBD_VICTRON")
        vic = cg.new_Pvariable(conf[CONF_ID])
        await cg.register_component(vic, conf)
        # Bluetooth controller only, no host stack (Bluedroid costs about 230 kB flash and 50 kB RAM)
        request_bluetooth()
        if CONF_WIFI in CORE.config:
            request_software_coexistence()
        if CONF_OTA in CORE.config:
            ota.request_ota_state_listeners()  # an update gets the radio for itself
        for name, value in {
            "CONFIG_BT_BLUEDROID_ENABLED": False,
            "CONFIG_BT_CONTROLLER_ONLY": True,
            "CONFIG_BTDM_CTRL_MODE_BLE_ONLY": True,
            "CONFIG_BTDM_CTRL_BLE_MAX_CONN": 1,
            "CONFIG_BTDM_BLE_SCAN_DUPL": False,
            "CONFIG_BTDM_BLE_ADV_REPORT_FLOW_CTRL_SUPP": False,
        }.items():
            add_idf_sdkconfig_option(name, value)
        cg.add(vic.set_parent(var))
        cg.add(vic.set_address(conf[CONF_MAC_ADDRESS].as_hex))
        key = bytes.fromhex(conf[CONF_BINDKEY])
        cg.add(vic.set_bindkey(cg.RawExpression("std::array<uint8_t, 16>{" + ",".join(str(b) for b in key) + "}")))
    # flash ring buffer for the records while there is no usable TF card
    add_partition(config[CONF_PARTITION], "data", "undefined", config[CONF_PARTITION_SIZE] & ~0xFFF)
