"""0.7.0: driving style, costs, DC forecast, battery lifetime, hotspot records."""

from datetime import datetime, timedelta
import json
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.leaf_vlinker import insights, leaf, tracker

from .test_init import V, ZE1_2101, _setup, _st, auto_enable_custom_integrations, fake_elm  # noqa: F401
from .test_tracker import T0, r


def test_sparse_trip_with_outside_temp_does_not_crash():
    """Regression 0.6.0: readings further apart than MAX_GAP_S plus outside temperature."""
    t = tracker.Tracker()
    for i, (soc, km) in enumerate([(80, 100), (75, 115), (70, 130)]):
        t.update({**r(soc, km), "ambient_temp": 4.0}, T0 + timedelta(minutes=10 * i))
    ev = t.session_ended(T0 + timedelta(minutes=21))
    d = ev[0][1]
    assert d["km"] == 30 and d["temp_aussen"] == 4.0
    assert "erfasst_prozent" not in d and "fahrstil" not in d


def test_driving_style_from_esp_counters():
    t = tracker.Tracker()
    t.update(r(80, 100), T0)
    t.add_style({"st_out": 1500.0, "st_regen": 300.0, "st_acc": 1, "st_brake": 2, "st_kw_max": 72.0, "st_regen_kw_max": 31.0})
    t.update(r(75, 110), T0 + timedelta(minutes=10))
    t.add_style({"st_out": 1500.0, "st_regen": 150.0, "st_acc": 1, "st_brake": 0, "st_kw_max": 40.0, "st_regen_kw_max": 12.0})
    t.update(r(70, 120), T0 + timedelta(minutes=20))
    d = t.session_ended(T0 + timedelta(minutes=21))[0][1]
    assert d["rekuperation_prozent"] == 15  # 450 of 3000 Wh
    assert d["beschleunigungen_stark"] == 2 and d["bremsungen_stark"] == 2
    assert d["beschleunigungen_je_10km"] == 1.0 and d["fahrstil"] == "normal"
    assert d["max_kw"] == 72.0 and d["max_rekuperation_kw"] == 31.0
    # no counters while no trip is running
    t.add_style({"st_out": 1.0})
    assert t.trip is None


def test_driving_style_limits():
    assert tracker.driving_style({"st_acc": 0, "st_out": 900, "st_regen": 90}, {"km": 25})["fahrstil"] == "sanft"
    assert tracker.driving_style({"st_acc": 9, "st_out": 900}, {"km": 25})["fahrstil"] == "sportlich"
    assert "fahrstil" not in tracker.driving_style({"st_acc": 3}, {"km": 1})
    # without the ESP: regeneration share from the regular readings only
    assert tracker.driving_style({}, {"kwh_antrieb": 4.0, "kwh_rekuperation": 0.8}) == {"rekuperation_prozent": 20}


def _charge(t, start, typ, wallbox=None, price=None, away=None, at_home=None, n=4):
    for i in range(n + 1):
        d = r(40 + i * 10, 500, power_on=False, charge=typ, obc=6600 if typ != "dc_schnell" else 0,
              hv_power=6.5 if typ != "dc_schnell" else 40.0)
        d.update(price_home=price, price_away=away, at_home=at_home,
                 wallbox_kwh=None if wallbox is None else wallbox + i * 4.5)
        t.update(d, start + timedelta(minutes=40 * i))
    end = r(80, 500, power_on=False, charge="keine", obc=0, hv_power=0)
    end.update(price_home=price, price_away=away, at_home=at_home)
    return t.update(end, start + timedelta(minutes=40 * n + 5))


def test_costs_home_away_trip_and_month():
    t = tracker.Tracker()
    ev = _charge(t, T0, "ac_l2", wallbox=0.0, price=0.30, away=0.59, at_home=True)
    home = ev[0][1]
    assert home["kosten_art"] == "zu_hause" and home["preis_kwh"] == 0.3
    assert home["kosten_eur"] == pytest.approx(18 * 0.30, abs=0.01)  # 4 x 4.5 kWh at the wallbox
    ev = _charge(t, T0 + timedelta(days=1), "dc_schnell", away=0.59, at_home=False)
    dc = ev[0][1]
    assert dc["kosten_art"] == "unterwegs" and dc["kosten_eur"] == pytest.approx(16 / 0.93 * 0.59, abs=0.01)
    price = t.energy_price()
    assert price == pytest.approx((home["kosten_eur"] + dc["kosten_eur"]) / 32, abs=0.001)
    # a trip costs its kWh at the price of the energy in the pack
    t.update(r(80, 500), T0 + timedelta(days=2))
    t.update(r(70, 530), T0 + timedelta(days=2, minutes=30))
    trip = t.session_ended(T0 + timedelta(days=2, minutes=31))[0][1]
    assert trip["kosten_eur"] == pytest.approx(4.0 * price, abs=0.01)
    assert trip["kosten_100km"] == pytest.approx(trip["kosten_eur"] / 30 * 100, abs=0.01)
    month = t.month_costs(T0)
    assert month["laden_eur"] == pytest.approx(home["kosten_eur"] + dc["kosten_eur"], abs=0.01)
    assert month["laden_kwh"] == 32.0 and month["fahrten"] == 1 and month["km"] == 30
    assert tracker.Tracker(t.as_dict()).energy_price() == price  # persisted


