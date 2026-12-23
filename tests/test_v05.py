"""Tests for the 0.5.0 additions: new decoders, energy bookkeeping and derived values."""

from datetime import datetime, timedelta

import pytest

from custom_components.leaf_vlinker import derived, leaf, tracker

from .test_leaf import frames_for


def test_cell_minmax():
    data = bytes(10) + (4046).to_bytes(2, "big") + (4029).to_bytes(2, "big") + bytes(12)
    d = leaf.decode_reply(leaf.REQ_CELL_MINMAX, frames_for(b"\x61\x03" + data))
    assert d == {"cell_min_mv": 4029, "cell_max_mv": 4046, "cell_delta_mv": 17}


def test_soh_block():
    # Battery-Emulator capture starts 61 61 2A F8 (Hx 110.00 %)
    data = bytearray(329)
    data[0:2] = (11000).to_bytes(2, "big")
    data[2:4] = (8908).to_bytes(2, "big")
    data[4] = 10
    data[5:7] = (8890).to_bytes(2, "big")
    data[12:16] = (1028300).to_bytes(4, "big")
    d = leaf.decode_reply(leaf.REQ_SOH, frames_for(b"\x61\x61" + bytes(data)))
    assert d == {"soh": 89.08, "hx_61": 110.0, "bars_bms": 10, "soh_raw": 88.9, "capacity_ah_61": 102.83}


def test_soh_block_bars_unset():
    data = bytearray(20)
    data[2:4] = (9000).to_bytes(2, "big")
    data[4] = 0xFF
    d = leaf.decode_reply(leaf.REQ_SOH, frames_for(b"\x61\x61" + bytes(data)))
    assert "bars_bms" not in d and d["soh"] == 90.0


def test_lifetime_ze1():
    data = bytearray(118)
    data[0:2] = (2553).to_bytes(2, "big")
    data[2:4] = (48).to_bytes(2, "big")
    for t in range(7):
        for i in range(8):
            data[6 + t * 16 + i * 2 : 8 + t * 16 + i * 2] = (t * 10 + i).to_bytes(2, "big")
    d = leaf.decode_reply(leaf.REQ_LIFETIME, frames_for(b"\x61\x62" + bytes(data)))
    assert d["full_charges"] == 67 and d["turtle_count"] == 66
    assert d["lbc_ac_count"] == 2553 and d["lbc_qc_count"] == 48
    assert d["lifetime_histograms"]["temp_fahrtbeginn"]["<35"] == 0
    assert d["lifetime_histograms"]["soc_ladebeginn"][">85"] == 57


def test_serial_and_part():
    serial = b"230UK1192E001482 \xa0"
    assert leaf.decode_reply(leaf.REQ_SERIAL, frames_for(b"\x61\x84" + serial)) == {"battery_serial": "230UK1192E001482"}
    part = b"3NK2ARB\x05\x17\x00\x00"
    assert leaf.decode_reply(leaf.REQ_PART_NO, frames_for(b"\x61\x83" + part)) == {"battery_part_no": "3NK2ARB"}


def test_meter_values():
    assert leaf.decode_reply(leaf.REQ_RANGE, frames_for(b"\x62\x0e\x2e\x00\x8c", "763")) == {"range_gom": 140}
    with pytest.raises(leaf.DecodeError):
        leaf.decode_reply(leaf.REQ_RANGE, frames_for(b"\x62\x0e\x2e\x07\xff", "763"))
    dash = bytearray(22)
    dash[14] = 87
    assert leaf.decode_reply(leaf.REQ_DASH_SOC, frames_for(b"\x62\x0e\x2d" + bytes(dash), "763")) == {"soc_dash": 87}


def test_hvac():
    data = bytearray(52)
    data[0:4] = bytes([48, 59, 51, 13])  # dalathegreat sample: 8 °C, 19 °C, 11 °C
    data[10] = 0x80
    data[11] = 0x80 | 5
    data[21:23] = (2400).to_bytes(2, "big")
    d = leaf.decode_reply(leaf.REQ_HVAC, frames_for(b"\x61\x10" + bytes(data), "764"))
    assert d["hvac_ambient"] == 8 and d["cabin_temp"] == 19 and d["evaporator_temp"] == 11
    assert d["hvac_ac_on"] and d["blower_on"] and d["blower_voltage"] == 5 and d["compressor_rpm"] == 2400


