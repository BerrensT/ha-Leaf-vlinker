"""Battery health diagnosis (pure Python, no HA imports)."""

from __future__ import annotations

from datetime import date, timedelta
from statistics import median
from typing import Any

# Rated capacity of a new pack (Ah). 24 kWh 66 Ah, 30 kWh 79 Ah, 40 kWh 115 Ah, 62 kWh 176 Ah.
NEW_PACK_AH = (66.0, 79.0, 115.0, 176.0)

RATINGS = ["sehr_gut", "gut", "befriedigend", "auffaellig", "kritisch"]


def guess_new_ah(generation: str | None, ah: float | None) -> float:
    """Best guess for the new-pack capacity when not configured."""
    if ah is None:
        return 115.0
    if generation == "ZE1":
        return 176.0 if ah > 125 else 115.0
    return 79.0 if ah > 68 else 66.0


def capacity_bars(soh: float | None) -> int | None:
    """Capacity bars on the dash (12 = new). First bar drops at 85 %, then every 6.25 %."""
    if soh is None:
        return None
    if soh >= 85:
        return 12
    return max(0, 12 - 1 - int((85 - soh) // 6.25))


def balance_rating(delta_mv: float | None, soc: float | None) -> str | None:
    """Rate cell spread. Spread is naturally larger at low SOC, so allow more there."""
    if delta_mv is None:
        return None
    factor = 1.5 if soc is not None and soc < 30 else 1.0
    if delta_mv <= 15 * factor:
        return "sehr_gut"
    if delta_mv <= 30 * factor:
        return "gut"
    if delta_mv <= 50 * factor:
        return "befriedigend"
    if delta_mv <= 100 * factor:
        return "auffaellig"
    return "kritisch"


def weak_cells(cells: list[int | None] | None, threshold_mv: float = 20.0) -> list[dict[str, Any]]:
    """Cells clearly below the pack median (sorted, weakest first)."""
    if not cells:
        return []
    valid = [c for c in cells if c is not None]
    if len(valid) < 10:
        return []
    med = median(valid)
    out = [
        {"zelle": i + 1, "mv": c, "abweichung_mv": round(c - med, 1)}
        for i, c in enumerate(cells)
        if c is not None and med - c >= threshold_mv
    ]
    return sorted(out, key=lambda x: x["abweichung_mv"])


def temp_rating(tmax: float | None, tmin: float | None) -> str | None:
    if tmax is None:
        return None
    if tmax >= 50:
        return "kritisch"
    if tmax >= 42:
        return "auffaellig"
    if tmax >= 35:
        return "befriedigend"
    if tmin is not None and tmin < 0:
        return "befriedigend"  # cold pack: less power/range, not a defect
    return "gut" if tmax >= 25 else "sehr_gut"


def soh_rating(soh: float | None) -> str | None:
    if soh is None:
        return None
    if soh >= 90:
        return "sehr_gut"
    if soh >= 80:
        return "gut"
    if soh >= 70:
        return "befriedigend"
    if soh >= 60:
        return "auffaellig"
    return "kritisch"


def resistance_pair(a: tuple[float, float], b: tuple[float, float], min_delta_a: float = 20.0) -> float | None:
    """Pack resistance (mΩ) from two (voltage, current) readings with a big current step.

    Current sign: negative = discharge, so R = ΔV/ΔI is positive.
    """
    di = b[1] - a[1]
    if abs(di) < min_delta_a:
        return None
    r = (b[0] - a[0]) / di * 1000.0
    return round(r, 1) if 20 <= r <= 600 else None


def internal_resistance(samples: list[tuple[float, float]], min_delta_a: float = 20.0) -> float | None:
    """Median of the pair estimates of consecutive samples (needs at least 5)."""
    est = [r for a, b in zip(samples, samples[1:]) if (r := resistance_pair(a, b, min_delta_a)) is not None]
    if len(est) < 5:
        return None
    return round(median(est), 1)


def trend(history: list[dict[str, Any]], key: str, min_days: int = 30) -> dict[str, Any]:
    """Linear regression of ``key`` over time. Returns loss per year and a 70 % forecast."""
    pts = [(date.fromisoformat(h["datum"]), float(h[key])) for h in history if h.get(key) is not None]
    if len(pts) < 5:
        return {}
    d0 = pts[0][0]
    xs = [(d - d0).days for d, _ in pts]
    if xs[-1] - xs[0] < min_days:
        return {}
    ys = [y for _, y in pts]
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx == 0:
        return {}
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx  # per day
    out: dict[str, Any] = {"pro_jahr": round(slope * 365.25, 2), "tage": xs[-1] - xs[0], "punkte": n}
    if key == "soh" and slope < 0:
        current = my + slope * (xs[-1] - mx)
        if current > 70:
            days = (70 - current) / slope
            out["prognose_70"] = (pts[-1][0] + timedelta(days=round(days))).isoformat()
    return out


def add_daily(history: list[dict[str, Any]], today: date, values: dict[str, Any], keep: int = 1100) -> list[dict[str, Any]]:
    """Keep one sample per day (latest wins) for long-term trends."""
    entry = {"datum": today.isoformat(), **values}
    hist = [h for h in history if h.get("datum") != entry["datum"]]
    hist.append(entry)
    hist.sort(key=lambda h: h["datum"])
    return hist[-keep:]


def diagnose(data: dict[str, Any], new_ah: float | None, resistance_mohm: float | None,
             soh_trend: dict[str, Any]) -> dict[str, Any]:
    """Overall rating with German reasons."""
    ah = data.get("capacity_ah")
    new = new_ah or guess_new_ah(data.get("generation"), ah)
    soh_calc = round(ah / new * 100.0, 1) if ah else None
    soh = data.get("soh") or soh_calc
    parts = {
        "soh": soh_rating(soh),
        "balance": balance_rating(data.get("cell_delta_mv"), data.get("soc")),
        "temperatur": temp_rating(data.get("temp_max"), data.get("temp_min")),
    }
    weak = weak_cells(data.get("cells_mv"))
    reasons: list[str] = []
    if soh is not None:
        reasons.append(f"SOH {soh:.1f} % ({capacity_bars(soh)} von 12 Balken)")
    if data.get("cell_delta_mv") is not None:
        reasons.append(f"Zellspreizung {data['cell_delta_mv']} mV")
    if weak:
        reasons.append("Schwache Zellen: " + ", ".join(f"Nr. {w['zelle']} ({w['abweichung_mv']} mV)" for w in weak[:5]))
        parts["zellen"] = "kritisch" if weak[0]["abweichung_mv"] <= -60 else "auffaellig"
    if data.get("temp_max") is not None:
        reasons.append(f"Akku {data.get('temp_min')}–{data['temp_max']} °C")
    if resistance_mohm is not None:
        reasons.append(f"Innenwiderstand ca. {resistance_mohm} mΩ")
    if soh_trend.get("pro_jahr") is not None:
        reasons.append(f"Trend {soh_trend['pro_jahr']:+.2f} %-Punkte/Jahr")
    if data.get("hx") is not None and soh is not None and data["hx"] < soh - 25:
        reasons.append(f"Hx {data['hx']:.0f} % deutlich unter SOH")

    rated = [p for p in parts.values() if p is not None]
    overall = max(rated, key=RATINGS.index) if rated else None
    return {
        "health_rating": overall,
        "health_parts": parts,
        "health_reasons": reasons,
        "soh_calc": soh_calc,
        "soh_best": soh,
        "new_ah": new,
        "capacity_bars": capacity_bars(soh),
        "weak_cells": weak,
        "weak_cells_count": len(weak),
        "balance_rating": parts["balance"],
    }
