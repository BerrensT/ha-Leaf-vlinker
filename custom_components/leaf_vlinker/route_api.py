"""Route planner: web services (all free, no account needed; Open Charge Map optional).

- Routing: OSRM on the FOSSGIS server (routing.openstreetmap.de), fallback OSRM demo
- Addresses: Nominatim (OpenStreetMap)
- Elevation + weather forecast: Open-Meteo
- Chargers: OpenStreetMap via Overpass, completed by the Open ChargePoint DataBase (OCPDB:
  Bundesnetzagentur register, live status where operators publish it), Open Charge Map with key
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any

import aiohttp

from .route_geo import Point, encode_polyline, haversine

_LOGGER = logging.getLogger(__name__)

USER_AGENT = "HomeAssistant-Routenplaner/0.8 (custom integration leaf_vlinker)"
OSRM_SERVERS = (
    "https://routing.openstreetmap.de/routed-car/route/v1/driving/",
    "https://router.project-osrm.org/route/v1/driving/",
)
NOMINATIM = "https://nominatim.openstreetmap.org/search"
OVERPASS_SERVERS = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
)
CHARGER_CACHE_S = 6 * 3600
_CHARGER_CACHE: dict[tuple, tuple[float, list[dict[str, Any]]]] = {}
_ELEV_CACHE: dict[tuple[int, int], float] = {}
OCPDB = "https://api.ocpdb.de/api/public/v1/locations"
OCPDB_STANDARD = {"chademo": "CHADEMO", "ccs": "IEC_62196_T2_COMBO"}
OCPDB_STEP_KM = 6.0
OCPDB_RADIUS_M = 4000
OCPDB_OUT = ("OUTOFORDER", "INOPERATIVE", "REMOVED", "PLANNED")
OCPDB_BUSY = ("CHARGING", "BLOCKED", "RESERVED")
OPEN_METEO_FORECAST = "https://api.open-meteo.com/v1/forecast"
OPEN_METEO_ELEVATION = "https://api.open-meteo.com/v1/elevation"
OCM = "https://api.openchargemap.io/v3/poi"

OSM_SOCKET = {"chademo": "socket:chademo", "ccs": "socket:type2_combo"}
OCM_CONNECTION = {"chademo": (2,), "ccs": (33,)}


class RouteApiError(Exception):
    """A web service did not answer usefully (message is shown to the user)."""


class RouteApi:
    def __init__(
        self, session: aiohttp.ClientSession, ocm_key: str | None = None, db: Any = None
    ) -> None:
        self._s = session
        self._db = db  # route_chargerdb.ChargerDB (local copy of all fast chargers)
        self._ocm_key = (ocm_key or "").strip() or None
        self._nominatim_lock = asyncio.Lock()

    async def _get(
        self, url: str, params: dict[str, Any] | None = None, timeout: float = 30
    ) -> Any:
        for attempt in range(3):
            async with self._s.get(
                url,
                params=params,
                headers={"User-Agent": USER_AGENT},
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as r:
                if r.status == 429 and attempt < 2:
                    pass  # rate limit: wait a moment and try again
                elif r.status != 200:
                    raise RouteApiError(
                        f"{url.split('/')[2]} antwortet mit HTTP {r.status}"
                    )
                else:
                    return await r.json(content_type=None)
            await asyncio.sleep(3 * (attempt + 1))
        raise RouteApiError(f"{url.split('/')[2]} antwortet mit HTTP 429")

    # ---------- addresses ----------
    async def geocode(self, text: str) -> tuple[Point, str]:
        async with self._nominatim_lock:  # Nominatim: max. 1 request per second
            data = await self._get(
                NOMINATIM,
                {
                    "q": text,
                    "format": "jsonv2",
                    "limit": 1,
                    "accept-language": "de",
                    "addressdetails": 0,
                },
            )
            await asyncio.sleep(1.0)
        if not data:
            raise RouteApiError(f"Adresse nicht gefunden: {text}")
        hit = data[0]
        name = hit.get("display_name") or text
        short = ", ".join(name.split(", ")[:3])
        return (float(hit["lat"]), float(hit["lon"])), short

    # ---------- routing ----------
    async def route(
        self, points: list[Point], exclude: list[str] | None = None
    ) -> dict[str, Any]:
        coords = ";".join(f"{lon:.6f},{lat:.6f}" for lat, lon in points)
        params = {
            "overview": "full",
            "geometries": "geojson",
            "annotations": "distance,duration",
            "steps": "false",
        }
        if exclude:
            params["exclude"] = ",".join(exclude)
        last: Exception | None = None
        for base in OSRM_SERVERS:
            for attempt_params in (
                (params, {k: v for k, v in params.items() if k != "exclude"})
                if exclude
                else (params,)
            ):
                try:
                    data = await self._get(base + coords, attempt_params, timeout=45)
                except (aiohttp.ClientError, TimeoutError, RouteApiError) as err:
                    last = err
                    break
                if data.get("code") != "Ok" or not data.get("routes"):
                    last = RouteApiError(
                        f"Keine Route gefunden ({data.get('code')}: {data.get('message', '')})"
                    )
                    continue
                rt = data["routes"][0]
                pts = [(c[1], c[0]) for c in rt["geometry"]["coordinates"]]
                dist: list[float] = []
                dur: list[float] = []
                for lg in rt["legs"]:
                    ann = lg.get("annotation") or {}
                    dist += ann.get("distance", [])
                    dur += ann.get("duration", [])
                if len(dist) != len(pts) - 1:
                    # no annotation: spread the duration evenly by distance
                    dist = [
                        haversine(pts[i], pts[i + 1]) * 1000
                        for i in range(len(pts) - 1)
                    ]
                    total_d = sum(dist) or 1.0
                    dur = [d / total_d * rt["duration"] for d in dist]
                return {
                    "points": pts,
                    "seg_m": dist,
                    "seg_s": dur,
                    "distance_km": rt["distance"] / 1000.0,
                    "duration_h": rt["duration"] / 3600.0,
                    "excluded": bool(exclude) and "exclude" in attempt_params,
                    "legs_km": [lg.get("distance", 0) / 1000.0 for lg in rt["legs"]],
                }
        raise RouteApiError(f"Routing nicht erreichbar: {last}")

    # ---------- elevation ----------
    async def elevations(self, points: list[Point]) -> list[float] | None:
        """Elevation per point; cached on a ~200 m grid (routes repeat, Open-Meteo has a quota)."""
        keys = [(round(p[0] * 500), round(p[1] * 500)) for p in points]
        missing = list(dict.fromkeys(k for k in keys if k not in _ELEV_CACHE))
        try:
            for k in range(0, len(missing), 100):
                chunk = missing[k : k + 100]
                data = await self._get(
                    OPEN_METEO_ELEVATION,
                    {
                        "latitude": ",".join(f"{c[0] / 500:.4f}" for c in chunk),
                        "longitude": ",".join(f"{c[1] / 500:.4f}" for c in chunk),
                    },
                )
                for c, e in zip(chunk, data["elevation"], strict=True):
                    _ELEV_CACHE[c] = float(e)
        except (
            aiohttp.ClientError,
            TimeoutError,
            RouteApiError,
            KeyError,
            ValueError,
            TypeError,
        ) as err:
            _LOGGER.warning("Höhendaten nicht verfügbar: %s", err)
            return None
        if len(_ELEV_CACHE) > 200_000:
            for old in list(_ELEV_CACHE)[:50_000]:
                del _ELEV_CACHE[old]
        return [_ELEV_CACHE[k] for k in keys]

    # ---------- weather ----------
    async def weather(
        self, points: list[Point], days: int
    ) -> list[dict[str, Any]] | None:
        """Hourly forecast per point: {'time': [epoch], 'temp': [], 'wind': [], 'wind_dir': [], 'rain': []}."""
        try:
            data = await self._get(
                OPEN_METEO_FORECAST,
                {
                    "latitude": ",".join(f"{p[0]:.4f}" for p in points),
                    "longitude": ",".join(f"{p[1]:.4f}" for p in points),
                    "hourly": "temperature_2m,wind_speed_10m,wind_direction_10m,precipitation",
                    "wind_speed_unit": "ms",
                    "timezone": "GMT",
                    "timeformat": "unixtime",
                    "forecast_days": max(1, min(16, days)),
                },
            )
        except (aiohttp.ClientError, TimeoutError, RouteApiError) as err:
            _LOGGER.warning("Wetterprognose nicht verfügbar: %s", err)
            return None
        items = data if isinstance(data, list) else [data]
        out = []
        try:
            for it in items:
                h = it["hourly"]
                out.append(
                    {
                        "time": h["time"],
                        "temp": h["temperature_2m"],
                        "wind": h["wind_speed_10m"],
                        "wind_dir": h["wind_direction_10m"],
                        "rain": h["precipitation"],
                    }
                )
        except (KeyError, TypeError) as err:
            _LOGGER.warning("Wetterprognose unlesbar: %s", err)
            return None
        return out

    # ---------- chargers ----------
    async def chargers(
        self, line: list[Point], radius_km: float, connector: str
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """All fast chargers with the right plug near the line. Returns (chargers, warnings)."""
        warnings: list[str] = []
        osm: list[dict[str, Any]] = []
        db = self._db
        if db is not None and db.count:
            osm = db.near_line(line, radius_km, connector)
        if db is None or not db.count or not db.covers(line):
            try:
                live = await self.chargers_osm(line, radius_km, connector)
                osm = merge_chargers(live, osm)
            except RouteApiError as err:
                if not osm:
                    warnings.append(str(err))
                else:
                    _LOGGER.info(
                        "Live-Abfrage OpenStreetMap: %s (lokale Liste wird genutzt)",
                        err,
                    )
        # OCPDB (Bundesnetzagentur register, live status where operators publish it) fills gaps
        extra: list[dict[str, Any]] = []
        try:
            extra = await self.chargers_ocpdb(line, radius_km, connector)
        except RouteApiError as err:
            _LOGGER.info("OCPDB: %s", err)
        ocm: list[dict[str, Any]] = []
        if self._ocm_key:
            try:
                ocm = await self.chargers_ocm(line, radius_km, connector)
            except RouteApiError as err:
                warnings.append(str(err))
        if not osm and not extra and not ocm and warnings:
            raise RouteApiError("Ladesäulen nicht abrufbar: " + "; ".join(warnings))
        if not osm and extra:
            warnings = [w for w in warnings if "OpenStreetMap" not in w]
            warnings.append(
                "OpenStreetMap war nicht erreichbar – Ladesäulen nur aus dem Ladesäulenregister (lückenhaft)."
            )
        return merge_chargers(merge_chargers(osm, extra), ocm), warnings

    async def chargers_osm(
        self, line: list[Point], radius_km: float, connector: str
    ) -> list[dict[str, Any]]:
        tag = OSM_SOCKET[connector]
        key = (
            connector,
            round(radius_km, 1),
            tuple((round(p[0], 3), round(p[1], 3)) for p in line),
        )
        hit = _CHARGER_CACHE.get(key)
        if hit and time.monotonic() - hit[0] < CHARGER_CACHE_S:
            return [dict(c) for c in hit[1]]
        if len(line) < 2:
            line = list(line) * 2
        # one request for the whole route (several statements in one union), keeps us
        # well inside the Overpass rate limit
        parts = []
        for k in range(0, len(line) - 1, 120):
            chunk = line[k : k + 121]
            if len(chunk) < 2:
                continue
            poly = ",".join(f"{p[0]:.5f},{p[1]:.5f}" for p in chunk)
            parts.append(
                f'nwr["amenity"="charging_station"]["{tag}"](around:{int(radius_km * 1000)},{poly});'
            )
        q = "[out:json][timeout:120];(" + "".join(parts) + ");out center tags;"
        data = None
        last = ""
        for attempt in range(3):
            for server in OVERPASS_SERVERS:
                try:
                    async with self._s.post(
                        server,
                        data={"data": q},
                        headers={
                            "User-Agent": USER_AGENT,
                            "Accept": "application/json",
                        },
                        timeout=aiohttp.ClientTimeout(total=130),
                    ) as r:
                        if r.status != 200:
                            body = (await r.text())[:200].replace("\n", " ")
                            last = f"{server.split('/')[2]} HTTP {r.status}"
                            _LOGGER.warning(
                                "Overpass %s antwortet %s: %s", server, r.status, body
                            )
                            continue
                        data = await r.json(content_type=None)
                        break
                except (aiohttp.ClientError, TimeoutError, ValueError) as err:
                    last = f"{server.split('/')[2]}: {err!r}"
                    _LOGGER.warning("Overpass %s nicht erreichbar: %r", server, err)
            if data is not None:
                break
            await asyncio.sleep(5 * (attempt + 1))
        if data is None:
            raise RouteApiError(f"OpenStreetMap-Ladesäulen nicht abrufbar ({last})")
        found: dict[str, dict[str, Any]] = {}
        for el in data.get("elements", []):
            c = parse_osm(el, connector)
            if c:
                found[c["id"]] = c
        result = list(found.values())
        _CHARGER_CACHE[key] = (time.monotonic(), [dict(c) for c in result])
        if len(_CHARGER_CACHE) > 20:
            _CHARGER_CACHE.pop(next(iter(_CHARGER_CACHE)))
        return result

    async def overpass_country(self, country: str) -> list[dict[str, Any]]:
        """All DC chargers of one country (one attempt per server, raises if none answers)."""
        from .route_chargerdb import overpass_country_query  # noqa: PLC0415 (circular import)

        q = overpass_country_query(country)
        last = ""
        for server in OVERPASS_SERVERS:
            try:
                async with self._s.post(
                    server,
                    data={"data": q},
                    headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                    timeout=aiohttp.ClientTimeout(total=330),
                ) as r:
                    if r.status != 200:
                        last = f"{server.split('/')[2]} HTTP {r.status}"
                        continue
                    data = await r.json(content_type=None)
                    if data.get("remark") and not data.get("elements"):
                        last = f"{server.split('/')[2]}: {data['remark'][:120]}"
                        continue
                    return data.get("elements", [])
            except (aiohttp.ClientError, TimeoutError, ValueError) as err:
                last = f"{server.split('/')[2]}: {err!r}"
        raise RouteApiError(f"Ladesäulenliste {country} nicht abrufbar ({last})")

    async def chargers_ocpdb(
        self, line: list[Point], radius_km: float, connector: str
    ) -> list[dict[str, Any]]:
        """Radius queries every few km along the route (the API has no corridor filter)."""
        centers = resample_line(line, OCPDB_STEP_KM)
        radius = int(max(OCPDB_RADIUS_M, radius_km * 1000 + 1000))
        key = (
            "ocpdb",
            connector,
            radius,
            tuple((round(p[0], 3), round(p[1], 3)) for p in centers),
        )
        hit = _CHARGER_CACHE.get(key)
        if hit and time.monotonic() - hit[0] < CHARGER_CACHE_S:
            return [dict(c) for c in hit[1]]
        sem = asyncio.Semaphore(5)
        failures = 0

        async def one(p: Point) -> list[dict[str, Any]]:
            nonlocal failures
            async with sem:
                for attempt in range(2):
                    try:
                        data = await self._get(
                            OCPDB,
                            {
                                "lat": f"{p[0]:.5f}",
                                "lon": f"{p[1]:.5f}",
                                "radius": radius,
                                "limit": 1000,
                            },
                            timeout=40,
                        )
                        return data.get("items", []) if isinstance(data, dict) else []
                    except (
                        aiohttp.ClientError,
                        TimeoutError,
                        RouteApiError,
                        ValueError,
                    ) as err:
                        if attempt:
                            _LOGGER.debug("OCPDB-Abfrage fehlgeschlagen: %s", err)
                        await asyncio.sleep(1.5)
                failures += 1
                return []

        results = await asyncio.gather(*(one(p) for p in centers))
        if failures > len(centers) * 0.3:
            raise RouteApiError(
                f"Ladesäulen-Datenbank OCPDB antwortet nicht zuverlässig ({failures}/{len(centers)} Fehler)"
            )
        found: dict[str, dict[str, Any]] = {}
        for items in results:
            for loc in items:
                c = parse_ocpdb(loc, connector)
                if c:
                    found[c["id"]] = c
        out = list(found.values())
        _CHARGER_CACHE[key] = (time.monotonic(), [dict(c) for c in out])
        if len(_CHARGER_CACHE) > 20:
            _CHARGER_CACHE.pop(next(iter(_CHARGER_CACHE)))
        return out

    async def ocpdb_live(
        self, lat: float, lon: float, connector: str
    ) -> dict[str, Any] | None:
        """Live state of the plugs at one site (matched by position, so it works for every source)."""
        try:
            data = await self._get(
                OCPDB,
                {"lat": f"{lat:.5f}", "lon": f"{lon:.5f}", "radius": 250, "limit": 50},
                timeout=20,
            )
        except (aiohttp.ClientError, TimeoutError, RouteApiError, ValueError):
            return None
        total = {"gesamt": 0, "frei": 0, "belegt": 0, "defekt": 0, "live": False}
        for loc in (data or {}).get("items", []) if isinstance(data, dict) else []:
            st = ocpdb_status(loc, connector)
            if not st["live"]:
                continue
            for k in ("gesamt", "frei", "belegt", "defekt"):
                total[k] += st[k]
            total["live"] = True
        return total if total["live"] else None

    async def chargers_ocm(
        self, line: list[Point], radius_km: float, connector: str
    ) -> list[dict[str, Any]]:
        found: dict[str, dict[str, Any]] = {}
        for k in range(0, max(1, len(line) - 1), 150):
            chunk = line[k : k + 151]
            try:
                data = await self._get(
                    OCM,
                    {
                        "output": "json",
                        "key": self._ocm_key,
                        "polyline": encode_polyline(chunk),
                        "distance": radius_km,
                        "distanceunit": "KM",
                        "connectiontypeid": ",".join(
                            str(c) for c in OCM_CONNECTION[connector]
                        ),
                        "maxresults": 1000,
                        "compact": "false",
                        "verbose": "false",
                        "includecomments": "false",
                    },
                    timeout=60,
                )
            except (aiohttp.ClientError, TimeoutError) as err:
                raise RouteApiError(
                    f"Open Charge Map nicht erreichbar ({err})"
                ) from err
            for poi in data or []:
                c = parse_ocm(poi, connector)
                if c:
                    found[c["id"]] = c
        return list(found.values())

    async def ocm_operational(self, ocm_ids: list[int]) -> dict[int, bool]:
        """Live status from Open Charge Map (only with key); missing = unknown."""
        if not self._ocm_key or not ocm_ids:
            return {}
        try:
            data = await self._get(
                OCM,
                {
                    "output": "json",
                    "key": self._ocm_key,
                    "chargepointid": ",".join(map(str, ocm_ids)),
                    "compact": "false",
                    "verbose": "false",
                },
            )
        except (aiohttp.ClientError, TimeoutError, RouteApiError):
            return {}
        out = {}
        for poi in data or []:
            st = (poi.get("StatusType") or {}).get("IsOperational")
            if st is not None:
                out[int(poi["ID"])] = bool(st)
        return out


_NUM = re.compile(r"(\d+(?:[.,]\d+)?)\s*(kw|w)?", re.I)


def parse_power(value: str | None) -> float | None:
    """'50 kW', '50', '150000 W', '2x50 kW;22 kW' → kW (largest)."""
    if not value:
        return None
    best = None
    for num, unit in _NUM.findall(value.replace("x", " ")):
        v = float(num.replace(",", "."))
        if (unit or "").lower() == "w" or v > 1000:
            v /= 1000.0
        if 3 <= v <= 400:
            best = v if best is None else max(best, v)
    return best


def parse_osm(el: dict[str, Any], connector: str) -> dict[str, Any] | None:
    t = el.get("tags") or {}
    tag = OSM_SOCKET[connector]
    sockets = t.get(tag, "")
    if sockets.lower() in ("no", "0", ""):
        return None
    if (
        t.get("access") in ("private", "no")
        or "disused:amenity" in t
        or t.get("operational_status") in ("closed", "out_of_order")
    ):
        return None
    lat = el.get("lat") or (el.get("center") or {}).get("lat")
    lon = el.get("lon") or (el.get("center") or {}).get("lon")
    if lat is None or lon is None:
        return None
    power = (
        parse_power(t.get(f"{tag}:output"))
        or parse_power(t.get("charging_station:output"))
        or parse_power(t.get("maxpower"))
    )
    try:
        count = int(sockets)
    except ValueError:
        count = 1
    operator = t.get("operator") or t.get("network") or t.get("brand") or ""
    name = t.get("name") or operator or "Ladesäule"
    if operator and operator.lower() not in name.lower():
        name = f"{name} ({operator})"
    city = t.get("addr:city") or ""
    return {
        "id": f"osm:{el.get('type', 'n')[0]}{el.get('id')}",
        "source": "OpenStreetMap",
        "lat": float(lat),
        "lon": float(lon),
        "name": name,
        "operator": operator,
        "city": city,
        "power_kw": power,
        "power_known": power is not None,
        "count": count,
        "opening_hours": t.get("opening_hours", ""),
        "customers_only": t.get("access") == "customers",
        "ocm_id": None,
        "operational": None,
    }


def parse_ocm(poi: dict[str, Any], connector: str) -> dict[str, Any] | None:
    addr = poi.get("AddressInfo") or {}
    wanted = OCM_CONNECTION[connector]
    conns = [
        c for c in poi.get("Connections") or [] if c.get("ConnectionTypeID") in wanted
    ]
    if not conns or addr.get("Latitude") is None:
        return None
    status = (poi.get("StatusType") or {}).get("IsOperational")
    if status is False:
        return None
    power = max((c.get("PowerKW") or 0) for c in conns) or None
    count = sum(c.get("Quantity") or 1 for c in conns)
    operator = (poi.get("OperatorInfo") or {}).get("Title") or ""
    if operator.startswith("(Unknown"):
        operator = ""
    name = addr.get("Title") or operator or "Ladesäule"
    if operator and operator.lower() not in name.lower():
        name = f"{name} ({operator})"
    return {
        "id": f"ocm:{poi['ID']}",
        "source": "Open Charge Map",
        "lat": float(addr["Latitude"]),
        "lon": float(addr["Longitude"]),
        "name": name,
        "operator": operator,
        "city": addr.get("Town") or "",
        "power_kw": float(power) if power else None,
        "power_known": bool(power),
        "count": count,
        "opening_hours": "",
        "customers_only": False,
        "ocm_id": int(poi["ID"]),
        "operational": status,
    }


def resample_line(line: list[Point], step_km: float) -> list[Point]:
    """Points every step_km along a polyline (first and last included)."""
    if not line:
        return []
    out = [line[0]]
    since = 0.0  # km since the last emitted point
    for a, b in zip(line, line[1:]):
        seg = haversine(a, b)
        pos = 0.0
        while seg > 0 and since + (seg - pos) >= step_km:
            pos += step_km - since
            f = pos / seg
            out.append((a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f))
            since = 0.0
        since += seg - pos
    if haversine(out[-1], line[-1]) > step_km / 3:
        out.append(line[-1])
    return out


def _ocpdb_matching(
    loc: dict[str, Any], connector: str
) -> list[tuple[dict[str, Any], float | None]]:
    std = OCPDB_STANDARD[connector]
    out = []
    for e in loc.get("evses") or []:
        power = None
        ok = False
        for c in e.get("connectors") or []:
            if c.get("standard") == std:
                ok = True
                w = c.get("max_electric_power")
                if w:
                    kw = float(w) / 1000.0 if float(w) > 1000 else float(w)
                    power = kw if power is None else max(power, kw)
        if ok:
            out.append((e, power))
    return out


def ocpdb_status(loc: dict[str, Any], connector: str) -> dict[str, Any]:
    plugs = _ocpdb_matching(loc, connector)
    st = [str(e.get("status") or "UNKNOWN").upper() for e, _ in plugs]
    known = [s for s in st if s not in ("UNKNOWN", "STATIC")]
    return {
        "gesamt": len(st),
        "frei": sum(1 for s in st if s == "AVAILABLE"),
        "belegt": sum(1 for s in st if s in OCPDB_BUSY),
        "defekt": sum(1 for s in st if s in OCPDB_OUT),
        "live": bool(known),
    }


def parse_ocpdb(loc: dict[str, Any], connector: str) -> dict[str, Any] | None:
    plugs = _ocpdb_matching(loc, connector)
    if not plugs:
        return None
    coords = loc.get("coordinates") or {}
    lat = coords.get("latitude", coords.get("lat"))
    lon = coords.get("longitude", coords.get("lon"))
    if lat is None or lon is None:
        return None
    status = ocpdb_status(loc, connector)
    if status["gesamt"] and status["defekt"] == status["gesamt"]:
        return None  # every matching plug is out of order
    powers = [p for _, p in plugs if p]
    power = max(powers) if powers else None
    operator = (loc.get("operator") or {}).get("name") or ""
    name = loc.get("name") or operator or "Ladesäule"
    if operator and operator.lower() not in name.lower():
        name = f"{name} ({operator})"
    ot = loc.get("opening_times") or {}
    return {
        "id": f"ocpdb:{loc.get('id')}",
        "source": "OCPDB",
        "lat": float(lat),
        "lon": float(lon),
        "name": name,
        "operator": operator,
        "city": loc.get("city") or "",
        "power_kw": power,
        "power_known": power is not None,
        "count": len(plugs),
        "opening_hours": "24/7" if ot.get("twentyfourseven") else "",
        "customers_only": False,
        "ocm_id": None,
        "operational": None,
        "live": status if status["live"] else None,
    }


def merge_chargers(
    osm: list[dict[str, Any]], ocm: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Same site in both sources (≤ 80 m): keep one, fill gaps from the other."""
    out = list(osm)
    for c in ocm:  # second source: OCPDB or Open Charge Map
        twin = next(
            (
                o
                for o in out
                if haversine((o["lat"], o["lon"]), (c["lat"], c["lon"])) < 0.08
            ),
            None,
        )
        if twin is None:
            out.append(c)
            continue
        if c.get("ocm_id"):
            twin["ocm_id"] = c["ocm_id"]
        if c.get("operational") is not None:
            twin["operational"] = c["operational"]
        if c.get("live"):
            twin["live"] = c["live"]
        if not twin["power_known"] and c["power_known"]:
            twin["power_kw"], twin["power_known"] = c["power_kw"], True
        twin["count"] = max(twin["count"], c["count"])
        if not twin["operator"] and c["operator"]:
            twin["operator"] = c["operator"]
    return out


def now_utc() -> datetime:
    return datetime.now(timezone.utc)
