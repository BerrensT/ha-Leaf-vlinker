"""Nissan Leaf diagnostic requests and decoders (pure Python, no HA imports).

Facts about the requests and byte positions come from public Leaf CAN
documentation (Dala's Leaf CAN sheets, the OVMS Nissan Leaf module) and
LeafSpy captures. ``payload`` in every decoder is the reassembled ISO-TP
payload WITHOUT the positive-response header (``61 01`` / ``62 12 03`` ...).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

# CAN ids
LBC_TX = "79B"  # Li-ion battery controller (BMS)
LBC_RX = "7BB"
VCM_TX = "797"  # vehicle control module / charger
VCM_RX = "79A"
BCM_TX = "743"  # body control / meter: odometer, tyre pressures
BCM_RX = "763"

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

    out: dict[str, Any] = {
        "generation": generation,
        "hv_current": round(_s(p, 0, 4) / 1024.0, 2),
        "hv_voltage": round(_u(p, 18, 2) / 100.0, 2),
        "hx": round(hx, 2),
        "soc": round(soc_raw / 10000.0, 2),
        "capacity_ah": round(ah_raw / 10000.0, 2),
    }
    out["hv_power"] = round(out["hv_current"] * out["hv_voltage"] / 1000.0, 2)
    if not 0 <= out["soc"] <= 105 or not 0 < out["capacity_ah"] < 250:
        raise DecodeError(f"21 01: implausible values {out}")
    return out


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
    """LBC group 0x61 (ZE1 only): SOH as shown by the car (/100 %)."""
    if len(p) < 4:
        raise DecodeError(f"21 61: unexpected length {len(p)}")
    soh = _u(p, 2, 2) / 100.0
    if not 0 < soh <= 110:
        raise DecodeError(f"21 61: implausible SOH {soh}")
    return {"soh": round(soh, 2)}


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
    return {"ambient_temp": round(p[0] / 2.0 - 40.0, 1)}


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


REQ_GEAR = LeafRequest("gear", VCM_TX, VCM_RX, "221156", decode_gear)
REQ_SPEED = LeafRequest("speed", VCM_TX, VCM_RX, "22121A", _byte("speed", 0.1, True, 2, 1))
REQ_MOTOR_POWER = LeafRequest("motor_power", VCM_TX, VCM_RX, "221146", _byte("motor_power", 40, True, 2))
REQ_RPM = LeafRequest("motor_rpm", VCM_TX, VCM_RX, "221255", _byte("motor_rpm", 1, True, 2))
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


def _dtc_entry(code: str, status: int, ftb: int | None = None) -> dict[str, Any]:
    entry: dict[str, Any] = {"code": code if ftb is None else f"{code}-{ftb:02X}", "status": f"{status:02X}"}
    if code in DTC_TEXT:
        entry["text"] = DTC_TEXT[code]
    return entry


def decode_dtc_uds(p: bytes) -> list[dict[str, Any]]:
    """Payload after ``59 02``: availability mask, then 4 bytes per DTC (3 code + status)."""
    out: list[dict[str, Any]] = []
    for i in range(1, len(p) - 3, 4):
        hi, lo, ftb, status = p[i], p[i + 1], p[i + 2], p[i + 3]
        if (hi, lo, ftb) == (0, 0, 0) or status == 0:
            continue
        entry = _dtc_entry(dtc_code(hi, lo), status, ftb)
        entry["aktiv"] = bool(status & 0x01)  # testFailed
        entry["bestaetigt"] = bool(status & 0x08)  # confirmedDTC (stored)
        entry["vorlaeufig"] = bool(status & 0x04)  # pendingDTC
        out.append(entry)
    return out


def decode_dtc_kwp(p: bytes) -> list[dict[str, Any]]:
    """Payload after ``58``: count, then 3 bytes per DTC (2 code + status)."""
    out: list[dict[str, Any]] = []
    for i in range(1, len(p) - 2, 3):
        hi, lo, status = p[i], p[i + 1], p[i + 2]
        if (hi, lo) == (0, 0):
            continue
        entry = _dtc_entry(dtc_code(hi, lo), status)
        # ISO 14230 status: bit 6/5 = storage state (11 = present now)
        entry["aktiv"] = (status & 0x60) == 0x60
        out.append(entry)
    return out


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


def dtc_result(uds: bytes | None, kwp: bytes | None = None) -> dict[str, Any]:
    """Interpret the fault-memory replies of one unit (None = no answer, b'' = unusable)."""
    result: dict[str, Any] = {"antwort": False}
    for proto, p in (("UDS", uds), ("KWP2000", kwp)):
        if p is None:
            continue
        result["antwort"] = True
        if proto == "UDS" and p[:2] == b"\x59\x02":
            result.update(protokoll=proto, fehler=decode_dtc_uds(p[2:]))
            return result
        if proto == "KWP2000" and p[:1] == b"\x58":
            result.update(protokoll=proto, fehler=decode_dtc_kwp(p[1:]))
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
    REQ_POWER, REQ_CHARGE_MODE, REQ_PLUG, REQ_BATTERY, REQ_12V, REQ_ODO, REQ_OBC,
    *REQ_LIVE, REQ_CELLS, REQ_TEMPS, REQ_SHUNTS, REQ_AMBIENT, *REQ_MODES,
    REQ_SOH, REQ_QC, REQ_L1L2, REQ_VIN, *REQ_TYRES,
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
            unit = {"name": name, "adresse": f"{tx}/{rx}", **dtc_result(get(DTC_UDS), get(DTC_KWP))}
            ident = ident_result({did: get(did) for did in ID_REQUESTS})
            if ident:
                unit["antwort"] = True
                unit["kennung"] = ident
            units[key] = unit
    return values, units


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
