"""Route planner: model, optimizer, planner and the trip monitor in Home Assistant."""

from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.leaf_vlinker.const import DOMAIN
from custom_components.leaf_vlinker.route_api import encode_polyline, parse_ocm, parse_osm, parse_power
from custom_components.leaf_vlinker.route_geo import cumulative, haversine, project, simplify_to
from custom_components.leaf_vlinker.route_model import LEAF, MG4, charge_session, segment_energy
from custom_components.leaf_vlinker.route_planner import Place, PlanError, PlanRequest, plan_trip

from .route_fake import FakeApi


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


# ---------- pure parts ----------
def test_consumption_is_plausible():
    # Leaf 100 km/h, mild, flat: ~15-17 kWh/100 km; 130 km/h much more; cold costs extra
    e100 = segment_energy(LEAF, 100, 100, temp_c=20)
    assert 14 < e100 < 18
    assert segment_energy(LEAF, 100, 130, temp_c=20) > e100 * 1.3
    assert segment_energy(LEAF, 100, 100, temp_c=-5) > e100 * 1.2
    # downhill regenerates
    assert segment_energy(MG4, 5, 80, dh_m=-400, temp_c=20) < 0
    # headwind costs, tailwind saves
    assert segment_energy(MG4, 100, 120, headwind_ms=5) > segment_energy(MG4, 100, 120) > segment_energy(MG4, 100, 120, headwind_ms=-5)


def test_leaf_rapidgate_slows_second_charge():
    cool = charge_session(LEAF, 10, 80, 36, 15, 50)
    hot = charge_session(LEAF, 10, 80, 36, 40, 50)
    assert 30 < cool.minutes < 50
    assert hot.minutes > cool.minutes * 1.2
    assert hot.limited_by_temp
    assert cool.temp_end > 15  # charging warms the pack


def test_mg4_charges_faster_than_leaf():
    assert charge_session(MG4, 10, 80, 61.7, 25, 150).minutes < 35
    # a 50 kW CHAdeMO limits the MG4 too
    assert charge_session(MG4, 10, 80, 61.7, 25, 50).minutes > 45


def test_geo_helpers():
    line = [(50.0, 8.0), (50.5, 8.0), (51.0, 8.0)]
    cum = cumulative(line)
    assert 110 < cum[-1] < 112
    s, off, _ = project(line, cum, (50.25, 8.01))
    assert 27 < s < 29 and off < 1
    assert simplify_to([(50 + i / 1000, 8.0) for i in range(500)], 10)[:1] == [0]
    assert encode_polyline([(38.5, -120.2), (40.7, -120.95), (43.252, -126.453)]) == "_p~iF~ps|U_ulLnnqC_mqNvxq`@"
    assert round(haversine((50, 8), (50, 9))) == 71


def test_parse_chargers():
    assert parse_power("50 kW") == 50
    assert parse_power("150000 W") == 150
    assert parse_power("2x50 kW;22 kW") == 50
    assert parse_power(None) is None
    osm = parse_osm({"type": "node", "id": 1, "lat": 50.1, "lon": 8.1, "tags": {"socket:chademo": "1", "socket:chademo:output": "50 kW", "operator": "EnBW"}}, "chademo")
    assert osm["power_kw"] == 50 and osm["operator"] == "EnBW" and osm["id"] == "osm:n1"
    assert parse_osm({"type": "node", "id": 2, "lat": 50, "lon": 8, "tags": {"socket:chademo": "no"}}, "chademo") is None
    assert parse_osm({"type": "node", "id": 3, "lat": 50, "lon": 8, "tags": {"socket:type2_combo": "2", "access": "private"}}, "ccs") is None
    ocm = parse_ocm({"ID": 7, "AddressInfo": {"Title": "Rastplatz", "Latitude": 50, "Longitude": 8}, "Connections": [{"ConnectionTypeID": 33, "PowerKW": 150, "Quantity": 4}], "OperatorInfo": {"Title": "Ionity"}}, "ccs")
    assert ocm["power_kw"] == 150 and ocm["count"] == 4 and ocm["ocm_id"] == 7
    assert parse_ocm({"ID": 8, "AddressInfo": {"Latitude": 50, "Longitude": 8}, "Connections": [{"ConnectionTypeID": 2}]}, "ccs") is None


def _req(vehicle, km, soc, cap, **kw):
    return PlanRequest(
        vehicle=vehicle, start=Place((50.0, 8.0), "Zuhause"), destination=Place((50 + km / 111, 8.0), "Ziel"),
        soc_start=soc, capacity_kwh=cap, cruise_kmh=vehicle.default_cruise_kmh, batt_temp=10, **kw,
    )


