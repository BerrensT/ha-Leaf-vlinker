from datetime import datetime, timedelta

from custom_components.leaf_vlinker import insights, tracker

T0 = datetime(2026, 11, 1, 7, 0)


def drive(mon, day, p, temp=10.0, n=5):
    t = T0 + timedelta(days=day)
    for i in range(n):
        mon.add_reading({f"tyre_{w}": p[j] for j, w in enumerate(insights.WHEELS)}, temp, t + timedelta(minutes=i))
    return mon.finish()


def test_normalize_bar():
    assert insights.normalize_bar(2.5, 20) == 2.5
    # colder air -> lower gauge pressure, normalised it is higher
    assert insights.normalize_bar(2.3, 0) > 2.3
    assert insights.normalize_bar(2.5, None) == 2.5


def test_tyres_need_samples_and_split_trips():
    mon = insights.TyreMonitor()
    assert drive(mon, 0, (2.5, 2.5, 2.5, 2.5), n=2) is None  # too few readings
    trip = drive(mon, 1, (2.5, 2.5, 2.4, 2.5), temp=20.0)
    assert trip["rl"] == 2.4 and trip["temp"] == 20.0 and trip["rl_roh"] == 2.4
    cold = drive(mon, 2, (2.5, 2.5, 2.4, 2.5), temp=0.0)
    assert cold["rl"] > 2.55 and cold["rl_roh"] == 2.4
    # readings more than 20 min apart start a new trip on their own
    mon.add_reading({"tyre_fl": 2.5}, 10, T0)
    mon.add_reading({"tyre_fl": 2.5}, 10, T0 + timedelta(hours=2))
    assert mon.acc["n"]["fl"] == 1


def test_slow_leak_detected_once():
    mon = insights.TyreMonitor()
    for day in range(0, 30, 3):
        drive(mon, day, (2.5, 2.5, 2.5, 2.5), temp=5 + day % 7)  # weather changes all four
    out, ev = mon.analyze(T0 + timedelta(days=30))
    assert out["warnung"] is False and ev == []
    for i, day in enumerate(range(30, 45, 3)):
        drive(mon, day, (2.5, 2.5 - 0.06 * (i + 1), 2.5, 2.5), temp=8)
    out, ev = mon.analyze(T0 + timedelta(days=45))
    assert out["warnung"] is True
    assert [e["rad"] for e in ev] == ["vorne rechts"]
    assert any("vorne rechts" in b for b in out["befund"])
    # same warning again -> no new event
    drive(mon, 46, (2.5, 2.15, 2.5, 2.5), temp=8)
    out, ev = mon.analyze(T0 + timedelta(days=46))
    assert out["warnung"] is True and ev == []
    # state round trip
    assert insights.TyreMonitor(mon.as_dict()).warned == ["fr"]


def test_tyres_too_few_trips():
    mon = insights.TyreMonitor()
    drive(mon, 0, (2.5, 2.5, 2.5, 2.5))
    out, ev = mon.analyze(T0)
    assert out["warnung"] is None and "hinweis" in out and ev == []


def trip(km, kwh, temp, minutes=30, klima=None):
    return insights.trip_record({"km": km, "kwh": kwh, "dauer_min": minutes, "temp_aussen": temp,
                                 "kwh_klima": klima, "ende": "2026-12-01T08:00:00"})


def test_trip_record_filters():
    assert trip(1, 0.3, 5) is None  # too short
    assert trip(10, 0.2, 5) is None  # implausible 2 kWh/100 km
    rec = trip(20, 3.0, 5, minutes=30, klima=0.5)
    assert rec["v"] == 40.0 and rec["temp"] == 5 and rec["klima"] == 0.5


def test_consumption_stats_and_winter_range():
    trips = [trip(20, 4.0, -2, klima=1.0), trip(20, 3.6, 2, klima=0.8), trip(30, 4.2, 12), trip(25, 3.25, 18),
             trip(40, 5.6, 22, minutes=25)]
    st = insights.consumption_stats(trips, 38.0)
    assert st["kwh_100km"] == round(20.65 / 135 * 100, 1)
    temps = {r["bereich"]: r["kwh_100km"] for r in st["nach_temperatur"]}
    assert temps["unter 0 °C"] == 20.0 and temps["0 bis 5 °C"] == 18.0
    speeds = {r["bereich"] for r in st["nach_geschwindigkeit"]}
    assert "über 90 km/h" in speeds
    w = st["winter"]
    assert w["km"] == 40 and w["kwh_100km"] == 19.0
    assert w["reichweite_km"] == round(38.0 * 0.85 / 19.0 * 100)


