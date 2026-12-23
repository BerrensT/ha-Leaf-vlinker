"""Trip, charge and long-term cell tracking (pure Python, no HA imports)."""

from __future__ import annotations

from datetime import datetime
from statistics import median
from typing import Any

MAX_CURVE_POINTS = 400
MAX_GAP_S = 180  # energy is only integrated between readings of one session
SEGMENT_GAP_S = 300  # readings further apart belong to different sessions
KEEP_SAMPLES = 20
KEEP_CAPACITY = 10


def _minutes(a: str, b: datetime) -> float:
    return round((b - datetime.fromisoformat(a)).total_seconds() / 60.0, 1)


def _integrate(sess: dict[str, Any], d: dict[str, Any], now: datetime) -> float | None:
    """Advance the energy bookkeeping of a trip/charge. Returns hours since the last reading."""
    prev_t, prev_p = sess.get("_t"), sess.get("_p")
    p = d.get("hv_power")
    sess["_t"], sess["_p"] = now.isoformat(), p
    if prev_t is None or p is None or prev_p is None:
        return None
    dt = (now - datetime.fromisoformat(prev_t)).total_seconds()
    if not 0 < dt <= MAX_GAP_S:
        return None
    sess["sek"] = sess.get("sek", 0.0) + dt
    return dt / 3600.0


def _add(sess: dict[str, Any], key: str, value: float) -> None:
    sess[key] = sess.get(key, 0.0) + value


