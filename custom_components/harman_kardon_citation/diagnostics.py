"""Privacy-preserving diagnostics for Harman Kardon Citation."""

from __future__ import annotations

import re
from dataclasses import asdict
from ipaddress import ip_address
from typing import Any

from homeassistant.components.diagnostics import REDACTED
from homeassistant.core import HomeAssistant

from .coordinator import CitationConfigEntry

_PRIVATE_KEYS = {
    "host",
    "hostname",
    "address",
    "ip",
    "ipv4",
    "ipv6",
    "mac",
    "macaddress",
    "serial",
    "serialnumber",
    "ssid",
    "bssid",
    "name",
    "title",
    "id",
    "uuid",
    "uniqueid",
    "entryid",
    "deviceid",
    "groupid",
    "alarmid",
    "timerid",
    "artist",
    "artistname",
    "album",
    "albumname",
    "email",
    "username",
    "location",
    "key",
    "userdata",
    "pwd",
    "cancelpath",
    "snoozepath",
}
_PRIVATE_FRAGMENTS = (
    "password",
    "passwd",
    "secret",
    "token",
    "credential",
    "authorization",
    "cookie",
    "privatekey",
    "publickey",
    "apikey",
    "url",
    "uri",
    "hostname",
    "address",
    "uuid",
    "serialnumber",
    "ssid",
    "macaddr",
)
_NETWORK_VALUE = re.compile(
    r"(?:https?://|rtsp://|(?:\d{1,3}\.){3}\d{1,3}|"
    r"(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}|"
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
    re.IGNORECASE,
)


def _redact_private_data(value: Any) -> Any:
    """Recursively remove network identifiers, credentials and personal labels.

    Alarm schedules remain inspectable; names and ids in raw payloads do not.
    Matching ignores key casing and separators used by the different APIs.
    """
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            normalized = re.sub(r"[^a-z0-9]", "", str(key).casefold())
            if (
                normalized in _PRIVATE_KEYS
                or normalized.endswith(("mac", "host", "name", "title", "id"))
                or any(fragment in normalized for fragment in _PRIVATE_FRAGMENTS)
            ):
                result[key] = REDACTED
            else:
                result[key] = _redact_private_data(item)
        return result
    if isinstance(value, list | tuple):
        return [_redact_private_data(item) for item in value]
    if isinstance(value, str):
        if _NETWORK_VALUE.search(value):
            return REDACTED
        try:
            ip_address(value)
        except ValueError:
            pass
        else:
            return REDACTED
    return value


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant,
    entry: CitationConfigEntry,
) -> dict[str, Any]:
    """Return raw protocol data only through recursively redacted diagnostics."""
    coordinator = entry.runtime_data
    return _redact_private_data(
        {
            "config_entry": {
                "entry_id": entry.entry_id,
                "title": entry.title,
                "data": dict(entry.data),
                "options": dict(entry.options),
            },
            "device": asdict(coordinator.device),
            "last_update_success": coordinator.last_update_success,
            "health": {
                "connected": coordinator.health.connected,
                "event_listener_connected": coordinator.health.event_listener_connected,
                "clock_offset_seconds": coordinator.health.clock_offset_seconds,
                "last_successful_contact": (
                    coordinator.health.last_successful_contact.isoformat()
                    if coordinator.health.last_successful_contact is not None
                    else None
                ),
            },
            "snapshot": asdict(coordinator.data)
            if coordinator.data is not None
            else None,
        }
    )
