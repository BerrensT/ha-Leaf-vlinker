"""Tyre pressure trend, consumption statistics, DC fast charges and load analysis.

Pure Python, no HA imports. All state is a plain dict so the coordinator can keep
it in the HA store.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from statistics import median
from typing import Any

# ------------------------------------------------------------------ tyres
WHEELS = ("fl", "fr", "rl", "rr")
WHEEL_NAMES = {"fl": "vorne links", "fr": "vorne rechts", "rl": "hinten links", "rr": "hinten rechts"}
KEEP_TYRE_TRIPS = 120
TYRE_TRIP_GAP_S = 1200  # readings further apart belong to different trips
TYRE_MIN_SAMPLES = 3  # readings per wheel before a trip counts
LEAK_DROP_BAR = 0.15  # a wheel lost this much against the other three (normalised to 20 °C)
LEAK_RATE_BAR_MONTH = 0.12  # and/or it loses this much per 30 days faster than the others
LOW_BAR = 2.0  # normalised pressure below this = low (Leaf ZE1 placard 2.5 bar)
BAR_ATM = 1.013


def normalize_bar(p: float, temp_c: float | None, ref_c: float = 20.0) -> float:
    """Gauge pressure converted to ``ref_c`` (gas law on the absolute pressure)."""
    if temp_c is None:
        return round(p, 3)
    return round((p + BAR_ATM) * (ref_c + 273.15) / (temp_c + 273.15) - BAR_ATM, 3)


def _slope_per_30d(points: list[tuple[datetime, float]]) -> float | None:
    if len(points) < 5:
        return None
    t0 = points[0][0]
    xs = [(t - t0).total_seconds() / 86400.0 for t, _ in points]
    if xs[-1] - xs[0] < 10:
        return None
    n = len(xs)
    mx = sum(xs) / n
    my = sum(v for _, v in points) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx == 0:
        return None
    slope = sum((x - mx) * (v - my) for x, (_, v) in zip(xs, points)) / sxx
    return round(slope * 30.0, 3)


class TyreMonitor:
    """Averages the four pressures per trip and looks for a wheel that slowly loses air.

    The car only reports pressures while driving. Each trip is averaged and normalised
    to 20 °C with the outside temperature, then every wheel is compared with the other
    three: a slow leak shows as a growing gap, even when the weather changes all four.
    """

    def __init__(self, state: dict[str, Any] | None = None) -> None:
        state = state or {}
        self.trips: list[dict[str, Any]] = state.get("trips", [])
        self.acc: dict[str, Any] | None = state.get("acc")
        self.warned: list[str] = state.get("warned", [])

    def as_dict(self) -> dict[str, Any]:
        return {"trips": self.trips, "acc": self.acc, "warned": self.warned}

    def add_reading(self, values: dict[str, Any], temp_c: float | None, now: datetime) -> None:
        got = {w: values.get(f"tyre_{w}") for w in WHEELS if values.get(f"tyre_{w}")}
        if not got:
            return
        if self.acc is not None and (now - datetime.fromisoformat(self.acc["last"])).total_seconds() > TYRE_TRIP_GAP_S:
            self.finish()
        if self.acc is None:
            self.acc = {"start": now.isoformat(timespec="seconds"), "last": now.isoformat(), "sum": {}, "n": {},
                        "t_sum": 0.0, "t_n": 0}
        acc = self.acc
        acc["last"] = now.isoformat()
        for w, p in got.items():
            acc["sum"][w] = acc["sum"].get(w, 0.0) + p
            acc["n"][w] = acc["n"].get(w, 0) + 1
        if temp_c is not None:
            acc["t_sum"] += temp_c
            acc["t_n"] += 1

    def finish(self) -> dict[str, Any] | None:
        """Close the trip in progress; returns the stored trip average or None."""
        acc, self.acc = self.acc, None
        if not acc or any(acc["n"].get(w, 0) < TYRE_MIN_SAMPLES for w in WHEELS):
            return None
        temp = round(acc["t_sum"] / acc["t_n"], 1) if acc["t_n"] else None
        trip = {"zeit": acc["start"], "temp": temp}
        for w in WHEELS:
            raw = acc["sum"][w] / acc["n"][w]
            trip[w] = normalize_bar(raw, temp)
            trip[f"{w}_roh"] = round(raw, 2)
        self.trips = (self.trips + [trip])[-KEEP_TYRE_TRIPS:]
        return trip

    def analyze(self, now: datetime) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Current assessment and the wheels whose warning is new (for the event)."""
        trips = self.trips
        out: dict[str, Any] = {"fahrten": len(trips), "warnung": None, "raeder": {}, "befund": []}
        if len(trips) < 3:
            out["hinweis"] = "Noch zu wenige Fahrten mit Reifendruck (mindestens 3)"
            return out, []
        recent = trips[-3:]
        cutoff = now - timedelta(days=14)
        old = [t for t in trips if datetime.fromisoformat(t["zeit"]) < cutoff] or trips[:5]
        warn: list[str] = []
        rates: dict[str, float | None] = {}
        for w in WHEELS:
            rates[w] = _slope_per_30d(
                [(datetime.fromisoformat(t["zeit"]), t[w]) for t in trips
                 if datetime.fromisoformat(t["zeit"]) >= now - timedelta(days=60)])
        for w in WHEELS:
            others = [o for o in WHEELS if o != w]

            def gap(t: dict[str, Any], w: str = w, others: list[str] = others) -> float:
                return t[w] - sum(t[o] for o in others) / 3.0

            now_p = round(median(t[w] for t in recent), 2)
            gap_now = median(gap(t) for t in recent)
            gap_base = median(gap(t) for t in old)
            drop = round(gap_base - gap_now, 2)
            rate = rates[w]
            other_rates = [r for o, r in rates.items() if o != w and r is not None]
            rel_rate = round(rate - median(other_rates), 3) if rate is not None and other_rates else None
            reasons = []
            if drop >= LEAK_DROP_BAR:
                reasons.append(f"{drop:.2f} bar weniger als die anderen Räder im Vergleich zu früher")
            if rate is not None and rate <= -LEAK_RATE_BAR_MONTH and (rel_rate is None or rel_rate <= -0.08):
                reasons.append(f"verliert {abs(rate):.2f} bar je 30 Tage")
            if now_p < LOW_BAR:
                reasons.append(f"nur {now_p:.2f} bar (bei 20 °C)")
            out["raeder"][WHEEL_NAMES[w]] = {
                "druck_20c_bar": now_p,
                "abweichung_zu_anderen_bar": round(gap_now, 2),
                "veraenderung_bar": -drop,
                "bar_je_30_tage": rate,
            }
            if reasons:
                warn.append(w)
                out["befund"].append(f"Reifen {WHEEL_NAMES[w]}: " + ", ".join(reasons))
        out["warnung"] = bool(warn)
        out["letzte_fahrt"] = trips[-1]["zeit"]
        new = [w for w in warn if w not in self.warned]
        self.warned = warn
        events = [{"rad": WHEEL_NAMES[w], **out["raeder"][WHEEL_NAMES[w]], "befund": out["befund"]} for w in new]
        return out, events


