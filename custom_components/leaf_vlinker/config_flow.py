"""Config flow for Leaf Akku (vLinker)."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.components.bluetooth import BluetoothServiceInfoBleak, async_discovered_service_info
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import (
    CONF_ADDRESS,
    CONF_GATE_EXTRA_ENTITY,
    CONF_GATE_VOLTAGE_ENTITY,
    CONF_GATE_VOLTAGE_OFF,
    CONF_GATE_VOLTAGE_ON,
    CONF_INTERVAL,
    CONF_NEW_AH,
    CONF_NOMINAL_VOLTAGE,
    CONF_START_DELAY,
    CONF_WALLBOX_ENERGY_ENTITY,
    CONF_WALLBOX_POWER_ENTITY,
    DEFAULT_GATE_VOLTAGE_ENTITY,
    DEFAULT_WALLBOX_ENERGY_ENTITY,
    DEFAULT_WALLBOX_POWER_ENTITY,
    DEFAULT_GATE_VOLTAGE_OFF,
    DEFAULT_GATE_VOLTAGE_ON,
    DEFAULT_INTERVAL,
    DEFAULT_NOMINAL_VOLTAGE,
    DEFAULT_START_DELAY,
    DOMAIN,
    NAME_HINTS,
    SERVICE_HINTS,
)

MANUAL = "__manual__"


def _gate_schema(values: dict[str, Any]) -> vol.Schema:
    def num(minimum: float, maximum: float, step: float, unit: str) -> selector.NumberSelector:
        return selector.NumberSelector(
            selector.NumberSelectorConfig(min=minimum, max=maximum, step=step, unit_of_measurement=unit, mode=selector.NumberSelectorMode.BOX)
        )

    extra = values.get(CONF_GATE_EXTRA_ENTITY)
    return vol.Schema(
        {
            vol.Required(CONF_GATE_VOLTAGE_ENTITY, default=values.get(CONF_GATE_VOLTAGE_ENTITY, DEFAULT_GATE_VOLTAGE_ENTITY)): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor", device_class="voltage")
            ),
            vol.Required(CONF_GATE_VOLTAGE_ON, default=values.get(CONF_GATE_VOLTAGE_ON, DEFAULT_GATE_VOLTAGE_ON)): num(12.5, 15.0, 0.1, "V"),
            vol.Required(CONF_GATE_VOLTAGE_OFF, default=values.get(CONF_GATE_VOLTAGE_OFF, DEFAULT_GATE_VOLTAGE_OFF)): num(12.0, 14.5, 0.1, "V"),
            vol.Optional(CONF_GATE_EXTRA_ENTITY, description={"suggested_value": extra} if extra else None): selector.EntitySelector(),
            vol.Required(CONF_START_DELAY, default=values.get(CONF_START_DELAY, DEFAULT_START_DELAY)): num(0, 600, 5, "s"),
            vol.Required(CONF_INTERVAL, default=values.get(CONF_INTERVAL, DEFAULT_INTERVAL)): num(15, 900, 5, "s"),
            vol.Required(CONF_NOMINAL_VOLTAGE, default=values.get(CONF_NOMINAL_VOLTAGE, DEFAULT_NOMINAL_VOLTAGE)): num(300, 420, 1, "V"),
            vol.Required(CONF_NEW_AH, default=values.get(CONF_NEW_AH, 0)): num(0, 250, 1, "Ah"),
            vol.Optional(
                CONF_WALLBOX_ENERGY_ENTITY,
                description={"suggested_value": values.get(CONF_WALLBOX_ENERGY_ENTITY, DEFAULT_WALLBOX_ENERGY_ENTITY)},
            ): selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor")),
            vol.Optional(
                CONF_WALLBOX_POWER_ENTITY,
                description={"suggested_value": values.get(CONF_WALLBOX_POWER_ENTITY, DEFAULT_WALLBOX_POWER_ENTITY)},
            ): selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor")),
        }
    )


def _looks_like_obd(info: BluetoothServiceInfoBleak) -> bool:
    name = (info.name or "").lower()
    if any(h in name for h in NAME_HINTS):
        return True
    return any(u.lower() in SERVICE_HINTS for u in info.service_uuids)


class LeafVlinkerConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._address: str | None = None
        self._name: str | None = None
        self._found: dict[str, str] = {}

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return LeafVlinkerOptionsFlow()

    async def async_step_bluetooth(self, discovery_info: BluetoothServiceInfoBleak) -> ConfigFlowResult:
        await self.async_set_unique_id(discovery_info.address)
        self._abort_if_unique_id_configured()
        self._address = discovery_info.address
        self._name = discovery_info.name or discovery_info.address
        self.context["title_placeholders"] = {"name": self._name}
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return await self.async_step_gate()
        self._set_confirm_only()
        return self.async_show_form(step_id="confirm", description_placeholders={"name": self._name or ""})

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            choice = user_input[CONF_ADDRESS]
            if choice == MANUAL:
                return await self.async_step_manual()
            self._address = choice
            self._name = self._found.get(choice, choice)
            await self.async_set_unique_id(choice, raise_on_progress=False)
            self._abort_if_unique_id_configured()
            return await self.async_step_gate()

        current = self._async_current_ids(include_ignore=False)
        for info in async_discovered_service_info(self.hass, connectable=True):
            if info.address in current or not _looks_like_obd(info):
                continue
            self._found[info.address] = f"{info.name} ({info.address}, {info.rssi} dBm)"
        options = [selector.SelectOptionDict(value=a, label=l) for a, l in self._found.items()]
        options.append(selector.SelectOptionDict(value=MANUAL, label="Adresse selbst eingeben"))
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {vol.Required(CONF_ADDRESS): selector.SelectSelector(selector.SelectSelectorConfig(options=options))}
            ),
            errors=errors,
        )

    async def async_step_manual(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            address = user_input[CONF_ADDRESS].strip().upper()
            if len(address) != 17 or address.count(":") != 5:
                errors[CONF_ADDRESS] = "invalid_address"
            else:
                self._address = self._name = address
                await self.async_set_unique_id(address, raise_on_progress=False)
                self._abort_if_unique_id_configured()
                return await self.async_step_gate()
        return self.async_show_form(
            step_id="manual", data_schema=vol.Schema({vol.Required(CONF_ADDRESS): str}), errors=errors
        )

    async def async_step_gate(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(
                title="Leaf Akku",
                data={CONF_ADDRESS: self._address},
                options=user_input,
            )
        return self.async_show_form(step_id="gate", data_schema=_gate_schema({}))


class LeafVlinkerOptionsFlow(OptionsFlow):
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        return self.async_show_form(step_id="init", data_schema=_gate_schema(dict(self.config_entry.options)))
