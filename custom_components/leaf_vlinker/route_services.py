"""Route planner: actions (services) leaf_vlinker.route_*."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv

from .const import DOMAIN
from .route_const import ENTRY_KIND, KIND_ROUTE
from .route_manager import RouteManager

PLAN_SCHEMA = vol.Schema(
    {
        vol.Required("vehicle"): vol.In(["leaf", "mg4"]),
        vol.Required("destination"): cv.string,
        vol.Optional("start"): cv.string,
        vol.Optional("via"): vol.Any(cv.string, [cv.string]),
        vol.Optional("departure"): vol.Any(cv.datetime, cv.string),
        vol.Optional("start_soc"): vol.All(
            vol.Coerce(float), vol.Range(min=1, max=100)
        ),
        vol.Optional("arrival_soc"): vol.All(
            vol.Coerce(float), vol.Range(min=0, max=90)
        ),
        vol.Optional("charger_min_soc"): vol.All(
            vol.Coerce(float), vol.Range(min=0, max=50)
        ),
        vol.Optional("max_charge_soc"): vol.All(
            vol.Coerce(float), vol.Range(min=50, max=100)
        ),
        vol.Optional("cruise_speed"): vol.All(
            vol.Coerce(float), vol.Range(min=60, max=180)
        ),
        vol.Optional("speed_factor"): vol.All(
            vol.Coerce(float), vol.Range(min=70, max=130)
        ),
        vol.Optional("consumption_factor"): vol.All(
            vol.Coerce(float), vol.Range(min=50, max=200)
        ),
        vol.Optional("payload_kg"): vol.All(
            vol.Coerce(float), vol.Range(min=0, max=800)
        ),
        vol.Optional("min_charger_power"): vol.All(
            vol.Coerce(float), vol.Range(min=10, max=350)
        ),
        vol.Optional("avoid_motorways"): cv.boolean,
        vol.Optional("avoid_tolls"): cv.boolean,
        vol.Optional("avoid_ferries"): cv.boolean,
        vol.Optional("stop_penalty_min"): vol.All(
            vol.Coerce(float), vol.Range(min=0, max=60)
        ),
        vol.Optional("exclude_operators"): cv.string,
        vol.Optional("prefer_operators"): cv.string,
        vol.Optional("start_trip", default=False): cv.boolean,
    }
)


def _manager(hass: HomeAssistant) -> RouteManager:
    for entry in hass.config_entries.async_entries(DOMAIN):
        if (
            entry.data.get(ENTRY_KIND) == KIND_ROUTE
            and hasattr(entry, "runtime_data")
            and isinstance(entry.runtime_data, RouteManager)
        ):
            return entry.runtime_data
    raise HomeAssistantError(
        "Der Routenplaner ist nicht eingerichtet (Integration Leaf Akku → Routenplaner hinzufügen)."
    )


def async_register_services(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, "route_plan"):
        return

    async def plan(call: ServiceCall) -> ServiceResponse:
        m = _manager(hass)
        data: dict[str, Any] = dict(call.data)
        start_trip = data.pop("start_trip", False)
        if hasattr(data.get("departure"), "isoformat"):
            data["departure"] = data["departure"].isoformat()
        result = await m.async_plan(data)
        if start_trip:
            await m.async_start_trip()
        if call.return_response:
            slim = {
                k: v
                for k, v in result.items()
                if k not in ("geometrie", "soc_verlauf", "hoehe", "ladesaeulen_karte")
            }
            return slim
        return None

    async def start(call: ServiceCall) -> None:
        await _manager(hass).async_start_trip()

    async def stop(call: ServiceCall) -> None:
        await _manager(hass).async_stop_trip()

    async def clear(call: ServiceCall) -> None:
        _manager(hass).clear()

    async def replan(call: ServiceCall) -> None:
        m = _manager(hass)
        if m.trip:
            await m._replan(
                "Neuplanung angefordert", [], True, m.soc(m.trip["vehicle"])[0]
            )
        elif m.request:
            await m.async_plan(m.request)
        else:
            raise HomeAssistantError("Noch keine Route geplant.")

    async def home_charge(call: ServiceCall) -> ServiceResponse:
        return await _manager(hass).async_home_charge_plan()

    hass.services.async_register(
        DOMAIN,
        "route_plan",
        plan,
        schema=PLAN_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(DOMAIN, "route_start", start)
    hass.services.async_register(DOMAIN, "route_stop", stop)
    hass.services.async_register(DOMAIN, "route_clear", clear)
    hass.services.async_register(DOMAIN, "route_replan", replan)
    hass.services.async_register(
        DOMAIN,
        "route_home_charge",
        home_charge,
        supports_response=SupportsResponse.OPTIONAL,
    )