# ------------------------------------------------------------- consumption
TEMP_BUCKETS = ((-60, 0, "unter 0 °C"), (0, 5, "0 bis 5 °C"), (5, 10, "5 bis 10 °C"), (10, 15, "10 bis 15 °C"),
                (15, 20, "15 bis 20 °C"), (20, 25, "20 bis 25 °C"), (25, 70, "über 25 °C"))
SPEED_BUCKETS = ((0, 30, "unter 30 km/h"), (30, 50, "30 bis 50 km/h"), (50, 70, "50 bis 70 km/h"),
                 (70, 90, "70 bis 90 km/h"), (90, 400, "über 90 km/h"))
KEEP_TRIPS = 300
WINTER_C = 5.0  # trips below this outside temperature count as winter
WINTER_REF_C = 0.0  # temperature the regression is read at when there are no winter trips yet
SOC_USABLE = 85.0  # % of the pack between a full charge (96 % BMS) and 0 % on the dash (11 % BMS)


def trip_record(data: dict[str, Any]) -> dict[str, Any] | None:
    """Reduce a finished trip (tracker event) to what the statistics need."""
    km, kwh, minutes = data.get("km"), data.get("kwh"), data.get("dauer_min")
    if not km or km < 2 or kwh is None or kwh <= 0 or not minutes:
        return None
    per100 = kwh / km * 100.0
    if not 5 <= per100 <= 45:
        return None
    return {
        "zeit": data.get("ende"),
        "km": round(km, 1),
        "kwh": round(kwh, 2),
        "temp": data.get("temp_aussen"),
        "v": round(km / (minutes / 60.0), 1),
        "klima": data.get("kwh_klima"),
    }