def test_charge_without_live_data_has_no_cost():
    t = tracker.Tracker()
    ev = _charge(t, T0, "ac_l2")
    assert "kosten_eur" not in ev[0][1]
    assert t.energy_price() is None


def test_dc_forecast():
    assert insights.dc_forecast([], None) is None
    f = insights.dc_forecast([], 20.0)
    assert f["kw"] == 42 and f["stufe"] == "normal" and f["grundlage"].startswith("typische")
    assert insights.dc_forecast([], 40.0)["stufe"] == "gedrosselt"
    assert insights.dc_forecast([], 47.0)["stufe"] == "stark_gedrosselt"
    own = [{"temp_start": 20.0, "kw_bei_50": 33.6}] * 3  # 80 % of the typical value
    f = insights.dc_forecast(own, 20.0)
    assert f["kw"] == 34 and f["grundlage"] == "eigene Schnellladungen (3)"


def test_lifetime_forecast():
    assert insights.lifetime_forecast(89.0, 3000, None, [], None, None) is None
    hist = [{"datum": "2026-01-01", "km": 40000, "temp": 12}, {"datum": "2026-12-01", "km": 47000, "temp": 31}]
    f = insights.lifetime_forecast(89.0, 47000, None, hist, 30, 270)
    assert f["grundlage"] == "Verlust seit neu" and f["verlust_je_10000km"] == pytest.approx(2.34, abs=0.01)
    assert f["km_bei_70"] == 128000
    assert f["km_pro_jahr"] == 7600 and 2037 < f["jahr_bei_70"] < 2038
    assert f["schnellladeanteil_prozent"] == 10
    assert insights.lifetime_forecast(89.0, 47000, 1.5, hist, None, None)["grundlage"] == "eigener Trend"


async def test_hotspot_records(hass: HomeAssistant, fake_elm, monkeypatch) -> None:  # noqa: F811
    """Records over the phone hotspot (webhook automation): driving style, driver, duplicates."""
    monkeypatch.setattr("custom_components.leaf_vlinker.device_tracker.bluetooth.async_last_service_info",
                        lambda *args, **kwargs: None)
    trips = []
    hass.bus.async_listen("leaf_vlinker_fahrt", lambda e: trips.append(e.data))
    hass.states.async_set(V, "unavailable")  # Victron not heard: only the hotspot can tell "home"
    hass.states.async_set("person.fahrer", "not_home")
    await _setup(hass)
    batt = leaf.payload_from_lines(ZE1_2101, "7BB").hex().upper()

    def rec(s, t, c, km, f, soc_hex="62130480"):
        r_ = {"79B:2101": batt, "797:221304": soc_hex, "797:22114E": "62114E00",
              "743:220E01": "620E01" + km.to_bytes(3, "big").hex().upper()}
        return {"payload": json.dumps({"s": s, "t": t, "c": c, "k": "zyklus", "r": r_, "f": f,
                                       "v": [13.84, 4.2, None]}),
                "quelle": "hotspot", "fahrer": "Testfahrer", "person": "person.fahrer"}

    t0 = int(datetime.now().timestamp()) - 600
    hass.bus.async_fire("esphome.leaf_obd_record", rec(10, t0, 1, 47540, [0, 0, 0, 0, 0, 0]))
    hass.bus.async_fire("esphome.leaf_obd_record", rec(11, t0 + 60, 2, 47550, [1200, 240, 2, 1, 65.0, 28.0]))
    hass.bus.async_fire("esphome.leaf_obd_record", rec(11, t0 + 60, 2, 47550, [1200, 240, 2, 1, 65.0, 28.0]))  # repeat
    hass.bus.async_fire("esphome.leaf_obd_record", rec(12, t0 + 120, 3, 47560, [2400, 480, 2, 1, 40.0, 10.0]))
    await hass.async_block_till_done()
    st = hass.states.get("sensor.leaf_akku_status")
    assert st.attributes["quelle"] == "ESPHome-Logger über iPhone-Hotspot"
    assert st.attributes["zuletzt_live_unterwegs"] is not None
    v12 = hass.states.get("sensor.leaf_akku_12_v_batterie_logger")
    assert float(v12.state) == 13.84 and v12.attributes["strom_a"] == 4.2
    assert v12.attributes.get("ladestand_prozent") is None
    # switched off: the next record comes after a long gap (new ESP boot, counters from zero)
    hass.bus.async_fire("esphome.leaf_obd_record", rec(13, t0 + 9000, 1, 47560, [10, 0, 0, 0, 5.0, 0.0]))
    await hass.async_block_till_done()
    assert len(trips) == 1
    trip = trips[0]
    assert trip["km"] == 20 and trip["fahrer"] == "Testfahrer"
    assert trip["beschleunigungen_stark"] == 2 and trip["beschleunigungen_je_10km"] == 1.0
    assert trip["fahrstil"] == "normal" and trip["rekuperation_prozent"] == 20
    assert _st(hass, "sensor.leaf_akku_letzte_fahrt_fahrstil") == "normal"
    # the phone came home after the departure: the car counts as home
    hass.states.async_set("person.fahrer", "home")
    hass.bus.async_fire("esphome.leaf_obd_record", rec(14, int(datetime.now().timestamp()), 2, 47560, [20, 0, 0, 0, 5.0, 0.0]))
    await hass.async_block_till_done()
    hass.states.async_set(V, "unknown")  # any watched change re-evaluates the tracker
    await hass.async_block_till_done()
    home = hass.states.get("device_tracker.leaf_akku_zu_hause")
    assert home.state == "home"
    assert "ESP-Logger über Hotspot, Handy zu Hause" in home.attributes["erkannt_durch"]
    entry = hass.config_entries.async_entries("leaf_vlinker")[0]
    assert entry.runtime_data.at_home is True


