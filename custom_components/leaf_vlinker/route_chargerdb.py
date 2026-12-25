"""Local database of all fast chargers (CHAdeMO + CCS) from OpenStreetMap.

The public Overpass servers are often overloaded or refuse requests. Planning a trip
must not depend on them, so the planner keeps its own copy of every DC charger in
Germany and the neighbouring countries. It is fetched country by country in the
background (retrying with long pauses) and renewed once a week; a trip then only
needs a quick look-up in memory.
"""

from __future__ import annotations

import math
import time
from typing import Any

from .route_api import parse_osm
from .route_geo import Point, haversine

# Germany and its neighbours (France and Poland are big; trips there use the live query)
COUNTRIES = ("DE", "AT", "CH", "NL", "BE", "LU", "DK", "CZ")
MAX_AGE_S = 7 * 86400
STALE_S = 45 * 86400  # older than this: still used, but the live query is tried as well
_CELL = 0.1  # degrees, grid index


def overpass_country_query(country: str) -> str:
    return (
        "[out:json][timeout:300];"
        f'area["ISO3166-1"="{country}"]["admin_level"="2"]->.a;'
        '(nwr["amenity"="charging_station"]["socket:chademo"](area.a);'
        'nwr["amenity"="charging_station"]["socket:type2_combo"](area.a););'
        "out center tags;"
    )


def compact(el: dict[str, Any]) -> dict[str, Any] | None:
    """Store both plug variants of one OSM element in a small dict."""
    ch = parse_osm(el, "chademo")
    cc = parse_osm(el, "ccs")
    base = ch or cc
    if not base:
        return None
    return {
        "i": base["id"],
        "a": round(base["lat"], 6),
        "o": round(base["lon"], 6),
        "n": base["name"],
        "p": base["operator"],
        "c": base["city"],
        "h": base["opening_hours"],
        "k": 1 if base["customers_only"] else 0,
        "ch": [ch["power_kw"], ch["count"]] if ch else None,
        "cc": [cc["power_kw"], cc["count"]] if cc else None,
    }


def expand(item: dict[str, Any], connector: str) -> dict[str, Any] | None:
    plug = item.get("ch" if connector == "chademo" else "cc")
    if not plug:
        return None
    power, count = plug
    return {
        "id": item["i"],
        "source": "OpenStreetMap",
        "lat": item["a"],
        "lon": item["o"],
        "name": item["n"],
        "operator": item["p"],
        "city": item["c"],
        "power_kw": power,
        "power_known": power is not None,
        "count": count,
        "opening_hours": item["h"],
        "customers_only": bool(item["k"]),
        "ocm_id": None,
        "operational": None,
    }


class ChargerDB:
    """In-memory charger list with a coarse grid index."""

    def __init__(self) -> None:
        self.countries: dict[
            str, dict[str, Any]
        ] = {}  # code -> {"t": epoch, "box": [..], "items": [...]}
        self._grid: dict[tuple[int, int], list[dict[str, Any]]] = {}

    # ------------- persistence -------------
    def load(self, data: dict[str, Any] | None) -> None:
        self.countries = dict((data or {}).get("laender") or {})
        self._reindex()

    def dump(self) -> dict[str, Any]:
        return {"laender": self.countries}

    def set_country(self, code: str, elements: list[dict[str, Any]]) -> int:
        seen: dict[str, dict[str, Any]] = {}
        for el in elements:
            c = compact(el)
            if c:
                seen[c["i"]] = c
        items = list(seen.values())
        if items:
            lats = [i["a"] for i in items]
            lons = [i["o"] for i in items]
            box = [
                min(lats) - 0.05,
                min(lons) - 0.05,
                max(lats) + 0.05,
                max(lons) + 0.05,
            ]
        else:
            box = None
        self.countries[code] = {"t": time.time(), "box": box, "items": items}
        self._reindex()
        return len(items)

    def _reindex(self) -> None:
        grid: dict[tuple[int, int], list[dict[str, Any]]] = {}
        for c in self.countries.values():
            for it in c.get("items") or []:
                grid.setdefault(
                    (math.floor(it["a"] / _CELL), math.floor(it["o"] / _CELL)), []
                ).append(it)
        self._grid = grid

    # ------------- state -------------
    @property
    def count(self) -> int:
        return sum(len(c.get("items") or []) for c in self.countries.values())

    def age_s(self, code: str) -> float | None:
        c = self.countries.get(code)
        return time.time() - c["t"] if c and c.get("t") else None

    def due(self) -> list[str]:
        """Countries that are missing or older than a week (Germany first)."""
        out = []
        for code in COUNTRIES:
            age = self.age_s(code)
            if age is None or age > MAX_AGE_S:
                out.append(code)
        return out

    def oldest_s(self) -> float | None:
        ages = [self.age_s(c) for c in COUNTRIES]
        if any(a is None for a in ages):
            return None
        return max(a for a in ages if a is not None)

    def covers(self, line: list[Point]) -> bool:
        """True if every point of the line lies in a country we hold reasonably fresh data for."""
        boxes = [
            c["box"]
            for c in self.countries.values()
            if c.get("box") and c.get("t") and time.time() - c["t"] < STALE_S
        ]
        if not boxes:
            return False
        for lat, lon in line:
            if not any(b[0] <= lat <= b[2] and b[1] <= lon <= b[3] for b in boxes):
                return False
        return True

    # ------------- query -------------
    def near_line(
        self, line: list[Point], radius_km: float, connector: str
    ) -> list[dict[str, Any]]:
        if not line:
            return []
        dlat = radius_km / 111.0 + _CELL
        prev = None
        pts: list[Point] = []
        for p in line:  # densify so no cell is skipped between far-apart points
            if prev is not None:
                d = haversine(prev, p)
                n = int(d / 5.0)
                for k in range(1, n + 1):
                    f = k / (n + 1)
                    pts.append(
                        (prev[0] + (p[0] - prev[0]) * f, prev[1] + (p[1] - prev[1]) * f)
                    )
            pts.append(p)
            prev = p
        cells: dict[tuple[int, int], list[Point]] = {}
        for lat, lon in pts:
            dlon = dlat / max(0.2, math.cos(math.radians(lat)))
            for i in range(
                math.floor((lat - dlat) / _CELL), math.floor((lat + dlat) / _CELL) + 1
            ):
                for j in range(
                    math.floor((lon - dlon) / _CELL),
                    math.floor((lon + dlon) / _CELL) + 1,
                ):
                    cells.setdefault((i, j), []).append((lat, lon))
        out: dict[str, dict[str, Any]] = {}
        for cell, near in cells.items():
            for it in self._grid.get(cell, ()):
                if it["i"] in out:
                    continue
                p = (it["a"], it["o"])
                if min(haversine(p, q) for q in near) > radius_km:
                    continue
                c = expand(it, connector)
                if c:
                    out[it["i"]] = c
        return list(out.values())
