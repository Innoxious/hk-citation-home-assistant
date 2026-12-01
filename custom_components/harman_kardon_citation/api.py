"""Client for the local StreamSDK API used by Harman Kardon Citation devices."""

from __future__ import annotations

import asyncio
import json
import math
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from enum import StrEnum
from time import monotonic
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiohttp import ClientError, ClientSession, ClientTimeout

from .const import (
    CAST_PORT,
    CAST_SETUP_ENDPOINT,
    DEFAULT_PORT,
    DEFAULT_TIMEOUT,
    PATH_ALERTS,
    PATH_ALERTS_CONTAINER,
    PATH_ALERTS_MINIMUM_VOLUME,
    PATH_ALERTS_SNOOZE_TIME,
    PATH_BLUETOOTH_STATE,
    PATH_CONNECTED_SOURCES,
    PATH_DAB_ALARM,
    PATH_DEVICE_NAME,
    PATH_DISPLAY_BRIGHTNESS,
    PATH_LOCAL_SOURCE,
    PATH_MAX_BOOT_VOLUME,
    PATH_MAX_VOLUME,
    PATH_MICROPHONE_MUTE,
    PATH_MODEL_NAME,
    PATH_MUTE,
    PATH_NEXT_SOURCE,
    PATH_PLAYER_CONTROL,
    PATH_PLAYER_DATA,
    PATH_PRIMARY_MAC,
    PATH_SERIAL_NUMBER,
    PATH_SOFTWARE_VERSION,
    PATH_TIME_FORMAT_24,
    PATH_TIMEZONE,
    PATH_VOLUME,
    SOURCE_NAMES,
)


class CitationApiError(Exception):
    """Base error raised by the Citation API client."""


class CitationConnectionError(CitationApiError):
    """Raised when the Citation device cannot be reached."""


class CitationInvalidResponseError(CitationApiError):
    """Raised when the Citation device returns an unexpected response."""


class CitationNodeNotFoundError(CitationApiError):
    """Raised when a StreamSDK path does not exist on the device."""


class CitationGroupRole(StrEnum):
    """Role held by a Citation device in a Cast group."""

    LEADER = "leader"
    FOLLOWER = "follower"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class CitationRows:
    """Container rows and the resolved path, including ephemeral editor handles."""

    path: str
    rows: tuple[dict[str, Any], ...]


@dataclass(frozen=True, slots=True)
class CitationGroupMembership:
    """Membership of a Citation device in one Cast group."""

    name: str
    uuid: str
    leader_host: str | None
    role: CitationGroupRole
    multichannel: bool
    channel: str | None
    dynamic: bool


@dataclass(frozen=True, slots=True)
class CitationMultizoneState:
    """Cast multizone state reported by a Citation device."""

    available: bool
    memberships: tuple[CitationGroupMembership, ...]

    @property
    def selected(self) -> CitationGroupMembership | None:
        """Return the only unambiguous group membership."""
        if self.available and len(self.memberships) == 1:
            return self.memberships[0]
        return None


@dataclass(frozen=True, slots=True)
class CitationDevice:
    """Stable identity information for one Citation device."""

    name: str
    model: str
    serial_number: str
    mac_address: str
    software_version: str
    timezone: str | None


@dataclass(frozen=True, slots=True)
class CitationAlerts:
    """Alarm and timer data reported by the speaker."""

    available: bool
    alarms: tuple[dict[str, Any], ...]
    timers: tuple[dict[str, Any], ...]
    next_alarm: dict[str, Any] | None
    enabled_alarm_count: int
    status: str

    @classmethod
    def unavailable(cls) -> CitationAlerts:
        """Return an unavailable alarm payload."""
        return cls(
            available=False,
            alarms=(),
            timers=(),
            next_alarm=None,
            enabled_alarm_count=0,
            status="unknown",
        )


@dataclass(frozen=True, slots=True)
class CitationNumberSetting:
    """Numeric StreamSDK setting metadata."""

    path: str
    value: int | float
    native_min_value: float
    native_max_value: float
    native_step: float


@dataclass(frozen=True, slots=True)
class CitationSnapshot:
    """Current state reported by a Citation device."""

    volume: int
    muted: bool
    player: dict[str, Any]
    settings: dict[str, Any]
    bluetooth: dict[str, Any] | None
    next_alarm: dict[str, Any] | None
    night_mode: CitationNightMode | None
    multizone: CitationMultizoneState
    alerts: CitationAlerts = field(default_factory=CitationAlerts.unavailable)
    number_settings: dict[str, CitationNumberSetting] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class CitationNightMode:
    """Google Cast night-mode configuration reported by the speaker."""

    enabled: bool
    do_not_disturb: bool
    led_brightness: float
    volume: float
    start_hour: float | None
    length_hours: float | None
    days: tuple[int, ...]

    @property
    def start_time(self) -> str | None:
        """Return the first schedule start as HH:MM."""
        return _format_hour(self.start_hour)

    @property
    def end_time(self) -> str | None:
        """Return the first schedule end as HH:MM."""
        if self.start_hour is None or self.length_hours is None:
            return None
        return _format_hour(self.start_hour + self.length_hours)


