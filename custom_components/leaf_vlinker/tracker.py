"""Trip, charge and long-term cell tracking (pure Python, no HA imports)."""

from __future__ import annotations

from datetime import datetime
from statistics import median
from typing import Any

MAX_CURVE_POINTS = 400


def _minutes(a: str, b: datetime) -> float:
    return round((b - datetime.fromisoformat(a)).total_seconds() / 60.0, 1)


class Tracker:
    """Detects trips and charging sessions from successive readings.

    State is a plain dict so it can be persisted in the HA store.
    ``update`` returns a list of finished events: ("fahrt"|"ladung", data).
    """

    def __init__(self, state: dict[str, Any] | None = None) -> None:
        state = state or {}
        self.trip: dict[str, Any] | None = state.get("trip")
        self.charge: dict[str, Any] | None = state.get("charge")
        self.last_trip: dict[str, Any] | None = state.get("last_trip")
        self.last_charge: dict[str, Any] | None = state.get("last_charge")
        self.last: dict[str, Any] = state.get("last", {})

    def as_dict(self) -> dict[str, Any]:
        return {
            "trip": self.trip,
            "charge": self.charge,
            "last_trip": self.last_trip,
            "last_charge": self.last_charge,
            "last": self.last,
        }

    @staticmethod
    def _snap(d: dict[str, Any], now: datetime) -> dict[str, Any]:
        return {
            "zeit": now.isoformat(),
            "km": d.get("odometer"),
            "kwh": d.get("energy_kwh"),
            "soc": d.get("soc"),
        }

    def update(self, d: dict[str, Any], now: datetime) -> list[tuple[str, dict[str, Any]]]:
        """Feed one complete reading (needs at least soc/energy_kwh)."""
        events: list[tuple[str, dict[str, Any]]] = []
        if d.get("energy_kwh") is None:
            return events
        charging = d.get("charge_mode") not in (None, "keine", "unbekannt") or (d.get("obc_power") or 0) > 300
        driving = bool(d.get("power_on")) and not charging

        # ---- charging session
        if charging:
            if self.trip is not None:
                events += self._end_trip(now)
            if self.charge is None:
                self.charge = {"start": self._snap(d, now), "typ": d.get("charge_mode"), "kurve": [], "max_kw": 0.0, "max_temp": None}
            kw = max((d.get("obc_power") or 0) / 1000.0, -(d.get("hv_power") or 0.0))
            self.charge["max_kw"] = round(max(self.charge["max_kw"], kw), 2)
            t = d.get("temp_max")
            if t is not None:
                self.charge["max_temp"] = t if self.charge["max_temp"] is None else max(self.charge["max_temp"], t)
            if d.get("charge_mode") == "dc_schnell":
                self.charge["typ"] = "dc_schnell"
            curve = self.charge["kurve"]
            curve.append([_minutes(self.charge["start"]["zeit"], now), d.get("soc"), round(kw, 2), t])
            if len(curve) > MAX_CURVE_POINTS:
                del curve[1::2]  # thin out, keep shape
        elif self.charge is not None:
            events += self._end_charge(now)

        # ---- trip
        if driving and self.trip is None:
            self.trip = {"start": self._snap(d, now)}
        self.last = self._snap(d, now)
        return events

    def session_ended(self, now: datetime) -> list[tuple[str, dict[str, Any]]]:
        """The car went to sleep / connection closed: close open trip or charge."""
        events: list[tuple[str, dict[str, Any]]] = []
        if self.trip is not None:
            events += self._end_trip(now)
        if self.charge is not None:
            events += self._end_charge(now)
        return events

    def _end_trip(self, now: datetime) -> list[tuple[str, dict[str, Any]]]:
        start, end, self.trip = self.trip["start"], self.last, None
        if not end or start["kwh"] is None or end.get("kwh") is None:
            return []
        km = None
        if start.get("km") is not None and end.get("km") is not None:
            km = end["km"] - start["km"]
        kwh = round(start["kwh"] - end["kwh"], 2)
        if (km is not None and km < 1) or (km is None and abs(kwh) < 0.2):
            return []  # switched on while parked (e.g. pre-heating): not a trip
        data = {
            "start": start["zeit"],
            "ende": end["zeit"],
            "dauer_min": _minutes(start["zeit"], datetime.fromisoformat(end["zeit"])),
            "km": km,
            "kwh": kwh,
            "kwh_100km": round(kwh / km * 100.0, 1) if km and km >= 1 else None,
            "soc_start": start["soc"],
            "soc_ende": end["soc"],
            "km_stand": end.get("km"),
        }
        self.last_trip = data
        return [("fahrt", data)]

    def _end_charge(self, now: datetime) -> list[tuple[str, dict[str, Any]]]:
        ch, end, self.charge = self.charge, self.last, None
        start = ch["start"]
        if not end or start["kwh"] is None or end.get("kwh") is None:
            return []
        kwh = round(end["kwh"] - start["kwh"], 2)
        if kwh < 0.2:
            return []
        data = {
            "start": start["zeit"],
            "ende": end["zeit"],
            "dauer_min": _minutes(start["zeit"], datetime.fromisoformat(end["zeit"])),
            "kwh_akku": kwh,
            "soc_start": start["soc"],
            "soc_ende": end["soc"],
            "typ": ch["typ"],
            "max_kw": ch["max_kw"],
            "max_temp": ch["max_temp"],
            "km_stand": end.get("km"),
        }
        self.last_charge = {**data, "kurve": ch["kurve"]}
        return [("ladung", data)]


# ------------------------------------------------------------ cell statistics
def update_cell_stats(stats: dict[str, Any] | None, cells: list[int | None], alpha: float = 0.1) -> dict[str, Any]:
    """Long-term per-cell deviation (EMA, mV vs pack median) and 'weakest' counts."""
    stats = stats or {"n": 0, "ema": [0.0] * len(cells), "weakest": [0] * len(cells)}
    valid = [c for c in cells if c is not None]
    if len(valid) < len(cells) // 2:
        return stats
    med = median(valid)
    first = stats["n"] == 0
    for i, c in enumerate(cells):
        if c is None:
            continue
        dev = c - med
        stats["ema"][i] = round(dev if first else stats["ema"][i] * (1 - alpha) + dev * alpha, 2)
    weakest = min(range(len(cells)), key=lambda i: cells[i] if cells[i] is not None else 10**6)
    stats["weakest"][weakest] += 1
    stats["n"] += 1
    return stats


def suspicious_cells(stats: dict[str, Any] | None, ema_mv: float = -12.0, min_samples: int = 10) -> list[dict[str, Any]]:
    """Cells that are persistently low (EMA below ``ema_mv``) or very often the weakest."""
    if not stats or stats["n"] < min_samples:
        return []
    n = stats["n"]
    out = []
    for i, (ema, cnt) in enumerate(zip(stats["ema"], stats["weakest"])):
        share = cnt / n
        if ema <= ema_mv or share >= 0.4:
            out.append({"zelle": i + 1, "abweichung_mv": ema, "anteil_schwaechste": round(share * 100)})
    return sorted(out, key=lambda x: x["abweichung_mv"])
