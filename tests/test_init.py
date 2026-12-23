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
        if req is leaf.REQ_VIN:
            return {"vin": "SJNFAAZE1U0012345"}
        raise ElmNoData(req.key)

    async def raw(self, tx, rx, request):
        self.requests.append(f"{tx}:{request}")
        if tx == "797" and request == leaf.DTC_UDS:
            return bytes.fromhex("5902FF") + bytes.fromhex("31020009")
        if tx == "797" and request == "22F187":
            return bytes.fromhex("62F187") + b"291A0-5SA0A"
        if tx == "79B" and request == leaf.DTC_UDS:
            return bytes.fromhex("7F1911")
        if tx == "79B" and request == leaf.DTC_KWP:
            return bytes.fromhex("5800")
        assert request[:2] in ("19", "18", "22")  # read-only services only
        raise ElmNoData(request)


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


async def test_full_scan_reads_fault_codes(hass: HomeAssistant, fake_elm) -> None:
    events = []
    hass.bus.async_listen("leaf_vlinker_fehlercodes", lambda e: events.append(e.data))
    hass.states.async_set(V, "12.4")
    await _setup(hass)
    hass.states.async_set(V, "14.3")
    for _ in range(5):
        await hass.async_block_till_done()
    elm = fake_elm.instances[0]
    sent = [r for r in elm.requests if ":" in r]
    assert all(r.split(":")[1][:2] in ("19", "18", "22") for r in sent)  # never clears anything
    assert "79B:1802FF00" in sent  # KWP fallback after the UDS refusal
    assert _st(hass, "sensor.leaf_akku_fehlercodes") == "1"
    attrs = hass.states.get("sensor.leaf_akku_fehlercodes").attributes
    assert attrs["fehlercodes"][0]["code"] == "P3102-00"
    assert attrs["fehlercodes"][0]["aktiv"] is True
    assert attrs["steuergeraete"]["Akku-Steuergerät (LBC)"] == []
    assert attrs["steuergeraete"]["Airbag"] == "keine Antwort"
    assert attrs["kennungen"]["Fahrzeugsteuerung (VCM)"]["F187"] == "291A0-5SA0A"
    assert _st(hass, "binary_sensor.leaf_akku_fehlercode_gespeichert") == "on"
    assert _st(hass, "sensor.leaf_akku_fahrgestellnummer") == "SJNFAAZE1U0012345"
    assert events and events[0]["neu"][0]["code"] == "P3102-00"
    # a second cycle within 6 h does not scan again
    n = len(sent)
    await hass.services.async_call("button", "press", {"entity_id": "button.leaf_akku_jetzt_abfragen"}, blocking=True)
    import asyncio
    await asyncio.sleep(1.5)
    await hass.async_block_till_done()
    assert len([r for r in elm.requests if ":" in r]) == n
    # the scan button forces one
    await hass.services.async_call("button", "press", {"entity_id": "button.leaf_akku_komplett_auslesen"}, blocking=True)
    await asyncio.sleep(1.5)
    await hass.async_block_till_done()
    assert len([r for r in elm.requests if ":" in r]) > n
    assert len(events) == 1  # no new codes -> no second event


async def test_scan_button_never_wakes(hass: HomeAssistant, fake_elm) -> None:
    hass.states.async_set(V, "12.4")
    await _setup(hass)
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call("button", "press", {"entity_id": "button.leaf_akku_komplett_auslesen"}, blocking=True)
    await hass.async_block_till_done()
    assert fake_elm.instances == []


