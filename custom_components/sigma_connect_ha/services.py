"""The get_history action: one page of the panel's events or actions (native TCP)."""
from __future__ import annotations

from datetime import date

import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv

from .const import DOMAIN

SERVICE_GET_HISTORY = "get_history"
SCHEMA = vol.Schema({
    vol.Optional("config_entry_id"): cv.string,
    vol.Optional("partition", default=1): vol.All(vol.Coerce(int), vol.Range(min=1, max=2)),
    vol.Optional("kind", default="events"): vol.In(("events", "actions")),
    vol.Optional("start", default=1): vol.All(vol.Coerce(int), vol.Range(min=1, max=100000)),
    vol.Optional("date"): cv.date,
})


def async_register_services(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, SERVICE_GET_HISTORY):
        return

    async def get_history(call: ServiceCall) -> dict:
        coordinators = {
            entry_id: value["coordinator"]
            for entry_id, value in hass.data.get(DOMAIN, {}).items()
        }
        entry_id = call.data.get("config_entry_id")
        if entry_id is None and len(coordinators) == 1:
            entry_id = next(iter(coordinators))
        if entry_id not in coordinators:
            raise HomeAssistantError("Choose the Sigma Alarm entry (config_entry_id)")
        day: date | None = call.data.get("date")
        if day is not None and call.data["start"] != 1:
            raise HomeAssistantError("Use either a date or a starting index, not both")
        page = await hass.async_add_executor_job(
            coordinators[entry_id].get_history,
            str(call.data["partition"]), call.data["kind"], call.data["start"], day,
        )
        return {
            "partition": call.data["partition"],
            "kind": call.data["kind"],
            "has_more": page.has_more,
            "records": page.records,
        }

    hass.services.async_register(
        DOMAIN, SERVICE_GET_HISTORY, get_history, schema=SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
