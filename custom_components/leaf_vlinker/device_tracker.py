"""'Leaf zu Hause': knows within seconds that the car is home, without the Nissan cloud."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from homeassistant.components import bluetooth
from homeassistant.components.device_tracker import SourceType, TrackerEntity
from homeassistant.const import STATE_HOME, STATE_NOT_HOME, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from . import LeafConfigEntry
from .const import HOME_STALE_S
from .coordinator import LeafCoordinator
from .entity import LeafEntity

CHECK_EVERY = timedelta(seconds=30)
DRIVE_OFF_S = 90  # the ESP said "moving" this shortly before it left the WiFi = drove away
AFTER_DEPARTURE_S = 120  # Bluetooth adverts this soon after leaving still come from the driveway


async def async_setup_entry(
    hass: HomeAssistant, entry: LeafConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    async_add_entities([LeafHome(entry.runtime_data)])


class LeafHome(LeafEntity, TrackerEntity, RestoreEntity):
    """Home as soon as anything at home hears the car; away once the ESP saw it drive off.

    Arrival (any one is enough):
    - the ESP logger is in the home WiFi (it only has power while the car is on),
    - the Victron battery monitor on the 12 V battery sends readings (Bluetooth),
    - the vLinker dongle in the OBD socket is heard by the Bluetooth proxy,
    - the ESP sends over the phone hotspot (it stays on the hotspot when the car comes home)
      and that phone's person entered the home zone after the departure.
    Departure: the ESP logger reported "Fährt" and then left the WiFi. Bluetooth silence
    alone is no proof (the Victron often drops out for hours while the car is parked),
    so without the ESP logger the last state is kept.
    """

    _attr_icon = "mdi:home-lightning-bolt-outline"
    _attr_source_type = SourceType.ROUTER

    def __init__(self, coordinator: LeafCoordinator) -> None:
        super().__init__(coordinator, "at_home")
        self._home: bool | None = None
        self._sources: list[str] = []
        self._since: str | None = None
        self._moving_at: datetime | None = None
        self._departed: datetime | None = None
        self._departed_mono: float | None = None

    @property
    def esp_entity(self) -> str:
        return self.coordinator.esp_status_entity

    @property
    def moving_entity(self) -> str:
        return self.coordinator.esp_moving_entity

    def _find_sources(self) -> list[str]:
        hass, c = self.hass, self.coordinator
        now = dt_util.utcnow()
        out: list[str] = []
        st = hass.states.get(self.esp_entity)
        if st is not None and st.state == STATE_ON:
            out.append("ESP-Logger im WLAN")
        st = hass.states.get(c.voltage_entity)
        if (st is not None and st.state not in (STATE_UNKNOWN, STATE_UNAVAILABLE)
                and (now - st.last_reported).total_seconds() <= HOME_STALE_S
                and (self._departed is None or (st.last_reported - self._departed).total_seconds() > AFTER_DEPARTURE_S)):
            out.append("Batteriewächter (Bluetooth)")
        info = bluetooth.async_last_service_info(hass, c.address, connectable=False)
        mono = bluetooth.MONOTONIC_TIME()
        if c.connected or (
            info is not None and mono - info.time <= HOME_STALE_S
            and (self._departed_mono is None or info.time - self._departed_mono > AFTER_DEPARTURE_S)
        ):
            out.append("vLinker (Bluetooth)")
        live, person = c.esp_live_at, c.esp_person
        st = hass.states.get(person) if person else None
        if (live is not None and st is not None and st.state == STATE_HOME
                and (now - dt_util.as_utc(live)).total_seconds() <= HOME_STALE_S
                and (self._departed is None or (st.last_changed - self._departed).total_seconds() > AFTER_DEPARTURE_S)):
            out.append("ESP-Logger über Hotspot, Handy zu Hause")
        return out

    @callback
    def _refresh(self, *_args: Any) -> None:
        sources = self._find_sources()
        home = self._home
        if sources:
            home, self._departed, self._departed_mono = True, None, None
        elif self._departed is not None:
            home = False
        if home != self._home:
            self._since = dt_util.now().isoformat(timespec="seconds")
        self.coordinator.at_home = home  # costs: charging at home or away
        if home == self._home and sources == self._sources:
            return
        self._home, self._sources = home, sources
        self.async_write_ha_state()

    @callback
    def _on_change(self, event: Event[EventStateChangedData]) -> None:
        eid, old, new = event.data["entity_id"], event.data["old_state"], event.data["new_state"]
        now = dt_util.utcnow()
        was_on = old is not None and old.state == STATE_ON
        is_on = new is not None and new.state == STATE_ON
        if eid == self.moving_entity and (was_on or is_on):
            self._moving_at = now  # moving now, or was moving until this moment
        if eid == self.esp_entity and was_on and not is_on:
            mov = self.hass.states.get(self.moving_entity)
            recently = self._moving_at is not None and (now - self._moving_at).total_seconds() <= DRIVE_OFF_S
            if recently or (mov is not None and mov.state == STATE_ON):
                self._departed, self._departed_mono = now, bluetooth.MONOTONIC_TIME()
        self._refresh()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None and last.state in (STATE_HOME, STATE_NOT_HOME):
            self._home = last.state == STATE_HOME
            self._since = last.attributes.get("seit")
        self._sources = self._find_sources()
        if self._sources:
            if self._home is not True:
                self._since = dt_util.now().isoformat(timespec="seconds")
            self._home = True
        self.coordinator.at_home = self._home
        self.async_on_remove(
            async_track_state_change_event(
                self.hass, [self.esp_entity, self.moving_entity, self.coordinator.voltage_entity], self._on_change
            )
        )
        self.async_on_remove(async_track_time_interval(self.hass, self._refresh, CHECK_EVERY))

    @property
    def location_name(self) -> str | None:
        if self._home is None:
            return None
        return STATE_HOME if self._home else STATE_NOT_HOME

    @property
    def available(self) -> bool:
        return True

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "erkannt_durch": self._sources,
            "seit": self._since,
            "abfahrt": self._departed.isoformat(timespec="seconds") if self._departed else None,
        }