def _format_hour(value: float | None) -> str | None:
    """Format a fractional hour as a 24-hour time."""
    if value is None or not math.isfinite(value):
        return None
    minutes = round(value * 60) % (24 * 60)
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def parse_night_mode(payload: Any) -> CitationNightMode | None:
    """Parse the Google Cast night-mode payload."""
    if not isinstance(payload, dict):
        return None

    windows = payload.get("windows")
    window = windows[0] if isinstance(windows, list) and windows else None
    if not isinstance(window, dict):
        window = {}

    brightness = _parse_float(payload.get("led_brightness", 1))
    volume = _parse_float(payload.get("volume", 1))
    if (
        not isinstance(payload.get("enabled"), bool)
        or not isinstance(payload.get("do_not_disturb", False), bool)
        or brightness is None
        or not 0 <= brightness <= 1
        or volume is None
        or not 0 <= volume <= 1
    ):
        return None
    start = _parse_float(window.get("start_hour"))
    length = _parse_float(window.get("length_hours"))
    start = start if start is not None and 0 <= start < 24 else None
    length = length if length is not None and 0 <= length <= 24 else None
    raw_days = window.get("days", [])
    days = (
        tuple(day for day in raw_days if type(day) is int and 0 <= day <= 6)
        if isinstance(raw_days, list)
        else ()
    )
    return CitationNightMode(
        enabled=payload["enabled"],
        do_not_disturb=payload.get("do_not_disturb", False),
        led_brightness=brightness,
        volume=volume,
        start_hour=start,
        length_hours=length,
        days=days,
    )


def _parse_leader_host(value: Any) -> str | None:
    """Extract a host from a Cast elected-leader value."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = urlsplit(f"//{value}")
    except ValueError:
        return None
    return parsed.hostname


def _parse_group_membership(
    payload: Any, local_host: str, *, dynamic: bool
) -> CitationGroupMembership | None:
    """Parse one Cast group membership."""
    if not isinstance(payload, dict):
        return None

    name = payload.get("name")
    raw_uuid = payload.get("uuid")
    elected_leader = payload.get("elected_leader")
    if not isinstance(name, str) or not name or not isinstance(raw_uuid, str):
        return None

    try:
        group_uuid = str(UUID(raw_uuid))
    except ValueError:
        return None

    is_leader = elected_leader == "self"
    leader_host = local_host if is_leader else _parse_leader_host(elected_leader)
    raw_channel = payload.get("channel_selection")
    channel = (
        raw_channel.casefold() if isinstance(raw_channel, str) and raw_channel else None
    )
    return CitationGroupMembership(
        name=name,
        uuid=group_uuid,
        leader_host=leader_host,
        role=(
            CitationGroupRole.LEADER
            if is_leader
            else CitationGroupRole.FOLLOWER
            if leader_host
            else CitationGroupRole.UNKNOWN
        ),
        multichannel=payload.get("multichannel_group") is True,
        channel=channel,
        dynamic=dynamic,
    )


def parse_multizone(payload: Any, local_host: str) -> CitationMultizoneState:
    """Parse the Google Cast multizone payload."""
    if not isinstance(payload, dict):
        return CitationMultizoneState(available=False, memberships=())

    static_groups = payload.get("groups")
    dynamic_groups = payload.get("dynamic_groups")
    if not isinstance(static_groups, list) or not isinstance(dynamic_groups, list):
        return CitationMultizoneState(available=False, memberships=())

    memberships: dict[str, CitationGroupMembership] = {}
    for groups, dynamic in ((static_groups, False), (dynamic_groups, True)):
        for group in groups:
            membership = _parse_group_membership(group, local_host, dynamic=dynamic)
            if membership is None:
                return CitationMultizoneState(available=False, memberships=())
            memberships.setdefault(membership.uuid, membership)

    return CitationMultizoneState(
        available=True,
        memberships=tuple(memberships.values()),
    )


def decode_typed_value(value: Any) -> Any:
    """Decode the tagged values returned by StreamSDK."""
    if not isinstance(value, dict):
        return value

    value_type = value.get("type")
    if isinstance(value_type, str) and value_type in value:
        return value[value_type]

    return value


def encode_typed_value(value: Any) -> dict[str, Any]:
    """Encode a Python value for StreamSDK's setData endpoint."""
    if isinstance(value, bool):
        return {"type": "bool_", "bool_": value}
    if isinstance(value, int):
        return {"type": "i32_", "i32_": value}
    if isinstance(value, float):
        return {"type": "double_", "double_": value}
    if isinstance(value, str):
        return {"type": "string_", "string_": value}
    if isinstance(value, dict):
        return value
    raise TypeError(f"Unsupported StreamSDK value: {type(value).__name__}")


