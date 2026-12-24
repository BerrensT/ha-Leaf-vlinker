"""Route planner inside Home Assistant: plan on request, watch the trip, re-plan when needed."""

from __future__ import annotations

import asyncio
import logging
from bisect import bisect_left
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_LATITUDE,
    ATTR_LONGITUDE,
    STATE_HOME,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import (
    CALLBACK_TYPE,
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .route_api import RouteApi, RouteApiError
from .route_chargerdb import ChargerDB
from .route_const import (
    ARRIVED_KM,
    AT_STOP_KM,
    CHARGER_DB_STORE_KEY,
    CONF_LEAF_BATT_TEMP,
    CONF_LEAF_CAPACITY,
    CONF_LEAF_CHARGING,
    CONF_LEAF_POSITION,
    CONF_LEAF_POSITION_DRIVING,
    CONF_LEAF_SOC,
    CONF_LEAF_SOC_FALLBACK,
    CONF_LIVE_ACTIVITY,
    CONF_MG4_CAPACITY_KWH,
    CONF_MG4_CHARGING,
    CONF_MG4_POSITION,
    CONF_MG4_SOC,
    CONF_NOTIFY,
    CONF_OCM_KEY,
    CONF_PRICE_AWAY,
    CONF_WEATHER,
    DB_COUNTRY_PAUSE_S,
    DB_FIRST_DELAY_S,
    DB_RETRY_PAUSES_S,
    DEFAULTS,
    LIVE_ACTIVITY_GAP_S,
    LIVE_TAG,
    OFF_ROUTE_KM,
    REPLAN_MIN_GAP_S,
    SIGNAL_ROUTE_UPDATE,
    SOC_FRESH_S,
    ST_ARRIVED,
    ST_CHARGING,
    ST_DRIVING,
    ST_ERROR,
    ST_IDLE,
    ST_PLANNED,
    ST_PLANNING,
    STORE_KEY,
    TICK_S,
)
from .route_geo import Point, haversine, parse_latlon, project
from .route_model import PROFILES, VehicleProfile
from .route_planner import (
    Place,
    PlanError,
    PlanRequest,
    PlanState,
    apple_maps_url,
    model_energy,
    plan_trip,
    remaining_from,
)

_LOGGER = logging.getLogger(__name__)

HOME_WORDS = ("zuhause", "zu hause", "home", "daheim")


def _num(state: State | None) -> float | None:
    if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE, "", "None"):
        return None
    try:
        return float(state.state)
    except ValueError:
        return None


def _iso_local(value: str | None) -> str:
    if not value:
        return "–"
    t = dt_util.parse_datetime(value)
    return dt_util.as_local(t).strftime("%H:%M") if t else "–"


