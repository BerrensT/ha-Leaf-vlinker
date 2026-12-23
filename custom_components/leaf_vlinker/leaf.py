"""Nissan Leaf diagnostic requests and decoders (pure Python, no HA imports).

Facts about the requests and byte positions come from public Leaf CAN
documentation (Dala's Leaf CAN sheets, the OVMS Nissan Leaf module) and
LeafSpy captures. ``payload`` in every decoder is the reassembled ISO-TP
payload WITHOUT the positive-response header (``61 01`` / ``62 12 03`` ...).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from .dtc_de import enrich as enrich_dtc
from .dtc_titles import DTC_TITLES

# CAN ids
LBC_TX = "79B"  # Li-ion battery controller (BMS)
LBC_RX = "7BB"
VCM_TX = "797"  # vehicle control module / charger
VCM_RX = "79A"
BCM_TX = "743"  # meter (cluster): odometer, tyre pressures, range, dash SOC
BCM_RX = "763"
METER_TX, METER_RX = BCM_TX, BCM_RX
HVAC_TX, HVAC_RX = "744", "764"  # climate control
INV_TX, INV_RX = "784", "78C"  # inverter / motor controller
ABS_TX, ABS_RX = "740", "760"  # ABS/VDC: pedal, steering angle, brake pressure, wheel speeds
BODY_TX, BODY_RX = "745", "765"  # BCM: stalk switches (lights, wipers, indicators)

NUM_CELLS = 96


class DecodeError(ValueError):
    """Raised when a reply cannot be decoded."""


@dataclass(frozen=True)
class LeafRequest:
    """One diagnostic request."""

    key: str
    tx: str
    rx: str
    request: str  # hex string, e.g. "2101"
    decoder: Callable[[bytes], dict[str, Any]]

    @property
    def response_prefix(self) -> bytes:
        req = bytes.fromhex(self.request)
        return bytes([req[0] + 0x40]) + req[1:]


def _u(data: bytes, start: int, length: int) -> int:
    return int.from_bytes(data[start : start + length], "big", signed=False)


def _s(data: bytes, start: int, length: int) -> int:
    return int.from_bytes(data[start : start + length], "big", signed=True)


# --------------------------------------------------------------------- 21 01
def decode_battery(p: bytes) -> dict[str, Any]:
    """LBC group 1: current, pack voltage, SOC, Hx, Ah.

    ZE1 (40/62 kWh, 2018+) answers 51 bytes, AZE0/ZE0 39 or 41 bytes.
    """
    n = len(p)
    if n >= 51:  # ZE1
        hx_raw, soc_raw, ah_raw = _u(p, 28, 2), _u(p, 31, 3), _u(p, 35, 3)
        hx = hx_raw / 102.4
        generation = "ZE1"
    elif n >= 39:  # ZE0 / AZE0
        hx_raw, soc_raw, ah_raw = _u(p, 26, 2), _u(p, 29, 3), _u(p, 33, 3)
        hx = hx_raw / 100.0
        generation = "AZE0"
    else:
        raise DecodeError(f"21 01: unexpected length {n}")

    current_1 = round(_s(p, 0, 4) / 1024.0, 2)
    current_2 = round(_s(p, 6, 4) / 1024.0, 2)
    # Current 2 (data bytes 6-9) matches the charger output within ~4 %; current 1 reads
    # 15-35 % too high while charging (canair captures, LeafDash). Positive = into the pack.
    current = current_2 if abs(current_2) < 700 else current_1
    out: dict[str, Any] = {
        "generation": generation,
        "hv_current": current,
        "hv_current_1": current_1,
        "hv_voltage": round(_u(p, 18, 2) / 100.0, 2),
        "hx": round(hx, 2),
        "soc": round(soc_raw / 10000.0, 2),
        "capacity_ah": round(ah_raw / 10000.0, 2),
    }
    out["hv_power"] = round(out["hv_current"] * out["hv_voltage"] / 1000.0, 2)
    if not 0 <= out["soc"] <= 105 or not 0 < out["capacity_ah"] < 250:
        raise DecodeError(f"21 01: implausible values {out}")
    lv = _u(p, 20, 2)  # 12 V battery as seen by the LBC, 1 mV resolution
    if 6000 < lv < 20000:
        out["aux_12v_lbc"] = round(lv / 1000.0, 3)
    iso = _u(p, 22, 2)  # isolation monitor, unscaled (ZE1 range 157-1023)
    if 0 < iso < 0xFFFF:
        out["insulation_raw"] = iso
    return out


# --------------------------------------------------------------------- 21 03
def decode_cell_minmax(p: bytes) -> dict[str, Any]:
    """LBC group 3: highest / lowest cell voltage (mV), a cheap live alternative to 21 02."""
    if len(p) < 14:
        raise DecodeError(f"21 03: unexpected length {len(p)}")
    vmax, vmin = _u(p, 10, 2), _u(p, 12, 2)
    if not 2000 <= vmin <= vmax <= 4500:
        raise DecodeError(f"21 03: implausible {vmin}/{vmax}")
    return {"cell_min_mv": vmin, "cell_max_mv": vmax, "cell_delta_mv": vmax - vmin}


# --------------------------------------------------------------------- 21 02
def decode_cells(p: bytes) -> dict[str, Any]:
    """LBC group 2: 96 cell voltages (mV), then pack and bus voltage."""
    if len(p) < NUM_CELLS * 2:
        raise DecodeError(f"21 02: unexpected length {len(p)}")
    cells: list[int | None] = []
    for i in range(NUM_CELLS):
        mv = _u(p, i * 2, 2)
        cells.append(mv if 2000 <= mv <= 4500 else None)
    valid = [c for c in cells if c is not None]
    if len(valid) < NUM_CELLS // 2:
        raise DecodeError("21 02: too few valid cells")
    vmin, vmax = min(valid), max(valid)
    out: dict[str, Any] = {
        "cells_mv": cells,
        "cell_min_mv": vmin,
        "cell_max_mv": vmax,
        "cell_avg_mv": round(sum(valid) / len(valid), 1),
        "cell_delta_mv": vmax - vmin,
        "cell_min_no": cells.index(vmin) + 1,
        "cell_max_no": cells.index(vmax) + 1,
    }
    if len(p) >= NUM_CELLS * 2 + 2:
        out["pack_voltage_cells"] = round(_u(p, 192, 2) / 100.0, 2)
    return out


# --------------------------------------------------------------------- 21 04
def decode_temps(p: bytes) -> dict[str, Any]:
    """LBC group 4: up to 4 pack thermistors (raw, °C byte)."""
    if len(p) < 12:
        raise DecodeError(f"21 04: unexpected length {len(p)}")
    temps: list[int | None] = []
    for i in range(4):
        raw = _u(p, i * 3, 2)
        t = p[i * 3 + 2]
        if raw == 0xFFFF or t == 0xFF:
            temps.append(None)
        else:
            temps.append(t - 256 if t > 127 else t)
    valid = [t for t in temps if t is not None]
    if not valid:
        raise DecodeError("21 04: no valid temperatures")
    return {
        "temps": temps,
        "temp_min": min(valid),
        "temp_max": max(valid),
        "temp_avg": round(sum(valid) / len(valid), 1),
    }


# --------------------------------------------------------------------- 21 06
def decode_shunts(p: bytes) -> dict[str, Any]:
    """LBC group 6: balancing shunts, 4 cells per byte (order 8-4-2-1)."""
    if len(p) < 24:
        raise DecodeError(f"21 06: unexpected length {len(p)}")
    # OVMS reads the bits inverted (balancing.flip()): a cleared bit = shunt active.
    active = []
    for i in range(24):
        for bit, mask in enumerate((0x08, 0x04, 0x02, 0x01)):
            if not p[i] & mask:
                active.append(i * 4 + bit + 1)
    return {"shunts_active": active, "shunts_count": len(active)}


# --------------------------------------------------------------------- 21 61
def decode_soh(p: bytes) -> dict[str, Any]:
    """LBC group 0x61 (ZE1 health block): SOH (/100 %) and, per Battery-Emulator, more.

    data bytes 0-1 Hx (/100 %), 2-3 SOH, 4 capacity bars, 5-6 unfiltered SOH,
    7-8 internal SOH, 12-15 capacity (u32, 1/10000 Ah).
    """
    if len(p) < 4:
        raise DecodeError(f"21 61: unexpected length {len(p)}")
    soh = _u(p, 2, 2) / 100.0
    if not 0 < soh <= 110:
        raise DecodeError(f"21 61: implausible SOH {soh}")
    out: dict[str, Any] = {"soh": round(soh, 2)}
    if len(p) >= 2 and 0 < _u(p, 0, 2) <= 20000:
        out["hx_61"] = round(_u(p, 0, 2) / 100.0, 2)
    if len(p) >= 5 and p[4] <= 12:
        out["bars_bms"] = p[4]
    # some packs answer with a counter here (e.g. 1.44), so only a value near the SOH counts
    if len(p) >= 7 and abs(_u(p, 5, 2) / 100.0 - soh) <= 20:
        out["soh_raw"] = round(_u(p, 5, 2) / 100.0, 2)
    if len(p) >= 16:
        cap = _u(p, 12, 4) / 10000.0
        if 1 < cap < 400:
            out["capacity_ah_61"] = round(cap, 2)
    return out


# --------------------------------------------------------------------- 21 62
TEMP_BINS = ["<35", "35-40", "40-45", "45-50", "50-55", "55-60", "60-65", ">65"]
SOC_BINS = ["<20", "20-30", "30-40", "40-50", "50-60", "60-70", "70-85", ">85"]
HISTOGRAMS = (  # LBC table order
    ("temp_fahrtbeginn", TEMP_BINS),
    ("temp_ladebeginn", TEMP_BINS),
    ("temp_spitze_fahrt", TEMP_BINS),
    ("temp_spitze_laden", TEMP_BINS),
    ("soc_fahrtbeginn", SOC_BINS),
    ("soc_ladebeginn", SOC_BINS),
)


def decode_lifetime(p: bytes) -> dict[str, Any]:
    """LBC group 0x62: lifetime charge counters and usage histograms.

    Layout from Battery-Emulator's "LBC history guide" (provisional): AC and quick charge
    counts at data bytes 0-3, then seven tables of eight u16 counts, starting at byte 4
    (ZE0/AZE0) or byte 6 (ZE1, reply 0x78 = 120 bytes incl. header). The last table counts
    charges to 100 % (bin 7) and turtle events (bin 6).
    """
    if len(p) < 4 + 7 * 16:
        raise DecodeError(f"21 62: unexpected length {len(p)}")
    start = 6 if len(p) >= 6 + 7 * 16 else 4
    tables = [[_u(p, start + t * 16 + i * 2, 2) for i in range(8)] for t in range(7)]
    hist = {
        name: dict(zip(bins, tables[t])) for t, (name, bins) in enumerate(HISTOGRAMS)
    }
    out: dict[str, Any] = {
        "full_charges": tables[6][7],
        "turtle_count": tables[6][6],
        "lifetime_histograms": hist,
    }
    ac, qc = _u(p, 0, 2), _u(p, 2, 2)
    if ac != 0xFFFF and qc != 0xFFFF:
        out["lbc_ac_count"], out["lbc_qc_count"] = ac, qc
    return out


def _ascii(key: str, start: int, length: int, minimum: int = 4) -> Callable[[bytes], dict[str, Any]]:
    def dec(p: bytes) -> dict[str, Any]:
        raw = p[start : start + length]
        text = bytes(b for b in raw if 0x20 <= b < 0x7F).decode("ascii").strip()
        if len(text) < minimum:
            raise DecodeError(f"{key}: implausible {raw.hex()}")
        return {key: text}

    return dec


def decode_lbc_counter(p: bytes) -> dict[str, Any]:
    """LBC group 0x0C: 32-bit counter (OBDb: 'battery controller distance counter', unit unknown)."""
    if len(p) < 5:
        raise DecodeError("21 0C: short reply")
    return {"lbc_counter": _u(p, 1, 4)}


# --------------------------------------------------------------------- VCM
def _counter(key: str) -> Callable[[bytes], dict[str, Any]]:
    def dec(p: bytes) -> dict[str, Any]:
        if len(p) < 2:
            raise DecodeError(f"{key}: unexpected length {len(p)}")
        v = _u(p, 0, 2)
        if v == 0xFFFF:
            raise DecodeError(f"{key}: not available")
        return {key: v}

    return dec


def decode_12v_current(p: bytes) -> dict[str, Any]:
    if len(p) < 2:
        raise DecodeError("12V current: short reply")
    return {"aux_12v_current": round(_s(p, 0, 2) / 256.0, 2)}


def decode_obc_power(p: bytes) -> dict[str, Any]:
    if len(p) < 2:
        raise DecodeError("OBC power: short reply")
    return {"obc_power": _s(p, 0, 2) * 100}


def decode_power_switch(p: bytes) -> dict[str, Any]:
    if len(p) < 1:
        raise DecodeError("power switch: short reply")
    return {"power_on": bool(p[0] & 0x80)}


def decode_plug_state(p: bytes) -> dict[str, Any]:
    if len(p) < 1:
        raise DecodeError("plug: short reply")
    return {"plug_state": {0: "nicht_gesteckt", 1: "teilweise", 2: "gesteckt"}.get(p[0], "unbekannt")}


def decode_charge_mode(p: bytes) -> dict[str, Any]:
    if len(p) < 1:
        raise DecodeError("charge mode: short reply")
    return {
        "charge_mode": {0: "keine", 1: "ac_l1", 2: "ac_l2", 3: "dc_schnell"}.get(p[0], "unbekannt")
    }


def decode_odometer(p: bytes) -> dict[str, Any]:
    if len(p) < 3:
        raise DecodeError("odometer: short reply")
    km = _u(p, 0, 3)
    if not 0 < km < 2_000_000:
        raise DecodeError(f"odometer: implausible {km}")
    return {"odometer": km}


def _tyre(key: str) -> Callable[[bytes], dict[str, Any]]:
    def dec(p: bytes) -> dict[str, Any]:
        if len(p) < 1 or p[0] in (0x00, 0xFF):
            raise DecodeError(f"{key}: no value")
        return {key: round(p[0] * 1.7236894 / 100.0, 2)}  # bar

    return dec


def decode_ambient(p: bytes) -> dict[str, Any]:
    if len(p) < 1 or p[0] == 0xFF:
        raise DecodeError("ambient: no value")
    return {"ambient_temp": round(p[0] / 2.0 - 40.5, 1)}  # 0.9 x - 40.9 °F


REQ_BATTERY = LeafRequest("battery", LBC_TX, LBC_RX, "2101", decode_battery)
REQ_CELLS = LeafRequest("cells", LBC_TX, LBC_RX, "2102", decode_cells)
REQ_TEMPS = LeafRequest("temps", LBC_TX, LBC_RX, "2104", decode_temps)
REQ_SHUNTS = LeafRequest("shunts", LBC_TX, LBC_RX, "2106", decode_shunts)
REQ_SOH = LeafRequest("soh", LBC_TX, LBC_RX, "2161", decode_soh)
REQ_QC = LeafRequest("qc_count", VCM_TX, VCM_RX, "221203", _counter("qc_count"))
REQ_L1L2 = LeafRequest("l1l2_count", VCM_TX, VCM_RX, "221205", _counter("l1l2_count"))
REQ_12V = LeafRequest("aux_12v", VCM_TX, VCM_RX, "221183", decode_12v_current)
REQ_OBC = LeafRequest("obc_power", VCM_TX, VCM_RX, "221236", decode_obc_power)
REQ_PLUG = LeafRequest("plug_state", VCM_TX, VCM_RX, "221234", decode_plug_state)
REQ_POWER = LeafRequest("power_on", VCM_TX, VCM_RX, "221304", decode_power_switch)
REQ_ODO = LeafRequest("odometer", BCM_TX, BCM_RX, "220E01", decode_odometer)
REQ_TYRES = (
    LeafRequest("tyre_fl", BCM_TX, BCM_RX, "220E26", _tyre("tyre_fl")),
    LeafRequest("tyre_fr", BCM_TX, BCM_RX, "220E25", _tyre("tyre_fr")),
    LeafRequest("tyre_rl", BCM_TX, BCM_RX, "220E28", _tyre("tyre_rl")),
    LeafRequest("tyre_rr", BCM_TX, BCM_RX, "220E27", _tyre("tyre_rr")),
)
REQ_AMBIENT = LeafRequest("ambient_temp", VCM_TX, VCM_RX, "22115D", decode_ambient)
REQ_CHARGE_MODE = LeafRequest("charge_mode", VCM_TX, VCM_RX, "22114E", decode_charge_mode)


# ------------------------------------------------------- more VCM live values
def _byte(key: str, factor: float = 1.0, signed: bool = False, length: int = 1,
          ndigits: int | None = None) -> Callable[[bytes], dict[str, Any]]:
    def dec(p: bytes) -> dict[str, Any]:
        if len(p) < length:
            raise DecodeError(f"{key}: short reply")
        raw = _s(p, 0, length) if signed else _u(p, 0, length)
        val = raw * factor
        if ndigits is not None:
            val = round(val, ndigits)
        elif factor == int(factor):
            val = int(val)
        return {key: val}

    return dec


def _flag(key: str, test: Callable[[int], bool]) -> Callable[[bytes], dict[str, Any]]:
    def dec(p: bytes) -> dict[str, Any]:
        if len(p) < 1:
            raise DecodeError(f"{key}: short reply")
        return {key: test(p[0])}

    return dec


GEARS = {1: "parken", 2: "rueckwaerts", 3: "neutral", 4: "fahren", 5: "eco", 7: "eco"}


def decode_gear(p: bytes) -> dict[str, Any]:
    if len(p) < 1:
        raise DecodeError("gear: short reply")
    return {"gear": GEARS.get(p[0], "unbekannt")}


def decode_vin(p: bytes) -> dict[str, Any]:
    """VCM 21 81: 17 ASCII characters (ESC is used as filler)."""
    text = bytes(b if 0x20 <= b < 0x7F else 0x20 for b in p[:17]).decode("ascii").strip()
    if len(text) < 11:
        raise DecodeError(f"VIN: implausible {text!r}")
    return {"vin": text}


def decode_motor_rpm(p: bytes) -> dict[str, Any]:
    """Motor speed; 0x3FFF is the placeholder while the inverter does not report one."""
    if len(p) < 2:
        raise DecodeError("motor_rpm: short reply")
    raw = _s(p, 0, 2)
    return {"motor_rpm": None if raw == 0x3FFF else raw}


REQ_GEAR = LeafRequest("gear", VCM_TX, VCM_RX, "221156", decode_gear)
REQ_SPEED = LeafRequest("speed", VCM_TX, VCM_RX, "22121A", _byte("speed", 0.1, True, 2, 1))
REQ_MOTOR_POWER = LeafRequest("motor_power", VCM_TX, VCM_RX, "221146", _byte("motor_power", 40, True, 2))
REQ_RPM = LeafRequest("motor_rpm", VCM_TX, VCM_RX, "221255", decode_motor_rpm)
REQ_AUX_POWER = LeafRequest("aux_power", VCM_TX, VCM_RX, "221152", _byte("aux_power", 100))
REQ_AC_POWER = LeafRequest("ac_power", VCM_TX, VCM_RX, "221151", _byte("ac_power", 250))
REQ_EST_AC = LeafRequest("est_ac_power", VCM_TX, VCM_RX, "221261", _byte("est_ac_power", 50))
REQ_EST_PTC = LeafRequest("est_ptc_power", VCM_TX, VCM_RX, "221262", _byte("est_ptc_power", 250))
REQ_12V_VOLT = LeafRequest("aux_12v_voltage", VCM_TX, VCM_RX, "221103", _byte("aux_12v_voltage", 0.08, ndigits=2))
REQ_AC_ON = LeafRequest("ac_on", VCM_TX, VCM_RX, "221106", _flag("ac_on", lambda b: b == 0x01))
REQ_REAR_HEATER = LeafRequest("rear_heater", VCM_TX, VCM_RX, "22110F", _flag("rear_heater", lambda b: b == 0xA2))
REQ_ECO = LeafRequest("eco_mode", VCM_TX, VCM_RX, "221318", _flag("eco_mode", lambda b: b in (0x10, 0x11)))
REQ_EPEDAL = LeafRequest("e_pedal", VCM_TX, VCM_RX, "22131A", _flag("e_pedal", lambda b: b == 0x04))
REQ_VIN = LeafRequest("vin", VCM_TX, VCM_RX, "2181", decode_vin)

# ------------------------------------------------------ meter (cluster) 743
def decode_gom_range(p: bytes) -> dict[str, Any]:
    """Range shown on the dash (km). 0 at start-up and 2047 with the car off are placeholders."""
    if len(p) < 2:
        raise DecodeError("range: short reply")
    km = _u(p, 0, 2)
    if km in (0, 2047) or km > 1000:
        raise DecodeError(f"range: no value ({km})")
    return {"range_gom": km}


def decode_dash_soc(p: bytes) -> dict[str, Any]:
    """SOC as the dash shows it: data byte 14 of the 22-byte reply (reads 100 with the car off)."""
    if len(p) < 15 or p[14] > 100:
        raise DecodeError("dash SOC: no value")
    return {"soc_dash": p[14]}


# ------------------------------------------------------------- HVAC 744
def decode_hvac(p: bytes) -> dict[str, Any]:
    """Climate control group 0x10 (answers in READY only)."""
    if len(p) < 12:
        raise DecodeError(f"21 10: unexpected length {len(p)}")
    out: dict[str, Any] = {
        "cabin_temp": p[1] - 40,
        "hvac_ambient": p[0] - 40,
        "evaporator_temp": p[2] - 40,
        "sunload": p[3],
        "hvac_ac_on": bool(p[10] & 0x80),
        "blower_on": bool(p[11] & 0x80),
        "blower_voltage": p[11] & 0x7F,
    }
    if len(p) >= 23:
        out["compressor_rpm"] = _u(p, 21, 2)
    if not -40 < out["cabin_temp"] < 90:
        raise DecodeError(f"21 10: implausible {out}")
    return out


def decode_motor_temp(p: bytes) -> dict[str, Any]:
    if len(p) < 1 or p[0] in (0x00, 0xFF):
        raise DecodeError("motor temp: no value")
    return {"motor_temp": p[0] - 40}


def _signed16(key: str, div: float, ndigits: int = 1) -> Callable[[bytes], dict[str, Any]]:
    def dec(p: bytes) -> dict[str, Any]:
        if len(p) < 2:
            raise DecodeError(f"{key}: short reply")
        return {key: round(_s(p, 0, 2) / div, ndigits)}

    return dec


# ------------------------------------------------------------- BCM 745
_ARROW_WIPER = (0x22, 0x09)
_RAIN = {**dict.fromkeys((0x0F, 0x1F, 0x47, 0x87), 1), **dict.fromkeys((0x0D, 0x1D, 0x45, 0x85), 2),
         **dict.fromkeys((0x0B, 0x13, 0x43, 0x83), 3), **dict.fromkeys((0x0A, 0x19, 0x41, 0x81), 4)}
_WIPER = {**dict.fromkeys((0x0F, 0x0D, 0x0B, 0x0A), "aus"), **dict.fromkeys((0x1F, 0x1D, 0x13, 0x19), "auto"),
          **dict.fromkeys((0x47, 0x45, 0x43, 0x41), "langsam"), **dict.fromkeys((0x87, 0x85, 0x83, 0x81), "schnell")}


_HEAD_ON = {(0x02, 0xC0), (0x02, 0xC8), (0x02, 0xE0), (0x02, 0xE8)}
_HEAD_AUTO = {(0x00, 0x10), (0x00, 0x18), (0x00, 0x30), (0x00, 0x38), (0x01, 0x10), (0x01, 0x18), (0x03, 0xC0), (0x03, 0xC8)}
_POS_ON = {(0x02, 0x00), (0x02, 0x08), (0x03, 0x00)}
_POS_AUTO = {(0x02, 0x20), (0x02, 0x28), (0x03, 0x08)}
_HIGH = {**dict.fromkeys(((0x01, 0x10), (0x01, 0x18), (0x03, 0xC0), (0x03, 0xC8)), "an"),
         **dict.fromkeys(((0x03, 0x00), (0x03, 0x08)), "auto"),
         **dict.fromkeys(((0x00, 0x30), (0x00, 0x38), (0x02, 0x20), (0x02, 0xE0), (0x02, 0x28), (0x02, 0xE8)), "manuell")}
_FOG = {(0x00, 0x18), (0x00, 0x38), (0x01, 0x18), (0x02, 0x08), (0x02, 0xC8), (0x02, 0x28), (0x02, 0xE8), (0x03, 0x08), (0x03, 0xC8)}


def decode_stalks(p: bytes) -> dict[str, Any]:
    """BCM group 0x09: stalk switches as raw lookup values.

    Lookup tables from dalathegreat's 2018 poll list (via ObdInsight); not confirmed on a ZE1.
    """
    if len(p) < 3:
        raise DecodeError("21 09: short reply")
    wiper, l1, l2 = p[0], p[1], p[2]
    arrows = wiper in _ARROW_WIPER
    pair = (l1, l2)
    if pair in _HEAD_ON:
        light = "abblendlicht"
    elif pair in _POS_ON:
        light = "standlicht"
    elif pair in _HEAD_AUTO or pair in _POS_AUTO:
        light = "auto"
    elif arrows:
        light = "unbekannt"
    else:
        light = "aus" if l1 == 0x00 and l2 == 0x00 else "unbekannt"
    return {
        "lights": light,
        "stalks": {
            "fernlicht": None if arrows else _HIGH.get(pair),
            "nebelscheinwerfer": None if arrows else pair in _FOG,
            "blinker_links": arrows and l1 == 0x06,
            "blinker_rechts": arrows and l1 == 0x0A,
            "scheibenwischer": None if arrows else _WIPER.get(wiper),
            "regenstufe": None if arrows else _RAIN.get(wiper),
            "roh": f"{wiper:02X} {l1:02X} {l2:02X}",
            "hinweis": "Zuordnung unbestätigt (dalathegreat 2018)",
        },
    }


REQ_CELL_MINMAX = LeafRequest("cell_minmax", LBC_TX, LBC_RX, "2103", decode_cell_minmax)
REQ_LIFETIME = LeafRequest("lifetime", LBC_TX, LBC_RX, "2162", decode_lifetime)
REQ_LBC_COUNTER = LeafRequest("lbc_counter", LBC_TX, LBC_RX, "210C", decode_lbc_counter)
REQ_PART_NO = LeafRequest("battery_part_no", LBC_TX, LBC_RX, "2183", _ascii("battery_part_no", 0, 7))
REQ_SERIAL = LeafRequest("battery_serial", LBC_TX, LBC_RX, "2184", _ascii("battery_serial", 0, 16, 8))
REQ_RANGE = LeafRequest("range_gom", METER_TX, METER_RX, "220E2E", decode_gom_range)
REQ_DASH_SOC = LeafRequest("soc_dash", METER_TX, METER_RX, "220E2D", decode_dash_soc)
REQ_HVAC = LeafRequest("hvac", HVAC_TX, HVAC_RX, "2110", decode_hvac)
REQ_MOTOR_TEMP = LeafRequest("motor_temp", INV_TX, INV_RX, "221121", decode_motor_temp)
REQ_INV_TORQUE = LeafRequest("inverter_torque", INV_TX, INV_RX, "221225", _signed16("inverter_torque", 64))
REQ_TORQUE = LeafRequest("motor_torque", VCM_TX, VCM_RX, "221254", _signed16("motor_torque", 64))
REQ_TORQUE_REQ = LeafRequest("motor_torque_request", VCM_TX, VCM_RX, "221128", _signed16("motor_torque_request", 64))
REQ_HV_CURRENT_VCM = LeafRequest("hv_current_vcm", VCM_TX, VCM_RX, "221248", _signed16("hv_current_vcm", 2))
REQ_PEDAL = LeafRequest("pedal", ABS_TX, ABS_RX, "221115", _byte("pedal", 0.5, ndigits=1))
REQ_STEERING = LeafRequest("steering_angle", ABS_TX, ABS_RX, "221208", _signed16("steering_angle", 10))
REQ_BRAKE = LeafRequest("brake_pressure", ABS_TX, ABS_RX, "221209", _byte("brake_pressure", 1, length=2))
REQ_WHEELS = (
    LeafRequest("wheel_fl", ABS_TX, ABS_RX, "221102", _byte("wheel_fl")),
    LeafRequest("wheel_fr", ABS_TX, ABS_RX, "221103", _byte("wheel_fr")),
    LeafRequest("wheel_rl", ABS_TX, ABS_RX, "221104", _byte("wheel_rl")),
    LeafRequest("wheel_rr", ABS_TX, ABS_RX, "221105", _byte("wheel_rr")),
)
REQ_STALKS = LeafRequest("stalks", BODY_TX, BODY_RX, "2109", decode_stalks)

# groups used by the session loop
REQ_METER = (REQ_RANGE, REQ_DASH_SOC)  # only while the car is on or charging
REQ_DRIVE = (REQ_HVAC, REQ_MOTOR_TEMP, REQ_INV_TORQUE, REQ_TORQUE, REQ_TORQUE_REQ, REQ_HV_CURRENT_VCM,
             REQ_PEDAL, REQ_STEERING, REQ_BRAKE, *REQ_WHEELS, REQ_STALKS)  # READY only, grouped by unit
REQ_RARE_LBC = (REQ_LIFETIME, REQ_LBC_COUNTER)
REQ_STATIC = (REQ_PART_NO, REQ_SERIAL)  # once, then only in the full read-out

REQ_LIVE = (REQ_GEAR, REQ_SPEED, REQ_MOTOR_POWER, REQ_RPM, REQ_AUX_POWER, REQ_AC_POWER)
REQ_MODES = (REQ_EST_AC, REQ_EST_PTC, REQ_12V_VOLT, REQ_AC_ON, REQ_REAR_HEATER, REQ_ECO, REQ_EPEDAL)


# ------------------------------------------------------------ fault codes
# Diagnostic address pairs of the Leaf's control units (Dala's leaf_can_bus_messages).
# Not every unit exists on every model year; units that do not answer are skipped.
ECUS: tuple[tuple[str, str, str, str], ...] = (
    ("vcm", "Fahrzeugsteuerung (VCM)", "797", "79A"),
    ("lbc", "Akku-Steuergerät (LBC)", "79B", "7BB"),
    ("inverter", "Inverter/Motorsteuerung", "784", "78C"),
    ("charger", "Ladegerät (OBC)", "792", "793"),
    ("bcm", "Bordnetz (BCM)", "745", "765"),
    ("meter", "Kombiinstrument", "743", "763"),
    ("hvac", "Klimaanlage", "744", "764"),
    ("abs", "ABS/ESP", "740", "760"),
    ("brake", "Bremse (ECB)", "70E", "70F"),
    ("eps", "Servolenkung", "742", "762"),
    ("airbag", "Airbag", "752", "772"),
    ("ipdm", "Sicherungskasten (IPDM)", "74D", "76D"),
    ("tcu", "Telematik (TCU)", "746", "783"),
    ("av", "Navi/Multi-AV", "747", "767"),
    ("vsp", "Fußgänger-Warnton (VSP)", "73F", "761"),
    ("shift", "Wählhebel (nur ZE0)", "79D", "7BD"),
)

# Read-only requests. Clearing (14 / 04) or session changes (10 / 27) are never sent.
DTC_UDS = "1902FF"  # ReadDTCInformation, reportDTCByStatusMask, all
DTC_KWP = "1802FF00"  # KWP2000 readDTCByStatus, all groups (older Nissan units)

# Plain SAE meanings (no guesswork for manufacturer specific codes).
DTC_TEXT = {
    "U1000": "CAN-Kommunikation gestört",
    "U1010": "CAN-Steuergerät intern",
    "P0A1F": "Akku-Steuergerät (LBC) Fehler",
    "P0AA1": "HV-Schütz Plus klebt",
    "P0AA4": "HV-Schütz Minus klebt",
    "P0AA6": "HV-Isolationsfehler",
    "P3102": "Akku/LBC passt nicht zur VCM (Pairing)",
}


def dtc_code(hi: int, lo: int) -> str:
    """Two DTC bytes -> SAE notation (P/C/B/U + 4 digits)."""
    return f"{'PCBU'[hi >> 6]}{(hi >> 4) & 0x3}{hi & 0xF:X}{lo >> 4:X}{lo & 0xF:X}"


# testFailed, ...ThisOperationCycle, pending, confirmed, ...SinceLastClear, warning lamp
UDS_FAULT_BITS = 0x01 | 0x02 | 0x04 | 0x08 | 0x20 | 0x80


def _dtc_entry(code: str, status: int, ftb: int | None = None, unit: str | None = None) -> dict[str, Any]:
    entry: dict[str, Any] = {"code": code if ftb is None else f"{code}-{ftb:02X}", "status": f"{status:02X}"}
    if code in DTC_TEXT:
        entry["text"] = DTC_TEXT[code]
    title = DTC_TITLES.get(unit or "", {}).get(code)
    if title is None and code[0] == "U":  # network codes are the same in every unit
        title = DTC_TITLES["vcm"].get(code)
    if title:
        entry["titel"] = title
        entry.setdefault("text", title)
    return entry


def decode_dtc_uds(p: bytes, unit: str | None = None) -> list[dict[str, Any]]:
    """Payload after ``59 02``: availability mask, then 4 bytes per DTC (3 code + status)."""
    out: list[dict[str, Any]] = []
    for i in range(1, len(p) - 3, 4):
        hi, lo, ftb, status = p[i], p[i + 1], p[i + 2], p[i + 3]
        # Only bits that mean "failed" count. 0x10/0x40 alone = "not tested yet"
        # (e.g. the navi lists ~700 such entries) – that is no fault.
        if (hi, lo, ftb) == (0, 0, 0) or not status & UDS_FAULT_BITS:
            continue
        entry = _dtc_entry(dtc_code(hi, lo), status, ftb, unit)
        entry["aktiv"] = bool(status & 0x01)  # testFailed
        entry["bestaetigt"] = bool(status & 0x08)  # confirmedDTC (stored)
        entry["vorlaeufig"] = bool(status & 0x04)  # pendingDTC
        out.append(enrich_dtc(entry, unit))
    return out


def decode_dtc_kwp(p: bytes, unit: str | None = None) -> list[dict[str, Any]]:
    """Payload after ``58``: count, then 3 bytes per DTC (2 code + status)."""
    out: list[dict[str, Any]] = []
    for i in range(1, len(p) - 2, 3):
        hi, lo, status = p[i], p[i + 1], p[i + 2]
        if (hi, lo) == (0, 0):
            continue
        entry = _dtc_entry(dtc_code(hi, lo), status, unit=unit)
        # ISO 14230 status: bit 6/5 = storage state (11 = present now)
        entry["aktiv"] = (status & 0x60) == 0x60
        out.append(enrich_dtc(entry, unit))
    return out


def is_fault(entry: dict[str, Any]) -> bool:
    """False for UDS entries that are only "not tested yet" (stored by older versions)."""
    if "bestaetigt" not in entry:  # KWP2000 entry
        return True
    try:
        return bool(int(entry.get("status", "0"), 16) & UDS_FAULT_BITS)
    except (TypeError, ValueError):
        return True


def clean_scan(scan: dict[str, Any] | None) -> dict[str, Any] | None:
    """Drop "not tested" pseudo codes from a stored full read-out."""
    if not scan:
        return scan
    scan = dict(scan)
    keys = {name: key for key, name, _tx, _rx in ECUS}
    scan["codes"] = [
        enrich_dtc(dict(c), keys.get(c.get("steuergeraet", ""))) for c in scan.get("codes", []) if is_fault(c)
    ]
    units = {}
    for key, unit in (scan.get("steuergeraete") or {}).items():
        unit = dict(unit)
        if "fehler" in unit:
            unit["fehler"] = [enrich_dtc(dict(f), key) for f in unit["fehler"] if is_fault(f)]
        units[key] = unit
    scan["steuergeraete"] = units
    return scan


def payload_from_lines(lines: list[str], rx: str) -> bytes:
    """Reassembled payload for ``rx``, skipping 'response pending' (7F xx 78) frames."""
    frames = [
        f for f in parse_elm_lines(lines, rx)
        if not (len(f) >= 4 and f[0] == 0x03 and f[1] == 0x7F and f[3] == 0x78)
    ]
    return reassemble_isotp(frames)


def ascii_or_hex(p: bytes) -> str:
    text = p.rstrip(b"\x00\xff ")
    if text and all(0x20 <= b < 0x7F for b in text):
        return text.decode("ascii").strip()
    return p.hex().upper()


def dtc_result(uds: bytes | None, kwp: bytes | None = None, unit: str | None = None) -> dict[str, Any]:
    """Interpret the fault-memory replies of one unit (None = no answer, b'' = unusable)."""
    result: dict[str, Any] = {"antwort": False}
    for proto, p in (("UDS", uds), ("KWP2000", kwp)):
        if p is None:
            continue
        result["antwort"] = True
        if proto == "UDS" and p[:2] == b"\x59\x02":
            result.update(protokoll=proto, fehler=decode_dtc_uds(p[2:], unit))
            return result
        if proto == "KWP2000" and p[:1] == b"\x58":
            result.update(protokoll=proto, fehler=decode_dtc_kwp(p[1:], unit))
            return result
        if p[:1] == b"\x7f":
            result[f"abgelehnt_{proto.lower()}"] = p.hex().upper()
        elif p:
            result[f"antwort_{proto.lower()}"] = p.hex().upper()
    return result


ID_REQUESTS = ("22F187", "22F18C", "22F195")  # spare part no., serial no., software version


def ident_result(replies: dict[str, bytes | None]) -> dict[str, str]:
    ident: dict[str, str] = {}
    for did in ID_REQUESTS:
        p = replies.get(did)
        if p and p[:3] == bytes.fromhex("62" + did[2:]):
            ident[did[2:]] = ascii_or_hex(p[3:])
    return ident


ALL_REQUESTS: tuple[LeafRequest, ...] = (
    REQ_POWER, REQ_CHARGE_MODE, REQ_PLUG, REQ_BATTERY, REQ_CELL_MINMAX, REQ_12V, REQ_ODO, REQ_OBC,
    *REQ_LIVE, REQ_CELLS, REQ_TEMPS, REQ_SHUNTS, REQ_AMBIENT, *REQ_MODES,
    REQ_SOH, REQ_QC, REQ_L1L2, REQ_VIN, *REQ_TYRES, *REQ_METER, *REQ_DRIVE, *REQ_RARE_LBC, *REQ_STATIC,
)


def decode_record(replies: dict[str, str]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Decode one record of the ESPHome logger: {"79B:2101": "6101...", ...}.

    Returns the decoded values and, if the record holds fault-memory replies, the
    per-unit scan results (same shape as the vLinker full read-out).
    """
    raw = {k.upper(): bytes.fromhex(v) for k, v in replies.items() if v and len(v) % 2 == 0}
    values: dict[str, Any] = {}
    for req in ALL_REQUESTS:
        p = raw.get(f"{req.tx}:{req.request}".upper())
        if not p or not p.startswith(req.response_prefix):
            continue
        try:
            values.update(req.decoder(p[len(req.response_prefix):]))
        except DecodeError:
            continue
    units: dict[str, Any] | None = None
    if any(k.endswith(":" + DTC_UDS) or k.endswith(":" + DTC_KWP) for k in raw):
        units = {}
        for key, name, tx, rx in ECUS:
            def get(req: str, tx: str = tx) -> bytes | None:
                return raw.get(f"{tx}:{req}")
            unit = {"name": name, "adresse": f"{tx}/{rx}", **dtc_result(get(DTC_UDS), get(DTC_KWP), key)}
            ident = ident_result({did: get(did) for did in ID_REQUESTS})
            if ident:
                unit["antwort"] = True
                unit["kennung"] = ident
            units[key] = unit
    return values, units


