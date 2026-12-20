"""Integration tests: the car is only contacted while it is awake anyway."""

from unittest.mock import MagicMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.leaf_vlinker import leaf
from custom_components.leaf_vlinker.const import DOMAIN
from custom_components.leaf_vlinker.elm import ElmNoData

from .test_leaf import ZE1_2101, frames_for

V = "sensor.leaf_12v_spannung"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


class FakeElm:
    instances: list["FakeElm"] = []
    power_on = True
    odo = 47540

    def __init__(self, device):
        self.requests: list[str] = []
        self.disconnected = False
        self.gatt_info = {"elm": "ELM327 v2.3"}
        FakeElm.instances.append(self)

    async def connect(self):
        pass

    async def disconnect(self):
        self.disconnected = True

    async def read_voltage(self):
        return 14.1

    async def request(self, req):
        self.requests.append(req.key)
        if req is leaf.REQ_BATTERY:
            return leaf.decode_reply(req, ZE1_2101)
        if req is leaf.REQ_POWER:
            return {"power_on": FakeElm.power_on}
        if req is leaf.REQ_CHARGE_MODE:
            return {"charge_mode": "keine"}
        if req is leaf.REQ_SOH:
            return leaf.decode_reply(req, frames_for(b"\x61\x61" + bytes(2) + (9312).to_bytes(2, "big") + bytes(4)))
        if req is leaf.REQ_ODO:
            FakeElm.odo += 5
            return {"odometer": FakeElm.odo}
        if req is leaf.REQ_QC:
            return {"qc_count": 12}
        if req is leaf.REQ_CELLS:
            cells = [3900 + (i % 5) for i in range(96)]
            data = b"".join(c.to_bytes(2, "big") for c in cells) + bytes(4)
            return leaf.decode_reply(req, frames_for(b"\x61\x02" + data))
        raise ElmNoData(req.key)


@pytest.fixture
def fake_elm():
    FakeElm.instances = []
    FakeElm.power_on = True
    FakeElm.odo = 47540
    with (
        patch("custom_components.leaf_vlinker.coordinator.ElmBle", FakeElm),
        patch(
            "custom_components.leaf_vlinker.coordinator.bluetooth.async_ble_device_from_address",
            return_value=MagicMock(),
        ),
    ):
        yield FakeElm


async def _setup(hass: HomeAssistant) -> MockConfigEntry:
    hass.config.language = "de"
    hass.config.components.add("bluetooth_adapters")
    hass.config.components.add("bluetooth")
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="AA:BB:CC:DD:EE:FF",
        data={"address": "AA:BB:CC:DD:EE:FF"},
        options={"gate_voltage_entity": V, "gate_voltage_on": 13.2, "gate_voltage_off": 12.9,
                 "start_delay": 0, "interval": 60, "nominal_voltage": 360},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _st(hass, eid):
    return hass.states.get(eid).state


async def test_asleep_never_connects(hass: HomeAssistant, fake_elm) -> None:
    hass.states.async_set(V, "12.45")
    await _setup(hass)
    assert fake_elm.instances == []
    assert _st(hass, "sensor.leaf_akku_status") == "schlaeft"
    assert _st(hass, "binary_sensor.leaf_akku_wach") == "off"
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call("button", "press", {"entity_id": "button.leaf_akku_jetzt_abfragen"}, blocking=True)
    await hass.async_block_till_done()
    assert fake_elm.instances == []
    # unavailable Victron must not count as awake
    hass.states.async_set(V, "unavailable")
    await hass.async_block_till_done()
    assert fake_elm.instances == []


