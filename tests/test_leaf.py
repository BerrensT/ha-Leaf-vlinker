"""Decoder tests with real captures (OVMS / Dala sheets)."""

import pytest

from custom_components.leaf_vlinker import leaf

ZE1_2101 = [
    "7BB10356101FFFFFC18",
    "7BB2102AFFFFFFB62FF",
    "7BB22FFF0DD0B1C30D4",
    "7BB23951D3306039500",
    "7BB24017000269A000C",
    "7BB2544B500110BB880",
    "7BB260001FFFFFB62FF",
    "7BB27FFFCAA01ADFFFF",
]


def frames_for(payload: bytes, rx: str = "7BB") -> list[str]:
    """Build ELM lines (ATH1 ATS0) for an ISO-TP payload."""
    if len(payload) <= 7:
        return [rx + (bytes([len(payload)]) + payload).ljust(8, b"\xff").hex().upper()]
    out = [rx + (bytes([0x10 | (len(payload) >> 8), len(payload) & 0xFF]) + payload[:6]).hex().upper()]
    rest, seq = payload[6:], 1
    while rest:
        out.append(rx + (bytes([0x20 | seq]) + rest[:7]).ljust(8, b"\xff").hex().upper())
        rest, seq = rest[7:], (seq + 1) & 0x0F
    return out


def test_ze1_battery():
    d = leaf.decode_reply(leaf.REQ_BATTERY, ZE1_2101)
    assert d["generation"] == "ZE1"
    assert d["soc"] == pytest.approx(80.4, abs=0.05)
    assert d["hx"] == pytest.approx(96.5, abs=0.05)
    assert d["capacity_ah"] == pytest.approx(111.71, abs=0.01)
    assert d["hv_voltage"] == pytest.approx(381.73)
    assert d["hv_current"] == pytest.approx(-0.98, abs=0.01)


def test_aze0_battery():
    # OVMS AZE0 capture, 39 bytes after 61 01
    data = bytes.fromhex("0000020d0287" "00000363ffffffff001c" "2af89a892e4b03a4" "005c269a000ecf81" "0009d7b0800001")
    d = leaf.decode_reply(leaf.REQ_BATTERY, frames_for(b"\x61\x01" + data))
    assert d["generation"] == "AZE0"
    assert d["capacity_ah"] == pytest.approx(64.5, abs=0.01)
    assert d["hx"] == pytest.approx(98.82, abs=0.01)
    assert d["hv_voltage"] == pytest.approx(395.61)


def test_cells():
    cells = [3900 + (i % 7) for i in range(96)]
    cells[41] = 3880
    data = b"".join(c.to_bytes(2, "big") for c in cells) + (38070).to_bytes(2, "big") + (38000).to_bytes(2, "big")
    d = leaf.decode_reply(leaf.REQ_CELLS, frames_for(b"\x61\x02" + data))
    assert d["cell_min_mv"] == 3880 and d["cell_min_no"] == 42
    assert d["cell_max_mv"] == 3906
    assert d["cell_delta_mv"] == 26
    assert d["pack_voltage_cells"] == pytest.approx(380.7)
    assert len(d["cells_mv"]) == 96


def test_temps_ze1_and_aze0():
    aze0 = bytes.fromhex("02510c024d0dffffff024d0d0c00")
    d = leaf.decode_reply(leaf.REQ_TEMPS, frames_for(b"\x61\x04" + aze0))
    assert d["temps"] == [12, 13, None, 13]
    ze1 = bytes.fromhex("020D1302031 4FFFFFF020B13130 0FFFFFFFF".replace(" ", "")) + bytes(11)
    d = leaf.decode_reply(leaf.REQ_TEMPS, frames_for(b"\x61\x04" + ze1))
    assert d["temps"] == [19, 20, None, 19]
    assert d["temp_max"] == 20


def test_soh_counters_negative():
    soh = bytes(2) + (9312).to_bytes(2, "big") + bytes(20)
    assert leaf.decode_reply(leaf.REQ_SOH, frames_for(b"\x61\x61" + soh))["soh"] == pytest.approx(93.12)
    qc = leaf.decode_reply(leaf.REQ_QC, frames_for(b"\x62\x12\x03\x00\x0c", "79A"))
    assert qc == {"qc_count": 12}
    with pytest.raises(leaf.DecodeError):
        leaf.decode_reply(leaf.REQ_L1L2, frames_for(b"\x7f\x22\x31", "79A"))
    p = leaf.decode_reply(leaf.REQ_POWER, frames_for(b"\x62\x13\x04\x80", "79A"))
    assert p == {"power_on": True}


def test_isotp_sequence_error():
    lines = list(ZE1_2101)
    del lines[3]
    with pytest.raises(leaf.DecodeError):
        leaf.decode_reply(leaf.REQ_BATTERY, lines)


def test_shunts():
    data = bytes([0xF7] + [0xFF] * 22 + [0xFE])
    assert leaf.decode_reply(leaf.REQ_SHUNTS, frames_for(b"\x61\x06" + data))["shunts_active"] == [1, 96]
