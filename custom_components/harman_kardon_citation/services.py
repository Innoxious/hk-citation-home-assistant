"""Device-targeted native alarm actions with verified stored readback."""

from __future__ import annotations

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr

from .alarms import REPEAT_MODES, CitationAlarmManager, validate_alarm_time
from .api import CitationApiError
from .const import DOMAIN
from .coordinator import CitationCoordinator
from .timers import CitationTimerManager, validate_timer_duration

SERVICES = (
    "create_alarm",
    "update_alarm",
    "remove_alarm",
    "start_timer",
    "cancel_timer",
)
ALARM_ID = vol.All(
    cv.string, vol.Match(r"^[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}\Z")
)
NAME = vol.All(cv.string, vol.Length(min=1, max=80))


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register once, resolving the selected device on every call."""
    if hass.services.has_service(DOMAIN, "create_alarm"):
        return
    managers: dict[str, CitationAlarmManager] = {}
    timers: dict[str, CitationTimerManager] = {}
    hass.data.setdefault(DOMAIN, {})["alarm_managers"] = managers
    hass.data[DOMAIN]["timer_managers"] = timers

    async def handle(call: ServiceCall) -> dict:
        device = dr.async_get(hass).async_get(call.data["device_id"])
        if device is None:
            raise HomeAssistantError("The selected Citation device does not exist")
        entries = [
            entry
            for entry in hass.config_entries.async_entries(DOMAIN)
            if entry.entry_id in device.config_entries
            and entry.state is ConfigEntryState.LOADED
        ]
        if len(entries) != 1:
            raise HomeAssistantError("Select one loaded Citation device")
        entry = entries[0]
        coordinator = entry.runtime_data
        if (
            not isinstance(coordinator, CitationCoordinator)
            or not coordinator.last_update_success
        ):
            raise HomeAssistantError("The selected Citation device is unavailable")
        if entry.entry_id not in managers:
            managers[entry.entry_id] = CitationAlarmManager(
                coordinator.client, coordinator.device.timezone or hass.config.time_zone
            )
        manager = managers[entry.entry_id]
        manager.timezone = coordinator.device.timezone or hass.config.time_zone
        try:
            if call.service in {"start_timer", "cancel_timer"}:
                if entry.entry_id not in timers:
                    timers[entry.entry_id] = CitationTimerManager(
                        coordinator.client,
                        manager.timezone,
                        lock=manager.transaction_lock,
                    )
                timer = timers[entry.entry_id]
                timer.timezone = manager.timezone
                if call.service == "start_timer":
                    result = await timer.async_start(
                        call.data["name"], call.data["duration_seconds"]
                    )
                else:
                    result = await timer.async_cancel(call.data["timer_id"])
            elif call.service == "create_alarm":
                result = await manager.async_create(
                    call.data["name"], call.data["time"], call.data["repeat"]
                )
            elif call.service == "update_alarm":
                result = await manager.async_update(
                    call.data["alarm_id"],
                    name=call.data.get("name"),
                    alarm_time=call.data.get("time"),
                    repeat=call.data.get("repeat"),
                )
            else:
                result = await manager.async_remove(call.data["alarm_id"])
        except (CitationApiError, ValueError, TypeError) as err:
            raise HomeAssistantError(str(err)) from err
        await coordinator.async_request_refresh()
        return result

    schemas = {
        "create_alarm": {
            vol.Required("device_id"): cv.string,
            vol.Required("time"): validate_alarm_time,
            vol.Optional("name", default="Home Assistant alarm"): NAME,
            vol.Optional("repeat", default="once"): vol.In(REPEAT_MODES),
        },
        "update_alarm": {
            vol.Required("device_id"): cv.string,
            vol.Required("alarm_id"): ALARM_ID,
            vol.Optional("time"): validate_alarm_time,
            vol.Optional("name"): NAME,
            vol.Optional("repeat"): vol.In(REPEAT_MODES),
        },
        "remove_alarm": {
            vol.Required("device_id"): cv.string,
            vol.Required("alarm_id"): ALARM_ID,
        },
        "start_timer": {
            vol.Required("device_id"): cv.string,
            vol.Required("duration_seconds"): validate_timer_duration,
            vol.Optional("name", default="Home Assistant timer"): NAME,
        },
        "cancel_timer": {
            vol.Required("device_id"): cv.string,
            vol.Required("timer_id"): ALARM_ID,
        },
    }
    for name, schema in schemas.items():
        hass.services.async_register(
            DOMAIN,
            name,
            handle,
            schema=vol.Schema(schema),
            supports_response=SupportsResponse.OPTIONAL,
        )


@callback
def async_unload_services(hass: HomeAssistant, entry_id: str) -> None:
    """Drop unloaded clients and remove actions when the last entry unloads."""
    data = hass.data.get(DOMAIN, {})
    data.get("alarm_managers", {}).pop(entry_id, None)
    data.get("timer_managers", {}).pop(entry_id, None)
    if any(
        entry.entry_id != entry_id and entry.state is ConfigEntryState.LOADED
        for entry in hass.config_entries.async_entries(DOMAIN)
    ):
        return
    for name in SERVICES:
        hass.services.async_remove(DOMAIN, name)
    hass.data.pop(DOMAIN, None)