def _bucket(trips: list[dict[str, Any]], key: str, buckets: tuple) -> list[dict[str, Any]]:
    rows = []
    for lo, hi, name in buckets:
        sel = [t for t in trips if t.get(key) is not None and lo <= t[key] < hi]
        km = sum(t["km"] for t in sel)
        if km < 5:
            continue
        kwh = sum(t["kwh"] for t in sel)
        klima = sum(t.get("klima") or 0.0 for t in sel)
        rows.append({
            "bereich": name,
            "kwh_100km": round(kwh / km * 100.0, 1),
            "davon_heizung_klima": round(klima / km * 100.0, 1) if any(t.get("klima") is not None for t in sel) else None,
            "km": round(km),
            "fahrten": len(sel),
        })
    return rows


def _weighted_regression(trips: list[dict[str, Any]]) -> tuple[float, float] | None:
    """kWh/100 km = a + b * temperature, weighted by km."""
    pts = [(t["temp"], t["kwh"] / t["km"] * 100.0, t["km"]) for t in trips if t.get("temp") is not None]
    if len(pts) < 5:
        return None
    temps = [p[0] for p in pts]
    if max(temps) - min(temps) < 8:
        return None
    w = sum(p[2] for p in pts)
    mx = sum(p[0] * p[2] for p in pts) / w
    my = sum(p[1] * p[2] for p in pts) / w
    sxx = sum(p[2] * (p[0] - mx) ** 2 for p in pts)
    if sxx == 0:
        return None
    b = sum(p[2] * (p[0] - mx) * (p[1] - my) for p in pts) / sxx
    return my - b * mx, b


def consumption_stats(trips: list[dict[str, Any]], capacity_kwh: float | None) -> dict[str, Any]:
    """Consumption by outside temperature, average speed and climate share, plus a winter range."""
    km = sum(t["km"] for t in trips)
    out: dict[str, Any] = {"fahrten": len(trips), "km": round(km), "kwh_100km": None, "winter": {}}
    if km < 10:
        return out
    kwh = sum(t["kwh"] for t in trips)
    out["kwh_100km"] = round(kwh / km * 100.0, 1)
    out["nach_temperatur"] = _bucket(trips, "temp", TEMP_BUCKETS)
    out["nach_geschwindigkeit"] = _bucket(trips, "v", SPEED_BUCKETS)
    with_klima = [t for t in trips if t.get("klima") is not None]
    if with_klima:
        out["heizung_klima_anteil_prozent"] = round(
            sum(t["klima"] for t in with_klima) / max(0.01, sum(t["kwh"] for t in with_klima)) * 100.0, 1)
    winter = [t for t in trips if t.get("temp") is not None and t["temp"] < WINTER_C]
    wkm = sum(t["km"] for t in winter)
    cons = None
    if wkm >= 30:
        cons = sum(t["kwh"] for t in winter) / wkm * 100.0
        out["winter"] = {"grundlage": f"{len(winter)} Fahrten unter {WINTER_C:.0f} °C", "km": round(wkm)}
    elif (reg := _weighted_regression(trips)) is not None:
        a, b = reg
        cons = a + b * WINTER_REF_C
        out["winter"] = {"grundlage": f"hochgerechnet auf {WINTER_REF_C:.0f} °C aus {len(trips)} Fahrten",
                         "mehrverbrauch_je_grad_kaelter": round(-b, 2)}
    if cons is not None and 5 <= cons <= 50:
        out["winter"]["kwh_100km"] = round(cons, 1)
        if capacity_kwh:
            usable = capacity_kwh * SOC_USABLE / 100.0
            out["winter"]["nutzbar_kwh"] = round(usable, 1)
            out["winter"]["reichweite_km"] = round(usable / cons * 100.0)
    return out