# ------------------------------------------------------ passive broadcasts
# EV-CAN messages (OVMS / dalathegreat). Whether they reach the OBD socket of a ZE1 is disputed;
# the ESP logger reports every id it hears, and these are decoded if they show up.
def decode_broadcasts(seen: dict[str, dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {"can_broadcasts": len(seen), "can_broadcast_list": dict(sorted(seen.items()))}

    def data(can_id: str) -> bytes | None:
        info = seen.get(can_id)
        try:
            return bytes.fromhex(info["daten"]) if info else None
        except (KeyError, ValueError):
            return None

    if (d := data("5BC")) and len(d) >= 6:
        g = (d[0] << 2) | (d[1] >> 6)
        if g != 1023:
            out["gids_max" if d[5] & 0x10 else "gids_can"] = g
    if (d := data("1DC")) and len(d) >= 3:
        out["power_limit_out_kw"] = round(((d[0] << 2) | (d[1] >> 6)) / 4.0, 2)
        out["power_limit_in_kw"] = round((((d[1] & 0x3F) << 4) | (d[2] >> 4)) / 4.0, 2)
    if (d := data("55B")) and len(d) >= 2:
        soc = ((d[0] << 2) | (d[1] >> 6)) / 10.0
        if soc <= 100:
            out["soc_can"] = soc
    if (d := data("1DB")) and len(d) >= 4:
        raw = (d[0] << 3) | (d[1] >> 5)
        amps = (raw - 2048 if raw & 0x400 else raw) / 2.0
        out["hv_current_can"] = -amps  # OVMS: positive = discharge; here positive = into the pack
        out["hv_voltage_can"] = ((d[2] << 2) | (d[3] >> 6)) / 2.0
    return out


# --------------------------------------------------------------- ISO-TP / ELM
def parse_elm_lines(lines: list[str], rx: str) -> list[bytes]:
    """Turn ELM327 output (ATH1 ATS0, CAN 11 bit) into raw CAN frames from ``rx``."""
    frames: list[bytes] = []
    rx = rx.upper()
    for raw in lines:
        line = raw.strip().replace(" ", "").upper()
        if len(line) < 5 or not line.startswith(rx):
            continue
        data = line[3:]
        if len(data) % 2:
            continue
        try:
            frames.append(bytes.fromhex(data))
        except ValueError:
            continue
    return frames


def reassemble_isotp(frames: list[bytes]) -> bytes:
    """Reassemble ISO-TP single/first/consecutive frames into one payload."""
    if not frames:
        raise DecodeError("no frames")
    first = frames[0]
    pci = first[0] >> 4
    if pci == 0:  # single frame
        length = first[0] & 0x0F
        return bytes(first[1 : 1 + length])
    if pci != 1:
        raise DecodeError(f"unexpected first PCI {first[0]:02X}")
    length = ((first[0] & 0x0F) << 8) | first[1]
    payload = bytearray(first[2:])
    expected_seq = 1
    for fr in frames[1:]:
        if fr[0] >> 4 != 2:
            continue
        seq = fr[0] & 0x0F
        if seq != expected_seq:
            raise DecodeError(f"ISO-TP sequence {seq} != {expected_seq}")
        payload.extend(fr[1:])
        expected_seq = (expected_seq + 1) & 0x0F
        if len(payload) >= length:
            break
    if len(payload) < length:
        raise DecodeError(f"ISO-TP incomplete {len(payload)}/{length}")
    return bytes(payload[:length])


def decode_reply(req: LeafRequest, lines: list[str]) -> dict[str, Any]:
    """Parse ELM lines for ``req`` and run its decoder."""
    payload = payload_from_lines(lines, req.rx)
    prefix = req.response_prefix
    if payload[:1] == b"\x7f":
        raise DecodeError(f"{req.key}: negative response {payload.hex()}")
    if not payload.startswith(prefix):
        raise DecodeError(f"{req.key}: unexpected reply {payload[:4].hex()}")
    return req.decoder(payload[len(prefix) :])