def test_dtc_german_and_assessment():
    from custom_components.leaf_vlinker import dtc_de

    stored = {
        "codes": [
            {"steuergeraet": "Akku-Steuergerät (LBC)", "code": "U1000-00", "status": "08",
             "titel": "CAN comm circuit", "text": "CAN comm circuit", "aktiv": False, "bestaetigt": True},
            {"steuergeraet": "ABS/ESP", "code": "C1101-00", "status": "09",
             "titel": "Rear right wheel sensor 1", "text": "Rear right wheel sensor 1", "aktiv": True,
             "bestaetigt": True},
        ],
        "steuergeraete": {"lbc": {"name": "Akku-Steuergerät (LBC)", "antwort": True, "fehler": []}},
    }
    scan = leaf.clean_scan(stored)
    u1000, c1101 = scan["codes"]
    assert u1000["text"] == "CAN-Kommunikation gestört" and u1000["bewertung"] == "harmlos"
    assert c1101["text"] == "Raddrehzahlsensor hinten rechts" and c1101["bewertung"] == "werkstatt"
    assert dtc_de.worst(scan["codes"]) == "werkstatt"
    assert dtc_de.worst([]) is None
    # every English title has a German one
    titles = {t for unit in leaf.DTC_TITLES.values() for t in unit.values()}
    assert all(dtc_de.german_title(t) for t in titles)
    # pending only, not serious -> at most "beobachten"
    e = dtc_de.enrich({"code": "P3000-00", "aktiv": False, "vorlaeufig": True, "bestaetigt": False}, "vcm")
    assert e["bewertung"] == "beobachten"


def test_range_model():
    assert insights.range_model([], 37.0, None) is None
    m = insights.range_model([], 37.0, 0.0)
    assert m["kwh_100km"] == 20.0 and m["grundlage"] == "typischer Leaf-Verbrauch"
    assert m["nutzbar_kwh_voll"] == 31.4  # 85 % of 37 kWh
    assert insights.range_today(m, 50) == 78  # 15.7 kWh / 20 kWh per 100 km
    assert insights.range_today(m, None) is None
    # own trips: 60 km at 0 °C with 22 kWh/100 km -> typical curve scaled by 1.1
    trips = [{"km": 20, "kwh": 4.4, "temp": 0.0} for _ in range(3)]
    m = insights.range_model(trips, 37.0, 10.0)
    assert m["kwh_100km"] == 18.7 and "angepasst" in m["grundlage"]