# --------------------------------------------------------- DC fast charges
KEEP_DC = 30


def dc_summary(charge: dict[str, Any], curve: list[list[Any]]) -> dict[str, Any]:
    """Short record of a DC fast charge: power at SOC marks, temperatures, average power."""
    pts = [p for p in curve if p[1] is not None and p[2] is not None]

    def kw_at(soc: float) -> float | None:
        near = [p for p in pts if abs(p[1] - soc) <= 4]
        return round(max(p[2] for p in near), 1) if near else None

    temps = [p[3] for p in curve if len(p) > 3 and p[3] is not None]
    minutes = charge.get("dauer_min") or 0
    kwh = charge.get("kwh_akku_gemessen") or charge.get("kwh_akku")
    return {
        "start": charge.get("start"),
        "dauer_min": minutes,
        "soc_start": charge.get("soc_start"),
        "soc_ende": charge.get("soc_ende"),
        "kwh": kwh,
        "max_kw": charge.get("max_kw"),
        "mittel_kw": round(kwh / (minutes / 60.0), 1) if kwh and minutes >= 3 else None,
        "kw_bei_30": kw_at(30),
        "kw_bei_50": kw_at(50),
        "kw_bei_70": kw_at(70),
        "temp_start": temps[0] if temps else None,
        "temp_max": charge.get("max_temp"),
        "temp_anstieg": round(temps[-1] - temps[0], 1) if len(temps) >= 2 else None,
        "km_stand": charge.get("km_stand"),
    }


# ----------------------------------------------------------- load analysis
LOAD_MIN_DELTA_A = 60.0  # current step between rest and load
LOAD_REST_MAX_A = 15.0
LOAD_REST_MAX_AGE_S = 4 * 3600
LOAD_ALPHA = 0.2
LOAD_EXTRA_MOHM = 0.3  # extra resistance of a cell (group) against the median that counts as weak
LOAD_MIN_CAPTURES = 5


def load_capture(rest: dict[str, Any] | None, cells: list[int | None], amps: float, volts: float,
                 now: datetime) -> dict[str, Any] | None:
    """Compare the cells under load with the last cells at rest.

    ``amps`` is the pack current during the capture (negative = discharge). The common
    part of the voltage drop (SOC change, pack resistance) is the median; what a cell
    drops more than the median, divided by the current step, is its extra resistance.
    """
    valid = [c for c in cells if c is not None]
    if len(valid) < len(cells) // 2:
        return None
    med_load = median(valid)
    lo, hi = min(valid), max(valid)
    weakest = cells.index(lo) + 1
    res: dict[str, Any] = {
        "zeit": now.isoformat(timespec="seconds"),
        "strom_a": round(amps, 1),
        "spannung_v": round(volts, 1),
        "spreizung_mv": hi - lo,
        "schwaechste_zelle": weakest,
        "schwaechste_unter_median_mv": round(med_load - lo, 1),
    }
    if not rest:
        return res
    age = (now - datetime.fromisoformat(rest["zeit"])).total_seconds()
    di = rest["strom_a"] - amps
    if not 0 <= age <= LOAD_REST_MAX_AGE_S or abs(rest["strom_a"]) > LOAD_REST_MAX_A or di < LOAD_MIN_DELTA_A:
        return res
    drops = [None if (r is None or c is None) else r - c for r, c in zip(rest["zellen"], cells)]
    vd = [d for d in drops if d is not None]
    if len(vd) < len(cells) // 2:
        return res
    med_drop = median(vd)
    res["extra_mohm"] = [None if d is None else round((d - med_drop) / di, 3) for d in drops]
    res["zellwiderstand_median_mohm"] = round(med_drop / di, 3)
    res["stromsprung_a"] = round(di, 1)
    return res


