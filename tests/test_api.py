"""Boundary and protocol tests using synthetic, non-private speaker data."""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from custom_components.harman_kardon_citation.api import (
    CitationApiClient,
    CitationConnectionError,
    CitationGroupRole,
    CitationInvalidResponseError,
    CitationNodeNotFoundError,
    _parse_alerts,
    _parse_number_setting,
    parse_alert_time,
    parse_multizone,
    parse_night_mode,
)
from custom_components.harman_kardon_citation.const import (
    PATH_ALERTS,
    PATH_ALERTS_MINIMUM_VOLUME,
    PATH_BLUETOOTH_STATE,
    PATH_DAB_ALARM,
    PATH_DEVICE_NAME,
    PATH_MODEL_NAME,
    PATH_MUTE,
    PATH_PLAYER_DATA,
    PATH_PRIMARY_MAC,
    PATH_SERIAL_NUMBER,
    PATH_SOFTWARE_VERSION,
    PATH_TIMEZONE,
    PATH_VOLUME,
)


def number_row(**updates):
    """Return a supported numeric setting with synthetic metadata."""
    return {
        "path": PATH_ALERTS_MINIMUM_VOLUME,
        "value": {"type": "i32_", "i32_": 20},
        "edit": {"min": 0, "max": 100, "step": 5},
        **updates,
    }


def alert_row(alarms=None):
    return {
        "path": PATH_ALERTS,
        "value": {
            "type": "alertsList",
            "alertsList": {
                "alarms": alarms or [],
                "timers": [],
            },
        },
    }


@pytest.mark.parametrize(
    "value",
    [
        None,
        {},
        {"alarms": []},
        {"alarms": [], "timers": None},
        {"alarms": [True], "timers": []},
    ],
)
def test_malformed_alerts_unavailable(value):
    assert not _parse_alerts(value).available


def test_alert_selection_matches_enabled_count_and_validates_dates():
    alarms = [
        {
            "id": "disabled",
            "state": "active",
            "enabled": False,
            "nextFireTime": {"year": 2026, "month": 10, "day": 5},
        },
        {
            "id": "bad-date",
            "state": "Active",
            "nextFireTime": {"year": "broken", "month": 10, "day": 6},
        },
        {
            "id": "next",
            "state": "Active",
            "nextFireTime": {"year": 2026, "month": 10, "day": 6, "hour": 7},
        },
        {
            "id": "later",
            "state": "active",
            "nextFireTime": {"year": 2026, "month": 10, "day": 7},
        },
    ]
    result = _parse_alerts({"alarms": alarms, "timers": []})
    assert result.available
    assert result.enabled_alarm_count == 3
    assert result.next_alarm["id"] == "next"
    assert _parse_alerts({"alarms": [], "timers": []}).status == "none"


@pytest.mark.parametrize("part", [False, float("nan"), float("inf"), 5.5, "nope"])
def test_invalid_dates_are_local_failures(part):
    assert parse_alert_time({"year": part, "month": 10, "day": 5}, "UTC") is None


def test_timezone_and_daylight_saving_offset():
    value = {"year": 2026, "month": 10, "day": 5, "hour": 7, "minute": 30}
    result = parse_alert_time(value, "Pacific/Auckland")
    assert result.isoformat() == "2026-10-05T07:30:00+13:00"
    assert parse_alert_time(value, "Unknown/Timezone") is None


@pytest.mark.parametrize(
    "value", [True, float("inf"), float("nan"), "broken", 1.1, -0.1]
)
def test_invalid_night_brightness_does_not_raise(value):
    assert parse_night_mode({"enabled": True, "led_brightness": value}) is None


def test_night_schedule_discards_invalid_days_and_hours():
    result = parse_night_mode(
        {
            "enabled": True,
            "volume": 0.5,
            "led_brightness": 0.5,
            "windows": [
                {
                    "start_hour": 22,
                    "length_hours": 8,
                    "days": [0, 1, True, "bad", 7, -1],
                }
            ],
        }
    )
    assert result.days == (0, 1)
    assert result.start_time == "22:00"
    assert result.end_time == "06:00"
    result = parse_night_mode(
        {"enabled": False, "windows": [{"start_hour": float("inf")}]}
    )
    assert result.start_time is None