def _extract_next_alarm(alerts: Any) -> dict[str, Any] | None:
    """Return the next active alarm from a decoded alerts payload."""
    if not isinstance(alerts, dict):
        return None

    alarms = alerts.get("alarms")
    if not isinstance(alarms, list):
        return None

    active = []
    for alarm in alarms:
        if not isinstance(alarm, dict) or not _is_enabled_alarm(alarm):
            continue
        fire_time = parse_alert_time(alarm.get("nextFireTime"), "UTC")
        if fire_time is not None:
            active.append((fire_time, alarm))
    return min(active, key=lambda item: item[0])[1] if active else None


def _alarm_state(alarm: dict[str, Any]) -> str:
    """Return a normalized alarm state."""
    state = alarm.get("state")
    if isinstance(state, str) and state:
        return state.casefold()
    return "unknown"


def _is_enabled_alarm(alarm: dict[str, Any]) -> bool:
    """Return whether an alarm should count as enabled."""
    enabled = alarm.get("enabled")
    if isinstance(enabled, bool):
        return enabled
    return _alarm_state(alarm) == "active"


def _alarm_status(alarms: tuple[dict[str, Any], ...]) -> str:
    """Return an aggregate alarm status."""
    if not alarms:
        return "none"

    states = {_alarm_state(alarm) for alarm in alarms}
    for state in ("ringing", "snoozed", "active"):
        if state in states:
            return state
    if len(states) == 1:
        return next(iter(states))
    return "multiple"


def _parse_alerts(alerts: Any) -> CitationAlerts:
    """Parse a decoded alerts payload."""
    if (
        not isinstance(alerts, dict)
        or not isinstance(alerts.get("alarms"), list)
        or not isinstance(alerts.get("timers"), list)
        or any(not isinstance(item, dict) for item in alerts["alarms"])
        or any(not isinstance(item, dict) for item in alerts["timers"])
    ):
        return CitationAlerts.unavailable()

    raw_alarms = alerts.get("alarms")
    raw_timers = alerts.get("timers")
    alarms = (
        tuple(alarm for alarm in raw_alarms if isinstance(alarm, dict))
        if isinstance(raw_alarms, list)
        else ()
    )
    timers = (
        tuple(timer for timer in raw_timers if isinstance(timer, dict))
        if isinstance(raw_timers, list)
        else ()
    )
    return CitationAlerts(
        available=True,
        alarms=alarms,
        timers=timers,
        next_alarm=_extract_next_alarm(alerts),
        enabled_alarm_count=sum(1 for alarm in alarms if _is_enabled_alarm(alarm)),
        status=_alarm_status(alarms),
    )


def _parse_float(value: Any) -> float | None:
    """Parse numeric metadata values returned as numbers or strings."""
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        number = float(value)
    except ValueError, OverflowError:
        return None
    return number if math.isfinite(number) else None


def _parse_number_setting(row: dict[str, Any]) -> CitationNumberSetting | None:
    """Parse writable numeric setting metadata from a StreamSDK row."""
    path = row.get("path")
    value = decode_typed_value(row.get("value"))
    if (
        not isinstance(path, str)
        or not isinstance(value, int | float)
        or _parse_float(value) is None
    ):
        return None

    edit = row.get("edit")
    minimum = maximum = step = None
    if isinstance(edit, dict):
        minimum = _parse_float(edit.get("min"))
        maximum = _parse_float(edit.get("max"))
        step = _parse_float(edit.get("step"))
        if any(
            key in edit and parsed is None
            for key, parsed in (("min", minimum), ("max", maximum), ("step", step))
        ):
            return None

    description = row.get("description")
    if (
        (minimum is None or maximum is None)
        and isinstance(description, str)
        and "range 0..100" in description
    ):
        minimum = 0
        maximum = 100

    step = 1 if step is None else step
    if (
        minimum is None
        or maximum is None
        or minimum >= maximum
        or step <= 0
        or step > maximum - minimum
        or not minimum <= value <= maximum
    ):
        return None

    return CitationNumberSetting(
        path=path,
        value=value,
        native_min_value=minimum,
        native_max_value=maximum,
        native_step=step,
    )


