"""Route planner: build a trip plan (route, energy along the way, charging stops).

No Home Assistant imports: everything comes in through PlanRequest, the web through RouteApi.
"""

from __future__ import annotations

import bisect
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from .route_api import RouteApi, RouteApiError
from .route_geo import Point, bearing, headwind, interpolate, project, simplify_to
from .route_model import VehicleProfile, charge_session, drive_heating, lerp_table, segment_energy
from .route_optimizer import Node, Params, Profile, optimize, soc_needed_direct

MOTORWAY_KMH = (
    85  # OSRM speed from which a stretch counts as motorway (cruise speed applies)
)
UNKNOWN_POWER_KW = (
    50  # OSM often has no power value; fast chargers with these plugs are mostly 50 kW
)
CHARGE_EFFICIENCY = 0.92  # station → battery (for costs)


class PlanError(Exception):
    """Planning failed; message is shown to the user (German)."""


@dataclass
class Place:
    point: Point
    label: str


@dataclass
class PlanRequest:
    vehicle: VehicleProfile
    start: Place
    destination: Place
    via: list[Place] = field(default_factory=list)
    departure: datetime | None = None
    soc_start: float = 80.0
    capacity_kwh: float = 0.0
    batt_temp: float | None = None
    min_soc_charger: float = 10.0
    min_soc_dest: float = 15.0
    max_soc: float = 90.0
    cruise_kmh: float = 120.0
    speed_factor: float = 1.0
    consumption_factor: float = 1.0
    payload_kg: float = 0.0
    min_power_kw: float = 40.0
    avoid: list[str] = field(default_factory=list)  # motorway, toll, ferry
    stop_penalty_min: float = 0.0
    exclude_operators: list[str] = field(default_factory=list)
    prefer_operators: list[str] = field(default_factory=list)
    exclude_charger_ids: list[str] = field(default_factory=list)
    price_kwh: float = 0.59
    ambient_fallback: float = 10.0
    search_radius_km: float = 3.0
    stop_overhead_min: float = 4.0
    keep_chargers: list[dict[str, Any]] | None = None  # reuse charger list on replans


@dataclass
class RouteProfile:
    points: list[Point]
    s: list[float]
    cum_e: list[float]
    cum_t: list[float]  # h, driving only
    ambient: list[float]
    elev: list[float]
    wind: list[float]  # headwind m/s
    rain: list[float]
    speed: list[float]  # km/h of the stretch ending at this point


@dataclass
class PlanState:
    """Internal data the trip monitor needs."""

    profile: RouteProfile
    stops_s: list[float]
    stop_socs: list[tuple[float, float]]
    capacity_kwh: float
    factor: float
    chargers: list[dict[str, Any]]


def _step_km(total_km: float) -> float:
    return 1.0 if total_km <= 700 else 2.0 if total_km <= 1500 else 4.0