async def test_esphome_records(hass: HomeAssistant, fake_elm) -> None:
    """Buffered records of the ESPHome logger are evaluated like live readings."""
    import json as _json

    trips, dtcs = [], []
    hass.bus.async_listen("leaf_vlinker_fahrt", lambda e: trips.append(e.data))
    hass.bus.async_listen("leaf_vlinker_fehlercodes", lambda e: dtcs.append(e.data))
    hass.states.async_set(V, "12.4")
    await _setup(hass)
    batt = leaf.payload_from_lines(ZE1_2101, "7BB").hex().upper()

    def rec(t, c, extra=None, km=47540):
        r = {"79B:2101": batt, "797:221304": "62130480", "797:22114E": "62114E00",
             "743:220E01": "620E01" + km.to_bytes(3, "big").hex().upper()}
        r.update(extra or {})
        return {"payload": _json.dumps({"s": c, "t": t, "c": c, "k": "zyklus", "r": r})}

    t0 = 1_766_300_000
    hass.bus.async_fire("esphome.leaf_obd_record", rec(t0, 1, {
        "797:1902FF": "5902FF0AA10009", "79B:1902FF": "7F1911", "79B:1802FF00": "5800",
        "797:2181": "6181" + b"SJNFAAZE1U0012345".hex().upper(),
    }))
    hass.bus.async_fire("esphome.leaf_obd_record", rec(t0 + 60, 2, km=47552))
    await hass.async_block_till_done()
    assert float(_st(hass, "sensor.leaf_akku_ladestand_bms")) == pytest.approx(80.4)
    assert _st(hass, "sensor.leaf_akku_fehlercodes") == "1"
    assert dtcs and dtcs[0]["neu"][0]["code"] == "P0AA1-00"
    assert _st(hass, "sensor.leaf_akku_fahrgestellnummer") == "SJNFAAZE1U0012345"
    assert hass.states.get("sensor.leaf_akku_status").attributes["quelle"] == "ESPHome-Logger"
    # a record 2 h later = new drive: the first session (0 km) is not a trip, the next one is
    hass.bus.async_fire("esphome.leaf_obd_record", rec(t0 + 7200, 1, km=47552))
    hass.bus.async_fire("esphome.leaf_obd_record", rec(t0 + 7260, 2, km=47570))
    hass.bus.async_fire("esphome.leaf_obd_record", rec(t0 + 9999, 1, km=47570))
    await hass.async_block_till_done()
    assert sorted(t["km"] for t in trips) == [12, 18]
    assert fake_elm.instances == []  # the vLinker was never contacted


A = "sensor.leaf_12v_strom"


async def test_afterrun_reads_once_after_arrival(hass: HomeAssistant, fake_elm) -> None:
    """Arrived home and switched off at once: one read-out while the car is still awake."""
    fake_elm.power_on = False  # car already reports "off"
    hass.states.async_set(V, "unavailable")  # away from home
    hass.states.async_set(A, "unavailable")
    with patch("custom_components.leaf_vlinker.coordinator.AFTERRUN_DELAY", 0):
        await _setup(hass)
        hass.states.async_set(A, "-0.17")  # still awake on its own after switch-off
        hass.states.async_set(V, "12.5")  # Victron back in range
        for _ in range(6):
            await hass.async_block_till_done()
        assert len(fake_elm.instances) == 1
        elm = fake_elm.instances[0]
        assert "battery" in elm.requests and "soh" in elm.requests  # full cycle despite "off"
        assert elm.disconnected
        assert _st(hass, "sensor.leaf_akku_status") == "schlaeft"
        # only once per window, even if the current keeps changing
        hass.states.async_set(A, "-0.16")
        for _ in range(3):
            await hass.async_block_till_done()
        assert len(fake_elm.instances) == 1


async def test_afterrun_never_when_asleep(hass: HomeAssistant, fake_elm) -> None:
    """Victron drop-out at home while the car sleeps (0 A) must never start a session."""
    hass.states.async_set(V, "unavailable")
    hass.states.async_set(A, "0.0")
    with patch("custom_components.leaf_vlinker.coordinator.AFTERRUN_DELAY", 0):
        await _setup(hass)
        hass.states.async_set(V, "12.5")
        for _ in range(4):
            await hass.async_block_till_done()
        assert fake_elm.instances == []
        hass.states.async_set(A, "unavailable")
        await hass.async_block_till_done()
        assert fake_elm.instances == []


