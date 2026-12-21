"""Values calculated from the readings (pure Python, no HA imports)."""

from __future__ import annotations

from datetime import datetime, timedelta
from statistics import median
from typing import Any

WH_PER_GID = 77.5
SOC_DASH_ZERO = 11.0  # raw (BMS) SOC at which the dash shows 0 % (approx., canair/LeafSpy)
SOC_FULL = 96.0  # raw SOC at the end of a full AC charge
SOC_80 = 79.0  # raw SOC that the dash shows as about 80 %
DEFAULT_CONSUMPTION = 16.0  # kWh/100 km at the battery, used until own trips are known


def usable_kwh(d: dict[str, Any]) -> float | None:
    cap, soc = d.get("capacity_kwh"), d.get("soc")
    if cap is None or soc is None:
        return None
    return round(cap * max(0.0, soc - SOC_DASH_ZERO) / 100.0, 2)


def gids(d: dict[str, Any]) -> int | None:
    e = d.get("energy_kwh")
    return None if e is None else round(e * 1000.0 / WH_PER_GID)


def range_own(d: dict[str, Any], consumption: dict[str, Any] | None) -> tuple[int | None, dict[str, Any]]:
    usable = usable_kwh(d)
    if usable is None or not consumption:
        return None, {"nutzbare_energie_kwh": usable}
    km = round(usable / consumption["kwh_100km"] * 100.0)
    return km, {
        "nutzbare_energie_kwh": usable,
        "verbrauch_kwh_100km": consumption["kwh_100km"],
        "grundlage_km": consumption["km"],
        "grundlage_messungen": consumption["anzahl"],
    }


def charge_forecast(d: dict[str, Any], now: datetime, charging: bool) -> tuple[str | None, dict[str, Any]]:
    """Time when the pack is full, from the remaining energy and the current battery power."""
    p, cap, soc = d.get("hv_power"), d.get("capacity_kwh"), d.get("soc")
    if not charging or p is None or p < 0.3 or cap is None or soc is None:
        return None, {}
    rest = cap * max(0.0, SOC_FULL - soc) / 100.0
    hours = rest / p
    if hours > 48:
        return None, {}
    rest80 = cap * max(0.0, SOC_80 - soc) / 100.0
    attrs = {
        "restdauer_min": round(hours * 60),
        "rest_kwh": round(rest, 2),
        "bis_80_prozent": (now + timedelta(hours=rest80 / p)).isoformat(timespec="minutes") if rest80 > 0 else None,
        "ladeleistung_akku_kw": p,
        "hinweis": "Schätzung mit aktueller Leistung, ohne Abregeln am Ende",
    }
    return (now + timedelta(hours=hours)).isoformat(timespec="seconds"), attrs


def charge_efficiency(d: dict[str, Any], charging: bool) -> float | None:
    """Battery power vs. wallbox power while the Leaf charges on the wallbox (AC Type 2)."""
    p, wb = d.get("hv_power"), d.get("wallbox_kw")
    if not charging or d.get("charge_mode") != "ac_l2" or p is None or wb is None or wb < 0.5 or p <= 0:
        return None
    eff = p / wb * 100.0
    return round(eff, 1) if 50 <= eff <= 100 else None


def full_cycles(d: dict[str, Any], new_kwh: float | None, consumption: dict[str, Any] | None) -> tuple[float | None, dict[str, Any]]:
    km = d.get("odometer")
    if not km or not new_kwh:
        return None, {}
    cons = consumption["kwh_100km"] if consumption else DEFAULT_CONSUMPTION
    cycles = km * cons / 100.0 / new_kwh
    return round(cycles), {
        "verbrauch_kwh_100km": cons,
        "verbrauch_quelle": "eigene Messungen" if consumption else "Annahme",
        "kapazitaet_neu_kwh": round(new_kwh, 1),
        "energie_gesamt_mwh": round(km * cons / 100.0 / 1000.0, 1),
    }


def soh_loss_per_10k(soh: float | None, km: float | None) -> float | None:
    if soh is None or not km or km < 1000:
        return None
    return round((100.0 - soh) / (km / 10000.0), 2)


def trend_per_10k_km(history: list[dict[str, Any]], key: str = "soh", min_km: float = 2000) -> float | None:
    """Linear regression of ``key`` over the odometer (change per 10,000 km)."""
    pts = [(float(h["km"]), float(h[key])) for h in history if h.get("km") is not None and h.get(key) is not None]
    if len(pts) < 5 or pts[-1][0] - pts[0][0] < min_km:
        return None
    n = len(pts)
    mx = sum(x for x, _ in pts) / n
    my = sum(y for _, y in pts) / n
    sxx = sum((x - mx) ** 2 for x, _ in pts)
    if sxx == 0:
        return None
    slope = sum((x - mx) * (y - my) for x, y in pts) / sxx
    return round(slope * 10000.0, 2)


def insulation_check(history: list[dict[str, Any]], current: float | None, min_days: int = 5) -> tuple[bool | None, dict[str, Any]]:
    """Warn when the isolation reading drops clearly below its own long-term median."""
    vals = [h["iso"] for h in history if h.get("iso")]
    if current is None or len(vals) < min_days:
        return None, {"tage": len(vals)}
    med = median(vals)
    ratio = current / med if med else 1.0
    return ratio < 0.6, {"median": med, "verhaeltnis_prozent": round(ratio * 100), "tage": len(vals)}


def dash_soc_attrs(d: dict[str, Any]) -> dict[str, Any]:
    if d.get("soc_dash") is None or d.get("soc") is None:
        return {}
    return {"ladestand_bms": d["soc"], "differenz_zum_bms": round(d["soc_dash"] - d["soc"], 1)}
