"""Diagnostics download (Settings → Devices → Leaf Akku → Download diagnostics)."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from . import LeafConfigEntry, is_route_entry


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: LeafConfigEntry) -> dict[str, Any]:
    c = entry.runtime_data
    if is_route_entry(entry):
        opts = {k: ("***" if k == "ocm_api_key" and v else v) for k, v in entry.options.items()}
        return {"options": opts, "status": c.state, "fehler": c.error, "plan": c.plan, "fahrt": c.trip, "live": c.live,
                "faktoren": c.factors, "fahrten": c.history[-10:]}
    return {
        "options": dict(entry.options),
        "status": c.status,
        "last_error": c.last_error,
        "last_success": c.last_success.isoformat() if c.last_success else None,
        "gate_open": c.gate_open(),
        "dongle": c.gatt_info,
        "data": c.data,
        "history_days": len(c.history),
        "history_last_30": c.history[-30:],
        "resistance_estimates": c.r_estimates[-30:],
        "full_scan": c.scan,
        "consumption_samples": c.tracker.samples,
        "capacity_measurements": c.tracker.capacity,
        "can_broadcasts": c.broadcasts,
    }