def test_drive_values():
    assert leaf.decode_reply(leaf.REQ_MOTOR_TEMP, frames_for(b"\x62\x11\x21\x3c", "78C")) == {"motor_temp": 20}
    assert leaf.decode_reply(leaf.REQ_TORQUE, frames_for(b"\x62\x12\x54\xfc\x00", "79A")) == {"motor_torque": -16.0}
    assert leaf.decode_reply(leaf.REQ_HV_CURRENT_VCM, frames_for(b"\x62\x12\x48\x00\x14", "79A")) == {"hv_current_vcm": 10.0}
    assert leaf.decode_reply(leaf.REQ_PEDAL, frames_for(b"\x62\x11\x15\x50", "760")) == {"pedal": 40.0}
    assert leaf.decode_reply(leaf.REQ_STEERING, frames_for(b"\x62\x12\x08\xff\x9c", "760")) == {"steering_angle": -10.0}


def test_stalks_at_rest():
    d = leaf.decode_reply(leaf.REQ_STALKS, frames_for(b"\x61\x09\x1d\x01\x10" + bytes(13), "765"))
    assert d["lights"] == "auto"
    assert d["stalks"]["scheibenwischer"] == "auto" and d["stalks"]["regenstufe"] == 2
    assert d["stalks"]["roh"] == "1D 01 10"


def test_dtc_titles():
    r = leaf.dtc_result(bytes.fromhex("5902FF307B0009"), unit="lbc")
    assert r["fehler"][0]["code"] == "P307B-00"
    assert r["fehler"][0]["titel"] == "ASIC1 open"
    assert r["fehler"][0]["text"] == r["fehler"][0]["titel_de"] == "Zellüberwachung 1 (ASIC): Unterbrechung"
    assert r["fehler"][0]["bewertung"] == "werkstatt"  # LBC, active
    r = leaf.dtc_result(bytes.fromhex("5902FF0A1F0009"), unit="lbc")
    assert r["fehler"][0]["text"] == "Akku-Steuergerät (LBC) Fehler"  # own German text wins
    r = leaf.dtc_result(bytes.fromhex("5902FFD0000009"), unit="eps")
    assert r["fehler"][0]["code"] == "U1000-00" and r["fehler"][0]["titel"] == "CAN comm circuit"


def test_broadcasts():
    seen = {"5BC": {"anzahl": 3, "daten": "7D80000000000000"}, "1DC": {"anzahl": 1, "daten": "6E0A5000"}}
    d = leaf.decode_broadcasts(seen)
    assert d["can_broadcasts"] == 2
    assert d["gids_can"] == (0x7D << 2) | (0x80 >> 6)
    assert d["power_limit_out_kw"] == pytest.approx(((0x6E << 2) | (0x0A >> 6)) / 4)


def _reading(t, **kw):
    base = {"energy_kwh": 20.0, "soc": 60.0, "odometer": 1000, "power_on": True, "charge_mode": "keine", "hv_power": -10.0,
            "hv_voltage": 360.0, "ac_power": 500, "aux_power": 200}
    base.update(kw)
    return base


def test_trip_energy_integration():
    tr = tracker.Tracker()
    t0 = datetime(2026, 12, 21, 10, 0)
    tr.update(_reading(t0), t0)
    for i in range(1, 61):  # one hour: 10 kW out, then regen in the last minute
        p = 5.0 if i == 60 else -10.0
        tr.update(_reading(t0 + timedelta(minutes=i), energy_kwh=20 - i * 0.16, soc=60 - i * 0.44, odometer=1000 + i,
                           hv_power=p, hv_voltage=350 - i / 10), t0 + timedelta(minutes=i))
    ev = tr.session_ended(t0 + timedelta(hours=1, minutes=1))
    trip = ev[0][1]
    assert trip["km"] == 60
    assert trip["kwh_antrieb"] == pytest.approx(10 * 59 / 60 + 2.5 / 60, abs=0.01)
    assert trip["kwh_rekuperation"] == 0.0  # trapezoid: the last minute averages -10 and +5 kW
    assert trip["kwh_klima"] == pytest.approx(0.5, abs=0.01)
    assert trip["max_kw"] == 10.0 and trip["max_rekuperation_kw"] == 5.0 and trip["min_spannung"] == 344
    assert trip["erfasst_prozent"] == 100
    assert tr.samples[-1]["quelle"] == "fahrt"


def test_charge_losses_and_capacity():
    tr = tracker.Tracker()
    t0 = datetime(2026, 12, 21, 20, 0)
    for i in range(0, 151):  # 5 h at 2.2 kW battery side, wallbox counts 2.43 kW
        t = t0 + timedelta(minutes=2 * i)
        tr.update(_reading(t, power_on=False, charge_mode="ac_l2", hv_power=2.2, soc=20 + i * 0.2,
                           energy_kwh=7 + i * 0.0733, wallbox_kwh=i * 2.43 / 30), t)
    end = t0 + timedelta(hours=5, minutes=2)
    ev = tr.update(_reading(end, power_on=False, hv_power=0.0, soc=50, energy_kwh=40), end)
    ch = ev[0][1]
    assert ch["kwh_akku_gemessen"] == pytest.approx(11.0, abs=0.05)
    assert ch["kwh_wallbox"] == pytest.approx(12.15, abs=0.05)
    assert ch["verlust_prozent"] == pytest.approx(9.5, abs=0.2)
    assert ch["kapazitaet_gemessen_kwh"] == pytest.approx(11.0 / 30 * 100, abs=0.2)
    assert tr.capacity_measured() == pytest.approx(36.67, abs=0.2)