@pytest.mark.parametrize(
    "updates",
    [
        {"value": True},
        {"value": float("inf")},
        {"value": float("nan")},
        {"value": -1},
        {"edit": {"min": True, "max": 100}},
        {"edit": {"min": 100, "max": 0}},
        {"edit": {"min": 0, "max": 0}},
        {"edit": {"min": 0, "max": 100, "step": 0}},
        {"edit": {"min": 0, "max": 100, "step": -1}},
        {"edit": {"min": 0, "max": 100, "step": True}},
        {"edit": {"min": 0, "max": 100, "step": float("nan")}},
        {"edit": {"min": 0, "max": "Infinity"}},
    ],
)
def test_invalid_numeric_metadata(updates):
    assert _parse_number_setting(number_row(**updates)) is None


def test_unknown_leader_is_unknown():
    result = parse_multizone(
        {
            "groups": [
                {
                    "name": "Example",
                    "uuid": "00000000-0000-0000-0000-000000000001",
                    "elected_leader": None,
                }
            ],
            "dynamic_groups": [],
        },
        "192.0.2.1",
    )
    assert result.available
    assert result.selected.role == CitationGroupRole.UNKNOWN


@pytest.fixture
def client():
    return CitationApiClient("192.0.2.1", MagicMock(spec=ClientSession))


async def test_rows_redirect_preserves_actual_editor_path(client):
    client._request = AsyncMock(
        side_effect=[
            {"rowsRedirect": "alerts:alarmView/123", "rows": []},
            {"rows": [{"path": "alerts:alarmView/123/title", "value": "Example"}]},
        ]
    )
    result = await client.async_get_rows_result("alerts:alarmView")
    assert result.path == "alerts:alarmView/123"
    assert len(result.rows) == 1


async def test_rows_redirect_loop_is_bounded(client):
    client._request = AsyncMock(
        return_value={"rowsRedirect": "alerts:alarmView", "rows": []}
    )
    with pytest.raises(CitationInvalidResponseError, match="loop"):
        await client.async_get_rows("alerts:alarmView")
    assert client._request.await_count == 1


async def test_explicit_roles_decode_position_arrays(client):
    client._request = AsyncMock(
        return_value={"rows": [["example:path", {"type": "i32_", "i32_": 20}]]}
    )
    rows = await client.async_get_rows("example:", roles="path,value")
    assert rows == [{"path": "example:path", "value": {"type": "i32_", "i32_": 20}}]


@pytest.mark.parametrize("payload", [False, {}, [], {"xclass": "NsdkActionReply"}])
async def test_action_invalid_acknowledgement(client, payload):
    client._request = AsyncMock(return_value=payload)
    with pytest.raises(CitationInvalidResponseError):
        await client.async_activate("example:action")


@pytest.mark.parametrize(
    "payload",
    [
        True,
        None,
        {"xclass": "NsdkActionReply", "result": {"path": "example"}},
        {
            "xclass": "NsdkActionReply",
            "events": [{"rowsType": "remove", "path": "alerts:alarmView/9"}],
        },
    ],
)
async def test_action_reply_preserved(client, payload):
    client._request = AsyncMock(return_value=payload)
    assert await client.async_activate("example:action") == payload


async def test_unsupported_optional_path_cached_but_transient_error_not_cached(client):
    client.async_get_value = AsyncMock(side_effect=CitationNodeNotFoundError())
    assert await client.async_get_optional_value("missing:path") is None
    assert await client.async_get_optional_value("missing:path") is None
    assert client.async_get_value.await_count == 1
    client.async_get_value = AsyncMock(side_effect=CitationConnectionError())
    with pytest.raises(CitationConnectionError):
        await client.async_get_optional_value("transient:path")
    with pytest.raises(CitationConnectionError):
        await client.async_get_optional_value("transient:path")
    assert client.async_get_value.await_count == 2