async def test_plan_leaf_long_trip_with_stops():
    api = FakeApi(every_km=40, power=50)
    plan, state = await plan_trip(api, _req(LEAF, 350, 90, 35))
    assert len(plan["stopps"]) >= 2
    assert plan["soc_ziel"] >= 14.5
    for st in plan["stopps"]:
        assert st["soc_ankunft"] >= 9.5
        assert st["soc_abfahrt"] <= 90.5
        assert st["apple_maps"].startswith("https://maps.apple.com/?daddr=")
    assert plan["stecker"] == "CHAdeMO"
    assert len(state.stops_s) == len(plan["stopps"])
    assert plan["laden_vor_abfahrt"]["direkt_moeglich"] is False
    # final route goes through the chargers
    assert api.calls.count(("chargers", api.calls[1][1])) == 1


async def test_charger_behind_a_loop_is_replaced():
    api = FakeApi(every_km=40, power=50)
    first, _ = await plan_trip(api, _req(LEAF, 350, 90, 35))
    bad = first["stopps"][0]
    api2 = FakeApi(every_km=40, power=50)
    api2.loop_at = [(bad["lat"], bad["lon"])]
    api2.loop_km = 25.0
    second, _ = await plan_trip(api2, _req(LEAF, 350, 90, 35))
    assert bad["id"] not in [s["id"] for s in second["stopps"]]
    assert all(s["soc_ankunft"] >= 9.5 for s in second["stopps"])


async def test_plan_short_trip_needs_no_stop():
    plan, _ = await plan_trip(FakeApi(), _req(MG4, 100, 80, 61.7))
    assert plan["stopps"] == []
    assert plan["soc_ziel"] > 40
    assert plan["laden_vor_abfahrt"]["direkt_moeglich"] is True


async def test_plan_impossible_gap_explains():
    with pytest.raises(PlanError, match="keinen CHAdeMO"):
        await plan_trip(FakeApi(every_km=200), _req(LEAF, 400, 60, 35))


async def test_plan_weather_missing_is_a_warning():
    plan, _ = await plan_trip(FakeApi(fail_weather=True), _req(MG4, 120, 80, 61.7))
    assert any("Wetterprognose" in w for w in plan["warnungen"])


async def test_fewer_stops_with_penalty():
    fast, _ = await plan_trip(FakeApi(every_km=30, power=150), _req(MG4, 700, 80, 61.7))
    few, _ = await plan_trip(FakeApi(every_km=30, power=150), _req(MG4, 700, 80, 61.7, stop_penalty_min=30))
    assert len(few["stopps"]) <= len(fast["stopps"])


# ---------- in Home Assistant ----------
async def _setup(hass: HomeAssistant, api: FakeApi):
    hass.config.latitude, hass.config.longitude = 50.0, 8.0
    hass.states.async_set("sensor.lsjwh4098pn196435_soc", "80", {"unit_of_measurement": "%"})
    hass.states.async_set("device_tracker.lsjwh4098pn196435_vehicle_position", "home", {"latitude": 50.0, "longitude": 8.0})
    hass.states.async_set("binary_sensor.lsjwh4098pn196435_battery_charging", "off")
    entry = MockConfigEntry(domain=DOMAIN, data={"kind": "routenplaner"}, options={"notify_service": "notify.test_phone"}, unique_id="routenplaner")
    entry.add_to_hass(hass)
    calls = []

    async def notify(call):
        calls.append(call.data)

    hass.services.async_register("notify", "test_phone", notify)
    with patch("custom_components.leaf_vlinker.route_manager.RouteManager.api", new=api):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry, calls