class Tracker:
    """Detects trips and charging sessions from successive readings.

    State is a plain dict so it can be persisted in the HA store.
    ``update`` returns a list of finished events: ("fahrt"|"ladung", data).
    Power sign: positive = into the pack (charging, regeneration).
    """

    def __init__(self, state: dict[str, Any] | None = None) -> None:
        state = state or {}
        self.trip: dict[str, Any] | None = state.get("trip")
        self.charge: dict[str, Any] | None = state.get("charge")
        self.last_trip: dict[str, Any] | None = state.get("last_trip")
        self.last_charge: dict[str, Any] | None = state.get("last_charge")
        self.last: dict[str, Any] = state.get("last", {})
        self.samples: list[dict[str, Any]] = state.get("samples", [])  # consumption per distance
        self.capacity: list[dict[str, Any]] = state.get("capacity", [])  # measured kWh per 100 % SOC

    def as_dict(self) -> dict[str, Any]:
        return {
            "trip": self.trip,
            "charge": self.charge,
            "last_trip": self.last_trip,
            "last_charge": self.last_charge,
            "last": self.last,
            "samples": self.samples,
            "capacity": self.capacity,
        }

    @staticmethod
    def _snap(d: dict[str, Any], now: datetime) -> dict[str, Any]:
        return {
            "zeit": now.isoformat(),
            "km": d.get("odometer"),
            "kwh": d.get("energy_kwh"),
            "soc": d.get("soc"),
            "qc": d.get("qc_count"),
            "ac": d.get("l1l2_count"),
        }

    # ------------------------------------------------------------ derived
    def consumption(self, last_n: int = 10) -> dict[str, Any] | None:
        """km-weighted consumption (kWh/100 km, battery side) over the latest samples."""
        recent = self.samples[-last_n:]
        km = sum(s["km"] for s in recent)
        if len(recent) < 2 or km < 20:
            return None
        kwh = sum(s["kwh"] for s in recent)
        return {"kwh_100km": round(kwh / km * 100.0, 1), "km": round(km, 1), "anzahl": len(recent)}

    def capacity_measured(self) -> float | None:
        if not self.capacity:
            return None
        return round(median(c["kwh"] for c in self.capacity), 2)

    def _add_sample(self, now: datetime, km: float, kwh: float, source: str) -> None:
        if km < 1 or kwh <= 0 or not 5 <= kwh / km * 100 <= 45:
            return
        self.samples = (self.samples + [{"zeit": now.isoformat(timespec="seconds"), "km": km, "kwh": round(kwh, 2), "quelle": source}])[-KEEP_SAMPLES:]

    def _add_capacity(self, now: datetime, kwh: float, dsoc: float, source: str) -> float | None:
        if dsoc < 10:
            return None
        cap = kwh / dsoc * 100.0
        if not 10 <= cap <= 90:
            return None
        self.capacity = (self.capacity + [{"zeit": now.isoformat(timespec="seconds"), "kwh": round(cap, 2), "soc_spanne": round(dsoc, 1), "quelle": source}])[-KEEP_CAPACITY:]
        return round(cap, 2)

    # ------------------------------------------------------------- update
    def update(self, d: dict[str, Any], now: datetime) -> list[tuple[str, dict[str, Any]]]:
        """Feed one complete reading (needs at least soc/energy_kwh)."""
        events: list[tuple[str, dict[str, Any]]] = []
        if d.get("energy_kwh") is None:
            return events
        charging = d.get("charge_mode") not in (None, "keine", "unbekannt") or (d.get("obc_power") or 0) > 300
        driving = bool(d.get("power_on")) and not charging
        self._segment(d, now, charging)

        # ---- charging session
        if charging:
            if self.trip is not None:
                events += self._end_trip(now)
            if self.charge is None:
                self.charge = {"start": self._snap(d, now), "typ": d.get("charge_mode"), "kurve": [], "max_kw": 0.0,
                               "max_temp": None, "wb_start": d.get("wallbox_kwh")}
            ch = self.charge
            p = d.get("hv_power") or 0.0
            kw = max((d.get("obc_power") or 0) / 1000.0, p)
            ch["max_kw"] = round(max(ch["max_kw"], kw), 2)
            h = _integrate(ch, d, now)
            if h is not None:
                _add(ch, "e_in", max(0.0, (p + ch.get("_pp", p)) / 2) * h)
            ch["_pp"] = p
            if d.get("wallbox_kwh") is not None:
                if ch.get("wb_start") is None:
                    ch["wb_start"] = d["wallbox_kwh"]
                ch["wb_last"] = d["wallbox_kwh"]
            t = d.get("temp_max")
            if t is not None:
                ch["max_temp"] = t if ch["max_temp"] is None else max(ch["max_temp"], t)
            if d.get("charge_mode") == "dc_schnell":
                ch["typ"] = "dc_schnell"
            elif d.get("charge_mode") in ("ac_l1", "ac_l2") and ch["typ"] in (None, "keine", "unbekannt"):
                ch["typ"] = d["charge_mode"]
            curve = ch["kurve"]
            curve.append([_minutes(ch["start"]["zeit"], now), d.get("soc"), round(kw, 2), t])
            if len(curve) > MAX_CURVE_POINTS:
                del curve[1::2]  # thin out, keep shape
        elif self.charge is not None:
            events += self._end_charge(now)

        # ---- trip
        if driving and self.trip is None:
            self.trip = {"start": self._snap(d, now)}
        if driving and self.trip is not None:
            self._trip_energy(self.trip, d, now)
        self.last = self._snap(d, now)
        return events

    def _segment(self, d: dict[str, Any], now: datetime, charging: bool) -> None:
        """Consumption between two sessions (e.g. left home, came back): odometer + energy."""
        prev = self.last
        if not prev or self.trip is not None or charging or prev.get("km") is None or prev.get("kwh") is None:
            return
        if d.get("odometer") is None:
            return
        gap = (now - datetime.fromisoformat(prev["zeit"])).total_seconds()
        dkm = d["odometer"] - prev["km"]
        dkwh = prev["kwh"] - d["energy_kwh"]
        charged = any(
            prev.get(k) is not None and d.get(key) is not None and d[key] != prev[k]
            for k, key in (("qc", "qc_count"), ("ac", "l1l2_count"))
        )
        if gap >= SEGMENT_GAP_S and dkm >= 2 and dkwh > 0.1 and not charged:
            self._add_sample(now, dkm, dkwh, "zwischen_abfragen")

    @staticmethod
    def _trip_energy(trip: dict[str, Any], d: dict[str, Any], now: datetime) -> None:
        p = d.get("hv_power")
        h = _integrate(trip, d, now)
        if d.get("ambient_temp") is not None:
            _add(trip, "t_sum", d["ambient_temp"])
            _add(trip, "t_n", 1)
        if p is not None:
            trip["max_kw"] = round(max(trip.get("max_kw", 0.0), -p), 2)
            trip["max_regen"] = round(max(trip.get("max_regen", 0.0), p), 2)
        v = d.get("hv_voltage")
        if v:
            trip["min_v"] = v if trip.get("min_v") is None else min(trip["min_v"], v)
        if h is None or p is None:
            trip["_pp"] = p
            return
        avg = (p + (trip.get("_pp") if trip.get("_pp") is not None else p)) / 2
        trip["_pp"] = p
        _add(trip, "e_out", max(0.0, -avg) * h)
        _add(trip, "e_regen", max(0.0, avg) * h)
        _add(trip, "e_klima", (d.get("ac_power") or 0) / 1000.0 * h)
        _add(trip, "e_neben", (d.get("aux_power") or 0) / 1000.0 * h)

    def session_ended(self, now: datetime) -> list[tuple[str, dict[str, Any]]]:
        """The car went to sleep / connection closed: close open trip or charge."""
        events: list[tuple[str, dict[str, Any]]] = []
        if self.trip is not None:
            events += self._end_trip(now)
        if self.charge is not None:
            events += self._end_charge(now)
        return events

    def _end_trip(self, now: datetime) -> list[tuple[str, dict[str, Any]]]:
        trip, end, self.trip = self.trip, self.last, None
        start = trip["start"]
        if not end or start["kwh"] is None or end.get("kwh") is None:
            return []
        km = None
        if start.get("km") is not None and end.get("km") is not None:
            km = end["km"] - start["km"]
        kwh = round(start["kwh"] - end["kwh"], 2)
        if (km is not None and km < 1) or (km is None and abs(kwh) < 0.2):
            return []  # switched on while parked (e.g. pre-heating): not a trip
        ende = datetime.fromisoformat(end["zeit"])
        data: dict[str, Any] = {
            "start": start["zeit"],
            "ende": end["zeit"],
            "dauer_min": _minutes(start["zeit"], ende),
            "km": km,
            "kwh": kwh,
            "kwh_100km": round(kwh / km * 100.0, 1) if km and km >= 1 else None,
            "soc_start": start["soc"],
            "soc_ende": end["soc"],
            "km_stand": end.get("km"),
        }
        if trip.get("sek"):
            net = trip.get("e_out", 0.0) - trip.get("e_regen", 0.0)
            data.update(
                kwh_antrieb=round(trip.get("e_out", 0.0), 2),
                kwh_rekuperation=round(trip.get("e_regen", 0.0), 2),
                kwh_netto=round(net, 2),
                kwh_klima=round(trip.get("e_klima", 0.0), 2),
                kwh_nebenverbraucher=round(trip.get("e_neben", 0.0), 2),
                max_kw=trip.get("max_kw"),
                max_rekuperation_kw=trip.get("max_regen"),
                min_spannung=trip.get("min_v"),
                erfasst_prozent=round(min(100.0, trip["sek"] / max(1.0, data["dauer_min"] * 60) * 100)),
            )
        if trip.get("t_n"):
            data["temp_aussen"] = round(trip["t_sum"] / trip["t_n"], 1)
            if data["erfasst_prozent"] >= 80 and start["soc"] is not None and end["soc"] is not None:
                cap = self._add_capacity(ende, net, start["soc"] - end["soc"], "fahrt")
                if cap:
                    data["kapazitaet_gemessen_kwh"] = cap
        if km:
            self._add_sample(ende, km, kwh, "fahrt")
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
        ende = datetime.fromisoformat(end["zeit"])
        data: dict[str, Any] = {
            "start": start["zeit"],
            "ende": end["zeit"],
            "dauer_min": _minutes(start["zeit"], ende),
            "kwh_akku": kwh,
            "soc_start": start["soc"],
            "soc_ende": end["soc"],
            "typ": ch["typ"],
            "max_kw": ch["max_kw"],
            "max_temp": ch["max_temp"],
            "km_stand": end.get("km"),
        }
        covered = ch.get("sek", 0.0) / max(1.0, data["dauer_min"] * 60)
        akku = kwh
        if covered >= 0.8 and ch.get("e_in"):
            akku = round(ch["e_in"], 2)
            data["kwh_akku_gemessen"] = akku
            if start["soc"] is not None and end["soc"] is not None:
                cap = self._add_capacity(ende, ch["e_in"], end["soc"] - start["soc"], "ladung")
                if cap:
                    data["kapazitaet_gemessen_kwh"] = cap
        wb0, wb1 = ch.get("wb_start"), ch.get("wb_last")
        if ch["typ"] == "ac_l2" and wb0 is not None and wb1 is not None:
            wb = wb1 - wb0 if wb1 >= wb0 else wb1  # evcc restarts its counter with a new session
            if wb >= 0.5:
                loss = (1 - akku / wb) * 100.0
                if -3 <= loss <= 45:
                    data["kwh_wallbox"] = round(wb, 2)
                    data["verlust_prozent"] = round(max(0.0, loss), 1)
                    data["verlust_kwh"] = round(max(0.0, wb - akku), 2)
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