async def test_new_values_from_esp_record(hass: HomeAssistant, fake_elm) -> None:
    """0.5.0: meter, climate, lifetime and passive broadcasts end up in their entities."""
    import json as _json

    hass.states.async_set(V, "12.4")
    await _setup(hass)
    batt = leaf.payload_from_lines(ZE1_2101, "7BB").hex().upper()
    dash = bytearray(22)
    dash[14] = 87
    hvac = bytearray(52)
    hvac[0:4] = bytes([48, 59, 51, 13])
    life = bytearray(118)
    life[6 + 6 * 16 + 14 : 6 + 6 * 16 + 16] = (12).to_bytes(2, "big")
    r = {
        "79B:2101": batt, "797:221304": "62130480", "797:22114E": "62114E00", "743:220E01": "620E0100B9B4",
        "743:220E2E": "620E2E008C", "743:220E2D": "620E2D" + dash.hex().upper(),
        "744:2110": "6110" + hvac.hex().upper(), "79B:2162": "6162" + life.hex().upper(),
        "79B:2184": "6184" + b"230UK1192E001482".hex().upper(),
    }
    payload = {"s": 1, "t": 1_766_300_000, "c": 1, "k": "zyklus", "r": r,
               "b": {"5BC": [10, "7D80000000000000"], "1DC": [5, "6E0A5000"]}}
    hass.bus.async_fire("esphome.leaf_obd_record", {"payload": _json.dumps(payload)})
    await hass.async_block_till_done()
    assert _st(hass, "sensor.leaf_akku_reichweite_tacho") == "140"
    assert _st(hass, "sensor.leaf_akku_ladestand_tacho") == "87"
    assert hass.states.get("sensor.leaf_akku_ladestand_tacho").attributes["differenz_zum_bms"] == pytest.approx(6.6)
    assert _st(hass, "sensor.leaf_akku_innenraumtemperatur") == "19"
    assert _st(hass, "sensor.leaf_akku_ladungen_auf_100") == "12"
    assert _st(hass, "sensor.leaf_akku_akku_seriennummer") == "230UK1192E001482"
    assert _st(hass, "sensor.leaf_akku_gids") == str((0x7D << 2) | 2)
    assert hass.states.get("sensor.leaf_akku_gids").attributes["quelle"] == "CAN 0x5BC"
    assert _st(hass, "sensor.leaf_akku_can_broadcasts_esp") == "2"
    assert _st(hass, "sensor.leaf_akku_isolationswert_roh") == "917"
    assert _st(hass, "binary_sensor.leaf_akku_isolation_auffallig") == "unknown"  # needs 5 days first
    assert _st(hass, "sensor.leaf_akku_voll_geladen_um") == "unknown"  # old record, not charging
    assert float(_st(hass, "sensor.leaf_akku_12v_spannung_auto")) == pytest.approx(13.06, abs=0.01)


async def test_gate_opens_on_dcdc_current_with_full_12v_battery(hass: HomeAssistant, fake_elm) -> None:
    """Full 12 V battery: DC/DC holds only ~13.08 V, but current flows into the battery."""
    hass.states.async_set(V, "12.4")
    hass.states.async_set(A, "0.0")
    with patch("custom_components.leaf_vlinker.coordinator.DEFAULT_START_DELAY", 0):
        await _setup(hass)
        hass.states.async_set(V, "13.08")  # below 13.2, no current yet -> stays asleep
        for _ in range(3):
            await hass.async_block_till_done()
        assert fake_elm.instances == []
        hass.states.async_set(A, "0.43")  # DC/DC charging the 12 V battery = car is on
        for _ in range(6):
            await hass.async_block_till_done()
        assert len(fake_elm.instances) == 1
        assert "battery" in fake_elm.instances[0].requests


async def test_gate_ignores_current_below_floor(hass: HomeAssistant, fake_elm) -> None:
    """Positive current with a low voltage (e.g. external charger) never opens the gate."""
    hass.states.async_set(V, "12.4")
    hass.states.async_set(A, "0.0")
    with patch("custom_components.leaf_vlinker.coordinator.DEFAULT_START_DELAY", 0):
        await _setup(hass)
        hass.states.async_set(A, "1.2")
        for _ in range(3):
            await hass.async_block_till_done()
        assert fake_elm.instances == []


def _batt(amps: float, volts: float) -> str:
    p = bytearray(leaf.payload_from_lines(ZE1_2101, "7BB"))
    p[8:12] = int(amps * 1024).to_bytes(4, "big", signed=True)
    p[20:22] = int(volts * 100).to_bytes(2, "big")
    return p.hex().upper()