async def test_range_today_from_forecast(hass: HomeAssistant, auto_enable_custom_integrations):  # noqa: F811
    from homeassistant.core import SupportsResponse

    async def forecasts(call):
        return {"weather.forecast_zuhause": {"forecast": [
            {"datetime": datetime.now().isoformat(), "temperature": 4.0, "templow": -2.0, "condition": "cloudy"},
        ]}}

    hass.services.async_register("weather", "get_forecasts", forecasts, supports_response=SupportsResponse.ONLY)
    hass.states.async_set("weather.forecast_zuhause", "cloudy")
    entry = await _setup(hass)
    coord = entry.runtime_data
    coord.data = {**coord.data, "capacity_kwh": 37.0, "soc_dash": 50.0}
    await coord._refresh_weather()
    await hass.async_block_till_done()
    st = hass.states.get("sensor.leaf_akku_reichweite_heute_wetter")
    assert st.attributes["temperatur"] == 1.0 and st.attributes["tief"] == -2.0
    assert int(st.state) == insights.range_today(insights.range_model([], 37.0, 1.0), 50.0)


async def test_esp_records_are_confirmed(hass: HomeAssistant, fake_elm) -> None:  # noqa: F811
    """Every record that came over the API is confirmed, also repeats and unreadable ones."""
    await _setup(hass)
    calls = []

    async def ack(call):
        calls.append(call.data["seq"])
        if call.data["seq"] == 3:
            raise RuntimeError("connection gone")

    hass.services.async_register("esphome", "leaf_obd_record_ack", ack)

    def fire(payload, action="leaf_obd_record_ack"):
        hass.bus.async_fire("esphome.leaf_obd_record", {"payload": payload, "ack": action} if action
                            else {"payload": payload})

    t0 = int(datetime.now().timestamp())
    one = json.dumps({"s": 65537, "t": t0, "c": 1, "k": "zyklus", "r": {}})
    fire(one)
    fire(one)  # the confirmation got lost: the logger sends it again
    fire('{"s": 2, "t"')  # cut off
    fire(json.dumps({"s": 3, "t": t0, "c": 2, "k": "zyklus", "r": {}}))  # confirming fails: no error
    fire(json.dumps({"s": 4, "t": t0, "c": 3, "k": "zyklus", "r": {}}), action=None)  # hotspot: HTTP confirms
    fire(json.dumps({"s": 5, "t": t0, "c": 4, "k": "zyklus", "r": {}}), action="homeassistant_restart")
    await hass.async_block_till_done()
    assert calls == [65537, 65537, 0, 3]


async def test_logger_without_vlinker_shows_no_error(hass: HomeAssistant, fake_elm) -> None:  # noqa: F811
    """The vLinker is unplugged, the logger delivers: no connection attempts, no error."""
    hass.states.async_set(V, "12.4")
    await _setup(hass)
    with patch(
        "custom_components.leaf_vlinker.coordinator.bluetooth.async_ble_device_from_address", return_value=None
    ) as lookup:
        hass.states.async_set(V, "14.4")  # car on, no record yet: one attempt fails
        for _ in range(5):
            await hass.async_block_till_done()
        assert _st(hass, "sensor.leaf_akku_status") == "fehler"
        rec = {"s": 9, "t": int(datetime.now().timestamp()), "c": 1, "k": "zyklus", "r": {}}
        hass.bus.async_fire("esphome.leaf_obd_record", {"payload": json.dumps(rec)})
        await hass.async_block_till_done()
        assert _st(hass, "sensor.leaf_akku_status") == "aktiv"
        for volt in ("14.3", "13.1", "14.5"):  # the retry timer is gone
            hass.states.async_set(V, volt)
            async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=130))
            await hass.async_block_till_done()
        assert _st(hass, "sensor.leaf_akku_status") == "aktiv"
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=310))  # no more records
        await hass.async_block_till_done()
        assert _st(hass, "sensor.leaf_akku_status") == "schlaeft"
        assert lookup.called and fake_elm.instances == []
    hass.states.async_set(V, "14.4")  # the vLinker is back: it is read again
    for _ in range(5):
        await hass.async_block_till_done()
    assert len(fake_elm.instances) == 1


def test_placeholders_are_not_shown_as_values():
    """Seen on the real car: 0x3FFF rpm with the inverter off, a counter instead of the raw SOH."""
    assert leaf.decode_motor_rpm(bytes.fromhex("3FFF")) == {"motor_rpm": None}
    assert leaf.decode_motor_rpm(bytes.fromhex("0185")) == {"motor_rpm": 389}
    assert leaf.decode_motor_rpm(bytes.fromhex("FF9C")) == {"motor_rpm": -100}
    d = leaf.decode_soh(bytes.fromhex("232822CC0C0090"))
    assert d["soh"] == 89.08 and "soh_raw" not in d