class RouteManager:
    """Owns the current plan and the trip that follows it."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.state: str = ST_IDLE
        self.plan: dict[str, Any] | None = None
        self.plan_state: PlanState | None = None
        self.request: dict[str, Any] | None = None  # service data of the last plan
        self.trip: dict[str, Any] | None = None
        self.live: dict[str, Any] = {}
        self.error: str | None = None
        self.factors: dict[str, float] = {"leaf": 1.0, "mg4": 1.0}
        self.recent: list[dict[str, Any]] = []
        self.history: list[dict[str, Any]] = []
        self._store: Store = Store(hass, 1, STORE_KEY)
        self._unsubs: list[CALLBACK_TYPE] = []
        self._pending: CALLBACK_TYPE | None = None
        self._busy = False
        self.chargers_db = ChargerDB()
        self._db_store: Store = Store(hass, 1, CHARGER_DB_STORE_KEY)
        self._db_task: asyncio.Task | None = None
        self._db_unsubs: list[CALLBACK_TYPE] = []
        self.db_error: str | None = None

    # ---------------- options ----------------
    def opt(self, key: str) -> Any:
        v = self.entry.options.get(key)
        return DEFAULTS.get(key) if v in (None, "") and key != CONF_OCM_KEY else v

    @property
    def api(self) -> RouteApi:
        return RouteApi(
            async_get_clientsession(self.hass), self.opt(CONF_OCM_KEY), self.chargers_db
        )

    # ---------------- lifecycle ----------------
    async def async_start(self) -> None:
        try:
            self.chargers_db.load(await self._db_store.async_load())
        except (ValueError, TypeError, KeyError) as err:
            _LOGGER.warning("Ladesäulenliste beschädigt, wird neu geladen: %s", err)
        self._db_unsubs.append(
            async_call_later(self.hass, DB_FIRST_DELAY_S, self._db_kick)
        )
        self._db_unsubs.append(
            async_track_time_change(
                self.hass, self._db_kick, hour=3, minute=40, second=0
            )
        )
        data = await self._store.async_load() or {}
        self.factors.update(
            {
                k: float(v)
                for k, v in (data.get("faktoren") or {}).items()
                if k in PROFILES
            }
        )
        self.recent = data.get("ziele") or []
        self.history = data.get("fahrten") or []
        saved = data.get("aktiv")
        if saved and saved.get("plan") and saved.get("request"):
            # resume after a restart: plan again from the current position
            self.plan, self.request, self.trip = (
                saved["plan"],
                saved["request"],
                saved.get("trip"),
            )
            self.state = ST_PLANNED
            if self.trip:
                self.hass.async_create_task(self._resume())

    async def _resume(self) -> None:
        try:
            await self.async_plan(
                self.request or {},
                from_vehicle=True,
                reason="Neustart von Home Assistant",
                keep_trip=True,
            )
            self._begin_watch()
            self.state = ST_DRIVING
            self._push_update()
        except (PlanError, HomeAssistantError) as err:
            _LOGGER.warning("Fahrt nach Neustart nicht fortgesetzt: %s", err)
            self.trip = None
            await self._save()

    async def async_stop(self) -> None:
        self._end_watch()
        for u in self._db_unsubs:
            u()
        self._db_unsubs.clear()
        if self._db_task and not self._db_task.done():
            self._db_task.cancel()

    # ---------------- local charger list ----------------
    @callback
    def _db_kick(self, _now: Any = None) -> None:
        if self._db_task and not self._db_task.done():
            return
        if not self.chargers_db.due():
            return
        self._db_task = self.hass.async_create_background_task(
            self._db_refresh(), "routenplaner_ladesaeulen"
        )

    async def _db_refresh(self) -> None:
        """Fetch every missing/old country; the public servers are often busy, so wait and retry."""
        api = self.api
        for code in self.chargers_db.due():
            for attempt, pause in enumerate((*DB_RETRY_PAUSES_S, None)):
                try:
                    els = await api.overpass_country(code)
                except RouteApiError as err:
                    self.db_error = str(err)
                    self._push_update()
                    _LOGGER.info("%s (Versuch %s)", err, attempt + 1)
                    if pause is None:
                        break
                    await asyncio.sleep(pause)
                    continue
                n = self.chargers_db.set_country(code, els)
                self.db_error = None
                _LOGGER.info("Ladesäulenliste %s: %s Schnelllader", code, n)
                await self._db_store.async_save(self.chargers_db.dump())
                self._push_update()
                break
            await asyncio.sleep(DB_COUNTRY_PAUSE_S)

    async def _save(self) -> None:
        aktiv = None
        if self.plan and self.request:
            aktiv = {"plan": self.plan, "request": self.request, "trip": self.trip}
        await self._store.async_save(
            {
                "faktoren": self.factors,
                "ziele": self.recent[:10],
                "fahrten": self.history[-30:],
                "aktiv": aktiv,
            }
        )

    @callback
    def _push_update(self) -> None:
        async_dispatcher_send(self.hass, SIGNAL_ROUTE_UPDATE)

    # ---------------- vehicle data ----------------
    def vehicle_entities(self, key: str) -> dict[str, str | None]:
        if key == "leaf":
            return {
                "soc": self.opt(CONF_LEAF_SOC),
                "soc_fallback": self.opt(CONF_LEAF_SOC_FALLBACK),
                "position": self.opt(CONF_LEAF_POSITION),
                "position_driving": self.opt(CONF_LEAF_POSITION_DRIVING),
                "charging": self.opt(CONF_LEAF_CHARGING),
                "batt_temp": self.opt(CONF_LEAF_BATT_TEMP),
            }
        return {
            "soc": self.opt(CONF_MG4_SOC),
            "soc_fallback": None,
            "position": self.opt(CONF_MG4_POSITION),
            "position_driving": self.opt(CONF_MG4_POSITION),
            "charging": self.opt(CONF_MG4_CHARGING),
            "batt_temp": None,
        }

    def soc(self, key: str, fresh_only: bool = False) -> tuple[float | None, str]:
        ents = self.vehicle_entities(key)
        for name in ("soc", "soc_fallback"):
            eid = ents.get(name)
            if not eid:
                continue
            st = self.hass.states.get(eid)
            v = _num(st)
            if v is None:
                continue
            if (
                fresh_only
                and (dt_util.utcnow() - st.last_updated).total_seconds() > SOC_FRESH_S
            ):
                continue
            return v, eid
        return None, ""

    def capacity(self, key: str) -> float:
        if key == "leaf":
            v = _num(self.hass.states.get(self.opt(CONF_LEAF_CAPACITY) or ""))
            # estimate of the whole pack; usable is a little less (bottom buffer)
            return v * 0.97 if v and 15 < v < 45 else PROFILES["leaf"].usable_kwh
        try:
            return float(self.opt(CONF_MG4_CAPACITY_KWH))
        except (TypeError, ValueError):
            return PROFILES["mg4"].usable_kwh

    def position(self, key: str, driving: bool = False) -> Point | None:
        ents = self.vehicle_entities(key)
        order = (
            ["position_driving", "position"]
            if driving
            else ["position", "position_driving"]
        )
        for name in order:
            st = self.hass.states.get(ents.get(name) or "")
            if st is None:
                continue
            lat, lon = (
                st.attributes.get(ATTR_LATITUDE),
                st.attributes.get(ATTR_LONGITUDE),
            )
            if lat is not None and lon is not None:
                return float(lat), float(lon)
            if st.state == STATE_HOME:
                return self._home()
        return None

    def _home(self) -> Point:
        return self.hass.config.latitude, self.hass.config.longitude

    def is_charging(self, key: str) -> bool:
        st = self.hass.states.get(self.vehicle_entities(key).get("charging") or "")
        if st is None:
            return False
        return st.state in ("on", "dc_schnell", "charging", "true")

    def ambient(self) -> float:
        st = self.hass.states.get(self.opt(CONF_WEATHER) or "")
        if st is not None:
            try:
                return float(st.attributes.get("temperature"))
            except (TypeError, ValueError):
                pass
        return 10.0

    def price(self) -> float:
        v = _num(self.hass.states.get(self.opt(CONF_PRICE_AWAY) or ""))
        return v if v and 0.05 < v < 2.0 else 0.59

    # ---------------- places ----------------
    async def resolve(self, text: str, api: RouteApi) -> Place:
        t = (text or "").strip()
        if not t:
            raise PlanError("Kein Ort angegeben.")
        if t.lower() in HOME_WORDS:
            return Place(self._home(), "Zuhause")
        p = parse_latlon(t)
        if p:
            return Place(p, t)
        for r in self.recent:
            if r.get("name", "").lower() == t.lower():
                return Place((r["lat"], r["lon"]), r["name"])
        st = self.hass.states.get(t)
        if st is None and not t.startswith("zone."):
            # zone by its friendly name ("Arbeit")
            st = next(
                (
                    z
                    for z in self.hass.states.async_all("zone")
                    if z.name.lower() == t.lower()
                ),
                None,
            )
        if st is not None and st.attributes.get(ATTR_LATITUDE) is not None:
            return Place(
                (
                    float(st.attributes[ATTR_LATITUDE]),
                    float(st.attributes[ATTR_LONGITUDE]),
                ),
                st.name,
            )
        try:
            p, label = await api.geocode(t)
        except RouteApiError as err:
            raise PlanError(str(err)) from err
        return Place(p, label)

    # ---------------- planning ----------------
    async def async_plan(
        self,
        data: dict[str, Any],
        from_vehicle: bool = False,
        reason: str = "",
        keep_trip: bool = False,
        exclude_ids: list[str] | None = None,
        reuse_chargers: bool = False,
    ) -> dict[str, Any]:
        if self._busy:
            raise HomeAssistantError("Es läuft schon eine Planung.")
        self._busy = True
        prev_state = self.state
        self.state = ST_PLANNING
        self._push_update()
        try:
            plan = await self._plan(data, from_vehicle, exclude_ids, reuse_chargers)
        except PlanError as err:
            self.error = str(err)
            self.state = ST_ERROR if not keep_trip else prev_state
            self._push_update()
            raise HomeAssistantError(str(err)) from err
        finally:
            self._busy = False
        if reason:
            plan["grund"] = reason
        self.plan = plan
        self.error = None
        self.request = dict(data)
        if not keep_trip:
            self.trip = None
            self.state = ST_PLANNED
        else:
            self.state = (
                prev_state if prev_state in (ST_DRIVING, ST_CHARGING) else ST_DRIVING
            )
        self._remember(plan["ziel"])
        await self._save()
        self._push_update()
        return plan

    async def _plan(
        self,
        data: dict[str, Any],
        from_vehicle: bool,
        exclude_ids: list[str] | None,
        reuse: bool,
    ) -> dict[str, Any]:
        key = data.get("vehicle", "mg4")
        if key not in PROFILES:
            raise PlanError(f"Unbekanntes Fahrzeug: {key}")
        veh: VehicleProfile = PROFILES[key]
        api = self.api
        driving = self.trip is not None
        if from_vehicle or not data.get("start"):
            pos = self.position(key, driving=driving)
            if pos is None:
                raise PlanError(
                    "Standort des Fahrzeugs unbekannt – bitte Start angeben."
                )
            near_home = haversine(pos, self._home()) < 0.3
            start = Place(
                pos,
                "Zuhause"
                if near_home
                else ("Aktueller Standort" if driving else "Standort Fahrzeug"),
            )
        else:
            start = await self.resolve(data["start"], api)
        dest = await self.resolve(data["destination"], api)
        via = [await self.resolve(v, api) for v in _split(data.get("via"))]
        soc = data.get("start_soc") if not from_vehicle else None
        if soc is None:
            soc, _ = self.soc(key)
        if soc is None:
            raise PlanError("Ladestand unbekannt – bitte Start-Ladestand angeben.")
        dep = data.get("departure")
        if isinstance(dep, str):
            dep = dt_util.parse_datetime(dep)
        if isinstance(dep, datetime):
            dep = dt_util.as_utc(
                dep
                if dep.tzinfo
                else dep.replace(tzinfo=dt_util.get_default_time_zone())
            )
        if from_vehicle or dep is None or dep < dt_util.utcnow():
            dep = dt_util.utcnow()
        batt = None
        bt_ent = self.vehicle_entities(key).get("batt_temp")
        if bt_ent:
            batt = _num(self.hass.states.get(bt_ent))
        factor = data.get("consumption_factor")
        factor = float(factor) / 100.0 if factor else self.factors.get(key, 1.0)
        if self.trip and from_vehicle:
            factor = (
                factor * self.trip.get("mult", 1.0) * self.trip.get("live_factor", 1.0)
            )
        avoid = [
            a
            for a, k in (
                ("motorway", "avoid_motorways"),
                ("toll", "avoid_tolls"),
                ("ferry", "avoid_ferries"),
            )
            if data.get(k)
        ]
        req = PlanRequest(
            vehicle=veh,
            start=start,
            destination=dest,
            via=via,
            departure=dep,
            soc_start=float(soc),
            capacity_kwh=self.capacity(key),
            batt_temp=batt,
            min_soc_charger=float(data.get("charger_min_soc", 10)),
            min_soc_dest=float(data.get("arrival_soc", 15)),
            max_soc=float(data.get("max_charge_soc", veh.default_max_soc)),
            cruise_kmh=float(data.get("cruise_speed", veh.default_cruise_kmh)),
            speed_factor=float(data.get("speed_factor", 100)) / 100.0,
            consumption_factor=factor,
            payload_kg=float(data.get("payload_kg", 0)),
            min_power_kw=float(data.get("min_charger_power", veh.default_min_power_kw)),
            avoid=avoid,
            stop_penalty_min=float(data.get("stop_penalty_min", 0)),
            exclude_operators=_split(data.get("exclude_operators"), ","),
            prefer_operators=_split(data.get("prefer_operators"), ","),
            exclude_charger_ids=list(exclude_ids or [])
            + list((self.trip or {}).get("excluded", [])),
            price_kwh=self.price(),
            ambient_fallback=self.ambient(),
            keep_chargers=self.plan_state.chargers
            if (reuse and self.plan_state and self.plan_state.chargers)
            else None,
        )
        plan, state = await plan_trip(api, req)
        self.plan_state = state
        plan["soc_quelle"] = self.soc(key)[1]
        plan["verbrauchsfaktor_gelernt"] = round(self.factors.get(key, 1.0) * 100)
        return plan

    def _remember(self, place: dict[str, Any]) -> None:
        if place.get("name") in ("Aktueller Standort", "Standort Fahrzeug"):
            return
        self.recent = [r for r in self.recent if r.get("name") != place["name"]]
        self.recent.insert(
            0, {"name": place["name"], "lat": place["lat"], "lon": place["lon"]}
        )
        self.recent = self.recent[:10]

    async def async_home_charge_plan(self) -> dict[str, Any]:
        """Set the departure plan in evcc to the SOC the trip needs (charging before the trip)."""
        if not self.plan:
            raise HomeAssistantError("Noch keine Route geplant.")
        key = self.plan["fahrzeug"]
        adv = self.plan.get("laden_vor_abfahrt") or {}
        target = adv.get("soc_fuer_direkt", 80)
        target = int(
            min(
                100,
                max(
                    self.plan["soc_start"],
                    target if adv.get("direkt_moeglich") else 100,
                ),
            )
        )
        target = int(5 * round(target / 5 + 0.49))
        if key == "leaf":
            # evcc uses the dashboard scale for the Leaf; BMS-% is a little higher → round up generously
            target = min(100, target + 5)
        vehicle = PROFILES[key].evcc_vehicle
        dep = dt_util.parse_datetime(self.plan["abfahrt"]) or dt_util.utcnow()
        if dep < dt_util.utcnow() + timedelta(minutes=30):
            raise HomeAssistantError(
                "Abfahrt ist zu bald für eine Ladeplanung – bitte Abfahrtszeit setzen."
            )
        await self.hass.services.async_call(
            "evcc_intg",
            "set_vehicle_plan",
            {
                "vehicle": vehicle,
                "soc": min(100, target),
                "startdate": dt_util.as_local(dep).strftime("%Y-%m-%d %H:%M:%S"),
            },
            blocking=True,
        )
        return {"fahrzeug": vehicle, "soc": target, "abfahrt": dep.isoformat()}

    # ---------------- trip monitoring ----------------
    async def async_start_trip(self) -> None:
        if not self.plan or not self.plan_state:
            raise HomeAssistantError("Erst eine Route planen.")
        key = self.plan["fahrzeug"]
        soc, _ = self.soc(key)
        self.trip = {
            "vehicle": key,
            "started": dt_util.utcnow().isoformat(),
            "start_soc": soc,
            "ref_s": 0.0,
            "ref_soc": soc,
            "live_factor": 1.0,
            "s": 0.0,
            "off_count": 0,
            "last_replan": 0.0,
            "last_live": 0.0,
            "last_status_check": 0.0,
            "notified": [],
            "excluded": [],
            "replans": 0,
            "at_stop": None,
        }
        self.state = ST_DRIVING
        self._begin_watch()
        await self._save()
        first = self.plan["stopps"][0] if self.plan["stopps"] else None
        msg = (
            f"Ziel {self.plan['ziel']['name']} um {_iso_local(self.plan['ankunft'])} mit {self.plan['soc_ziel']:.0f} %. "
            + (
                f"Erster Stopp: {first['name']} (km {first['km']:.0f}, {first['soc_ankunft']:.0f} %)."
                if first
                else "Kein Ladestopp nötig."
            )
        )
        await self._notify(
            "Routenplaner: Fahrt gestartet", msg, self.plan["apple_maps"]
        )
        self._push_update()
        self.hass.async_create_task(self._update())

    async def async_stop_trip(self, arrived: bool = False) -> None:
        self._end_watch()
        if self.trip and arrived:
            self._learn()
        if self.trip:
            self.history.append(
                {
                    "fahrzeug": self.trip["vehicle"],
                    "start": self.trip["started"],
                    "ende": dt_util.utcnow().isoformat(),
                    "ziel": (self.plan or {}).get("ziel", {}).get("name"),
                    "angekommen": arrived,
                    "faktor": round(
                        self.trip.get("mult", 1.0) * self.trip.get("live_factor", 1.0),
                        3,
                    ),
                    "neuplanungen": self.trip.get("replans", 0),
                }
            )
        self.trip = None
        self.state = ST_ARRIVED if arrived else (ST_PLANNED if self.plan else ST_IDLE)
        await self._clear_live()
        await self._save()
        self._push_update()

    def clear(self) -> None:
        self._end_watch()
        self.plan = self.plan_state = self.request = self.trip = None
        self.state = ST_IDLE
        self.hass.async_create_task(self._save())
        self._push_update()

    def _begin_watch(self) -> None:
        self._end_watch()
        key = (self.trip or {}).get("vehicle") or (self.plan or {}).get(
            "fahrzeug", "mg4"
        )
        ents = [e for e in self.vehicle_entities(key).values() if e]
        self._unsubs.append(
            async_track_time_interval(self.hass, self._tick, timedelta(seconds=TICK_S))
        )
        self._unsubs.append(
            async_track_state_change_event(self.hass, ents, self._changed)
        )

    def _end_watch(self) -> None:
        for u in self._unsubs:
            u()
        self._unsubs.clear()
        if self._pending:
            self._pending()
            self._pending = None

    @callback
    def _changed(self, event: Event[EventStateChangedData]) -> None:
        if self._pending is None:
            self._pending = async_call_later(self.hass, 3, self._delayed)

    async def _delayed(self, _now: datetime) -> None:
        self._pending = None
        await self._update()

    async def _tick(self, _now: datetime) -> None:
        await self._update()

    async def _update(self) -> None:
        if not self.trip or not self.plan or not self.plan_state or self._busy:
            return
        try:
            await self._evaluate()
        except Exception:  # never let a monitoring error kill the watch
            _LOGGER.exception("Fehler bei der Fahrtüberwachung")

    async def _evaluate(self) -> None:
        trip, plan, ps = self.trip, self.plan, self.plan_state
        assert trip is not None and plan is not None and ps is not None
        key = trip["vehicle"]
        now = dt_util.utcnow().timestamp()
        pos = self.position(key, driving=True)
        prof = ps.profile
        s_now, off = trip["s"], 0.0
        if pos is not None:
            s_prev = trip["s"]
            i0 = max(0, bisect_left(prof.s, s_prev) - 30)
            s_now, off, _ = project(prof.points, prof.s, pos, i0, i0 + 400)
            if off > OFF_ROUTE_KM:
                s_full, off_full, _ = project(prof.points, prof.s, pos)
                if off_full < off:
                    s_now, off = s_full, off_full
            if s_now < s_prev - 1.0 and off < OFF_ROUTE_KM:
                s_now = max(s_now, s_prev - 1.0)
            trip["s"] = s_now
        soc, _ = self.soc(key, fresh_only=True)

        # learn the real consumption since the last reference point
        if (
            soc is not None
            and trip.get("ref_soc") is not None
            and s_now - trip["ref_s"] >= 10
        ):
            model_e = model_energy(ps, trip["ref_s"], s_now)
            used = (trip["ref_soc"] - soc) / 100.0 * ps.capacity_kwh
            if model_e > 1.0 and used > 0:
                trip["live_factor"] = max(0.6, min(1.6, used / model_e))
        lf = trip.get("live_factor", 1.0)
        pred = remaining_from(ps, s_now, soc, lf)

        # arrival
        dest = (plan["ziel"]["lat"], plan["ziel"]["lon"])
        started = dt_util.parse_datetime(trip["started"]) or dt_util.utcnow()
        moving_long_enough = (dt_util.utcnow() - started).total_seconds() > 180
        if moving_long_enough and (
            (pos is not None and haversine(pos, dest) < ARRIVED_KM)
            or (pred["rest_km"] < ARRIVED_KM and off < 1.0)
        ):
            await self._notify(
                "Routenplaner: angekommen",
                f"{plan['ziel']['name']} erreicht"
                + (f" mit {soc:.0f} %." if soc is not None else ".")
                + f" Verbrauch {trip.get('mult', 1.0) * lf * 100:.0f} % der Planung.",
                None,
            )
            await self.async_stop_trip(arrived=True)
            return

        # at a planned charging stop?
        stops = plan["stopps"]
        at_stop = None
        if pos is not None:
            for k, stp in enumerate(stops):
                if haversine(pos, (stp["lat"], stp["lon"])) < AT_STOP_KM:
                    at_stop = k
                    break
        if at_stop is not None:
            await self._at_stop(at_stop, soc, ps, lf)
            self._set_live(pred, soc, s_now, off, at_stop)
            await self._live_activity(soc)
            self._push_update()
            return
        if trip.get("at_stop") is not None:
            # left the charger: new reference for the consumption learning
            trip["at_stop"] = None
            trip["ref_s"], trip["ref_soc"] = s_now, soc
            self.state = ST_DRIVING

        reason = None
        exclude: list[str] = []
        reuse = True
        if pos is not None and off > OFF_ROUTE_KM:
            trip["off_count"] = trip.get("off_count", 0) + 1
            if trip["off_count"] >= 2:
                reason, reuse = "Route verlassen", False
        else:
            trip["off_count"] = 0
        nxt = (
            next(
                (k for k, stp in enumerate(stops) if ps.stops_s[k] > s_now + 0.3), None
            )
            if len(ps.stops_s) == len(stops)
            else None
        )
        if reason is None and soc is not None:
            if (
                nxt is not None
                and "soc_naechster_stopp" in pred
                and pred["soc_naechster_stopp"]
                < float(self.request.get("charger_min_soc", 10)) - 3
            ):
                reason = f"Ladestand reicht nicht bis {stops[nxt]['name']} (≈ {pred['soc_naechster_stopp']:.0f} %)"
            elif (
                nxt is None
                and pred.get("soc_ziel_ohne_laden", 100)
                < float(self.request.get("arrival_soc", 15)) - 3
            ):
                reason = f"Ladestand reicht nicht bis zum Ziel (≈ {pred['soc_ziel_ohne_laden']:.0f} %)"
            elif (
                nxt is not None
                and pred.get("soc_ziel_ohne_laden", -1)
                >= float(self.request.get("arrival_soc", 15)) + 3
            ):
                reason = "Ladestopp nicht mehr nötig"
        # live status of the next charger (Open Charge Map, only with API key)
        if (
            reason is None
            and nxt is not None
            and now - trip.get("last_status_check", 0) > 900
        ):
            trip["last_status_check"] = now
            ocm_id = stops[nxt].get("ocm_id")
            if ocm_id:
                status = await self.api.ocm_operational([ocm_id])
                if status.get(int(ocm_id)) is False:
                    reason = f"{stops[nxt]['name']} meldet „außer Betrieb“"
                    exclude = [stops[nxt]["id"]]
                    trip["excluded"] = list(set(trip.get("excluded", []) + exclude))
        # live occupancy of the next charger (OCPDB: many operators publish it, by law/AFIR)
        if (
            reason is None
            and nxt is not None
            and now - trip.get("last_live_check", 0) > 300
        ):
            km_to = pred.get("km_naechster_stopp", 999)
            if km_to <= 60:
                trip["last_live_check"] = now
                conn = "chademo" if plan.get("stecker") == "CHAdeMO" else "ccs"
                live = await self.api.ocpdb_live(
                    stops[nxt]["lat"], stops[nxt]["lon"], conn
                )
                if live is not None and live.get("live"):
                    stops[nxt]["live"] = live
                    if live["gesamt"] and live["defekt"] >= live["gesamt"]:
                        reason = f"{stops[nxt]['name']} ist außer Betrieb"
                        exclude = [stops[nxt]["id"]]
                    elif live["frei"] == 0 and live["belegt"] > 0 and km_to <= 30:
                        trip["busy_count"] = trip.get("busy_count", 0) + 1
                        if trip["busy_count"] >= 2:
                            reason = f"{stops[nxt]['name']} ist belegt ({live['belegt']}/{live['gesamt']})"
                            exclude = [stops[nxt]["id"]]
                    else:
                        trip["busy_count"] = 0
                    if exclude:
                        trip["excluded"] = list(set(trip.get("excluded", []) + exclude))
                        trip["busy_count"] = 0
        # heads-up before the next stop
        if (
            nxt is not None
            and "km_naechster_stopp" in pred
            and pred["km_naechster_stopp"] <= 10
        ):
            tag = f"bald:{stops[nxt]['id']}"
            if tag not in trip["notified"]:
                trip["notified"].append(tag)
                await self._notify(
                    "Routenplaner: Ladestopp in Kürze",
                    f"{stops[nxt]['name']} in {pred['km_naechster_stopp']:.0f} km, Ankunft mit ≈ {pred.get('soc_naechster_stopp', stops[nxt]['soc_ankunft']):.0f} %.",
                    stops[nxt]["apple_maps"],
                )
        if reason and now - trip.get("last_replan", 0) >= REPLAN_MIN_GAP_S:
            await self._replan(reason, exclude, reuse, soc)
            return
        self._set_live(pred, soc, s_now, off, None)
        await self._live_activity(soc)
        self._push_update()

    async def _at_stop(
        self, k: int, soc: float | None, ps: PlanState, lf: float
    ) -> None:
        trip, plan = self.trip, self.plan
        assert trip is not None and plan is not None
        stp = plan["stopps"][k]
        trip["at_stop"] = k
        key = trip["vehicle"]
        charging = self.is_charging(key)
        self.state = (
            ST_CHARGING
            if charging or (soc is not None and soc > stp["soc_ankunft"] + 2)
            else ST_DRIVING
        )
        if soc is None:
            return
        # SOC needed now for the rest, with what we learned about the real consumption
        next_s = ps.stops_s[k + 1] if k + 1 < len(ps.stops_s) else ps.profile.s[-1]
        target = (
            float(self.request.get("charger_min_soc", 10))
            if k + 1 < len(ps.stops_s)
            else float(self.request.get("arrival_soc", 15))
        )
        e = (
            model_energy(
                ps, ps.stops_s[k] if k < len(ps.stops_s) else trip["s"], next_s
            )
            * lf
        )
        need = min(100.0, target + e / ps.capacity_kwh * 100.0 + 2.0)
        stp["soc_noetig_live"] = round(need, 1)
        tag = f"weiter:{stp['id']}"
        if soc >= need and tag not in trip["notified"]:
            trip["notified"].append(tag)
            nxt = plan["stopps"][k + 1] if k + 1 < len(plan["stopps"]) else None
            target_name = nxt["name"] if nxt else plan["ziel"]["name"]
            url = (
                nxt["apple_maps"]
                if nxt
                else apple_maps_url(
                    plan["ziel"]["lat"], plan["ziel"]["lon"], plan["ziel"]["name"]
                )
            )
            await self._notify(
                "Routenplaner: genug geladen",
                f"{soc:.0f} % reichen bis {target_name} (nötig {need:.0f} %). Du kannst weiterfahren.",
                url,
            )

    async def _replan(
        self, reason: str, exclude: list[str], reuse: bool, soc: float | None
    ) -> None:
        trip = self.trip
        assert trip is not None
        trip["last_replan"] = dt_util.utcnow().timestamp()
        data = dict(self.request or {})
        data["vehicle"] = trip["vehicle"]
        try:
            await self.async_plan(
                data,
                from_vehicle=True,
                reason=reason,
                keep_trip=True,
                exclude_ids=exclude,
                reuse_chargers=reuse,
            )
        except HomeAssistantError as err:
            await self._notify(
                "Routenplaner: Neuplanung fehlgeschlagen", f"{reason}. {err}", None
            )
            return
        trip["replans"] = trip.get("replans", 0) + 1
        trip["mult"] = trip.get("mult", 1.0) * trip.get("live_factor", 1.0)
        trip["live_factor"] = 1.0
        trip["s"] = 0.0
        trip["ref_s"], trip["ref_soc"] = 0.0, soc
        trip["off_count"] = 0
        plan = self.plan
        assert plan is not None
        first = plan["stopps"][0] if plan["stopps"] else None
        msg = (
            f"{reason}. "
            + (
                f"Neuer Stopp: {first['name']} in {first['km']:.0f} km, Ankunft ≈ {first['soc_ankunft']:.0f} %, laden bis {first['soc_abfahrt']:.0f} %."
                if first
                else f"Ohne Ladestopp ans Ziel, Ankunft ≈ {plan['soc_ziel']:.0f} %."
            )
            + f" Ankunft {_iso_local(plan['ankunft'])}."
        )
        await self._notify("Routenplaner: neue Ladeplanung", msg, plan["apple_maps"])
        await self._save()

    def _set_live(
        self,
        pred: dict[str, Any],
        soc: float | None,
        s_now: float,
        off: float,
        at_stop: int | None,
    ) -> None:
        plan = self.plan or {}
        stops = plan.get("stopps", [])
        ps = self.plan_state
        nxt = None
        if ps is not None and len(ps.stops_s) == len(stops):
            nxt = next(
                (k for k in range(len(stops)) if ps.stops_s[k] > s_now + 0.3), None
            )
        charge_left = sum(
            s["lade_min"] for k, s in enumerate(stops) if nxt is not None and k >= nxt
        )
        eta = dt_util.utcnow() + timedelta(
            hours=pred.get("rest_fahr_h", 0.0), minutes=charge_left
        )
        soc_dest = None
        if soc is not None:
            if nxt is None:
                soc_dest = pred.get("soc_ziel_ohne_laden")
            else:
                soc_dest = plan.get("soc_ziel")
        self.live = {
            "km_gefahren": round(s_now, 1),
            "rest_km": pred.get("rest_km"),
            "abweichung_km": round(off, 2),
            "soc_jetzt": soc,
            "soc_ziel": soc_dest if soc_dest is not None else plan.get("soc_ziel"),
            "ankunft": eta.isoformat(),
            "naechster_stopp": stops[nxt]["name"] if nxt is not None else None,
            "km_naechster_stopp": pred.get("km_naechster_stopp"),
            "soc_naechster_stopp": pred.get("soc_naechster_stopp"),
            "an_ladesaeule": stops[at_stop]["name"] if at_stop is not None else None,
            "soc_noetig_zum_weiterfahren": stops[at_stop].get("soc_noetig_live")
            if at_stop is not None
            else None,
            "verbrauch_ggue_planung": round(
                (self.trip or {}).get("mult", 1.0)
                * (self.trip or {}).get("live_factor", 1.0)
                * 100
            ),
            "aktualisiert": dt_util.utcnow().isoformat(),
        }

    # ---------------- learning ----------------
    def _learn(self) -> None:
        trip = self.trip
        if not trip:
            return
        lf = trip.get("mult", 1.0) * trip.get("live_factor", 1.0)
        if abs(lf - 1.0) < 0.005:
            return
        key = trip["vehicle"]
        old = self.factors.get(key, 1.0)
        # the plan already used the old factor; blend 30 % of the new evidence in
        self.factors[key] = round(max(0.7, min(1.5, old * (0.7 + 0.3 * lf))), 3)

    # ---------------- phone ----------------
    async def _notify(self, title: str, message: str, url: str | None) -> None:
        svc = self.opt(CONF_NOTIFY) or ""
        if "." not in svc:
            return
        domain, name = svc.split(".", 1)
        data: dict[str, Any] = {"tag": "routenplaner", "group": "routenplaner"}
        if url:
            data["url"] = url
            data["actions"] = [
                {"action": "URI", "title": "Navigation (Apple Karten)", "uri": url}
            ]
        try:
            await self.hass.services.async_call(
                domain,
                name,
                {"title": title, "message": message, "data": data},
                blocking=False,
            )
        except HomeAssistantError as err:
            _LOGGER.warning("Push nicht gesendet: %s", err)

    async def _live_activity(self, soc: float | None) -> None:
        if not self.opt(CONF_LIVE_ACTIVITY) or not self.trip:
            return
        now = dt_util.utcnow().timestamp()
        if now - self.trip.get("last_live", 0) < LIVE_ACTIVITY_GAP_S:
            return
        self.trip["last_live"] = now
        svc = self.opt(CONF_NOTIFY) or ""
        if "." not in svc:
            return
        domain, name = svc.split(".", 1)
        lv = self.live
        total = (self.plan or {}).get("km") or 1
        done = max(0, min(100, round(lv.get("km_gefahren", 0) / total * 100)))
        if lv.get("an_ladesaeule"):
            msg = f"Laden bis {lv.get('soc_noetig_zum_weiterfahren') or '–'} %"
        elif lv.get("naechster_stopp"):
            msg = f"Stopp in {lv.get('km_naechster_stopp', 0):.0f} km · {lv.get('soc_naechster_stopp') or '–'} %"
        else:
            msg = f"Ziel {lv.get('rest_km', 0):.0f} km · {lv.get('soc_ziel') or '–'} %"
        title = f"Ankunft {_iso_local(lv.get('ankunft'))}" + (
            f" · {soc:.0f} %" if soc is not None else ""
        )
        color = (
            "#F44336"
            if (lv.get("soc_naechster_stopp") or lv.get("soc_ziel") or 50) < 8
            else "#2196F3"
        )
        try:
            await self.hass.services.async_call(
                domain,
                name,
                {
                    "title": title,
                    "message": msg,
                    "data": {
                        "tag": LIVE_TAG,
                        "live_update": True,
                        "progress": done,
                        "progress_max": 100,
                        "progress_bar_color": color,
                        "notification_icon": "mdi:map-marker-path",
                        "notification_icon_color": color,
                        "url": "/routen-planer",
                        "silent": True,
                    },
                },
                blocking=False,
            )
        except HomeAssistantError:
            pass

    async def _clear_live(self) -> None:
        svc = self.opt(CONF_NOTIFY) or ""
        if not self.opt(CONF_LIVE_ACTIVITY) or "." not in svc:
            return
        domain, name = svc.split(".", 1)
        try:
            await self.hass.services.async_call(
                domain,
                name,
                {"message": "clear_notification", "data": {"tag": LIVE_TAG}},
                blocking=False,
            )
        except HomeAssistantError:
            pass

    # ---------------- for entities ----------------
    def _db_info(self) -> dict[str, Any]:
        db = self.chargers_db
        ts = [c["t"] for c in db.countries.values() if c.get("t")]
        return {
            "anzahl": db.count,
            "laender": sorted(db.countries),
            "stand": dt_util.utc_from_timestamp(min(ts)).isoformat() if ts else None,
            "laedt": bool(self._db_task and not self._db_task.done()),
            "fehler": self.db_error,
        }

    def attributes(self) -> dict[str, Any]:
        return {
            "plan": self.plan,
            "fahrt": self.live if self.trip else None,
            "fehler": self.error,
            "letzte_ziele": self.recent,
            "ladesaeulen_liste": self._db_info(),
            "verbrauchsfaktoren": {k: round(v * 100) for k, v in self.factors.items()},
            "fahrzeuge": {
                k: {
                    "name": p.name,
                    "stecker": "CHAdeMO" if p.connector == "chademo" else "CCS",
                    "soc": self.soc(k)[0],
                    "kapazitaet_kwh": round(self.capacity(k), 1),
                    "reisetempo": p.default_cruise_kmh,
                    "max_soc": p.default_max_soc,
                    "min_leistung_kw": p.default_min_power_kw,
                }
                for k, p in PROFILES.items()
            },
            "routenplaner": True,
        }


def _split(value: Any, sep: str = ";") -> list[str]:
    if not value:
        return []
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    text = str(value).replace("\n", sep)
    return [p.strip() for p in text.split(sep) if p.strip()]
