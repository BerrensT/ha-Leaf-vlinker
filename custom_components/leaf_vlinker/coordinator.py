"""Session handling: only talk to the Leaf while it is awake anyway."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import datetime, timedelta
import json
import logging
from typing import Any

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later, async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from . import derived, dtc_de, health, insights, leaf, tracker
from .const import (
    CONF_ESP_MOVING_ENTITY,
    CONF_ESP_STATUS_ENTITY,
    CONF_WALLBOX_ENERGY_ENTITY,
    DEFAULT_ESP_MOVING_ENTITY,
    DEFAULT_ESP_STATUS_ENTITY,
    CONF_WALLBOX_POWER_ENTITY,
    CONF_PRICE_AWAY_ENTITY,
    CONF_WEATHER_ENTITY,
    CONF_PRICE_HOME_ENTITY,
    DEFAULT_PRICE_AWAY_ENTITY,
    DEFAULT_WEATHER_ENTITY,
    DEFAULT_PRICE_HOME_ENTITY,
    DEFAULT_WALLBOX_ENERGY_ENTITY,
    DEFAULT_WALLBOX_POWER_ENTITY,
    AFTERRUN_AWAKE_CURRENT,
    GATE_CHARGE_CURRENT,
    AFTERRUN_DELAY,
    AFTERRUN_WINDOW,
    CONF_GATE_CURRENT_ENTITY,
    DEFAULT_GATE_CURRENT_ENTITY,
    CONF_ADDRESS,
    CONF_GATE_EXTRA_ENTITY,
    CONF_GATE_VOLTAGE_ENTITY,
    CONF_GATE_VOLTAGE_OFF,
    CONF_GATE_VOLTAGE_ON,
    CONF_INTERVAL,
    CONF_NEW_AH,
    CONF_NOMINAL_VOLTAGE,
    CONF_START_DELAY,
    DEFAULT_GATE_VOLTAGE_ENTITY,
    DEFAULT_GATE_VOLTAGE_OFF,
    DEFAULT_GATE_VOLTAGE_ON,
    DEFAULT_INTERVAL,
    DEFAULT_NOMINAL_VOLTAGE,
    DEFAULT_START_DELAY,
    DOMAIN,
    HEAVY_EVERY,
    RARE_EVERY,
    STATUS_ACTIVE,
    STATUS_CONNECTING,
    STATUS_ERROR,
    STATUS_LOCKED,
    STATUS_SLEEPING,
    STATUS_WAITING,
)
from .elm import ElmBle, ElmError, ElmNoData

_LOGGER = logging.getLogger(__name__)

TRUTHY = {STATE_ON, "true", "charging", "laden"}
RETRY_DELAY = 120  # s before a new attempt after an error while the car stays awake
SCAN_EVERY = 6 * 3600  # s between automatic full read-outs (fault codes of all units)
ESP_EVENT = "esphome.leaf_obd_record"  # records of the ESPHome logger (esphome/leaf-obd.yaml)
ESP_SESSION_GAP = 300  # s without a record = car switched off
WEATHER_EVERY = timedelta(minutes=30)  # forecast for "Reichweite heute"
LIVE_MAX_AGE = 300  # s; older (buffered) readings never get live wallbox values or forecasts


class _GateClosed(Exception):
    """The car is going to sleep: stop sending immediately."""


class LeafCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Owns the BLE session. Data dict is merged over time."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, _LOGGER, config_entry=entry, name=DOMAIN, update_interval=None)
        self.address: str = entry.data[CONF_ADDRESS]
        self.data = {}
        self.status = STATUS_SLEEPING
        self.last_error: str | None = None
        self.last_success: datetime | None = None
        self.connected = False
        self.gatt_info: dict[str, Any] = {}
        self._task: asyncio.Task | None = None
        self._unsubs: list[CALLBACK_TYPE] = []
        self._start_timer: CALLBACK_TYPE | None = None
        self._locked = False  # car reported "off" -> wait for gate to drop first
        self._refresh_now = asyncio.Event()
        self._store: Store[dict[str, Any]] = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}")
        self.history: list[dict[str, Any]] = []
        self.r_estimates: list[float] = []
        self._last_iv: tuple[float, float] | None = None
        self.tracker = tracker.Tracker()
        self.cell_stats: dict[str, Any] | None = None
        self.tyres = insights.TyreMonitor()
        self.tyre_check: dict[str, Any] | None = None
        self.trip_stats: list[dict[str, Any]] = []
        self.dc_charges: list[dict[str, Any]] = []
        self.dc_total = 0
        self.dc_curve: list[list[Any]] | None = None
        self.load_stats: dict[str, Any] | None = None
        self.rest_cells: dict[str, Any] | None = None
        self._cell_stats_at: datetime | None = None
        self.scan: dict[str, Any] | None = None
        self.source = "ble"
        self.esp_via: str | None = None  # "wlan" (ESPHome API at home) or "hotspot" (webhook on the road)
        self.weather_today: dict[str, Any] | None = None
        self.esp_live_at: datetime | None = None  # last record that came in over the hotspot
        self.esp_person: str | None = None  # person entity of the hotspot's owner (from the webhook automation)
        self._esp_seen: list[tuple[Any, ...]] = []  # (sequence, cycle, time) of the last records (drops repeats)
        self._esp_f: list[float] | None = None  # last driving-style counters of the ESP
        self.at_home: bool | None = None  # set by the "Zu Hause" tracker entity
        self._esp_last: tuple[datetime, int] | None = None
        self._esp_timer: CALLBACK_TYPE | None = None
        # state before a session was closed only because no record arrived: (last record, state, closed events)
        self._esp_paused: tuple[tuple[datetime, int], dict[str, Any], dict[str, str]] | None = None
        self._replaces: dict[str, str] = {}  # kind -> end of the event that the next one replaces
        self._esp_scan: tuple[int, dict[str, Any]] | None = None
        self._scan_requested = False
        self._afterrun_until: datetime | None = None  # window for one read-out after switch-off
        self._afterrun_done = False
        self._afterrun = False  # current session is such an after-run read-out
        self._was_open = False
        self.broadcasts: dict[str, Any] = {}

    # ---------------------------------------------------------------- options
    def _opt(self, key: str, default: Any) -> Any:
        return self.config_entry.options.get(key, self.config_entry.data.get(key, default))

    @property
    def voltage_entity(self) -> str:
        return self._opt(CONF_GATE_VOLTAGE_ENTITY, DEFAULT_GATE_VOLTAGE_ENTITY)

    @property
    def extra_entity(self) -> str | None:
        return self._opt(CONF_GATE_EXTRA_ENTITY, None) or None

    @property
    def esp_status_entity(self) -> str:
        return self._opt(CONF_ESP_STATUS_ENTITY, DEFAULT_ESP_STATUS_ENTITY)

    @property
    def esp_moving_entity(self) -> str:
        return self._opt(CONF_ESP_MOVING_ENTITY, DEFAULT_ESP_MOVING_ENTITY)

    @property
    def nominal_voltage(self) -> float:
        return float(self._opt(CONF_NOMINAL_VOLTAGE, DEFAULT_NOMINAL_VOLTAGE))

    def _voltage(self) -> float | None:
        st = self.hass.states.get(self.voltage_entity)
        if st is None or st.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return None
        try:
            return float(st.state)
        except ValueError:
            return None

    def gate_open(self, *, keep: bool = False) -> bool:
        """True when the car is awake on its own (DC/DC on or charging).

        ``keep`` uses the lower switch-off threshold (hysteresis) for a running session.
        """
        extra = self.extra_entity
        if extra:
            st = self.hass.states.get(extra)
            if st is not None and st.state.lower() in TRUTHY:
                return True
        v = self._voltage()
        if v is None:
            return False  # no information -> never risk waking the car
        limit = self._opt(CONF_GATE_VOLTAGE_OFF if keep else CONF_GATE_VOLTAGE_ON,
                          DEFAULT_GATE_VOLTAGE_OFF if keep else DEFAULT_GATE_VOLTAGE_ON)
        if v >= float(limit):
            return True
        # With a nearly full 12 V battery the DC/DC only holds ~13.1 V. Current flowing
        # INTO the battery still proves it runs (READY or charging), so the car is awake.
        floor = float(self._opt(CONF_GATE_VOLTAGE_OFF, DEFAULT_GATE_VOLTAGE_OFF))
        return v >= floor and self._dcdc_charging()

    def _dcdc_charging(self) -> bool:
        st = self.hass.states.get(self.current_entity)
        if st is None or st.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return False
        try:
            return float(st.state) >= GATE_CHARGE_CURRENT
        except ValueError:
            return False

    @property
    def current_entity(self) -> str:
        return self._opt(CONF_GATE_CURRENT_ENTITY, DEFAULT_GATE_CURRENT_ENTITY)

    def _awake_by_current(self) -> bool:
        st = self.hass.states.get(self.current_entity)
        if st is None or st.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return False
        try:
            return float(st.state) <= AFTERRUN_AWAKE_CURRENT
        except ValueError:
            return False

    def _start_afterrun(self, reason: str) -> None:
        self._afterrun_until = dt_util.utcnow() + timedelta(seconds=AFTERRUN_WINDOW)
        recent = self.last_success is not None and (
            dt_util.utcnow() - self.last_success
        ).total_seconds() < 120
        self._afterrun_done = recent  # just read anyway -> no extra read-out
        _LOGGER.debug("Nachlauf-Fenster %s s (%s)", AFTERRUN_WINDOW, reason)

    def afterrun_open(self) -> bool:
        """Car just switched off / just arrived and is still awake on its own."""
        return (
            self._afterrun_until is not None
            and dt_util.utcnow() < self._afterrun_until
            and self._awake_by_current()
        )

    def _may_talk(self) -> bool:
        return self.gate_open(keep=True) or (self._afterrun and self.afterrun_open())

    # -------------------------------------------------------------- lifecycle
    async def async_start(self) -> None:
        stored = await self._store.async_load() or {}
        self.history = stored.get("history", [])
        self.r_estimates = stored.get("r_estimates", [])
        self.tracker = tracker.Tracker(stored.get("tracker"))
        self.cell_stats = stored.get("cell_stats")
        self.tyres = insights.TyreMonitor(stored.get("tyres"))
        self.tyre_check = stored.get("tyre_check")
        self._replaces = stored.get("replaces", {})
        self.trip_stats = stored.get("trip_stats", [])
        self.dc_charges = stored.get("dc_charges", [])
        self.dc_total = stored.get("dc_total", len(self.dc_charges))
        self.dc_curve = stored.get("dc_curve")
        self.load_stats = stored.get("load_stats")
        self.rest_cells = stored.get("rest_cells")
        self._esp_f = stored.get("esp_f")
        self.scan = leaf.clean_scan(stored.get("scan"))
        self.broadcasts = stored.get("broadcasts", {})
        last = stored.get("last", {})
        if last:
            self.data = dict(last)
        self._merge(self._tracking_values())
        self._merge(self._scan_values())
        entities = [self.voltage_entity, self.current_entity] + (
            [self.extra_entity] if self.extra_entity else []
        )
        self._unsubs.append(async_track_state_change_event(self.hass, entities, self._on_gate_change))
        self._unsubs.append(self.hass.bus.async_listen(ESP_EVENT, self._on_esp_record))
        self._unsubs.append(async_track_time_interval(self.hass, self._refresh_weather, WEATHER_EVERY))
        self._unsubs.append(async_call_later(self.hass, 60, self._refresh_weather))
        self._evaluate()

    async def async_stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        self._cancel_timer()
        if self._esp_timer is not None:
            self._esp_timer()
            self._esp_timer = None
        await self._stop_session()

    @callback
    def _on_gate_change(self, event: Event[EventStateChangedData]) -> None:
        if event.data["entity_id"] == self.voltage_entity:
            old = event.data.get("old_state")
            if old is None or old.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
                new = event.data.get("new_state")
                if new is not None and new.state not in (STATE_UNKNOWN, STATE_UNAVAILABLE):
                    self._start_afterrun("Fahrzeug wieder in Reichweite")  # arrived home
        self._evaluate()

    @callback
    def _evaluate(self) -> None:
        running = self._task is not None and not self._task.done()
        is_open = self.gate_open(keep=True)
        if self._was_open and not is_open:
            self._start_afterrun("Fahrzeug ausgeschaltet")
        self._was_open = is_open
        if running:
            return  # the session loop checks the gate itself
        if self._locked:
            if not self.gate_open(keep=True):
                self._locked = False
                self._set_status(STATUS_SLEEPING)
            return
        if self._logger_only():
            self._cancel_timer()
            self._set_status(STATUS_ACTIVE if self._esp_timer is not None else STATUS_SLEEPING)
            return
        if self.gate_open():
            if self._start_timer is None:
                delay = int(self._opt(CONF_START_DELAY, DEFAULT_START_DELAY))
                if self.status == STATUS_ERROR:
                    delay = max(delay, RETRY_DELAY)  # keep the error visible meanwhile
                else:
                    self._set_status(STATUS_WAITING)
                self._start_timer = async_call_later(self.hass, delay, self._delayed_start)
        elif not self._afterrun_done and self.afterrun_open():
            if self._start_timer is None:
                self._set_status(STATUS_WAITING)
                self._start_timer = async_call_later(self.hass, AFTERRUN_DELAY, self._delayed_start)
        else:
            self._cancel_timer()
            if self.status != STATUS_ERROR:
                self._set_status(STATUS_SLEEPING)

    def _logger_only(self) -> bool:
        """The ESP logger delivers and the vLinker is not plugged in: nothing to connect to, no error."""
        return self.source == "esp" and (
            bluetooth.async_ble_device_from_address(self.hass, self.address, connectable=True) is None
        )

    @callback
    def _delayed_start(self, _now: datetime) -> None:
        self._start_timer = None
        self._afterrun = False
        if not self.gate_open() and not self._afterrun_done and self.afterrun_open():
            self._afterrun = True  # one read-out right after switch-off, then stop
        if self._afterrun or (self.gate_open() and not self._locked):
            self._task = self.config_entry.async_create_background_task(
                self.hass, self._session(), f"{DOMAIN}_session"
            )
        else:
            self._set_status(STATUS_SLEEPING)

    def _cancel_timer(self) -> None:
        if self._start_timer is not None:
            self._start_timer()
            self._start_timer = None

    async def _stop_session(self) -> None:
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    async def async_request_poll(self) -> bool:
        """Button: poll now, but only if the car is awake. Never wakes the car."""
        if self._task is not None and not self._task.done():
            self._refresh_now.set()
            return True
        if self.gate_open(keep=True) and not self._locked:
            self._cancel_timer()
            self._task = self.config_entry.async_create_background_task(
                self.hass, self._session(), f"{DOMAIN}_session"
            )
            return True
        _LOGGER.info("Leaf schläft laut %s – keine Abfrage, um ihn nicht zu wecken", self.voltage_entity)
        return False

    async def async_request_scan(self) -> bool:
        """Button: full read-out (fault codes of all units) – only while the car is awake."""
        if not (self._task is not None and not self._task.done()) and not (
            self.gate_open(keep=True) and not self._locked
        ):
            return False
        self._scan_requested = True
        return await self.async_request_poll()

    def _scan_due(self) -> bool:
        if self._scan_requested or not self.scan:
            return True
        try:
            last = datetime.fromisoformat(self.scan["zeit"])
        except (KeyError, TypeError, ValueError):
            return True
        return (dt_util.now() - last).total_seconds() >= SCAN_EVERY

    # ---------------------------------------------------------------- session
    def _set_status(self, status: str) -> None:
        if status != self.status:
            self.status = status
            self.async_update_listeners()

    def _merge(self, values: dict[str, Any]) -> None:
        self.data = {**self.data, **values}

    async def _session(self) -> None:
        elm: ElmBle | None = None
        cycle = 0
        try:
            self._set_status(STATUS_CONNECTING)
            device = bluetooth.async_ble_device_from_address(self.hass, self.address, connectable=True)
            if device is None:
                raise ElmError("vLinker nicht in Reichweite eines verbindbaren Bluetooth-Adapters/Proxys")
            self._last_iv = None
            elm = ElmBle(device)
            await elm.connect()
            self.gatt_info = elm.gatt_info
            self.connected = True
            self.source = "ble"
            self._esp_paused = None
            self._set_status(STATUS_ACTIVE)
            interval = int(self._opt(CONF_INTERVAL, DEFAULT_INTERVAL))

            while self._may_talk():
                try:
                    await self._cycle(elm, cycle)
                except _GateClosed:
                    break
                if self._afterrun:
                    self._afterrun_done = True
                    break
                if self._locked:
                    break
                cycle += 1
                self._refresh_now.clear()
                # sleep in small steps so we react quickly when the car goes to sleep
                for _ in range(interval):
                    if self._refresh_now.is_set() or not self._may_talk():
                        break
                    await asyncio.sleep(1)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            self.last_error = f"{type(err).__name__}: {err}"
            _LOGGER.warning("Leaf-Abfrage abgebrochen: %s", self.last_error)
            self._set_status(STATUS_ERROR)
        finally:
            self.connected = False
            if self._afterrun:
                self._afterrun_done = True  # also after an error: only one attempt
                self._afterrun = False
            if elm is not None:
                await elm.disconnect()
            self._session_end(dt_util.now())
            self._task = None
            if self.status not in (STATUS_ERROR, STATUS_LOCKED):
                self._set_status(STATUS_SLEEPING)
            self.async_update_listeners()
            # re-arm: retries after an error while awake, or waits for the next wake
            self.hass.loop.call_soon(self._evaluate)

    async def _safe(self, elm: ElmBle, req: leaf.LeafRequest) -> dict[str, Any]:
        if not self._may_talk():
            raise _GateClosed
        try:
            return await elm.request(req)
        except ElmNoData:
            _LOGGER.debug("%s: keine Antwort", req.key)
        except (leaf.DecodeError, ElmError) as err:
            _LOGGER.debug("%s: %s", req.key, err)
        return {}

    async def _group(self, elm: ElmBle, reqs: tuple[leaf.LeafRequest, ...]) -> dict[str, Any]:
        """Requests to several units; once a unit stays silent its other requests are skipped."""
        values: dict[str, Any] = {}
        silent: set[str] = set()
        for req in reqs:
            if req.tx in silent:
                continue
            if not self._may_talk():
                raise _GateClosed
            try:
                values.update(await elm.request(req))
            except ElmNoData:
                silent.add(req.tx)
            except (leaf.DecodeError, ElmError) as err:
                _LOGGER.debug("%s: %s", req.key, err)
        return values

    async def _cycle(self, elm: ElmBle, cycle: int) -> None:
        values: dict[str, Any] = {}
        try:
            values["obd_voltage"] = await elm.read_voltage()
        except ElmError:
            pass

        # Is the car really on or charging? Otherwise stop and lock.
        state: dict[str, Any] = {}
        for req in (leaf.REQ_POWER, leaf.REQ_CHARGE_MODE, leaf.REQ_PLUG):
            state.update(await self._safe(elm, req))
        values.update(state)
        car_on = state.get("power_on")
        charging = state.get("charge_mode") not in (None, "keine", "unbekannt")
        if car_on is False and not charging and not self._afterrun:
            _LOGGER.info("Leaf meldet 'aus' und lädt nicht – Verbindung beendet bis zum nächsten Aufwachen")
            self._locked = True
            self._merge(values)
            self._set_status(STATUS_LOCKED)
            return

        battery = await self._safe(elm, leaf.REQ_BATTERY)
        values.update(battery)
        heavy = cycle % HEAVY_EVERY == 0
        if not heavy:  # cheap min/max cell voltage between the full cell reads
            values.update(await self._safe(elm, leaf.REQ_CELL_MINMAX))
        values.update(await self._safe(elm, leaf.REQ_12V))
        values.update(await self._safe(elm, leaf.REQ_ODO))
        for req in leaf.REQ_LIVE:
            values.update(await self._safe(elm, req))
        if charging:
            values.update(await self._safe(elm, leaf.REQ_OBC))
        else:
            values["obc_power"] = 0
        if (car_on or charging) and not self._afterrun:  # the dash reads placeholders when off
            # every cycle: the range reads 0 for a while after switching on
            values.update(await self._safe(elm, leaf.REQ_RANGE))
            if heavy:
                values.update(await self._safe(elm, leaf.REQ_DASH_SOC))
        if heavy:
            values.update(await self._safe(elm, leaf.REQ_CELLS))
            values.update(await self._safe(elm, leaf.REQ_TEMPS))
            if charging:  # balancing only happens while charging; reading is unreliable otherwise
                values.update(await self._safe(elm, leaf.REQ_SHUNTS))
            else:
                values.update({"shunts_active": [], "shunts_count": 0})
            values.update(await self._safe(elm, leaf.REQ_AMBIENT))
            for req in leaf.REQ_MODES:
                values.update(await self._safe(elm, req))
            for req in leaf.REQ_TYRES:
                values.update(await self._safe(elm, req))
            if car_on:  # these units only answer in READY
                values.update(await self._group(elm, leaf.REQ_DRIVE))
        if cycle % RARE_EVERY == 0:
            values.update(await self._safe(elm, leaf.REQ_SOH))
            values.update(await self._safe(elm, leaf.REQ_QC))
            values.update(await self._safe(elm, leaf.REQ_L1L2))
            values.update(await self._safe(elm, leaf.REQ_VIN))
            for req in leaf.REQ_RARE_LBC:
                values.update(await self._safe(elm, req))
            for req in leaf.REQ_STATIC:
                if not self.data.get(req.key):
                    values.update(await self._safe(elm, req))

        self._process(values, dt_util.now())
        if self._scan_due():
            await self._full_scan(elm)

    def _process(self, values: dict[str, Any], now: datetime) -> None:
        """Evaluate one set of readings (live from the vLinker or a buffered ESP record)."""
        live = abs((dt_util.now() - now).total_seconds()) <= LIVE_MAX_AGE
        battery = "capacity_ah" in values and "soc" in values
        if values.get("aux_12v_lbc") is not None:
            values["aux_12v_voltage"] = values["aux_12v_lbc"]  # 1 mV instead of 80 mV resolution
        if battery:
            values["capacity_kwh"] = round(values["capacity_ah"] * self.nominal_voltage / 1000.0, 2)
            values["energy_kwh"] = round(values["capacity_kwh"] * values["soc"] / 100.0, 2)
            self._track_resistance(values["hv_voltage"], values["hv_current"])
            self.last_success = dt_util.as_utc(now)
            self.last_error = None
            if live:
                values.update(self._wallbox())
                values.update(self._prices())
            else:
                values.update({"wallbox_kwh": None, "wallbox_kw": None, "price_home": None, "price_away": None,
                               "at_home": None})
        self._merge(values)
        if values.get("cells_mv"):
            self._update_cell_stats(values["cells_mv"], now)
            amps = values.get("hv_current")
            if amps is not None and abs(amps) <= insights.LOAD_REST_MAX_A:
                self.rest_cells = {"zeit": now.isoformat(timespec="seconds"), "strom_a": amps,
                                   "zellen": values["cells_mv"]}
        if any(values.get(f"tyre_{w}") for w in insights.WHEELS):
            self.tyres.add_reading(values, self.data.get("ambient_temp"), now)
        if battery:
            self._update_health(now)
            self._handle_events(self.tracker.update(self.data, now))
            self._merge(self._derived(now, live))
        self.async_set_updated_data(self.data)

    def _entity_number(self, entity_id: str | None, unit_w: bool = False) -> float | None:
        st = self.hass.states.get(entity_id) if entity_id else None
        if st is None or st.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            return None
        try:
            val = float(st.state)
        except ValueError:
            return None
        if unit_w and st.attributes.get("unit_of_measurement") == "W":
            val /= 1000.0
        return val

    def _wallbox(self) -> dict[str, Any]:
        return {
            "wallbox_kwh": self._entity_number(self._opt(CONF_WALLBOX_ENERGY_ENTITY, DEFAULT_WALLBOX_ENERGY_ENTITY)),
            "wallbox_kw": self._entity_number(self._opt(CONF_WALLBOX_POWER_ENTITY, DEFAULT_WALLBOX_POWER_ENTITY), unit_w=True),
        }

    def _price(self, entity_id: str | None) -> float | None:
        val = self._entity_number(entity_id)
        st = self.hass.states.get(entity_id) if entity_id else None
        if val is not None and st is not None and "ct" in str(st.attributes.get("unit_of_measurement", "")):
            val /= 100.0
        return val if val is None or 0 <= val < 5 else None

    def _prices(self) -> dict[str, Any]:
        return {
            "price_home": self._price(self._opt(CONF_PRICE_HOME_ENTITY, DEFAULT_PRICE_HOME_ENTITY)),
            "price_away": self._price(self._opt(CONF_PRICE_AWAY_ENTITY, DEFAULT_PRICE_AWAY_ENTITY)),
            "at_home": self.at_home,
        }

    def _derived(self, now: datetime, live: bool) -> dict[str, Any]:
        d = self.data
        charging = d.get("charge_mode") not in (None, "keine", "unbekannt") or (d.get("obc_power") or 0) > 300
        cons = self.tracker.consumption()
        rng, rng_attrs = derived.range_own(d, cons)
        full_at, full_attrs = derived.charge_forecast(d, now, charging) if live else (None, {})
        new_kwh = (d.get("new_ah") or 0) * self.nominal_voltage / 1000.0 or None
        cycles, cycles_attrs = derived.full_cycles(d, new_kwh, cons)
        return {
            "gids": derived.gids(d),
            "usable_kwh": derived.usable_kwh(d),
            "range_own": rng,
            "range_own_attrs": rng_attrs,
            "charge_full_at": full_at,
            "charge_full_attrs": full_attrs,
            "charge_efficiency": derived.charge_efficiency(d, charging) if live else None,
            "full_cycles": cycles,
            "full_cycles_attrs": cycles_attrs,
            "soh_loss_10k": derived.soh_loss_per_10k(d.get("soh_best"), d.get("odometer")),
            "soh_loss_10k_trend": derived.trend_per_10k_km(self.history),
            "capacity_measured_kwh": self.tracker.capacity_measured(),
            "capacity_measurements": self.tracker.capacity or None,
            "consumption_samples": self.tracker.samples[-10:] or None,
        }

    # ------------------------------------------------------- ESPHome logger
    @callback
    def _confirm_esp_record(self, event: Event, rec: Any) -> None:
        """Tell the logger that this record arrived; until then it keeps it and sends it again."""
        action = str(event.data.get("ack") or "")
        if not action.endswith("_record_ack") or not self.hass.services.has_service("esphome", action):
            return
        seq = rec.get("s") if isinstance(rec, dict) else None
        self.hass.async_create_task(self._call_record_ack(action, seq if isinstance(seq, int) else 0))

    async def _call_record_ack(self, action: str, seq: int) -> None:
        try:
            await self.hass.services.async_call("esphome", action, {"seq": seq})
        except Exception as err:  # noqa: BLE001 - connection just went away: the logger sends the record again
            _LOGGER.debug("Empfangsbestätigung an den ESP nicht möglich: %s", err)

    @callback
    def _on_esp_record(self, event: Event) -> None:
        rec: Any = None
        try:
            payload = event.data.get("payload") or "{}"
            # an automation template (hotspot webhook) turns JSON text back into an object
            rec = dict(payload) if isinstance(payload, dict) else json.loads(payload)
            replies = rec.get("r") or {}
            values, units = leaf.decode_record(replies)
        except (ValueError, TypeError, AttributeError) as err:
            _LOGGER.warning("ESP-Datensatz unlesbar: %s", err)
            self._confirm_esp_record(event, rec)  # sending it again would not help
            return
        self._confirm_esp_record(event, rec)
        key = (rec.get("s"), rec.get("c"), rec.get("t"))
        if isinstance(key[0], int):
            if key in self._esp_seen:
                return  # the same record a second time (e.g. a hotspot upload whose reply got lost)
            self._esp_seen = (self._esp_seen + [key])[-200:]
        self.esp_via = "hotspot" if event.data.get("quelle") == "hotspot" else "wlan"
        if self.esp_via == "hotspot":
            self.esp_live_at = dt_util.now()
            self.esp_person = event.data.get("person") or None  # whose phone the hotspot is
        ts = rec.get("t") or 0
        now = dt_util.as_local(dt_util.utc_from_timestamp(ts)) if ts > 1_600_000_000 else dt_util.now()
        cycle = rec.get("c") or 0
        last = self._esp_last = self._esp_last or self._esp_resume(now, cycle)
        if last is not None and ((now - last[0]).total_seconds() > ESP_SESSION_GAP or cycle < last[1]):
            self._session_end(last[0])  # car was switched off in between
            self._last_iv = None
        self._esp_last = (now, cycle)
        self.source = "esp"
        if rec.get("k") == "last":
            self._on_load_record(replies, now)
            self._arm_esp_timeout()
            return
        if rec.get("b"):
            self._merge_broadcasts(rec["b"], now)
        if values:
            self._process(values, now)
        if isinstance(rec.get("f"), list):
            self._esp_style(rec["f"])
        if isinstance(rec.get("v"), list):
            self._esp_12v(rec["v"], now)
        if event.data.get("fahrer"):
            self.tracker.set_driver(str(event.data["fahrer"]))
        if units is not None:
            # a long read-out may be split over several records of the same cycle
            if self._esp_scan is not None and self._esp_scan[0] == cycle:
                units = {k: (u if u["antwort"] else self._esp_scan[1].get(k, u)) for k, u in units.items()}
            self._esp_scan = (cycle, units)
            vin = {"vin": values["vin"]} if "vin" in values else {}
            self._finish_scan(units, vin, now)
        self._arm_esp_timeout()
        self._evaluate()

    async def _refresh_weather(self, _now: Any = None) -> None:
        """Today's forecast temperature (mean of high and low) for the range of today."""
        entity = self._opt(CONF_WEATHER_ENTITY, DEFAULT_WEATHER_ENTITY)
        if not entity or self.hass.states.get(entity) is None:
            return
        try:
            resp = await self.hass.services.async_call(
                "weather", "get_forecasts", {"entity_id": entity, "type": "daily"},
                blocking=True, return_response=True,
            )
            days = (resp or {}).get(entity, {}).get("forecast") or []
        except (HomeAssistantError, KeyError, TypeError, ValueError) as err:
            _LOGGER.debug("Wettervorhersage nicht lesbar: %s", err)
            return
        today = dt_util.now().date()
        day = next((f for f in days if (dt := dt_util.parse_datetime(str(f.get("datetime", "")))) is not None
                    and dt_util.as_local(dt).date() == today), days[0] if days else None)
        if not day or not isinstance(day.get("temperature"), (int, float)):
            return
        high = float(day["temperature"])
        low = float(day["templow"]) if isinstance(day.get("templow"), (int, float)) else None
        self.weather_today = {
            "temp": round((high + low) / 2.0, 1) if low is not None else high,
            "hoch": high, "tief": low, "wetter": day.get("condition"),
        }
        self._merge(self._range_values())
        self.async_update_listeners()

    def _range_values(self) -> dict[str, Any]:
        w = self.weather_today or {}
        model = insights.range_model(self.trip_stats, self.data.get("capacity_kwh"), w.get("temp"))
        if model is not None:
            model = {**model, "hoch": w.get("hoch"), "tief": w.get("tief"), "wetter": w.get("wetter")}
        return {"range_model": model}

    def _esp_12v(self, v: list[Any], now: datetime) -> None:
        """12 V battery from the Victron SmartShunt, heard by the ESP: [V, A (+ = charging), SOC %]."""

        def num(i: int, lo: float, hi: float) -> float | None:
            try:
                x = float(v[i])
            except (IndexError, TypeError, ValueError):
                return None
            return x if lo <= x <= hi else None

        volts = num(0, 5.0, 20.0)
        if volts is None:
            return
        self._merge({
            "v12_logger": round(volts, 2),
            "v12_logger_a": num(1, -500.0, 500.0),
            "v12_logger_soc": num(2, 0.0, 100.0),
            "v12_logger_at": now.isoformat(timespec="seconds"),
        })

    def _esp_style(self, f: list[Any]) -> None:
        """Driving-style counters of the ESP: [Wh out, Wh regen, accelerations, regen brakings, kW max, regen kW max].

        The first four count up since the ESP started (it restarts with every power-on), the
        peaks cover the time since its previous record.
        """
        try:
            cur = [float(x) for x in f[:6]]
        except (TypeError, ValueError):
            return
        if len(cur) < 6:
            return
        prev, self._esp_f = self._esp_f, cur
        if prev is None or len(prev) < 4 or any(c < p for c, p in zip(cur[:4], prev[:4], strict=False)):
            prev = [0.0, 0.0, 0.0, 0.0]  # ESP restarted: its counters began at zero
        keys = ("st_out", "st_regen", "st_acc", "st_brake")
        delta = {k: cur[i] - prev[i] for i, k in enumerate(keys)}
        delta.update(st_kw_max=cur[4], st_regen_kw_max=cur[5])
        self.tracker.add_style(delta)

    def _on_load_record(self, replies: dict[str, str], now: datetime) -> None:
        """Cells read right after the ESP saw a high discharge current (k = "last").

        Kept apart from the normal readings: cell voltages under load would spoil the
        cell statistics and the trip/charge bookkeeping.
        """
        before, _ = leaf.decode_record({k: v for k, v in replies.items() if k.upper() in ("79B:2101", "79B:2102")})
        after, _ = leaf.decode_record({"79B:2101": replies.get("79B:2101b") or replies.get("79B:2101B") or ""})
        cells, amps, volts = before.get("cells_mv"), before.get("hv_current"), before.get("hv_voltage")
        if not cells or amps is None or volts is None:
            return
        if after.get("hv_current") is not None and after.get("hv_voltage") is not None:
            r = health.resistance_pair((volts, amps), (after["hv_voltage"], after["hv_current"]))
            if r is not None:
                self.r_estimates = (self.r_estimates + [r])[-100:]
            amps = (amps + after["hv_current"]) / 2.0
            volts = (volts + after["hv_voltage"]) / 2.0
        cap = insights.load_capture(self.rest_cells, cells, amps, volts, now)
        if cap is None:
            return
        self.load_stats = insights.update_load_stats(self.load_stats, cap)
        self._merge(self._tracking_values())
        self._save()
        self.async_update_listeners()

    def _merge_broadcasts(self, seen: dict[str, Any], now: datetime) -> None:
        """CAN ids the ESP logger heard passively ({"5BC": [count, "hex"], ...})."""
        for can_id, info in seen.items():
            try:
                count, data = int(info[0]), str(info[1])
            except (IndexError, TypeError, ValueError):
                continue
            old = self.broadcasts.get(can_id.upper(), {})
            self.broadcasts[can_id.upper()] = {"anzahl": old.get("anzahl", 0) + count, "daten": data,
                                               "zuletzt": now.isoformat(timespec="seconds")}
        self._merge(leaf.decode_broadcasts(self.broadcasts))
        self._save()

    def _arm_esp_timeout(self) -> None:
        if self._esp_timer is not None:
            self._esp_timer()
        self._esp_timer = async_call_later(self.hass, ESP_SESSION_GAP, self._esp_timeout)

    @callback
    def _esp_timeout(self, _now: datetime) -> None:
        self._esp_timer = None
        if self._esp_last is not None and (dt_util.now() - self._esp_last[0]).total_seconds() >= ESP_SESSION_GAP - 5:
            # switched off, or only the hotspot is gone: the logger may still deliver the rest of the trip
            state = self._session_state()
            closed = self._session_end(self._esp_last[0])
            self._esp_paused = (self._esp_last, state, closed)
            self._esp_last = None
            self.async_update_listeners()
        self._evaluate()

    def _session_state(self) -> dict[str, Any]:
        """Everything the end of a session changes (see ``_esp_resume``)."""
        return deepcopy({
            "tracker": self.tracker.as_dict(),
            "tyres": self.tyres.as_dict(),
            "tyre_check": self.tyre_check,
            "trip_stats": self.trip_stats,
            "dc_charges": self.dc_charges,
            "dc_total": self.dc_total,
            "dc_curve": self.dc_curve,
            "replaces": self._replaces,
        })

    def _esp_resume(self, now: datetime, cycle: int) -> tuple[datetime, int] | None:
        """Continue a session that was closed because the hotspot was gone, not because the car was off.

        The logger keeps its records and sends them later. If the next one directly follows the last
        one before the pause, trip or charge go on, and their final event replaces the first one.
        """
        paused, self._esp_paused = self._esp_paused, None
        if paused is None:
            return None
        last, state, closed = paused
        if not 0 <= (now - last[0]).total_seconds() <= ESP_SESSION_GAP or cycle < last[1]:
            return None
        self.tracker = tracker.Tracker(state["tracker"])
        warned = self.tyres.warned  # a tyre warning is not sent twice
        self.tyres = insights.TyreMonitor({**state["tyres"], "warned": warned})
        for key in ("tyre_check", "trip_stats", "dc_charges", "dc_total", "dc_curve"):
            setattr(self, key, state[key])
        self._replaces = {**state["replaces"], **closed}
        return last

    # ------------------------------------------------------------- full scan
    async def _raw(self, elm: ElmBle, tx: str, rx: str, request: str) -> bytes | None:
        """One read-only request; None if the unit stays silent or the reply is unusable."""
        if not self.gate_open(keep=True):
            raise _GateClosed
        try:
            return await elm.raw(tx, rx, request)
        except ElmNoData:
            return None
        except (leaf.DecodeError, ElmError) as err:
            _LOGGER.debug("%s %s: %s", tx, request, err)
            return b""

    async def _read_dtcs(self, elm: ElmBle, key: str, tx: str, rx: str) -> dict[str, Any]:
        uds = await self._raw(elm, tx, rx, leaf.DTC_UDS)
        if uds is not None and uds[:2] == b"\x59\x02":
            return leaf.dtc_result(uds, unit=key)
        return leaf.dtc_result(uds, await self._raw(elm, tx, rx, leaf.DTC_KWP), key)

    async def _full_scan(self, elm: ElmBle) -> None:
        """Read everything that can be read without changing anything in the car.

        Fault codes of all control units (read-only services 19 / 18 only, nothing is
        ever cleared), identification strings and the VIN. Runs at most every 6 h or
        when the button is pressed, and only inside a session (car awake anyway).
        """
        self._scan_requested = False
        _LOGGER.info("Leaf: Komplett-Auslesung (Fehlercodes aller Steuergeräte) startet")
        units: dict[str, Any] = {}
        for key, name, tx, rx in leaf.ECUS:
            unit = {"name": name, "adresse": f"{tx}/{rx}", **await self._read_dtcs(elm, key, tx, rx)}
            if unit["antwort"]:
                ident = leaf.ident_result({did: await self._raw(elm, tx, rx, did) for did in leaf.ID_REQUESTS})
                if ident:
                    unit["kennung"] = ident
            units[key] = unit
        vin = await self._safe(elm, leaf.REQ_VIN)
        self._finish_scan(units, vin, dt_util.now())

    def _finish_scan(self, units: dict[str, Any], vin: dict[str, Any], when: datetime) -> None:
        codes = [
            {"steuergeraet": u["name"], **f} for u in units.values() for f in u.get("fehler", [])
        ]
        old = {(c["steuergeraet"], c["code"]) for c in (self.scan or {}).get("codes", [])}
        new = [c for c in codes if (c["steuergeraet"], c["code"]) not in old]
        self.scan = {
            "zeit": when.isoformat(timespec="seconds"),
            "codes": codes,
            "steuergeraete": units,
            "antworten": sum(1 for u in units.values() if u["antwort"]),
            "dtc_gelesen": sum(1 for u in units.values() if "fehler" in u),
        }
        self._merge({**vin, **self._scan_values()})
        _LOGGER.info(
            "Leaf: Komplett-Auslesung fertig – %s Steuergeräte antworten, %s Fehlercodes",
            self.scan["antworten"], len(codes),
        )
        if new:
            self.hass.bus.async_fire(f"{DOMAIN}_fehlercodes", {"neu": new, "alle": codes})
        self._save()
        self.async_set_updated_data(self.data)

    def _scan_values(self) -> dict[str, Any]:
        scan = self.scan or {}
        if not scan:
            return {}
        return {
            "dtc_count": len(scan.get("codes", [])) if scan.get("dtc_gelesen") else None,
            "dtc_codes": scan.get("codes"),
            "dtc_units": {
                u["name"]: (
                    [f["code"] for f in u["fehler"]] if "fehler" in u
                    else ("antwortet, Fehlerspeicher nicht lesbar" if u["antwort"] else "keine Antwort")
                )
                for u in scan.get("steuergeraete", {}).values()
            },
            "dtc_scan_time": scan.get("zeit"),
            "dtc_assessment": dtc_de.worst(scan.get("codes") or []),
            "dtc_workshop": sum(1 for c in scan.get("codes") or [] if c.get("bewertung") == dtc_de.WERKSTATT),
            "ecu_ident": {
                u["name"]: u["kennung"] for u in scan.get("steuergeraete", {}).values() if u.get("kennung")
            },
        }

    # --------------------------------------------------------------- tracking
    def _update_cell_stats(self, cells: list[int | None], now: datetime) -> None:
        if self._cell_stats_at is not None and (now - self._cell_stats_at).total_seconds() < 3600:
            return  # at most one sample per hour so long drives don't dominate
        self._cell_stats_at = now
        self.cell_stats = tracker.update_cell_stats(self.cell_stats, cells)

    def _tracking_values(self) -> dict[str, Any]:
        trip = self.tracker.last_trip or {}
        charge = self.tracker.last_charge or {}
        sus = tracker.suspicious_cells(self.cell_stats)
        return {
            "trip_km": trip.get("km"),
            "trip_kwh": trip.get("kwh"),
            "trip_kwh_100km": trip.get("kwh_100km"),
            "last_trip": trip or None,
            "charge_kwh": charge.get("kwh_akku"),
            "last_charge": charge or None,
            "suspicious_cells": sus,
            "suspicious_cells_count": len(sus) if self.cell_stats and self.cell_stats.get("n", 0) >= 10 else None,
            "cell_stats_samples": (self.cell_stats or {}).get("n"),
            "trip_active": self.tracker.trip is not None,
            "driving_style": trip.get("fahrstil"),
            "trip_cost": trip.get("kosten_eur"),
            "cost_month": self.tracker.month_costs(dt_util.now()),
            "cost_months": dict(sorted((self.tracker.costs.get("monate") or {}).items())[-12:]) or None,
            "energy_price": self.tracker.energy_price(),
            "charge_active": self.tracker.charge is not None,
            **self._insight_values(),
        }

    def _insight_values(self) -> dict[str, Any]:
        stats = insights.consumption_stats(self.trip_stats, self.data.get("capacity_kwh"))
        check = self.tyre_check or {}
        load = self.load_stats or {}
        weak = insights.weak_cells_under_load(self.load_stats)
        return {
            "tyre_leak": check.get("warnung"),
            "tyre_check": check or None,
            "consumption_stats": stats,
            "consumption_avg": stats.get("kwh_100km"),
            "range_winter": stats.get("winter", {}).get("reichweite_km"),
            "dc_charges_count": self.dc_total or None,
            "dc_charges": self.dc_charges[-10:] or None,
            "dc_curve": self.dc_curve,
            "load_spread_mv": (load.get("letzte") or {}).get("spreizung_mv"),
            "load_last": load.get("letzte"),
            "load_history": load.get("spreizung") or None,
            "load_weak_cells": weak,
            "load_weak_cells_count": len(weak) if load.get("n", 0) >= insights.LOAD_MIN_CAPTURES else None,
            "load_captures": load.get("n"),
            "dc_forecast": insights.dc_forecast(self.dc_charges, self.data.get("temp_max") or self.data.get("temp_avg")),
            **self._range_values(),
            "battery_lifetime": insights.lifetime_forecast(
                self.data.get("soh_best"), self.data.get("odometer"), derived.trend_per_10k_km(self.history),
                self.history, self.data.get("qc_count"), self.data.get("l1l2_count")),
        }

    def _session_end(self, now: datetime) -> dict[str, str]:
        """The car was switched off (or the connection ended): close trip, charge and tyre trip.

        Returns the end time of every trip/charge event that was sent.
        """
        events = self.tracker.session_ended(now)
        if self.tyres.finish() is not None:
            self.tyre_check, new = self.tyres.analyze(now)
            for ev in new:
                events.append(("reifen", ev))
        self._handle_events(events)
        return {kind: data["ende"] for kind, data in events if kind in ("fahrt", "ladung")}

    def _insights(self, kind: str, data: dict[str, Any]) -> None:
        if kind == "fahrt" and (rec := insights.trip_record(data)) is not None:
            self.trip_stats = (self.trip_stats + [rec])[-insights.KEEP_TRIPS:]
        elif kind == "ladung" and data.get("typ") == "dc_schnell":
            curve = (self.tracker.last_charge or {}).get("kurve") or []
            self.dc_charges = (self.dc_charges + [insights.dc_summary(data, curve)])[-insights.KEEP_DC:]
            self.dc_total += 1
            step = max(1, len(curve) // 100)
            self.dc_curve = curve[::step]

    def _handle_events(self, events: list[tuple[str, dict[str, Any]]]) -> None:
        for kind, data in events:
            self._insights(kind, data)
            if kind in self._replaces:
                data = {**data, "ersetzt": self._replaces.pop(kind)}
            self.hass.bus.async_fire(f"{DOMAIN}_{kind}", data)
            _LOGGER.info("Leaf %s: %s", kind, data)
        self._merge(self._tracking_values())
        self._save()
        if events:
            self.async_update_listeners()

    def _save(self) -> None:
        skip = ("power_on", "last_trip", "last_charge", "dtc_codes", "dtc_units", "ecu_ident",
                "charge_full_at", "charge_full_attrs", "charge_efficiency", "wallbox_kw", "wallbox_kwh",
                "capacity_measurements", "consumption_samples", "tyre_check", "consumption_stats", "dc_charges",
                "dc_curve", "load_last", "load_history", "load_weak_cells", "cost_month", "cost_months",
                "dc_forecast", "battery_lifetime", "price_home", "price_away", "at_home", "range_model")
        keep = {k: v for k, v in self.data.items() if k not in skip}
        self._store.async_delay_save(
            lambda: {
                "history": self.history,
                "r_estimates": self.r_estimates,
                "last": keep,
                "tracker": self.tracker.as_dict(),
                "cell_stats": self.cell_stats,
                "scan": self.scan,
                "broadcasts": self.broadcasts,
                "tyres": self.tyres.as_dict(),
                "tyre_check": self.tyre_check,
                "replaces": self._replaces,
                "trip_stats": self.trip_stats,
                "dc_charges": self.dc_charges,
                "dc_total": self.dc_total,
                "dc_curve": self.dc_curve,
                "load_stats": self.load_stats,
                "rest_cells": self.rest_cells,
                "esp_f": self._esp_f,
            },
            30,
        )

    # ----------------------------------------------------------------- health
    def _track_resistance(self, volt: float, amp: float) -> None:
        if self._last_iv is not None:
            r = health.resistance_pair(self._last_iv, (volt, amp))
            if r is not None:
                self.r_estimates = (self.r_estimates + [r])[-100:]
        self._last_iv = (volt, amp)

    @property
    def resistance(self) -> float | None:
        if len(self.r_estimates) < 5:
            return None
        return round(health.median(self.r_estimates), 1)

    def _update_health(self, now: datetime) -> None:
        new_ah = float(self._opt(CONF_NEW_AH, 0)) or None
        diag = health.diagnose(self.data, new_ah, self.resistance, health.trend(self.history, "soh"))
        bars = self.data.get("bars_bms")
        if bars is not None:
            diag["capacity_bars_calc"] = diag["capacity_bars"]
            diag["capacity_bars"] = bars  # what the car itself shows
        iso_warn, iso_attrs = derived.insulation_check(self.history, self.data.get("insulation_raw"))
        diag["insulation_warning"] = iso_warn
        diag["insulation_attrs"] = iso_attrs
        if iso_warn:
            diag["health_reasons"] = diag["health_reasons"] + [
                f"Isolationswert {self.data.get('insulation_raw')} deutlich unter dem eigenen Mittel ({iso_attrs.get('median')})"
            ]
            diag["health_parts"] = {**diag["health_parts"], "isolation": "auffaellig"}
            if health.RATINGS.index(diag["health_rating"] or "sehr_gut") < health.RATINGS.index("auffaellig"):
                diag["health_rating"] = "auffaellig"
        self._merge(diag)
        sample = {
            "soh": diag["soh_best"],
            "ah": self.data.get("capacity_ah"),
            "hx": self.data.get("hx"),
            "delta_mv": self.data.get("cell_delta_mv"),
            "temp": self.data.get("temp_avg"),
            "r_mohm": self.resistance,
            "km": self.data.get("odometer"),
            "iso": self.data.get("insulation_raw"),
        }
        self.history = health.add_daily(self.history, now.date(), sample)
        t_soh = health.trend(self.history, "soh")
        t_ah = health.trend(self.history, "ah")
        self._merge(
            {
                "internal_resistance": self.resistance,
                "soh_trend_year": t_soh.get("pro_jahr"),
                "soh_forecast_70": t_soh.get("prognose_70"),
                "ah_trend_year": t_ah.get("pro_jahr"),
                "trend_days": t_soh.get("tage"),
            }
        )
        self._save()

