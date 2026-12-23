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
KEEP_COST_CHARGES = 10  # charges that make up the price of the energy in the pack
KEEP_MONTHS = 24
DC_BILLED_FACTOR = 1 / 0.93  # DC chargers bill about 7 % more than goes into the pack
AC_BILLED_FACTOR = 1 / 0.88  # AC elsewhere / granny cable: charger losses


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


STYLE_LIMITS = (1.0, 3.0)  # hard accelerations per 10 km: below 1 gentle, below 3 normal, else sporty


def driving_style(trip: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    """Driving style of one trip.

    With the ESP logger the pack power is sampled about once a second: ``st_out``/``st_regen``
    (Wh, sampled), ``st_acc`` (accelerations above 60 kW), ``st_brake`` (regeneration above
    25 kW) and the peaks. Without it only the regeneration share from the regular readings.
    """
    res: dict[str, Any] = {}
    out, regen = trip.get("st_out", 0.0), trip.get("st_regen", 0.0)
    if out >= 50:
        res["rekuperation_prozent"] = round(regen / out * 100)
    elif (data.get("kwh_antrieb") or 0) >= 0.2:
        res["rekuperation_prozent"] = round((data.get("kwh_rekuperation") or 0) / data["kwh_antrieb"] * 100)
    if "st_acc" not in trip:
        return res
    acc, km = int(trip["st_acc"]), data.get("km")
    res["beschleunigungen_stark"] = acc
    res["bremsungen_stark"] = int(trip.get("st_brake", 0))
    if trip.get("st_kw_max"):
        res["max_kw"] = max(data.get("max_kw") or 0.0, trip["st_kw_max"])
    if trip.get("st_regen_kw_max"):
        res["max_rekuperation_kw"] = max(data.get("max_rekuperation_kw") or 0.0, trip["st_regen_kw_max"])
    if km and km >= 2:
        per = acc / km * 10
        res["beschleunigungen_je_10km"] = round(per, 1)
        res["fahrstil"] = "sanft" if per < STYLE_LIMITS[0] else "normal" if per < STYLE_LIMITS[1] else "sportlich"
    return res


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
        # costs: last charges [eur, kwh into the pack], months {"2026-12": {...}}, home price as fallback
        self.costs: dict[str, Any] = state.get("costs") or {"ladungen": [], "monate": {}}

    def as_dict(self) -> dict[str, Any]:
        return {
            "trip": self.trip,
            "charge": self.charge,
            "last_trip": self.last_trip,
            "last_charge": self.last_charge,
            "last": self.last,
            "samples": self.samples,
            "capacity": self.capacity,
            "costs": self.costs,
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
            self._charge_cost_step(ch, d)
        elif self.charge is not None:
            events += self._end_charge(now)

        if d.get("price_home") is not None:
            self.costs["preis_zuhause"] = d["price_home"]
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

    @staticmethod
    def _charge_cost_step(ch: dict[str, Any], d: dict[str, Any]) -> None:
        """Wallbox energy x the live price at that moment (only live readings carry both)."""
        wb, price = d.get("wallbox_kwh"), d.get("price_home")
        if d.get("at_home") is not None:
            ch["at_home"] = d["at_home"]
        if price is not None:
            ch["price_home"] = price
        if d.get("price_away") is not None:
            ch["price_away"] = d["price_away"]
        if wb is None or d.get("at_home") is False:
            return
        ch["wb_seen"] = True
        prev = ch.get("_wbc")
        ch["_wbc"] = wb
        if prev is not None and price is not None and 0 <= wb - prev < 30:
            _add(ch, "eur_home", (wb - prev) * price)
            _add(ch, "kwh_home", wb - prev)

    @staticmethod
    def _charge_cost(ch: dict[str, Any], data: dict[str, Any], akku: float) -> tuple[float, str, float] | None:
        """(cost in EUR, "zu_hause"/"unterwegs", price per billed kWh) of a finished charge."""
        typ = data.get("typ")
        if typ != "dc_schnell" and ch.get("kwh_home", 0.0) >= 0.3:
            price = ch["eur_home"] / ch["kwh_home"]
            billed = data.get("kwh_wallbox") or ch["kwh_home"]
            return round(billed * price, 2), "zu_hause", round(price, 4)
        if typ != "dc_schnell" and ch.get("at_home") and ch.get("price_home") is not None:
            return round(akku * AC_BILLED_FACTOR * ch["price_home"], 2), "zu_hause", ch["price_home"]
        price = ch.get("price_away")
        if price is None:
            return None
        if typ == "dc_schnell":
            return round(akku * DC_BILLED_FACTOR * price, 2), "unterwegs", price
        if ch.get("wb_seen") or ch.get("at_home") is False:
            return round(akku * AC_BILLED_FACTOR * price, 2), "unterwegs", price
        return None

    def _month(self, when: datetime) -> dict[str, Any]:
        months = self.costs.setdefault("monate", {})
        key = when.strftime("%Y-%m")
        if key not in months:
            months[key] = {"laden_eur": 0.0, "laden_kwh": 0.0, "fahrten_eur": 0.0, "km": 0.0, "fahrten": 0}
            for old in sorted(months)[:-KEEP_MONTHS]:
                del months[old]
        return months[key]

    def energy_price(self) -> float | None:
        """EUR per kWh in the pack: last charges, else the home price plus charger losses."""
        charges = self.costs.get("ladungen") or []
        kwh = sum(c[1] for c in charges)
        if kwh >= 1:
            return round(sum(c[0] for c in charges) / kwh, 4)
        home = self.costs.get("preis_zuhause")
        return round(home * AC_BILLED_FACTOR, 4) if home else None

    def month_costs(self, when: datetime) -> dict[str, Any]:
        return dict(self.costs.get("monate", {}).get(when.strftime("%Y-%m")) or {
            "laden_eur": 0.0, "laden_kwh": 0.0, "fahrten_eur": 0.0, "km": 0.0, "fahrten": 0})

    def set_driver(self, name: str) -> None:
        if self.trip is not None and name:
            self.trip["fahrer"] = name

    def add_style(self, delta: dict[str, float]) -> None:
        """Counters of the ESP logger since its last record (see ``driving_style``)."""
        if self.trip is None:
            return
        for key, value in delta.items():
            if key.endswith("_max"):
                self.trip[key] = round(max(self.trip.get(key, 0.0), value), 1)
            else:
                _add(self.trip, key, value)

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
            if data["erfasst_prozent"] >= 80 and start["soc"] is not None and end["soc"] is not None:
                cap = self._add_capacity(ende, net, start["soc"] - end["soc"], "fahrt")
                if cap:
                    data["kapazitaet_gemessen_kwh"] = cap
        if trip.get("t_n"):
            data["temp_aussen"] = round(trip["t_sum"] / trip["t_n"], 1)
        data.update(driving_style(trip, data))
        if trip.get("fahrer"):
            data["fahrer"] = trip["fahrer"]
        price = self.energy_price()
        if price is not None and kwh > 0:
            data["kosten_eur"] = round(kwh * price, 2)
            if km and km >= 1:
                data["kosten_100km"] = round(data["kosten_eur"] / km * 100, 2)
            month = self._month(ende)
            month["fahrten_eur"] = round(month["fahrten_eur"] + data["kosten_eur"], 2)
            month["km"] = round(month["km"] + (km or 0), 1)
            month["fahrten"] += 1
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
        cost = self._charge_cost(ch, data, akku)
        if cost is not None:
            data["kosten_eur"], data["kosten_art"], data["preis_kwh"] = cost
            self.costs["ladungen"] = (self.costs.get("ladungen", []) + [[cost[0], akku]])[-KEEP_COST_CHARGES:]
            month = self._month(ende)
            month["laden_eur"] = round(month["laden_eur"] + cost[0], 2)
            month["laden_kwh"] = round(month["laden_kwh"] + akku, 2)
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