def _cells(cells: list[int]) -> str:
    return ("6102" + "".join(f"{c:04X}" for c in cells) + "00000000")


async def test_esp_load_capture_tyres_and_home(hass: HomeAssistant, fake_elm) -> None:
    """0.6.0: load captures stay out of the normal readings; tyre trips; 'Leaf zu Hause'."""
    import json as _json

    esp, moving, home = "binary_sensor.leaf_obd_verbunden", "binary_sensor.leaf_obd_fahrt", "device_tracker.leaf_akku_zu_hause"
    hass.states.async_set(V, "12.4")
    hass.states.async_set(esp, "off")
    with patch("custom_components.leaf_vlinker.device_tracker.bluetooth.async_last_service_info", return_value=None):
        await _setup(hass)
        assert _st(hass, home) == "home"  # Victron just reported
        hass.states.async_set(esp, "on")
        await hass.async_block_till_done()
        assert "ESP-Logger im WLAN" in hass.states.get(home).attributes["erkannt_durch"]
        # switched off at home: the ESP disappears without "Fährt" -> stays home
        hass.states.async_set(esp, "unavailable")
        await hass.async_block_till_done()
        assert _st(hass, home) == "home"
        # drove off: "Fährt" and then the ESP leaves the WiFi; the Victron reading from the
        # driveway (reported just before) no longer counts
        hass.states.async_set(esp, "on")
        hass.states.async_set(moving, "on")
        await hass.async_block_till_done()
        hass.states.async_set(moving, "unavailable")
        hass.states.async_set(esp, "unavailable")
        await hass.async_block_till_done()
        st = hass.states.get(home)
        assert st.state == "not_home" and st.attributes["abfahrt"]
        # back home: the ESP is in the WiFi again
        hass.states.async_set(esp, "on")
        await hass.async_block_till_done()
        assert _st(hass, home) == "home" and hass.states.get(home).attributes["abfahrt"] is None

    t0 = 1_766_300_000

    def send(t, c, k, r):
        hass.bus.async_fire("esphome.leaf_obd_record", {"payload": _json.dumps({"s": c, "t": t, "c": c, "k": k, "r": r})})

    rest = [3900] * 96
    base = {"797:221304": "62130480", "797:22114E": "62114E00", "743:220E01": "620E0100B9B4"}
    tyres = {f"743:220E2{n}": f"620E2{n}91" for n in (5, 6, 7, 8)}
    send(t0, 1, "zyklus", {**base, "79B:2101": _batt(-2.0, 360.0), "79B:2102": _cells(rest), **tyres})
    loaded = [3850] * 96
    loaded[41] = 3800
    send(t0 + 30, 1, "last", {"79B:2101": _batt(-150.0, 340.0), "79B:2102": _cells(loaded),
                               "79B:2101b": _batt(-120.0, 346.0)})
    for i in range(2, 5):
        send(t0 + 60 * i, i, "zyklus", {**base, "79B:2101": _batt(-10.0, 358.0), **tyres})
    await hass.async_block_till_done()
    st = hass.states.get("sensor.leaf_akku_zellspreizung_unter_last")
    assert st.state == "50"
    assert st.attributes["schwaechste_zelle"] == 42 and st.attributes["stromsprung_a"] == 133.0
    # the cells under load did not replace the normal cell readings
    assert hass.states.get("sensor.leaf_akku_zellspannung_differenz").attributes["zellen_mv"][41] == 3900
    assert _st(hass, "sensor.leaf_akku_schwache_zellen_unter_last") == "unknown"  # needs 5 captures
    co = hass.config_entries.async_entries(DOMAIN)[0].runtime_data
    assert co.r_estimates  # pack resistance from the two currents of the capture
    assert co.tyres.acc is not None and co.tyres.acc["n"]["fl"] == 4
    # car switched off (gap > 5 min): the tyre trip is stored
    send(t0 + 3600, 1, "zyklus", {**base, "79B:2101": _batt(-1.0, 360.0)})
    await hass.async_block_till_done()
    assert len(co.tyres.trips) == 1
    assert _st(hass, "binary_sensor.leaf_akku_reifen_verliert_luft") == "unknown"  # needs 3 trips