async def test_service_plans_and_monitors_trip(hass: HomeAssistant):
    api = FakeApi(every_km=40, power=150)
    with patch("custom_components.leaf_vlinker.route_manager.RouteManager.api", new=api):
        entry, calls = await _setup(hass, api)
        resp = await hass.services.async_call(DOMAIN, "route_plan", {"vehicle": "mg4", "destination": "50.0,8.0".replace("50.0", str(50 + 500 / 111))}, blocking=True, return_response=True)
        assert resp["stopps"]
        st = hass.states.get("sensor.routenplaner_status")
        assert st.state == "geplant"
        assert st.attributes["plan"]["geometrie"]
        assert hass.states.get("sensor.routenplaner_charging_stops").state == str(len(resp["stopps"]))

        await hass.services.async_call(DOMAIN, "route_start", {}, blocking=True)
        await hass.async_block_till_done()
        assert hass.states.get("sensor.routenplaner_status").state == "unterwegs"
        assert any(c.get("title") == "Routenplaner: Fahrt gestartet" for c in calls)

        m = entry.runtime_data
        first = m.plan["stopps"][0]
        # drive 60 km, consuming much more than planned → replan with a warning push
        lat = 50 + 60 / 111
        hass.states.async_set("device_tracker.lsjwh4098pn196435_vehicle_position", "not_home", {"latitude": lat, "longitude": 8.0})
        hass.states.async_set("sensor.lsjwh4098pn196435_soc", "45")
        await m._update()
        await hass.async_block_till_done()
        assert m.trip["mult"] > 1.2  # replan folded the measured consumption into the plan
        assert any(c.get("title") == "Routenplaner: neue Ladeplanung" for c in calls)
        assert m.trip["replans"] == 1
        assert m.plan["start"]["name"] == "Aktueller Standort"

        # at the (new) first charger, charging until enough → "genug geladen"
        stp = m.plan["stopps"][0]
        m.trip["last_replan"] = dt_util.utcnow().timestamp()
        hass.states.async_set("device_tracker.lsjwh4098pn196435_vehicle_position", "not_home", {"latitude": stp["lat"], "longitude": stp["lon"]})
        hass.states.async_set("binary_sensor.lsjwh4098pn196435_battery_charging", "on")
        hass.states.async_set("sensor.lsjwh4098pn196435_soc", "95")
        await m._update()
        assert hass.states.get("sensor.routenplaner_status").state == "laedt"
        assert any(c.get("title") == "Routenplaner: genug geladen" for c in calls)
        assert first is not None

        # arrival
        m.trip["started"] = (dt_util.utcnow() - timedelta(hours=3)).isoformat()
        hass.states.async_set("device_tracker.lsjwh4098pn196435_vehicle_position", "not_home", {"latitude": m.plan["ziel"]["lat"], "longitude": 8.0})
        hass.states.async_set("sensor.lsjwh4098pn196435_soc", "30")
        await m._update()
        await hass.async_block_till_done()
        assert hass.states.get("sensor.routenplaner_status").state == "angekommen"
        assert m.factors["mg4"] != 1.0  # learned from the trip
        assert any(c.get("message") == "clear_notification" for c in calls)


async def test_plan_error_is_shown(hass: HomeAssistant):
    api = FakeApi(every_km=300)
    with patch("custom_components.leaf_vlinker.route_manager.RouteManager.api", new=api):
        await _setup(hass, api)
        hass.states.async_set("sensor.lsjwh4098pn196435_soc", "30")
        from homeassistant.exceptions import HomeAssistantError

        with pytest.raises(HomeAssistantError):
            await hass.services.async_call(DOMAIN, "route_plan", {"vehicle": "mg4", "destination": f"{50 + 600 / 111},8.0"}, blocking=True)
        st = hass.states.get("sensor.routenplaner_status")
        assert st.state == "fehler"
        assert "Nicht machbar" in st.attributes["fehler"]


async def test_home_charge_sets_evcc_plan(hass: HomeAssistant):
    api = FakeApi(every_km=40, power=150)
    with patch("custom_components.leaf_vlinker.route_manager.RouteManager.api", new=api):
        await _setup(hass, api)
        evcc = AsyncMock()
        hass.services.async_register("evcc_intg", "set_vehicle_plan", evcc)
        dep = (dt_util.now() + timedelta(hours=10)).isoformat()
        await hass.services.async_call(DOMAIN, "route_plan", {"vehicle": "mg4", "destination": f"{50 + 300 / 111},8.0", "departure": dep, "start_soc": 40}, blocking=True)
        resp = await hass.services.async_call(DOMAIN, "route_home_charge", {}, blocking=True, return_response=True)
        assert resp["fahrzeug"] == "db:8"
        assert 40 < resp["soc"] <= 100
        evcc.assert_awaited()


async def test_resume_after_restart(hass: HomeAssistant, hass_storage):
    api = FakeApi(every_km=40, power=150)
    with patch("custom_components.leaf_vlinker.route_manager.RouteManager.api", new=api):
        entry, _ = await _setup(hass, api)
        await hass.services.async_call(DOMAIN, "route_plan", {"vehicle": "mg4", "destination": f"{50 + 300 / 111},8.0"}, blocking=True)
        await hass.services.async_call(DOMAIN, "route_start", {}, blocking=True)
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert hass.states.get("sensor.routenplaner_status").state == "unterwegs"
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=40))
        await hass.async_block_till_done()
        await hass.services.async_call(DOMAIN, "route_stop", {}, blocking=True)
        assert hass.states.get("sensor.routenplaner_status").state == "geplant"