async def build_profile(
    api: RouteApi,
    req: PlanRequest,
    route: dict[str, Any],
    weather_cache: dict[str, Any] | None = None,
) -> tuple[RouteProfile, list[str]]:
    warnings: list[str] = []
    pts: list[Point] = route["points"]
    cum_km = [0.0]
    cum_h = [0.0]
    for m, sec in zip(route["seg_m"], route["seg_s"]):
        cum_km.append(cum_km[-1] + m / 1000.0)
        cum_h.append(cum_h[-1] + sec / 3600.0)
    total = cum_km[-1]
    if total < 0.05:
        raise PlanError("Start und Ziel liegen zu nah beieinander.")
    step = _step_km(total)
    samples = [k * step for k in range(int(total / step) + 1)]
    if total - samples[-1] > 0.05:
        samples.append(total)
    spts: list[Point] = []
    osrm_h: list[float] = []
    hint = 0
    for s in samples:
        p, hint = interpolate(pts, cum_km, s, hint)
        seg = cum_km[hint + 1] - cum_km[hint]
        f = 0.0 if seg <= 0 else (s - cum_km[hint]) / seg
        osrm_h.append(cum_h[hint] + (cum_h[hint + 1] - cum_h[hint]) * f)
        spts.append(p)

    elev = await api.elevations(spts)
    if elev is None or len(elev) != len(spts):
        warnings.append("Höhenprofil nicht verfügbar – ohne Steigungen gerechnet.")
        elev = [0.0] * len(spts)

    # driving speed per stretch: cruise speed on motorways, otherwise the road speed
    speed = [0.0]
    t_cum = [0.0]
    for k in range(1, len(samples)):
        d = samples[k] - samples[k - 1]
        dh = max(1e-6, osrm_h[k] - osrm_h[k - 1])
        v_road = d / dh
        v = req.cruise_kmh if v_road >= MOTORWAY_KMH else v_road * req.speed_factor
        v = max(5.0, min(v, max(req.cruise_kmh, v_road)))
        speed.append(v)
        t_cum.append(t_cum[-1] + d / v)
    speed[0] = speed[1] if len(speed) > 1 else 50.0

    # weather along the route at the time the car passes
    dep = req.departure or datetime.now(timezone.utc)
    nwx = max(1, min(10, int(total / 60) + 1))
    wx_idx = (
        sorted({round(i * (len(spts) - 1) / max(1, nwx - 1)) for i in range(nwx)})
        if nwx > 1
        else [0]
    )
    days = (
        int((dep - datetime.now(timezone.utc)).total_seconds() // 86400)
        + 2
        + int(t_cum[-1] // 24)
    )
    # rounded to ~10 km so the final route (with detours to the stops) hits the cache
    key = f"{[(round(spts[i][0], 1), round(spts[i][1], 1)) for i in wx_idx]}{days}"
    wx = (weather_cache or {}).get(key) if weather_cache is not None else None
    if wx is None:
        wx = await api.weather([spts[i] for i in wx_idx], days)
        if weather_cache is not None and wx is not None:
            weather_cache.clear()
            weather_cache[key] = wx
        elif wx is None and weather_cache:
            # service busy (HTTP 429): reuse the forecast fetched for this trip moments ago
            prev = next(iter(weather_cache.values()))
            if len(prev) == len(wx_idx):
                wx = prev
    if wx is None:
        warnings.append(
            f"Wetterprognose nicht verfügbar – mit {req.ambient_fallback:.0f} °C ohne Wind gerechnet."
        )

    ambient, wind_from, wind_ms, rain = [], [], [], []
    for k in range(len(spts)):
        if wx is None:
            ambient.append(req.ambient_fallback)
            wind_from.append(0.0)
            wind_ms.append(0.0)
            rain.append(0.0)
            continue
        j = min(range(len(wx_idx)), key=lambda q: abs(wx_idx[q] - k))
        w = wx[j]
        ts = (dep + timedelta(hours=t_cum[k])).timestamp()
        h = min(max(0, bisect.bisect_left(w["time"], ts) - 1), len(w["time"]) - 1)
        ambient.append(_hour_value(w["temp"], h, req.ambient_fallback))
        wind_from.append(_hour_value(w["wind_dir"], h, 0.0))
        wind_ms.append(_hour_value(w["wind"], h, 0.0))
        rain.append(_hour_value(w["rain"], h, 0.0))

    cum_e = [0.0]
    hw = [0.0]
    batt = req.batt_temp if req.batt_temp is not None else ambient[0] + 3
    for k in range(1, len(samples)):
        d = samples[k] - samples[k - 1]
        course = bearing(spts[k - 1], spts[k])
        head = (
            headwind(course, wind_from[k], wind_ms[k]) * 0.6
        )  # 10 m wind → car height
        hw.append(head)
        e = segment_energy(
            req.vehicle,
            d,
            speed[k],
            dh_m=elev[k] - elev[k - 1],
            temp_c=ambient[k],
            headwind_ms=head,
            wet=rain[k] >= 0.2,
            payload_kg=req.payload_kg,
            batt_temp_c=batt,
        )
        batt = drive_heating(req.vehicle, batt, ambient[k], max(0.0, e), d / speed[k])
        cum_e.append(cum_e[-1] + e * req.consumption_factor)
    return RouteProfile(
        spts, samples, cum_e, t_cum, ambient, elev, hw, rain, speed
    ), warnings


def _loop_charger(
    seq: list[tuple[float, Point, dict[str, Any] | None]],
    legs_km: list[float],
    total_km: float,
) -> dict[str, Any] | None:
    """The first charger whose leg to or from it is much longer than expected (turning loop)."""
    marks = [(0.0, None)] + [(s, c) for s, _, c in seq] + [(total_km, None)]
    if len(legs_km) != len(marks) - 1:
        return None
    for k, leg in enumerate(legs_km):
        (s0, c0), (s1, c1) = marks[k], marks[k + 1]
        allow = (
            max(0.0, s1 - s0) + 2.0 * sum(c["detour_km"] for c in (c0, c1) if c) + 4.0
        )
        if leg > allow * 1.05:
            return c1 or c0
    return None


def _hour_value(arr: list[Any], h: int, default: float) -> float:
    v = arr[h] if h < len(arr) else None
    return default if v is None else float(v)


def _thin(
    cands: list[dict[str, Any]], window_km: float = 10.0, per_window: int = 3
) -> list[dict[str, Any]]:
    buckets: dict[int, list[dict[str, Any]]] = {}
    for c in cands:
        buckets.setdefault(int(c["s_km"] // window_km), []).append(c)
    out = []
    for lst in buckets.values():
        lst.sort(key=lambda c: (-(c["power_kw"] or 0), c["detour_km"], -c["count"]))
        out += lst[:per_window]
    return out


def _match(op: str, names: list[str]) -> bool:
    o = op.lower()
    return any(n.strip().lower() and n.strip().lower() in o for n in names)


def place_chargers(
    req: PlanRequest, prof: RouteProfile, chargers: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Position every charger along the route and drop the unusable ones."""
    out = []
    for c in chargers:
        if c["id"] in req.exclude_charger_ids:
            continue
        name_op = f"{c['operator']} {c['name']}"
        if req.exclude_operators and _match(name_op, req.exclude_operators):
            continue
        power = c["power_kw"] if c["power_known"] else UNKNOWN_POWER_KW
        if power < req.min_power_kw:
            continue
        s, off, _ = project(prof.points, prof.s, (c["lat"], c["lon"]))
        if off > req.search_radius_km:
            continue
        d = dict(c)
        d["s_km"] = s
        d["detour_km"] = off * 1.4 + 0.3
        d["detour_min"] = d["detour_km"] / 40.0 * 60.0 + 1.0
        d["power_used_kw"] = power
        d["preferred"] = bool(req.prefer_operators) and _match(
            name_op, req.prefer_operators
        )
        out.append(d)
    return out


def _index_at(prof: RouteProfile, s: float) -> int:
    return min(len(prof.s) - 1, max(0, bisect.bisect_left(prof.s, s)))


def _profile_for_optimizer(prof: RouteProfile) -> Profile:
    return Profile(prof.s, prof.cum_e, prof.cum_t, prof.ambient)


def _nodes(prof: RouteProfile, cands: list[dict[str, Any]]) -> list[Node]:
    out = []
    for c in cands:
        idx = _index_at(prof, c["s_km"])
        if idx <= 0 or idx >= len(prof.s) - 1:
            continue
        out.append(
            Node(
                idx=idx,
                s=prof.s[idx],
                power_kw=c["power_used_kw"],
                detour_km=c["detour_km"],
                detour_min=c["detour_min"],
                preferred=c["preferred"],
                ref=c,
            )
        )
    return out


def _params(req: PlanRequest, cap: float, batt: float, relax: bool = False) -> Params:
    return Params(
        capacity_kwh=cap,
        soc_start=req.soc_start,
        batt_temp=batt,
        min_soc_charger=min(req.min_soc_charger, 5.0) if relax else req.min_soc_charger,
        min_soc_dest=min(req.min_soc_dest, 5.0) if relax else req.min_soc_dest,
        max_soc=100.0 if relax else req.max_soc,
        stop_overhead_min=req.stop_overhead_min,
        stop_penalty_min=req.stop_penalty_min,
        factor=req.consumption_factor,
    )


def _largest_gap(
    prof: RouteProfile, cands: list[dict[str, Any]]
) -> tuple[float, float]:
    marks = sorted([0.0] + [c["s_km"] for c in cands] + [prof.s[-1]])
    best = (0.0, 0.0)
    for a, b in zip(marks, marks[1:]):
        if b - a > best[1] - best[0]:
            best = (a, b)
    return best


def apple_maps_url(lat: float, lon: float, name: str = "") -> str:
    from urllib.parse import quote

    q = f"&q={quote(name)}" if name else ""
    return f"https://maps.apple.com/?daddr={lat:.6f},{lon:.6f}&dirflg=d{q}"


async def plan_trip(
    api: RouteApi, req: PlanRequest
) -> tuple[dict[str, Any], PlanState]:
    cap = req.capacity_kwh or req.vehicle.usable_kwh
    exclude = [a for a in req.avoid if a in ("motorway", "toll", "ferry")]
    waypoints = [req.start.point] + [v.point for v in req.via] + [req.destination.point]
    try:
        route = await api.route(waypoints, exclude)
    except RouteApiError as err:
        raise PlanError(str(err)) from err
    warnings: list[str] = []
    if exclude and not route.get("excluded"):
        warnings.append(
            "Der Routing-Dienst konnte Autobahn/Maut/Fähre nicht ausschließen – Route ohne diese Einschränkung."
        )
    weather_cache: dict[str, Any] = {}
    prof, w = await build_profile(api, req, route, weather_cache)
    warnings += w
    batt0 = req.batt_temp if req.batt_temp is not None else prof.ambient[0] + 3

    direct_need = soc_needed_direct(_profile_for_optimizer(prof), cap, req.min_soc_dest)
    if req.keep_chargers is not None:
        raw = req.keep_chargers
    elif direct_need <= req.soc_start:
        raw = []
        try:  # alternatives for the map even without a planned stop
            line = [prof.points[i] for i in simplify_to(prof.points, 300)]
            raw, cw = await api.chargers(
                line, req.search_radius_km, req.vehicle.connector
            )
            warnings += cw
        except RouteApiError as err:
            warnings.append(str(err))
    else:
        line = [prof.points[i] for i in simplify_to(prof.points, 300)]
        try:
            raw, cw = await api.chargers(
                line, req.search_radius_km, req.vehicle.connector
            )
        except RouteApiError as err:
            raise PlanError(str(err)) from err
        warnings += cw

    cands = place_chargers(req, prof, raw)
    nodes = _nodes(prof, _thin(cands))
    opt_prof = _profile_for_optimizer(prof)
    sol = optimize(req.vehicle, opt_prof, nodes, _params(req, cap, batt0))
    relaxed = False
    if sol is None:
        sol = optimize(
            req.vehicle, opt_prof, nodes, _params(req, cap, batt0, relax=True)
        )
        relaxed = sol is not None
    if sol is None:
        a, b = _largest_gap(prof, cands)
        plug = "CHAdeMO" if req.vehicle.connector == "chademo" else "CCS"
        if req.soc_start < direct_need and not cands:
            raise PlanError(
                f"Keine {plug}-Schnelllader (≥ {req.min_power_kw:.0f} kW) entlang der Route gefunden."
            )
        raise PlanError(
            f"Nicht machbar: zwischen km {a:.0f} und km {b:.0f} gibt es keinen {plug}-Schnelllader "
            f"(≥ {req.min_power_kw:.0f} kW), die Lücke ist zu groß für den Akku."
        )
    if relaxed:
        warnings.append("Nur machbar mit Laden bis 100 % und Reserve bis 5 % – knapp!")

    # final route through the chosen chargers; a charger that the road only reaches with a
    # big loop (rest area on the other side of the motorway) is dropped and the stops re-chosen
    prof2 = prof
    bad: set[str] = set()
    for _attempt in range(4):
        stop_cands = [st.node.ref for st in sol.stops]
        if not stop_cands:
            prof2 = prof
            break
        via_s = [project(prof.points, prof.s, v.point)[0] for v in req.via]
        seq: list[tuple[float, Point, dict[str, Any] | None]] = [
            (s, v.point, None) for s, v in zip(via_s, req.via)
        ]
        seq += [(c["s_km"], (c["lat"], c["lon"]), c) for c in stop_cands]
        seq.sort(key=lambda x: x[0])
        try:
            route2 = await api.route(
                [req.start.point] + [p for _, p, _ in seq] + [req.destination.point],
                exclude if route.get("excluded") else None,
            )
        except RouteApiError:
            warnings.append(
                "Feinroute über die Ladesäulen nicht abrufbar – Umwege geschätzt."
            )
            prof2 = prof
            break
        culprit = _loop_charger(seq, route2.get("legs_km") or [], prof.s[-1])
        if culprit is None:
            try:
                prof2, w2 = await build_profile(api, req, route2, weather_cache)
                warnings += [w for w in w2 if w not in warnings]
            except PlanError:
                prof2 = prof
            break
        bad.add(culprit["id"])
        nodes = [nd for nd in nodes if nd.ref["id"] not in bad]
        retry = optimize(
            req.vehicle, opt_prof, nodes, _params(req, cap, batt0, relaxed)
        )
        if retry is None:
            warnings.append(
                f"{culprit['name']} ist nur mit Umweg erreichbar (andere Fahrtrichtung?) – bitte prüfen."
            )
            prof2, w2 = await build_profile(api, req, route2, weather_cache)
            warnings += [w for w in w2 if w not in warnings]
            break
        sol = retry
    if bad:
        cands = [c for c in cands if c["id"] not in bad]

    result, state = simulate(req, prof2, cap, batt0, list(sol.stops), cands, relaxed)
    # home charging advice (what a higher start SOC would bring)
    adv: dict[str, Any] = {
        "soc_fuer_direkt": round(direct_need, 0),
        "direkt_moeglich": direct_need <= 100,
    }
    if sol.stops and req.soc_start < 100:
        full = optimize(
            req.vehicle,
            opt_prof,
            nodes,
            Params(
                **{**_params(req, cap, batt0, relaxed).__dict__, "soc_start": 100.0}
            ),
        )
        if full is not None:
            adv["stopps_bei_100"] = len(full.stops)
            adv["minuten_gespart_bei_100"] = max(
                0, round(sol.total_min - full.total_min)
            )
    result["laden_vor_abfahrt"] = adv
    result["warnungen"] = warnings + result["warnungen"]
    state.chargers = raw
    return result, state


def simulate(
    req: PlanRequest,
    prof: RouteProfile,
    cap: float,
    batt0: float,
    stops: list[Any],
    cands: list[dict[str, Any]],
    relaxed: bool = False,
) -> tuple[dict[str, Any], PlanState]:
    """Drive the final route with the chosen stops and work out times, SOCs and costs."""
    dep = req.departure or datetime.now(timezone.utc)
    max_soc = 100.0 if relaxed else req.max_soc
    min_c = min(req.min_soc_charger, 5.0) if relaxed else req.min_soc_charger
    min_d = min(req.min_soc_dest, 5.0) if relaxed else req.min_soc_dest
    stop_idx = []
    for st in stops:
        c = st.node.ref
        s, _, _ = project(prof.points, prof.s, (c["lat"], c["lon"]))
        stop_idx.append(_index_at(prof, s))
    marks = stop_idx + [len(prof.s) - 1]

    warnings: list[str] = []
    soc = req.soc_start
    batt = batt0
    t_h = 0.0  # since departure, incl. charging
    prev = 0
    out_stops = []
    trace: list[list[float]] = []
    charge_total = 0.0
    kwh_total = 0.0
    cost_total = 0.0
    stop_socs = []
    for n, idx in enumerate(marks):
        # drive prev → idx
        for k in range(prev + 1, idx + 1):
            soc -= (prof.cum_e[k] - prof.cum_e[k - 1]) / cap * 100.0
            if k % max(1, len(prof.s) // 250) == 0 or k == idx:
                trace.append([round(prof.s[k], 1), round(soc, 1)])
        e_leg = prof.cum_e[idx] - prof.cum_e[prev]
        h_leg = prof.cum_t[idx] - prof.cum_t[prev]
        batt = drive_heating(
            req.vehicle, batt, prof.ambient[idx], max(0.0, e_leg), h_leg
        )
        t_h += h_leg
        if n == len(marks) - 1:
            break
        st = stops[n]
        c = st.node.ref
        nxt = marks[n + 1]
        target = min_d if n + 1 == len(marks) - 1 else min_c
        e_next = prof.cum_e[nxt] - prof.cum_e[idx]
        peak = max(prof.cum_e[idx : nxt + 1]) - prof.cum_e[idx]
        need = max(target + e_next / cap * 100.0, 3.0 + peak / cap * 100.0)
        depart = min(max_soc, max(need, st.soc_depart))
        if need > max_soc + 0.5:
            warnings.append(
                f"Etappe nach {c['name']} ist knapp: Ankunft unter {target:.0f} %."
            )
        arrive = soc
        if arrive < min_c - 1.0:
            warnings.append(
                f"Achtung: {c['name']} wird nur mit {arrive:.0f} % erreicht."
            )
        ch = charge_session(req.vehicle, arrive, depart, cap, batt, c["power_used_kw"])
        cost = ch.kwh / CHARGE_EFFICIENCY * req.price_kwh
        arrive_t = dep + timedelta(hours=t_h)
        t_h += (ch.minutes + req.stop_overhead_min) / 60.0
        charge_total += ch.minutes + req.stop_overhead_min
        kwh_total += ch.kwh
        cost_total += cost
        out_stops.append(
            {
                "nr": n + 1,
                "id": c["id"],
                "name": c["name"],
                "betreiber": c["operator"],
                "ort": c.get("city", ""),
                "lat": c["lat"],
                "lon": c["lon"],
                "leistung_kw": round(c["power_kw"]) if c["power_known"] else None,
                "anschluesse": c["count"],
                "quelle": c["source"],
                "ocm_id": c.get("ocm_id"),
                "nur_kunden": c.get("customers_only", False),
                "live": c.get("live"),
                "oeffnungszeiten": c.get("opening_hours", ""),
                "km": round(prof.s[idx], 1),
                "km_seit_vorher": round(prof.s[idx] - prof.s[prev], 1),
                "ankunft": arrive_t.isoformat(),
                "abfahrt": (dep + timedelta(hours=t_h)).isoformat(),
                "soc_ankunft": round(arrive, 1),
                "soc_abfahrt": round(depart, 1),
                "lade_min": round(ch.minutes),
                "lade_kwh": round(ch.kwh, 1),
                "kosten_eur": round(cost, 2),
                "mittel_kw": round(ch.avg_kw),
                "max_kw": round(ch.max_kw),
                "akku_temp_ankunft": round(batt, 1),
                "akku_temp_abfahrt": round(ch.temp_end, 1),
                "temperatur_begrenzt": ch.limited_by_temp,
                "apple_maps": apple_maps_url(c["lat"], c["lon"], c["name"]),
                "alternativen": _alternatives(
                    cands, c, prof, soc, cap, req.min_soc_charger
                ),
            }
        )
        stop_socs.append((round(arrive, 1), round(depart, 1)))
        lim = req.vehicle.temp_limit
        hot = lerp_table(lim, ch.temp_end) < lerp_table(lim, 25.0) - 1
        if ch.limited_by_temp and ch.temp_end >= 35 and hot:
            hint = " (Rapidgate)" if req.vehicle.rapidgate else ""
            warnings.append(
                f"Stopp {n + 1}: Akku warm ({batt:.0f} → {ch.temp_end:.0f} °C), Laden gedrosselt{hint}."
            )
        elif ch.limited_by_temp and batt < 18 and ch.minutes >= 10:
            warnings.append(
                f"Stopp {n + 1}: Akku kalt ({batt:.0f} °C), Laden anfangs langsamer."
            )
        batt = ch.temp_end
        soc = depart
        trace.append([round(prof.s[idx], 1), round(soc, 1)])
        prev = idx
    soc_dest = soc
    if soc_dest < min_d - 0.5:
        warnings.append(f"Ankunft mit nur {soc_dest:.0f} % (Wunsch {min_d:.0f} %).")
    if soc_dest < 0:
        warnings.append("Achtung: Ziel so nicht erreichbar!")
    energy = prof.cum_e[-1]
    km = prof.s[-1]
    geo_idx = simplify_to(prof.points, 450)
    elev_step = max(1, len(prof.s) // 200)
    dest_t = dep + timedelta(hours=t_h)
    result = {
        "fahrzeug": req.vehicle.key,
        "fahrzeug_name": req.vehicle.name,
        "stecker": "CHAdeMO" if req.vehicle.connector == "chademo" else "CCS",
        "erstellt": datetime.now(timezone.utc).isoformat(),
        "abfahrt": dep.isoformat(),
        "ankunft": dest_t.isoformat(),
        "start": {
            "name": req.start.label,
            "lat": req.start.point[0],
            "lon": req.start.point[1],
        },
        "ziel": {
            "name": req.destination.label,
            "lat": req.destination.point[0],
            "lon": req.destination.point[1],
        },
        "zwischenziele": [
            {"name": v.label, "lat": v.point[0], "lon": v.point[1]} for v in req.via
        ],
        "km": round(km, 1),
        "fahrzeit_min": round(prof.cum_t[-1] * 60),
        "ladezeit_min": round(charge_total),
        "gesamt_min": round(t_h * 60),
        "soc_start": round(req.soc_start, 1),
        "soc_ziel": round(soc_dest, 1),
        "energie_kwh": round(energy, 1),
        "verbrauch_kwh_100km": round(energy / km * 100, 1) if km > 0 else None,
        "geladen_kwh": round(kwh_total, 1),
        "kosten_eur": round(cost_total, 2),
        "kapazitaet_kwh": round(cap, 1),
        "akku_temp_start": round(batt0, 1),
        "akku_temp_ziel": round(batt, 1),
        "stopps": out_stops,
        "soc_verlauf": trace,
        "hoehe": [
            [round(prof.s[k], 1), round(prof.elev[k])]
            for k in range(0, len(prof.s), elev_step)
        ],
        "geometrie": [
            [round(prof.points[i][0], 5), round(prof.points[i][1], 5)] for i in geo_idx
        ],
        "wetter": {
            "temp_min": round(min(prof.ambient), 1),
            "temp_max": round(max(prof.ambient), 1),
            "gegenwind_max_ms": round(max(prof.wind), 1),
            "regen": any(r >= 0.2 for r in prof.rain),
        },
        "apple_maps": out_stops[0]["apple_maps"]
        if out_stops
        else apple_maps_url(*req.destination.point, req.destination.label),
        "einstellungen": {
            "min_soc_lader": req.min_soc_charger,
            "min_soc_ziel": req.min_soc_dest,
            "max_soc": req.max_soc,
            "reisetempo": req.cruise_kmh,
            "tempo_faktor": round(req.speed_factor * 100),
            "verbrauchsfaktor": round(req.consumption_factor * 100),
            "zuladung_kg": req.payload_kg,
            "min_leistung_kw": req.min_power_kw,
            "meiden": req.avoid,
            "preis_kwh": req.price_kwh,
        },
        "ladesaeulen_karte": [
            {
                "name": c["name"],
                "lat": c["lat"],
                "lon": c["lon"],
                "kw": round(c["power_kw"]) if c["power_known"] else None,
            }
            for c in sorted(cands, key=lambda c: c["s_km"])[:150]
        ],
        "warnungen": warnings,
    }
    state = PlanState(
        prof, [prof.s[i] for i in stop_idx], stop_socs, cap, req.consumption_factor, []
    )
    return result, state


def _alternatives(
    cands: list[dict[str, Any]],
    chosen: dict[str, Any],
    prof: RouteProfile,
    soc_arrive: float,
    cap: float,
    min_soc: float = 0.0,
) -> list[dict[str, Any]]:
    """Up to three reachable chargers near a planned stop (arrival at least the charger minimum)."""
    s0 = next((c["s_km"] for c in cands if c["id"] == chosen["id"]), None)
    if s0 is None:
        return []
    near = [c for c in cands if c["id"] != chosen["id"] and abs(c["s_km"] - s0) <= 25]
    near.sort(
        key=lambda c: (
            abs(c["s_km"] - s0) / 10 - (c["power_used_kw"] / 50),
            c["detour_km"],
        )
    )
    out = []
    i0 = _index_at(prof, s0)
    for c in near:
        if len(out) >= 3:
            break
        i = _index_at(prof, c["s_km"])
        soc = soc_arrive - (prof.cum_e[i] - prof.cum_e[i0]) / cap * 100.0
        if soc < min_soc:
            continue
        out.append(
            {
                "name": c["name"],
                "lat": c["lat"],
                "lon": c["lon"],
                "leistung_kw": round(c["power_kw"]) if c["power_known"] else None,
                "km": round(c["s_km"], 1),
                "umweg_km": round(c["detour_km"] * 2, 1),
                "soc_ankunft": round(soc, 1),
                "apple_maps": apple_maps_url(c["lat"], c["lon"], c["name"]),
            }
        )
    return out


def remaining_from(
    state: PlanState, s_now: float, soc_now: float | None, live_factor: float
) -> dict[str, Any]:
    """Prediction from the current position: SOC at the next stop and at the destination."""
    prof = state.profile
    i_now = _index_at(prof, s_now)
    nxt = [s for s in state.stops_s if s > s_now + 0.3]
    out: dict[str, Any] = {"rest_km": round(max(0.0, prof.s[-1] - s_now), 1)}
    out["rest_fahr_h"] = max(0.0, prof.cum_t[-1] - prof.cum_t[i_now])
    if soc_now is None:
        return out

    def soc_at(s: float) -> float:
        j = _index_at(prof, s)
        return (
            soc_now
            - (prof.cum_e[j] - prof.cum_e[i_now])
            * live_factor
            / state.capacity_kwh
            * 100.0
        )

    if nxt:
        out["soc_naechster_stopp"] = round(soc_at(nxt[0]), 1)
        out["km_naechster_stopp"] = round(nxt[0] - s_now, 1)
    out["soc_ziel_ohne_laden"] = round(soc_at(prof.s[-1]), 1)
    return out


def model_energy(state: PlanState, s_from: float, s_to: float) -> float:
    prof = state.profile
    return prof.cum_e[_index_at(prof, s_to)] - prof.cum_e[_index_at(prof, s_from)]
