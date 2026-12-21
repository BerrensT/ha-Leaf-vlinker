from datetime import datetime, timedelta

from custom_components.leaf_vlinker import leaf, tracker

from .test_leaf import frames_for

T0 = datetime(2026, 12, 21, 7, 0)


def r(soc, km, power_on=True, charge="keine", obc=0, hv_power=-5.0, temp=12):
    return {"soc": soc, "energy_kwh": round(40 * soc / 100, 2), "odometer": km, "power_on": power_on,
            "charge_mode": charge, "obc_power": obc, "hv_power": hv_power, "temp_max": temp}


def test_trip():
    t = tracker.Tracker()
    assert t.update(r(80, 47540), T0) == []
    t.update(r(75, 47555), T0 + timedelta(minutes=15))
    t.update(r(70, 47570), T0 + timedelta(minutes=30))
    ev = t.session_ended(T0 + timedelta(minutes=31))
    assert ev[0][0] == "fahrt"
    d = ev[0][1]
    assert d["km"] == 30 and d["kwh"] == 4.0 and d["kwh_100km"] == 13.3
    assert t.trip is None
    # persisted state round trip
    t2 = tracker.Tracker(t.as_dict())
    assert t2.last_trip["km"] == 30


def test_short_on_is_no_trip():
    t = tracker.Tracker()
    t.update(r(80, 47540), T0)
    t.update(r(80, 47540), T0 + timedelta(minutes=2))
    assert t.session_ended(T0 + timedelta(minutes=3)) == []


def test_charge_after_trip():
    t = tracker.Tracker()
    t.update(r(60, 100), T0)
    t.update(r(55, 120), T0 + timedelta(minutes=20))
    ev = t.update(r(55, 120, power_on=False, charge="ac_l2", obc=6600, hv_power=6.2), T0 + timedelta(minutes=30))
    assert ev and ev[0][0] == "fahrt"
    for i in range(1, 6):
        t.update(r(55 + i * 5, 120, power_on=False, charge="ac_l2", obc=6600, hv_power=6.2, temp=15 + i), T0 + timedelta(minutes=30 + i * 30))
    ev = t.update(r(80, 120, power_on=False, charge="keine", obc=0, hv_power=0), T0 + timedelta(hours=4))
    assert ev[0][0] == "ladung"
    d = ev[0][1]
    assert d["kwh_akku"] == 10.0 and d["typ"] == "ac_l2" and d["max_kw"] == 6.6 and d["max_temp"] == 20
    assert len(t.last_charge["kurve"]) == 6


def test_cell_stats():
    stats = None
    for _ in range(12):
        cells = [3950] * 96
        cells[7] = 3925
        stats = tracker.update_cell_stats(stats, cells)
    sus = tracker.suspicious_cells(stats)
    assert sus[0]["zelle"] == 8 and sus[0]["anteil_schwaechste"] == 100
    assert tracker.suspicious_cells(tracker.update_cell_stats(None, [3950] * 96)) == []


def test_odo_tyres_ambient():
    assert leaf.decode_reply(leaf.REQ_ODO, frames_for(b"\x62\x0e\x01\x00\xb9\xb4", "763")) == {"odometer": 47540}
    assert leaf.decode_reply(leaf.REQ_TYRES[0], frames_for(b"\x62\x0e\x26\x8c", "763")) == {"tyre_fl": 2.41}
    assert leaf.decode_reply(leaf.REQ_AMBIENT, frames_for(b"\x62\x11\x5d\x64", "79A")) == {"ambient_temp": 10.0}


def test_parked_with_car_on_is_no_trip() -> None:
    from datetime import datetime, timedelta

    from custom_components.leaf_vlinker.tracker import Tracker

    t = Tracker()
    t0 = datetime(2026, 12, 21, 5, 32)
    base = {"soc": 62.6, "energy_kwh": 23.2, "odometer": 47540, "hv_power": 1.0, "charge_mode": "keine", "power_on": True}
    t.update(base, t0)
    t.update({**base, "soc": 62.0, "energy_kwh": 22.96}, t0 + timedelta(minutes=3))
    assert t.session_ended(t0 + timedelta(minutes=4)) == []