def test_segment_between_sessions():
    tr = tracker.Tracker()
    t0 = datetime(2026, 12, 21, 7, 0)
    tr.update(_reading(t0, power_on=False, qc_count=48, l1l2_count=2553), t0)
    t1 = t0 + timedelta(hours=8)
    tr.update(_reading(t1, power_on=False, odometer=1040, energy_kwh=13.6, qc_count=48, l1l2_count=2553), t1)
    assert tr.samples[-1] == {"zeit": t1.isoformat(timespec="seconds"), "km": 40, "kwh": 6.4, "quelle": "zwischen_abfragen"}
    t2 = t1 + timedelta(hours=8)  # charged elsewhere in between -> no sample
    tr.update(_reading(t2, power_on=False, odometer=1100, energy_kwh=10.0, qc_count=49, l1l2_count=2553), t2)
    assert len(tr.samples) == 1
    tr.update(_reading(t2 + timedelta(hours=8), power_on=False, odometer=1130, energy_kwh=5.5, qc_count=49, l1l2_count=2553), t2 + timedelta(hours=8))
    assert tr.consumption() == {"kwh_100km": 15.6, "km": 70, "anzahl": 2}


def test_derived_values():
    now = datetime(2026, 12, 21, 18, 0)
    d = {"capacity_kwh": 37.0, "soc": 61.0, "energy_kwh": 22.57, "hv_power": 6.6, "charge_mode": "ac_l2", "wallbox_kw": 7.2,
         "odometer": 47540}
    assert derived.gids(d) == 291
    assert derived.usable_kwh(d) == 18.5
    rng, attrs = derived.range_own(d, {"kwh_100km": 15.0, "km": 100, "anzahl": 5})
    assert rng == 123 and attrs["verbrauch_kwh_100km"] == 15.0
    at, a = derived.charge_forecast(d, now, True)
    assert a["restdauer_min"] == round(37.0 * 0.35 / 6.6 * 60)
    assert datetime.fromisoformat(at) > now
    assert derived.charge_efficiency(d, True) == pytest.approx(91.7)
    assert derived.charge_efficiency({**d, "charge_mode": "ac_l1"}, True) is None
    cycles, ca = derived.full_cycles(d, 41.4, None)
    assert cycles == round(47540 * 0.16 / 41.4) and ca["verbrauch_quelle"] == "Annahme"
    assert derived.soh_loss_per_10k(89.08, 47540) == pytest.approx(2.3, abs=0.01)
    hist = [{"km": 40000 + i * 1000, "soh": 90 - i * 0.2} for i in range(6)]
    assert derived.trend_per_10k_km(hist) == pytest.approx(-2.0, abs=0.01)
    warn, info = derived.insulation_check([{"iso": 900}] * 6, 400)
    assert warn is True and info["median"] == 900
    assert derived.insulation_check([{"iso": 900}] * 3, 400)[0] is None


def test_uds_not_tested_entries_are_no_faults():
    # 59 02 FF | U1000-00 st 08 | B130B-13 st 10 (not tested) | U1300-01 st 28 | B1311-1C st 50
    p = bytes.fromhex("FF" "D0000008" "930B1310" "D3000128" "93111C50")
    codes = leaf.decode_dtc_uds(p, "vcm")
    assert [c["code"] for c in codes] == ["U1000-00", "U1300-01"]


def test_clean_scan_drops_stored_pseudo_codes():
    scan = {
        "zeit": "2026-12-22T05:35:22+01:00",
        "codes": [
            {"steuergeraet": "LBC", "code": "U1000-00", "status": "08", "bestaetigt": True},
            {"steuergeraet": "Navi", "code": "B130B-13", "status": "10", "bestaetigt": False},
            {"steuergeraet": "X", "code": "P0AA6", "status": "60"},  # KWP entry stays
        ],
        "steuergeraete": {"av": {"name": "Navi", "antwort": True, "fehler": [{"code": "B130B-13", "status": "10", "bestaetigt": False}]}},
    }
    out = leaf.clean_scan(scan)
    assert [c["code"] for c in out["codes"]] == ["U1000-00", "P0AA6"]
    assert out["steuergeraete"]["av"]["fehler"] == []
    assert len(scan["codes"]) == 3  # input untouched