def parse_alert_time(value: Any, timezone: str | None) -> datetime | None:
    """Parse a StreamSDK alert timestamp using a named timezone."""
    if not isinstance(value, dict) or not timezone:
        return None

    try:
        parts = [
            value.get(part, 0)
            for part in ("year", "month", "day", "hour", "minute", "second")
        ]
        if any(
            isinstance(part, bool)
            or not isinstance(part, int | str)
            or (isinstance(part, str) and not part.isdecimal())
            for part in parts
        ):
            return None
        return datetime(
            *(int(part) for part in parts),
            tzinfo=ZoneInfo(timezone),
        )
    except KeyError, TypeError, ValueError, OverflowError, ZoneInfoNotFoundError:
        return None


def _parse_alert_rows(
    rows: list[dict[str, Any]] | None,
) -> tuple[CitationAlerts, dict[str, CitationNumberSetting]]:
    """Parse the settings:/alerts container rows."""
    if rows is None:
        return CitationAlerts.unavailable(), {}

    alerts = CitationAlerts.unavailable()
    number_settings: dict[str, CitationNumberSetting] = {}
    for row in rows:
        path = row.get("path")
        if not isinstance(path, str):
            continue
        if path == PATH_ALERTS:
            alerts = _parse_alerts(decode_typed_value(row.get("value")))
        elif path in {PATH_ALERTS_MINIMUM_VOLUME, PATH_ALERTS_SNOOZE_TIME}:
            setting = _parse_number_setting(row)
            if setting is not None:
                number_settings[setting.path] = setting

    return alerts, number_settings