def test_winter_range_from_regression():
    trips = [trip(30, 30 * (20 - 0.3 * t) / 100, t) for t in (6, 9, 12, 15, 18, 21)]
    st = insights.consumption_stats(trips, 38.0)
    assert st["winter"]["kwh_100km"] == 20.0
    assert st["winter"]["mehrverbrauch_je_grad_kaelter"] == 0.3
    assert "hochgerechnet" in st["winter"]["grundlage"]


def test_dc_summary():
    curve = [[0, 20, 40.0, 20], [5, 30, 45.5, 22], [10, 41, 44.0, 25], [15, 50, 38.0, 28], [25, 70, 22.0, 31], [30, 78, 15.0, 31]]
    ch = {"start": "2026-12-01T10:00:00", "dauer_min": 30, "soc_start": 20, "soc_ende": 78, "kwh_akku": 22.0,
          "max_kw": 45.5, "max_temp": 31}
    s = insights.dc_summary(ch, curve)
    assert s["kw_bei_30"] == 45.5 and s["kw_bei_50"] == 38.0 and s["kw_bei_70"] == 22.0
    assert s["mittel_kw"] == 44.0 and s["temp_anstieg"] == 11 and s["temp_start"] == 20


def test_load_capture_finds_weak_cell():
    now = T0
    rest = {"zeit": (now - timedelta(minutes=10)).isoformat(), "strom_a": -2.0, "zellen": [3900] * 96}
    cells = [3850] * 96
    cells[41] = 3820  # cell 42 drops 30 mV more at 150 A -> 0.2 mΩ extra
    cap = insights.load_capture(rest, cells, -152.0, 340.0, now)
    assert cap["schwaechste_zelle"] == 42 and cap["spreizung_mv"] == 30
    assert cap["stromsprung_a"] == 150.0
    assert cap["extra_mohm"][41] == 0.2 and cap["extra_mohm"][0] == 0.0
    stats = None
    for _ in range(insights.LOAD_MIN_CAPTURES - 1):
        stats = insights.update_load_stats(stats, cap)
    assert insights.weak_cells_under_load(stats) == []  # not enough captures yet
    cells[41] = 3790  # 0.4 mΩ
    cap = insights.load_capture(rest, cells, -152.0, 340.0, now)
    for _ in range(10):
        stats = insights.update_load_stats(stats, cap)
    weak = insights.weak_cells_under_load(stats)
    assert [w["zelle"] for w in weak] == [42]
    assert "extra_mohm" not in stats["letzte"]


def test_load_capture_without_usable_rest():
    cells = [3850] * 96
    assert "extra_mohm" not in insights.load_capture(None, cells, -150, 340, T0)
    old = {"zeit": (T0 - timedelta(hours=6)).isoformat(), "strom_a": 0.0, "zellen": [3900] * 96}
    assert "extra_mohm" not in insights.load_capture(old, cells, -150, 340, T0)
    small = {"zeit": T0.isoformat(), "strom_a": 0.0, "zellen": [3900] * 96}
    assert "extra_mohm" not in insights.load_capture(small, cells, -40, 340, T0)
    assert insights.load_capture(small, [None] * 96, -150, 340, T0) is None


def test_trip_has_outside_temperature():
    t = tracker.Tracker()
    base = {"charge_mode": "keine", "obc_power": 0, "hv_power": -8.0, "power_on": True}
    t.update({**base, "soc": 80, "energy_kwh": 32.0, "odometer": 1000, "ambient_temp": 2.0}, T0)
    t.update({**base, "soc": 77, "energy_kwh": 30.8, "odometer": 1008, "ambient_temp": 4.0}, T0 + timedelta(minutes=1))
    t.update({**base, "soc": 74, "energy_kwh": 29.6, "odometer": 1016}, T0 + timedelta(minutes=2))
    ev = t.session_ended(T0 + timedelta(minutes=3))
    assert ev[0][1]["temp_aussen"] == 3.0
