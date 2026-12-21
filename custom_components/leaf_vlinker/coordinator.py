"""Session handling: only talk to the Leaf while it is awake anyway."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import json
import logging
from typing import Any

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from . import health, leaf, tracker
from .const import (
    AFTERRUN_AWAKE_CURRENT,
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
        self._cell_stats_at: datetime | None = None
        self.scan: dict[str, Any] | None = None
        self.source = "ble"
        self._esp_last: tuple[datetime, int] | None = None
        self._esp_timer: CALLBACK_TYPE | None = None
        self._esp_scan: tuple[int, dict[str, Any]] | None = None
        self._scan_requested = False
        self._afterrun_until: datetime | None = None  # window for one read-out after switch-off
        self._afterrun_done = False
        self._afterrun = False  # current session is such an after-run read-out
        self._was_open = False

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
        return v >= float(limit)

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
        self.scan = stored.get("scan")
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
            self._handle_events(self.tracker.session_ended(dt_util.now()))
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
        values.update(await self._safe(elm, leaf.REQ_12V))
        values.update(await self._safe(elm, leaf.REQ_ODO))
        for req in leaf.REQ_LIVE:
            values.update(await self._safe(elm, req))
        if charging:
            values.update(await self._safe(elm, leaf.REQ_OBC))
        else:
            values["obc_power"] = 0
        if cycle % HEAVY_EVERY == 0:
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
        if cycle % RARE_EVERY == 0:
            values.update(await self._safe(elm, leaf.REQ_SOH))
            values.update(await self._safe(elm, leaf.REQ_QC))
            values.update(await self._safe(elm, leaf.REQ_L1L2))
            values.update(await self._safe(elm, leaf.REQ_VIN))

        self._process(values, dt_util.now())
        if self._scan_due():
            await self._full_scan(elm)

    def _process(self, values: dict[str, Any], now: datetime) -> None:
        """Evaluate one set of readings (live from the vLinker or a buffered ESP record)."""
        battery = "capacity_ah" in values and "soc" in values
        if battery:
            values["capacity_kwh"] = round(values["capacity_ah"] * self.nominal_voltage / 1000.0, 2)
            values["energy_kwh"] = round(values["capacity_kwh"] * values["soc"] / 100.0, 2)
            self._track_resistance(values["hv_voltage"], values["hv_current"])
            self.last_success = dt_util.as_utc(now)
            self.last_error = None
        self._merge(values)
        if values.get("cells_mv"):
            self._update_cell_stats(values["cells_mv"], now)
        if battery:
            self._update_health(now)
            self._handle_events(self.tracker.update(self.data, now))
        self.async_set_updated_data(self.data)

    # ------------------------------------------------------- ESPHome logger
    @callback
    def _on_esp_record(self, event: Event) -> None:
        try:
            rec = json.loads(event.data.get("payload") or "{}")
            replies = rec.get("r") or {}
            values, units = leaf.decode_record(replies)
        except (ValueError, TypeError, AttributeError) as err:
            _LOGGER.warning("ESP-Datensatz unlesbar: %s", err)
            return
        ts = rec.get("t") or 0
        now = dt_util.as_local(dt_util.utc_from_timestamp(ts)) if ts > 1_600_000_000 else dt_util.now()
        cycle = rec.get("c") or 0
        last = self._esp_last
        if last is not None and ((now - last[0]).total_seconds() > ESP_SESSION_GAP or cycle < last[1]):
            self._handle_events(self.tracker.session_ended(last[0]))  # car was switched off in between
            self._last_iv = None
        self._esp_last = (now, cycle)
        self.source = "esp"
        if values:
            self._process(values, now)
        if units is not None:
            # a long read-out may be split over several records of the same cycle
            if self._esp_scan is not None and self._esp_scan[0] == cycle:
                units = {k: (u if u["antwort"] else self._esp_scan[1].get(k, u)) for k, u in units.items()}
            self._esp_scan = (cycle, units)
            vin = {"vin": values["vin"]} if "vin" in values else {}
            self._finish_scan(units, vin, now)
        self._arm_esp_timeout()

    def _arm_esp_timeout(self) -> None:
        if self._esp_timer is not None:
            self._esp_timer()
        self._esp_timer = async_call_later(self.hass, ESP_SESSION_GAP, self._esp_timeout)

    @callback
    def _esp_timeout(self, _now: datetime) -> None:
        self._esp_timer = None
        if self._esp_last is not None and (dt_util.now() - self._esp_last[0]).total_seconds() >= ESP_SESSION_GAP - 5:
            self._handle_events(self.tracker.session_ended(self._esp_last[0]))
            self._esp_last = None
            self.async_update_listeners()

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

    async def _read_dtcs(self, elm: ElmBle, tx: str, rx: str) -> dict[str, Any]:
        uds = await self._raw(elm, tx, rx, leaf.DTC_UDS)
        if uds is not None and uds[:2] == b"\x59\x02":
            return leaf.dtc_result(uds)
        return leaf.dtc_result(uds, await self._raw(elm, tx, rx, leaf.DTC_KWP))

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
            unit = {"name": name, "adresse": f"{tx}/{rx}", **await self._read_dtcs(elm, tx, rx)}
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
            "charge_active": self.tracker.charge is not None,
        }

    def _handle_events(self, events: list[tuple[str, dict[str, Any]]]) -> None:
        for kind, data in events:
            self.hass.bus.async_fire(f"{DOMAIN}_{kind}", data)
            _LOGGER.info("Leaf %s: %s", kind, data)
        self._merge(self._tracking_values())
        self._save()
        if events:
            self.async_update_listeners()

    def _save(self) -> None:
        skip = ("power_on", "last_trip", "last_charge", "dtc_codes", "dtc_units", "ecu_ident")
        keep = {k: v for k, v in self.data.items() if k not in skip}
        self._store.async_delay_save(
            lambda: {
                "history": self.history,
                "r_estimates": self.r_estimates,
                "last": keep,
                "tracker": self.tracker.as_dict(),
                "cell_stats": self.cell_stats,
                "scan": self.scan,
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
        self._merge(diag)
        sample = {
            "soh": diag["soh_best"],
            "ah": self.data.get("capacity_ah"),
            "hx": self.data.get("hx"),
            "delta_mv": self.data.get("cell_delta_mv"),
            "temp": self.data.get("temp_avg"),
            "r_mohm": self.resistance,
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