class CitationApiClient:
    """Async client for a Citation speaker's local HTTP API."""

    def __init__(
        self,
        host: str,
        session: ClientSession,
        port: int = DEFAULT_PORT,
    ) -> None:
        """Initialize the API client."""
        self.host = host
        self.port = port
        self._session = session
        self._url_host = (
            f"[{host}]" if ":" in host and not host.startswith("[") else host
        )
        self._base_url = f"http://{self._url_host}:{port}"
        self._timeout = ClientTimeout(total=DEFAULT_TIMEOUT)
        self._unsupported_paths: set[str] = set()
        self._setting_metadata: dict[str, dict[str, Any]] = {}
        self._setting_write_locks: dict[str, asyncio.Lock] = {}
        self._device_time: datetime | None = None
        self._device_time_monotonic: float | None = None
        self._alert_metadata: dict[str, dict[str, Any]] = {}
        self._alerts_metadata_loaded = False
        self._cast_state: tuple[CitationNightMode | None, CitationMultizoneState] = (
            None,
            CitationMultizoneState(available=False, memberships=()),
        )

    @property
    def device_time(self) -> datetime | None:
        """Extrapolate the observed HTTP clock without extra speaker polling.

        Native alert deadlines use the speaker clock, which can differ from HA.
        Existing API responses keep this UTC clock estimate fresh. It is not a
        proof that the device is synchronized to an external time provider.
        """
        if self._device_time is None or self._device_time_monotonic is None:
            return None
        return self._device_time + timedelta(
            seconds=monotonic() - self._device_time_monotonic
        )

    @property
    def clock_offset_seconds(self) -> float | None:
        """Return host-minus-speaker seconds for translating native deadlines."""
        clock = self.device_time
        return None if clock is None else (datetime.now(UTC) - clock).total_seconds()

    @property
    def clock_sample_age_seconds(self) -> float | None:
        """Return the age of the last real NSDK Date observation."""
        if self._device_time_monotonic is None:
            return None
        return max(0.0, monotonic() - self._device_time_monotonic)

    def _capture_device_time(self, header: Any) -> None:
        """Accept only a valid timezone-aware HTTP Date header."""
        if not isinstance(header, str):
            return
        try:
            timestamp = parsedate_to_datetime(header)
        except TypeError, ValueError, OverflowError:
            return
        if timestamp.tzinfo is not None:
            self._device_time = timestamp.astimezone(UTC)
            self._device_time_monotonic = monotonic()

    @property
    def configuration_url(self) -> str:
        """Return the device web interface URL."""
        return self.main_page_url

    @property
    def main_page_url(self) -> str:
        """Return the StreamSDK main page URL."""
        return f"{self._base_url}/main.fcgi"

    @property
    def webclient_url(self) -> str:
        """Return the packaged webclient URL."""
        return f"{self._base_url}/webclientAmp/"

    def clone_for_host(self, host: str) -> CitationApiClient:
        """Return a client for another speaker using the same session and port."""
        return CitationApiClient(host, self._session, self.port)

    async def _request_url(
        self,
        url: str,
        params: dict[str, str],
        *,
        verify_ssl: bool = True,
        timeout: ClientTimeout | None = None,
    ) -> Any:
        try:
            async with self._session.get(
                url,
                params=params,
                timeout=timeout or self._timeout,
                ssl=None if verify_ssl else False,
            ) as response:
                if url.startswith(f"{self._base_url}/api/"):
                    self._capture_device_time(response.headers.get("Date"))
                # Check status before decoding: firmware may send an HTML error page.
                if response.status >= 400:
                    # StreamSDK uses HTTP errors for missing optional nodes too.
                    try:
                        payload = await response.json(content_type=None)
                    except ValueError as err:
                        raise CitationInvalidResponseError(
                            f"Citation device returned HTTP {response.status}"
                        ) from err
                else:
                    try:
                        payload = await response.json(content_type=None)
                    except ValueError as err:
                        raise CitationInvalidResponseError(
                            "Citation device returned invalid JSON"
                        ) from err
        except (TimeoutError, ClientError) as err:
            raise CitationConnectionError(
                f"Unable to communicate with Citation device at {self.host}"
            ) from err

        if isinstance(payload, dict) and "error" in payload:
            error = payload["error"]
            if (
                isinstance(error, dict)
                and error.get("name") == "CMAbstractWorker::invalidPath"
            ):
                raise CitationNodeNotFoundError(
                    str(error.get("message", "Unknown path"))
                )
            raise CitationInvalidResponseError(str(error))

        if response.status >= 400:
            raise CitationInvalidResponseError(
                f"Citation device returned HTTP {response.status}"
            )

        return payload

    async def _request(self, endpoint: str, params: dict[str, str]) -> Any:
        return await self._request_url(f"{self._base_url}{endpoint}", params)

    async def async_get_value(self, path: str) -> Any:
        """Read and decode the value role of a StreamSDK node."""
        payload = await self._request(
            "/api/getData",
            {"path": path, "roles": "value"},
        )
        if not isinstance(payload, list) or len(payload) != 1:
            raise CitationInvalidResponseError(f"Unexpected value response for {path}")
        return decode_typed_value(payload[0])

    async def async_get_optional_value(self, path: str) -> Any:
        """Read a value that may not exist on every Citation model."""
        if path in self._unsupported_paths:
            return None
        try:
            return await self.async_get_value(path)
        except CitationNodeNotFoundError:
            self._unsupported_paths.add(path)
            return None

    async def async_get_node(self, path: str) -> dict[str, Any]:
        """Read all metadata for a StreamSDK node."""
        payload = await self._request(
            "/api/getData",
            {"path": path, "roles": "@all"},
        )
        if not isinstance(payload, dict):
            raise CitationInvalidResponseError(f"Unexpected node response for {path}")
        return payload

    async def async_get_rows(
        self, path: str, *, roles: str = "@all"
    ) -> list[dict[str, Any]]:
        """Read child nodes from a StreamSDK container."""
        return list((await self.async_get_rows_result(path, roles=roles)).rows)

    async def async_get_rows_result(
        self, path: str, *, roles: str = "@all"
    ) -> CitationRows:
        """Follow bounded StreamSDK redirects and preserve the resolved handle."""
        visited: set[str] = set()
        for _ in range(8):
            if path in visited:
                raise CitationInvalidResponseError("StreamSDK rows redirect loop")
            visited.add(path)
            payload = await self._request(
                "/api/getRows",
                {"path": path, "roles": roles, "from": "0", "to": "500"},
            )
            if not isinstance(payload, dict):
                raise CitationInvalidResponseError(
                    f"Unexpected rows response for {path}"
                )
            redirect = payload.get("rowsRedirect")
            if redirect is not None:
                if not isinstance(redirect, str) or not redirect:
                    raise CitationInvalidResponseError(
                        "Invalid StreamSDK rows redirect"
                    )
                path = redirect
                continue
            rows = payload.get("rows")
            if not isinstance(rows, list):
                raise CitationInvalidResponseError(
                    f"Unexpected rows response for {path}"
                )
            decoded_rows = []
            role_names = [role.strip() for role in roles.split(",")]
            for row in rows:
                if isinstance(row, dict):
                    decoded_rows.append(row)
                elif (
                    roles != "@all"
                    and isinstance(row, list)
                    and len(row) == len(role_names)
                ):
                    decoded_rows.append(dict(zip(role_names, row, strict=True)))
                else:
                    raise CitationInvalidResponseError(
                        f"Unexpected row response for {path}"
                    )
            return CitationRows(path=path, rows=tuple(decoded_rows))
        raise CitationInvalidResponseError("Too many StreamSDK rows redirects")

    async def async_get_optional_rows(self, path: str) -> list[dict[str, Any]] | None:
        """Read rows that may not exist on every Citation model."""
        if path in self._unsupported_paths:
            return None
        try:
            return await self.async_get_rows(path)
        except CitationNodeNotFoundError:
            self._unsupported_paths.add(path)
            return None

    async def async_set_value(self, path: str, value: Any) -> None:
        """Write the value role of a StreamSDK node."""
        payload = await self._request(
            "/api/setData",
            {
                "path": path,
                "role": "value",
                "value": json.dumps(encode_typed_value(value), separators=(",", ":")),
            },
        )
        if payload is True:
            return

        if isinstance(payload, dict) and "value" in payload:
            applied_value = decode_typed_value(payload["value"])
            if applied_value == value:
                return

        raise CitationInvalidResponseError(f"Write to {path} was not acknowledged")

    async def async_set_verified_value(self, path: str, value: Any) -> None:
        """Serialize physical setting writes and independently confirm persistence."""
        from .verification import async_verify_setting_write

        lock = self._setting_write_locks.setdefault(path, asyncio.Lock())
        async with lock:
            await async_verify_setting_write(self, path, value)

    async def async_activate(
        self, path: str, value: dict[str, Any] | None = None
    ) -> bool | dict[str, Any] | None:
        """Activate a StreamSDK action node."""
        payload = await self._request(
            "/api/setData",
            {
                "path": path,
                "role": "activate",
                "value": json.dumps(value or {}, separators=(",", ":")),
            },
        )
        if payload is True or payload is None:
            return payload
        if (
            isinstance(payload, dict)
            and payload.get("xclass") == "NsdkActionReply"
            and (
                "result" in payload
                or (
                    isinstance(payload.get("events"), list)
                    and all(isinstance(event, dict) for event in payload["events"])
                )
            )
        ):
            # Preserve the reply; callers must inspect it and verify persistence.
            return payload
        raise CitationInvalidResponseError(f"Action {path} was not acknowledged")

    async def async_get_device(self) -> CitationDevice:
        """Read stable device identity information."""
        name, model, serial, mac, version, timezone = await asyncio.gather(
            self.async_get_value(PATH_DEVICE_NAME),
            self.async_get_value(PATH_MODEL_NAME),
            self.async_get_value(PATH_SERIAL_NUMBER),
            self.async_get_value(PATH_PRIMARY_MAC),
            self.async_get_value(PATH_SOFTWARE_VERSION),
            self.async_get_optional_value(PATH_TIMEZONE),
        )

        if not isinstance(model, str) or not re.match(
            r"^(?:(?:HK|Harman Kardon)[ -]+)?Citation(?:[ -]|$)", model, re.IGNORECASE
        ):
            raise CitationInvalidResponseError(
                f"Device at {self.host} is not a Harman Kardon Citation"
            )
        if any(
            not isinstance(value, str) or not value.strip()
            for value in (name, serial, mac, version)
        ) or not re.fullmatch(r"(?:[0-9a-fA-F]{2}[:-]){5}[0-9a-fA-F]{2}", mac):
            raise CitationInvalidResponseError("Incomplete Citation device identity")

        return CitationDevice(
            name=name,
            model=model,
            serial_number=serial,
            mac_address=mac,
            software_version=version,
            timezone=timezone if isinstance(timezone, str) and timezone else None,
        )

    async def async_get_sources(self) -> dict[str, str]:
        """Return selectable local sources keyed by display name."""
        sources: dict[str, str] = {}
        try:
            rows = await self.async_get_rows(PATH_CONNECTED_SOURCES)
        except CitationNodeNotFoundError:
            rows = []

        for row in rows:
            raw_source = str(row.get("path", "")).rsplit("/", 1)[-1]
            connected = decode_typed_value(row.get("value"))
            supported_by_default = decode_typed_value(row.get("defaultValue"))
            source_key = raw_source.casefold()
            if (
                connected is True or supported_by_default is True
            ) and source_key in SOURCE_NAMES:
                sources[SOURCE_NAMES[source_key]] = raw_source

        try:
            await self.async_get_node(PATH_BLUETOOTH_STATE)
        except CitationNodeNotFoundError:
            pass
        else:
            sources[SOURCE_NAMES["bluetooth"]] = "bluetooth"

        try:
            await self.async_get_node(PATH_LOCAL_SOURCE)
        except CitationNodeNotFoundError:
            return {}

        return dict(sorted(sources.items()))

    async def async_get_cast_state(
        self,
    ) -> tuple[CitationNightMode | None, CitationMultizoneState]:
        """Read night-mode and multizone state from the Cast setup API."""
        payload = await self._request_url(
            f"https://{self._url_host}:{CAST_PORT}{CAST_SETUP_ENDPOINT}",
            {"params": "night_mode_params,multizone", "options": "detail"},
            verify_ssl=False,
        )
        if not isinstance(payload, dict):
            return None, CitationMultizoneState(available=False, memberships=())
        return (
            parse_night_mode(payload.get("night_mode_params")),
            parse_multizone(payload.get("multizone"), self.host),
        )

    async def async_get_snapshot(
        self, *, refresh_cast: bool = False
    ) -> CitationSnapshot:
        """Read current playback and device control state."""
        if refresh_cast:
            await self.async_refresh_cast_state()
        (
            volume,
            muted,
            player,
            dab_alarm,
            bluetooth,
            alert_rows,
            device_settings,
        ) = await asyncio.gather(
            self.async_get_value(PATH_VOLUME),
            self.async_get_value(PATH_MUTE),
            self.async_get_value(PATH_PLAYER_DATA),
            self._async_get_optional_snapshot_value(PATH_DAB_ALARM),
            self._async_get_optional_snapshot_value(PATH_BLUETOOTH_STATE),
            self._async_get_alert_rows(),
            self._async_get_control_settings(),
        )

        if not isinstance(player, dict):
            raise CitationInvalidResponseError("Player state is not an object")
        numeric_volume = _parse_float(volume)
        if (
            not isinstance(volume, int | float)
            or numeric_volume is None
            or not 0 <= numeric_volume <= 100
            or not isinstance(muted, bool)
        ):
            raise CitationInvalidResponseError("Invalid volume or mute state")

        alerts, number_settings = _parse_alert_rows(alert_rows)
        settings = {PATH_DAB_ALARM: dab_alarm} if isinstance(dab_alarm, bool) else {}
        extra_settings, extra_numbers = device_settings
        settings.update(extra_settings)
        number_settings.update(extra_numbers)
        settings.update(
            {path: setting.value for path, setting in number_settings.items()}
        )

        night_mode, multizone = self._cast_state
        return CitationSnapshot(
            volume=int(numeric_volume),
            muted=muted,
            player=player,
            settings=settings,
            bluetooth=bluetooth if isinstance(bluetooth, dict) else None,
            alerts=alerts,
            number_settings=number_settings,
            next_alarm=alerts.next_alarm,
            night_mode=night_mode,
            multizone=multizone,
        )

    async def _async_get_setting_row(self, path: str) -> dict[str, Any] | None:
        """Discover a node once, then poll its value without repeating metadata."""
        if path in self._unsupported_paths:
            return None
        try:
            if path not in self._setting_metadata:
                row = await self.async_get_node(path)
                return {**row, "path": path}
            value = await self.async_get_value(path)
            return {**self._setting_metadata[path], "path": path, "value": value}
        except CitationNodeNotFoundError:
            self._unsupported_paths.add(path)
            return None
        except CitationApiError:
            # A transient failure does not prove a capability is unsupported.
            return None

    async def _async_get_control_settings(
        self,
    ) -> tuple[dict[str, Any], dict[str, CitationNumberSetting]]:
        """Read model-specific controls without any Cast setup requests."""
        paths = (
            PATH_DISPLAY_BRIGHTNESS,
            PATH_MAX_VOLUME,
            PATH_MAX_BOOT_VOLUME,
            PATH_TIME_FORMAT_24,
            PATH_MICROPHONE_MUTE,
        )
        rows = await asyncio.gather(
            *(self._async_get_setting_row(path) for path in paths)
        )
        settings: dict[str, Any] = {}
        numbers: dict[str, CitationNumberSetting] = {}
        for row in rows:
            if row is None:
                continue
            path = row["path"]
            value = decode_typed_value(row.get("value"))
            if path == PATH_MICROPHONE_MUTE and isinstance(value, bool):
                # The reported flag is observable; no microphone writes are exposed.
                settings[path] = value
                self._cache_setting_metadata(row)
                continue
            if row.get("modifiable") is not True:
                continue
            if path == PATH_TIME_FORMAT_24:
                if isinstance(value, bool):
                    settings[path] = value
                    self._cache_setting_metadata(row)
                continue
            if path == PATH_MAX_BOOT_VOLUME and "edit" not in row:
                # This named percentage cap has no edit limits on Oasis firmware.
                # Keep it within the media-volume protocol's 0..100 integer scale.
                if type(value) is not int:
                    continue
                row = {**row, "edit": {"min": 0, "max": 100, "step": 1}}
            setting = _parse_number_setting(row)
            if setting is not None:
                numbers[path] = setting
                settings[path] = setting.value
                self._cache_setting_metadata(row)
        return settings, numbers

    def _cache_setting_metadata(self, row: dict[str, Any]) -> None:
        """Cache only a successfully parsed capability, never a partial reply."""
        self._setting_metadata[row["path"]] = {
            key: value for key, value in row.items() if key != "value"
        }

    async def _async_get_optional_snapshot_value(self, path: str) -> Any:
        """Keep optional failures local without caching transient errors."""
        try:
            return await self.async_get_optional_value(path)
        except CitationApiError:
            return None

    async def _async_get_alert_rows(self) -> list[dict[str, Any]] | None:
        """Cache stable numeric metadata and request only current values afterward."""
        if PATH_ALERTS_CONTAINER in self._unsupported_paths:
            return None
        try:
            rows = await self.async_get_rows(
                PATH_ALERTS_CONTAINER,
                roles="path,value" if self._alerts_metadata_loaded else "@all",
            )
        except CitationNodeNotFoundError:
            self._unsupported_paths.add(PATH_ALERTS_CONTAINER)
            return None
        except CitationApiError:
            return None
        if not self._alerts_metadata_loaded:
            for row in rows:
                if _parse_number_setting(row) is not None:
                    self._alert_metadata[row["path"]] = {
                        key: value for key, value in row.items() if key != "value"
                    }
            # Retry discovery when a malformed/partial initial response had no limits.
            self._alerts_metadata_loaded = bool(self._alert_metadata)
        return [
            {**self._alert_metadata.get(row.get("path"), {}), **row}
            for row in rows
            if isinstance(row.get("path"), str)
        ]

    async def async_refresh_cast_state(
        self,
    ) -> tuple[CitationNightMode | None, CitationMultizoneState]:
        """Explicitly refresh cached Cast state, keeping setup failures local."""
        try:
            self._cast_state = await self.async_get_cast_state()
        except CitationApiError:
            self._cast_state = (
                None,
                CitationMultizoneState(available=False, memberships=()),
            )
        return self._cast_state

    async def async_event_subscribe(self, paths: list[str]) -> str:
        """Create a queue subscribing to StreamSDK values."""
        payload = await self._request(
            "/api/event/modifyQueue",
            {
                "queueId": "",
                "subscribe": json.dumps(
                    [{"path": path, "type": "itemWithValue"} for path in paths],
                    separators=(",", ":"),
                ),
                "unsubscribe": "[]",
            },
        )
        if not isinstance(payload, str) or not payload:
            raise CitationInvalidResponseError("Invalid StreamSDK event queue ID")
        return payload

    async def async_event_poll(
        self, queue_id: str, timeout: int = 30
    ) -> list[dict[str, Any]]:
        """Long-poll a queue; firmware's timeout parameter is in seconds."""
        if type(timeout) is not int or not 1 <= timeout <= 60:
            raise ValueError("Event poll timeout must be 1–60 seconds")
        payload = await self._request_url(
            f"{self._base_url}/api/event/pollQueue",
            {"queueId": queue_id, "timeout": str(timeout)},
            timeout=ClientTimeout(total=timeout + DEFAULT_TIMEOUT),
        )
        if not isinstance(payload, list) or any(
            not isinstance(event, dict) for event in payload
        ):
            raise CitationInvalidResponseError("Invalid StreamSDK event payload")
        return payload

    async def async_event_unsubscribe(self, queue_id: str, paths: list[str]) -> None:
        """Remove subscriptions from a queue on shutdown."""
        payload = await self._request(
            "/api/event/modifyQueue",
            {
                "queueId": queue_id,
                "subscribe": "[]",
                "unsubscribe": json.dumps(
                    [{"path": path, "type": "itemWithValue"} for path in paths],
                    separators=(",", ":"),
                ),
            },
        )
        if payload != queue_id:
            raise CitationInvalidResponseError("Event unsubscribe was not acknowledged")

    async def async_player_control(self, control: str) -> None:
        """Send a playback control command."""
        await self.async_activate(PATH_PLAYER_CONTROL, {"control": control})

    async def async_next_source(self) -> None:
        """Cycle to the next local Citation audio source."""
        await self.async_activate(PATH_NEXT_SOURCE)
