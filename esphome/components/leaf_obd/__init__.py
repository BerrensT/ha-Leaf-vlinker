"""ESPHome external component: Nissan Leaf OBD logger (read-only).

Polls the Leaf's diagnostic requests over CAN (ISO-TP), keeps every cycle in a
flash ring buffer and sends the raw replies to Home Assistant (event
esphome.leaf_obd_record) as soon as the API is connected. Decoding happens in the Home Assistant integration leaf_vlinker.
The board is powered from OBD pin 8 (switched +12 V), so it only runs while the
car is switched on and can never wake it.
"""

import esphome.codegen as cg
from esphome.components import canbus, time
from esphome.components.esp32 import add_partition
import esphome.config_validation as cv
from esphome.const import CONF_ID, CONF_TIME_ID

CODEOWNERS = ["@BerrensT"]
DEPENDENCIES = ["canbus"]
AUTO_LOAD = []

CONF_CANBUS_ID = "canbus_id"
CONF_INTERVAL = "poll_interval"
CONF_PARTITION = "partition"
CONF_PARTITION_SIZE = "partition_size"

leaf_obd_ns = cg.esphome_ns.namespace("leaf_obd")
LeafObd = leaf_obd_ns.class_("LeafObd", cg.Component)

CONFIG_SCHEMA = cv.Schema(
    {
        cv.GenerateID(): cv.declare_id(LeafObd),
        cv.Required(CONF_CANBUS_ID): cv.use_id(canbus.CanbusComponent),
        cv.Optional(CONF_TIME_ID): cv.use_id(time.RealTimeClock),
        cv.Optional(CONF_INTERVAL, default="60s"): cv.positive_time_period_milliseconds,
        cv.Optional(CONF_PARTITION, default="leaflog"): cv.string_strict,
        cv.Optional(CONF_PARTITION_SIZE, default=0xC0000): cv.int_range(min=0x10000, max=0x200000),
    }
).extend(cv.COMPONENT_SCHEMA)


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
    # raw flash ring buffer for the records while the car is away from Wi-Fi
    add_partition(config[CONF_PARTITION], "data", "undefined", config[CONF_PARTITION_SIZE] & ~0xFFF)