async def test_awake_polls_then_stops(hass: HomeAssistant, fake_elm) -> None:
    hass.states.async_set(V, "12.4")
    await _setup(hass)
    hass.states.async_set(V, "14.3")
    await hass.async_block_till_done()
    for _ in range(5):
        await hass.async_block_till_done()
    assert len(fake_elm.instances) == 1
    elm = fake_elm.instances[0]
    assert "battery" in elm.requests and "soh" in elm.requests and "cells" in elm.requests
    assert float(_st(hass, "sensor.leaf_akku_ladestand_bms")) == pytest.approx(80.4)
    assert float(_st(hass, "sensor.leaf_akku_soh")) == pytest.approx(93.12)
    assert float(_st(hass, "sensor.leaf_akku_kapazitat")) == pytest.approx(111.71)
    assert float(_st(hass, "sensor.leaf_akku_kapazitat_geschatzt")) == pytest.approx(40.22, abs=0.01)
    assert _st(hass, "sensor.leaf_akku_akku_gesundheit") in ("sehr_gut", "gut")
    assert float(_st(hass, "sensor.leaf_akku_soh_aus_kapazitat")) == pytest.approx(97.1, abs=0.1)
    assert _st(hass, "binary_sensor.leaf_akku_akku_problem") == "off"
    assert _st(hass, "sensor.leaf_akku_status") == "aktiv"
    assert _st(hass, "binary_sensor.leaf_akku_verbunden") == "on"
    attrs = hass.states.get("sensor.leaf_akku_zellspannung_differenz").attributes
    assert len(attrs["zellen_mv"]) == 96
    # 13.0 V keeps the session (hysteresis), 12.6 V ends it
    hass.states.async_set(V, "13.0")
    await hass.async_block_till_done()
    assert not elm.disconnected
    n = len(elm.requests)
    hass.states.async_set(V, "12.6")
    for _ in range(3):
        await hass.async_block_till_done()
    import asyncio
    await asyncio.sleep(1.2)
    await hass.async_block_till_done()
    assert elm.disconnected
    assert len(elm.requests) == n
    assert _st(hass, "sensor.leaf_akku_status") == "schlaeft"
    # values stay visible while asleep
    assert float(_st(hass, "sensor.leaf_akku_soh")) == pytest.approx(93.12)


async def test_car_off_locks_until_voltage_drops(hass: HomeAssistant, fake_elm) -> None:
    fake_elm.power_on = False
    hass.states.async_set(V, "12.4")
    await _setup(hass)
    hass.states.async_set(V, "13.5")  # surface charge after DC/DC stopped
    for _ in range(5):
        await hass.async_block_till_done()
    elm = fake_elm.instances[0]
    assert "battery" not in elm.requests  # stopped right after the power check
    assert elm.disconnected
    assert _st(hass, "sensor.leaf_akku_status") == "gesperrt"
    hass.states.async_set(V, "13.4")
    await hass.async_block_till_done()
    assert len(fake_elm.instances) == 1  # no new connection while locked
    hass.states.async_set(V, "12.5")
    await hass.async_block_till_done()
    assert _st(hass, "sensor.leaf_akku_status") == "schlaeft"
    fake_elm.power_on = True
    hass.states.async_set(V, "14.2")
    for _ in range(5):
        await hass.async_block_till_done()
    assert len(fake_elm.instances) == 2


async def test_trip_event_on_sleep(hass: HomeAssistant, fake_elm) -> None:
    import asyncio

    events = []
    hass.bus.async_listen("leaf_vlinker_fahrt", lambda e: events.append(e.data))
    hass.states.async_set(V, "12.4")
    await _setup(hass)
    hass.states.async_set(V, "14.3")
    for _ in range(5):
        await hass.async_block_till_done()
    await hass.services.async_call("button", "press", {"entity_id": "button.leaf_akku_jetzt_abfragen"}, blocking=True)
    await asyncio.sleep(1.5)
    await hass.async_block_till_done()
    assert _st(hass, "binary_sensor.leaf_akku_fahrt_lauft") == "on"
    assert float(_st(hass, "sensor.leaf_akku_kilometerstand")) >= 47550
    hass.states.async_set(V, "12.5")
    await asyncio.sleep(1.5)
    await hass.async_block_till_done()
    assert events and events[0]["km"] >= 5
    assert float(_st(hass, "sensor.leaf_akku_letzte_fahrt_strecke")) >= 5
    assert _st(hass, "binary_sensor.leaf_akku_fahrt_lauft") == "off"