async def test_snapshot_never_polls_cast_by_default_and_optional_failure_recovers(
    client,
):
    client._async_get_control_settings = AsyncMock(return_value=({}, {}))
    values = {
        PATH_VOLUME: 35,
        PATH_MUTE: False,
        PATH_PLAYER_DATA: {},
        PATH_DAB_ALARM: True,
        PATH_BLUETOOTH_STATE: {},
    }
    client.async_get_value = AsyncMock(side_effect=lambda path: values[path])
    client.async_get_cast_state = AsyncMock(
        return_value=(
            None,
            parse_multizone({"groups": [], "dynamic_groups": []}, client.host),
        )
    )
    client.async_get_rows = AsyncMock(
        side_effect=[
            [alert_row(), number_row()],
            CitationConnectionError(),
            [alert_row(), {"path": PATH_ALERTS_MINIMUM_VOLUME, "value": 25}],
        ]
    )
    first = await client.async_get_snapshot()
    assert first.number_settings[PATH_ALERTS_MINIMUM_VOLUME].native_step == 5
    second = await client.async_get_snapshot()
    assert not second.alerts.available
    assert PATH_ALERTS_MINIMUM_VOLUME not in second.settings
    third = await client.async_get_snapshot()
    assert third.number_settings[PATH_ALERTS_MINIMUM_VOLUME].value == 25
    assert third.number_settings[PATH_ALERTS_MINIMUM_VOLUME].native_step == 5
    assert client.async_get_cast_state.await_count == 0
    await client.async_refresh_cast_state()
    assert client._cast_state[1].available
    assert client.async_get_cast_state.await_count == 1
    assert client.async_get_rows.call_args_list[1].kwargs["roles"] == "path,value"


@pytest.mark.parametrize(
    "key,value",
    [
        (PATH_SERIAL_NUMBER, None),
        (PATH_DEVICE_NAME, {}),
        (PATH_PRIMARY_MAC, "bad"),
        (PATH_MODEL_NAME, "Not a citation device"),
    ],
)
async def test_identity_not_coerced(client, key, value):
    values = {
        PATH_DEVICE_NAME: "Example",
        PATH_MODEL_NAME: "HK Citation Oasis",
        PATH_SERIAL_NUMBER: "test-serial",
        PATH_PRIMARY_MAC: "00:11:22:33:44:55",
        PATH_SOFTWARE_VERSION: "1.0",
        PATH_TIMEZONE: "UTC",
        key: value,
    }
    client.async_get_value = AsyncMock(side_effect=lambda path: values[path])
    with pytest.raises(CitationInvalidResponseError):
        await client.async_get_device()


async def test_event_protocol_and_http_timeout(client):
    client._request = AsyncMock(return_value="queue-example")
    queue = await client.async_event_subscribe([PATH_ALERTS])
    params = client._request.call_args.args[1]
    assert json.loads(params["subscribe"]) == [
        {"path": PATH_ALERTS, "type": "itemWithValue"}
    ]
    client._request_url = AsyncMock(return_value=[])
    assert await client.async_event_poll(queue, timeout=30) == []
    assert client._request_url.call_args.kwargs["timeout"].total > 30
    await client.async_event_unsubscribe(queue, [PATH_ALERTS])
    assert (
        json.loads(client._request.call_args.args[1]["unsubscribe"])[0]["type"]
        == "itemWithValue"
    )


@pytest.mark.parametrize(
    "status,text,error",
    [
        (503, "<html>temporary failure</html>", CitationInvalidResponseError),
        (200, "invalid json", CitationInvalidResponseError),
        (
            404,
            '{"error":{"name":"CMAbstractWorker::invalidPath"}}',
            CitationNodeNotFoundError,
        ),
    ],
)
async def test_real_aiohttp_response_classification(
    socket_enabled, status, text, error
):
    async def handler(request):
        return web.Response(status=status, text=text)

    app = web.Application()
    app.router.add_get("/api/getData", handler)
    async with TestServer(app) as server, ClientSession() as session:
        client = CitationApiClient(server.host, session, server.port)
        with pytest.raises(error):
            await client.async_get_value("example:path")


def test_ipv6_urls(client):
    ipv6 = client.clone_for_host("2001:db8::1")
    assert ipv6.main_page_url == "http://[2001:db8::1]:80/main.fcgi"