def test_ocpdb_parsing_and_status():
    from custom_components.leaf_vlinker.route_api import ocpdb_status, parse_ocpdb, resample_line

    loc = {
        "id": "42", "name": "Rastanlage Montabaur", "city": "Montabaur", "operator": {"name": "EnBW"},
        "coordinates": {"latitude": 50.43, "longitude": 7.83}, "opening_times": {"twentyfourseven": True},
        "evses": [
            {"status": "AVAILABLE", "connectors": [{"standard": "CHADEMO", "max_electric_power": 50000}, {"standard": "IEC_62196_T2_COMBO", "max_electric_power": 150000}]},
            {"status": "CHARGING", "connectors": [{"standard": "IEC_62196_T2_COMBO", "max_electric_power": 300000}]},
            {"status": "AVAILABLE", "connectors": [{"standard": "IEC_62196_T2", "max_electric_power": 22000}]},
        ],
    }
    leaf = parse_ocpdb(loc, "chademo")
    assert leaf["power_kw"] == 50 and leaf["count"] == 1 and leaf["id"] == "ocpdb:42" and leaf["opening_hours"] == "24/7"
    mg = parse_ocpdb(loc, "ccs")
    assert mg["power_kw"] == 300 and mg["count"] == 2
    assert mg["live"] == {"gesamt": 2, "frei": 1, "belegt": 1, "defekt": 0, "live": True}
    assert "(EnBW)" in mg["name"]
    # AC only → not a fast charger for either car
    assert parse_ocpdb({"id": 1, "coordinates": {"latitude": 50, "longitude": 8}, "evses": [{"connectors": [{"standard": "IEC_62196_T2"}]}]}, "ccs") is None
    # all plugs broken → skipped
    broken = {"id": 2, "coordinates": {"latitude": 50, "longitude": 8}, "evses": [{"status": "OUTOFORDER", "connectors": [{"standard": "CHADEMO"}]}]}
    assert parse_ocpdb(broken, "chademo") is None
    assert ocpdb_status(broken, "chademo")["defekt"] == 1
    pts = resample_line([(50.0, 8.0), (51.0, 8.0)], 6.0)
    assert 19 <= len(pts) <= 21


async def test_charger_db_lookup_without_live_query() -> None:
    """The local charger list answers the corridor search; Overpass is not asked."""
    from custom_components.leaf_vlinker.route_api import RouteApi
    from custom_components.leaf_vlinker.route_chargerdb import ChargerDB

    els = [
        {"type": "node", "id": 1, "lat": 50.30, "lon": 8.00, "tags": {"amenity": "charging_station", "socket:chademo": "1", "socket:chademo:output": "50 kW", "socket:type2_combo": "2", "name": "Beide"}},
        {"type": "node", "id": 2, "lat": 50.60, "lon": 8.02, "tags": {"amenity": "charging_station", "socket:type2_combo": "4", "socket:type2_combo:output": "300 kW"}},
        {"type": "way", "id": 3, "center": {"lat": 50.45, "lon": 8.50}, "tags": {"amenity": "charging_station", "socket:chademo": "1"}},
        {"type": "node", "id": 4, "lat": 50.5, "lon": 8.0, "tags": {"amenity": "charging_station", "socket:chademo": "1", "access": "private"}},
    ]
    db = ChargerDB()
    assert db.set_country("DE", els) == 3
    db2 = ChargerDB()
    db2.load(db.dump())
    line = [(50.0, 8.0), (51.0, 8.0)]
    assert db2.covers([(50.3, 8.0), (50.6, 8.02)])
    assert not db2.covers(line)  # 50.0 lies outside the box of the test data
    ch = db2.near_line(line, 3.0, "chademo")
    cc = db2.near_line(line, 3.0, "ccs")
    assert [c["name"] for c in ch] == ["Beide"] and ch[0]["power_kw"] == 50
    assert sorted(c["id"] for c in cc) == ["osm:n1", "osm:n2"]

    class NoLive(RouteApi):
        async def chargers_osm(self, *a, **k):
            raise AssertionError("live query not expected")

        async def chargers_ocpdb(self, *a, **k):
            return []

    api = NoLive(None, None, db2)
    found, warns = await api.chargers([(50.3, 8.0), (50.6, 8.02)], 3.0, "ccs")
    assert len(found) == 2 and not warns
