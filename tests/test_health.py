from datetime import date, timedelta

import pytest

from custom_components.leaf_vlinker import health


def test_bars():
    assert health.capacity_bars(95) == 12
    assert health.capacity_bars(84.9) == 11
    assert health.capacity_bars(78.8) == 11
    assert health.capacity_bars(78.7) == 10
    assert health.capacity_bars(40) == 4


def test_guess_new_ah():
    assert health.guess_new_ah("ZE1", 104) == 115
    assert health.guess_new_ah("ZE1", 160) == 176
    assert health.guess_new_ah("AZE0", 60) == 66
    assert health.guess_new_ah("AZE0", 72) == 79


def test_weak_cells_and_diagnose():
    cells = [3950] * 96
    cells[10] = 3905  # 45 mV low
    d = {"generation": "ZE1", "capacity_ah": 103.5, "soh": 91.2, "soc": 80, "cells_mv": cells,
         "cell_delta_mv": 45, "temp_min": 12, "temp_max": 14, "hx": 88}
    r = health.diagnose(d, None, 95.0, {"pro_jahr": -1.8})
    assert r["soh_calc"] == 90.0
    assert r["capacity_bars"] == 12
    assert r["weak_cells"][0]["zelle"] == 11
    assert r["health_parts"]["balance"] == "befriedigend"
    assert r["health_rating"] == "auffaellig"  # weak cell dominates
    assert any("Nr. 11" in x for x in r["health_reasons"])


def test_good_pack():
    cells = [3950 + (i % 3) for i in range(96)]
    d = {"generation": "ZE1", "capacity_ah": 110, "soc": 60, "cells_mv": cells, "cell_delta_mv": 2, "temp_min": 18, "temp_max": 20}
    r = health.diagnose(d, 115, None, {})
    assert r["soh_best"] == pytest.approx(95.7)
    assert r["health_rating"] == "sehr_gut"


def test_resistance():
    # 100 mΩ pack: 380 V at -10 A, 375 V at -60 A
    samples = []
    for k in range(6):
        samples += [(380.0, -10.0), (375.0, -60.0)]
    assert health.internal_resistance(samples) == pytest.approx(100.0)
    assert health.resistance_pair((380, -10), (379.9, -12)) is None


def test_trend_and_forecast():
    hist = []
    d0 = date(2026, 1, 1)
    for i in range(0, 200, 10):
        hist = health.add_daily(hist, d0 + timedelta(days=i), {"soh": 90 - i * 0.01, "ah": 100})
    t = health.trend(hist, "soh")
    assert t["pro_jahr"] == pytest.approx(-3.65, abs=0.01)
    assert t["prognose_70"].startswith("20")
    assert health.trend(hist[:3], "soh") == {}
    hist2 = health.add_daily(hist, d0 + timedelta(days=190), {"soh": 1})
    assert len(hist2) == len(hist)  # same day replaced