async def test_webhook_automation_hands_over_records(hass: HomeAssistant, fake_elm) -> None:  # noqa: F811
    """The hotspot automation renders the record with a template, which may turn it into an object again."""
    from homeassistant.helpers.template import Template

    await _setup(hass)
    batt = leaf.payload_from_lines(ZE1_2101, "7BB").hex().upper()
    t0 = int(datetime.now().timestamp())

    def rec(s, km):
        return {"s": s, "t": t0 + s, "c": s, "k": "zyklus", "f": [10, 0, 0, 0, 5.0, 0.0],
                "r": {"79B:2101": batt, "797:221304": "62130480",
                      "743:220E01": "620E01" + km.to_bytes(3, "big").hex().upper()}}

    for s, km, tpl, kind in ((1, 47600, "{{ d | to_json }}", dict),
                             (2, 47610, "{{ dict(d, hs=true) | to_json }}", str)):
        payload = Template(tpl, hass).async_render({"d": rec(s, km)})
        assert isinstance(payload, kind)
        hass.bus.async_fire("esphome.leaf_obd_record", {"payload": payload, "quelle": "hotspot"})
        await hass.async_block_till_done()
        assert int(_st(hass, "sensor.leaf_akku_kilometerstand")) == km


async def test_hotspot_gap_does_not_split_a_trip(hass: HomeAssistant, fake_elm) -> None:  # noqa: F811
    """No record for 5 min closes the trip, but records delivered later continue and replace it."""
    trips = []
    hass.bus.async_listen("leaf_vlinker_fahrt", lambda e: trips.append(dict(e.data)))
    entry = await _setup(hass)
    entry.runtime_data.tracker.costs["preis_zuhause"] = 0.30
    lines = leaf.payload_from_lines(ZE1_2101, "7BB")
    at = lines.index(b"\x61\x01") + 2 + 31  # SOC in the reply to 21 01
    t0 = int(datetime.now().timestamp()) - 3600

    async def rec(minute, km, cycle=None):
        c = cycle or minute + 1
        batt = lines[:at] + round((80 - (km - 100) * 0.6) * 10000).to_bytes(3, "big") + lines[at + 3:]
        r = {"79B:2101": batt.hex().upper(), "797:221304": "62130480", "797:22114E": "62114E00",
             "743:220E01": "620E01" + km.to_bytes(3, "big").hex().upper()}
        hass.bus.async_fire("esphome.leaf_obd_record", {"quelle": "hotspot", "payload": json.dumps(
            {"s": 1000 + minute, "t": t0 + minute * 60, "c": c, "k": "zyklus", "r": r})})
        await hass.async_block_till_done()

    async def silence():
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=301))
        await hass.async_block_till_done()

    for m, km in ((0, 100), (1, 101), (2, 102)):
        await rec(m, km)
    await silence()  # hotspot gone, the car is still driving
    assert [t["km"] for t in trips] == [2] and "ersetzt" not in trips[0]
    assert _st(hass, "binary_sensor.leaf_akku_fahrt_lauft") == "off"
    assert _st(hass, "sensor.leaf_akku_letzte_fahrt_strecke") == "2"

    for m, km in ((3, 103), (4, 105), (5, 107)):
        await rec(m, km)
    assert _st(hass, "binary_sensor.leaf_akku_fahrt_lauft") == "on"
    await silence()  # a second gap
    assert trips[1]["km"] == 7 and trips[1]["start"] == trips[0]["start"]
    assert trips[1]["ersetzt"] == trips[0]["ende"]

    await rec(6, 110)
    await rec(20, 110, cycle=1)  # 14 min later: the car was switched off in between
    assert [t["km"] for t in trips] == [2, 7, 10]
    assert trips[2]["ersetzt"] == trips[1]["ende"]

    await rec(21, 115, cycle=2)
    await silence()
    await rec(40, 115, cycle=1)  # gap longer than a session: nothing is continued
    await rec(41, 119, cycle=2)
    await silence()
    assert [t["km"] for t in trips] == [2, 7, 10, 5, 4]
    assert "ersetzt" not in trips[3] and "ersetzt" not in trips[4]
    # the parts that were replaced are not counted twice
    tr = entry.runtime_data.tracker
    month = tr.month_costs(dt_util.as_local(dt_util.utc_from_timestamp(t0)))
    assert month["km"] == 19 and month["fahrten"] == 3
    assert [x["km"] for x in tr.samples if x["quelle"] == "fahrt"] == [10, 5, 4]
    assert [x["km"] for x in entry.runtime_data.trip_stats] == [10, 5, 4]
    assert trips[2]["kwh_100km"] == pytest.approx(trips[0]["kwh_100km"], abs=1)