def update_load_stats(stats: dict[str, Any] | None, capture: dict[str, Any]) -> dict[str, Any]:
    """Running average (EMA) of every cell's extra resistance, plus the latest capture."""
    stats = stats or {"n": 0, "ema": None, "spreizung": [], "letzte": None}
    stats["letzte"] = {k: v for k, v in capture.items() if k != "extra_mohm"}
    stats["spreizung"] = (stats["spreizung"] + [[capture["zeit"], capture["spreizung_mv"], capture["strom_a"]]])[-50:]
    extra = capture.get("extra_mohm")
    if extra:
        if stats["ema"] is None:
            stats["ema"] = [e if e is not None else 0.0 for e in extra]
        else:
            stats["ema"] = [
                round(old if e is None else old * (1 - LOAD_ALPHA) + e * LOAD_ALPHA, 3)
                for old, e in zip(stats["ema"], extra)
            ]
        stats["n"] += 1
    return stats


def weak_cells_under_load(stats: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not stats or stats.get("n", 0) < LOAD_MIN_CAPTURES or not stats.get("ema"):
        return []
    out = [{"zelle": i + 1, "mehr_widerstand_mohm": e} for i, e in enumerate(stats["ema"]) if e >= LOAD_EXTRA_MOHM]
    return sorted(out, key=lambda x: -x["mehr_widerstand_mohm"])


# ------------------------------------------------- DC power forecast (rapid gate)
# Typical power of a 40 kWh Leaf (ZE1) around 50 % SOC by pack temperature (rough community
# values; the pack has no active cooling, so a warm pack is throttled hard).
DC_TYPICAL = ((0.0, 20.0), (10.0, 30.0), (20.0, 42.0), (30.0, 45.0), (35.0, 38.0), (40.0, 30.0),
              (45.0, 22.0), (50.0, 15.0), (55.0, 10.0))
DC_WARN_C = 35.0
DC_HARD_C = 45.0


def _interp(table: tuple[tuple[float, float], ...], x: float) -> float:
    if x <= table[0][0]:
        return table[0][1]
    for (x0, y0), (x1, y1) in zip(table, table[1:], strict=False):
        if x <= x1:
            return y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    return table[-1][1]


def dc_forecast(charges: list[dict[str, Any]], temp: float | None) -> dict[str, Any] | None:
    """Expected DC fast-charge power at the current pack temperature.

    The typical curve is scaled by how the own fast charges compared with it (median ratio of
    the power at 50 % SOC, or the mean power), once there are at least three of them.
    """
    if temp is None:
        return None
    pts = [(c["temp_start"], c.get("kw_bei_50") or c.get("mittel_kw")) for c in charges
           if c.get("temp_start") is not None and (c.get("kw_bei_50") or c.get("mittel_kw"))]
    kw = _interp(DC_TYPICAL, temp)
    basis = "typische Werte Leaf 40 kWh"
    if len(pts) >= 3:
        factor = min(1.5, max(0.5, median(p / _interp(DC_TYPICAL, t) for t, p in pts)))
        kw *= factor
        basis = f"eigene Schnellladungen ({len(pts)})"
    stage = "normal" if temp < DC_WARN_C else "gedrosselt" if temp < DC_HARD_C else "stark_gedrosselt"
    return {"kw": round(kw), "akkutemperatur": temp, "stufe": stage, "grundlage": basis}


# ------------------------------------------------------ battery lifetime
LIFE_END_SOH = 70.0


def lifetime_forecast(soh: float | None, km: float | None, trend_10k: float | None,
                      history: list[dict[str, Any]], qc: int | None, ac: int | None) -> dict[str, Any] | None:
    """When the pack reaches 70 % SOH: by odometer and, with enough history, by year.

    Uses the own SOH trend per 10 000 km once it is plausible, else the loss since new.
    Linear, so only a rough guide (packs usually lose faster early on).
    """
    if soh is None or not km or km < 5000 or soh <= LIFE_END_SOH:
        return None
    since_new = (100.0 - soh) / (km / 10000.0)
    trend_ok = trend_10k is not None and 0.2 <= trend_10k <= 10
    loss = trend_10k if trend_ok else since_new
    if loss < 0.05:
        return None
    km_end = km + (soh - LIFE_END_SOH) / loss * 10000.0
    out: dict[str, Any] = {
        "km_bei_70": int(round(km_end, -3)),
        "verlust_je_10000km": round(loss, 2),
        "grundlage": "eigener Trend" if trend_ok else "Verlust seit neu",
        "schnellladeanteil_prozent": round(qc / (qc + ac) * 100) if qc is not None and ac and qc + ac > 0 else None,
    }
    pts = [(h["datum"], h["km"]) for h in history if h.get("km") is not None and h.get("datum")]
    if len(pts) >= 2:
        d0, d1 = datetime.fromisoformat(pts[0][0]), datetime.fromisoformat(pts[-1][0])
        days = (d1 - d0).days
        if days >= 30 and pts[-1][1] > pts[0][1]:
            per_year = (pts[-1][1] - pts[0][1]) / days * 365
            out["km_pro_jahr"] = int(round(per_year, -2))
            out["jahr_bei_70"] = round(d1.year + d1.timetuple().tm_yday / 365 + (km_end - km) / per_year, 1)
    hot = [h for h in history if h.get("temp") is not None]
    if len(hot) >= 10:
        out["tage_ueber_30_grad_prozent"] = round(sum(1 for h in hot if h["temp"] >= 30) / len(hot) * 100)
    return out


# ------------------------------------------------------------ range today (weather)
# Typical Leaf ZE1 consumption (kWh/100 km, mixed driving incl. heating) over the outside temperature.
TYPICAL_CONSUMPTION = ((-10, 23.0), (0, 20.0), (5, 18.5), (10, 17.0), (15, 15.5), (20, 14.5), (25, 14.5),
                       (30, 15.5), (35, 17.0))


def range_model(trips: list[dict[str, Any]], capacity_kwh: float | None, temp: float | None) -> dict[str, Any] | None:
    """Consumption expected at ``temp`` (forecast of today) and the usable energy of a full battery.

    Own trips first (regression over the temperature, then the matching temperature band),
    otherwise the typical Leaf curve scaled to the own average consumption.
    """
    if temp is None or not capacity_kwh:
        return None
    cons = basis = None
    if (reg := _weighted_regression(trips)) is not None:
        cons, basis = reg[0] + reg[1] * temp, f"eigene Fahrten (Temperaturverlauf, {len(trips)} Fahrten)"
    else:
        for lo, hi, name in TEMP_BUCKETS:
            if lo <= temp < hi:
                row = next((r for r in _bucket(trips, "temp", TEMP_BUCKETS) if r["bereich"] == name), None)
                if row and row["km"] >= 30:
                    cons, basis = row["kwh_100km"], f"eigene Fahrten bei {name}"
                break
    if cons is None:
        cons, basis = _interp(TYPICAL_CONSUMPTION, temp), "typischer Leaf-Verbrauch"
        with_temp = [t for t in trips if t.get("temp") is not None and t.get("km")]
        km = sum(t["km"] for t in with_temp)
        if km >= 50:
            own = sum(t["kwh"] for t in with_temp) / km * 100.0
            mean_t = sum(t["temp"] * t["km"] for t in with_temp) / km
            scale = min(1.5, max(0.7, own / _interp(TYPICAL_CONSUMPTION, mean_t)))
            cons, basis = cons * scale, "typischer Leaf-Verbrauch, an eigene Fahrten angepasst"
    cons = min(40.0, max(8.0, cons))
    return {
        "kwh_100km": round(cons, 1),
        "temperatur": round(temp, 1),
        "nutzbar_kwh_voll": round(capacity_kwh * SOC_USABLE / 100.0, 1),
        "grundlage": basis,
    }


def range_today(model: dict[str, Any] | None, soc_dash: float | None) -> int | None:
    """km left today: usable energy at the dash state of charge / expected consumption."""
    if not model or soc_dash is None:
        return None
    return round(model["nutzbar_kwh_voll"] * max(0.0, min(100.0, soc_dash)) / 100.0 / model["kwh_100km"] * 100.0)
