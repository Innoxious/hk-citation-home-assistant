"""Verified control writes and cached, model-dependent capability discovery."""

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from custom_components.harman_kardon_citation.api import (
    CitationApiClient,
    CitationConnectionError,
    CitationInvalidResponseError,
    CitationNodeNotFoundError,
)
from custom_components.harman_kardon_citation.const import (
    PATH_DISPLAY_BRIGHTNESS,
    PATH_MAX_BOOT_VOLUME,
    PATH_MAX_VOLUME,
    PATH_MICROPHONE_MUTE,
    PATH_TIME_FORMAT_24,
)


def _node(path, value, **updates):
    return {
        "path": path,
        "type": "value",
        "modifiable": True,
        "value": value,
        **updates,
    }


@pytest.fixture
def client():
    return CitationApiClient("192.0.2.1", MagicMock(spec=ClientSession))


@pytest.fixture
def nodes():
    return {
        PATH_DISPLAY_BRIGHTNESS: _node(
            PATH_DISPLAY_BRIGHTNESS, 5, edit={"min": "1", "max": "10"}
        ),
        PATH_MAX_VOLUME: _node(
            PATH_MAX_VOLUME, 100, edit={"min": "10", "max": "100", "step": "5"}
        ),
        PATH_MAX_BOOT_VOLUME: _node(PATH_MAX_BOOT_VOLUME, 100),
        PATH_TIME_FORMAT_24: _node(PATH_TIME_FORMAT_24, True),
        PATH_MICROPHONE_MUTE: _node(PATH_MICROPHONE_MUTE, False, modifiable=False),
    }


async def test_controls_discover_metadata_once_then_read_only_values(client, nodes):
    client.async_get_node = AsyncMock(side_effect=lambda path: nodes[path])
    client.async_get_value = AsyncMock(side_effect=lambda path: nodes[path]["value"])
    first_settings, first_numbers = await client._async_get_control_settings()
    assert first_settings[PATH_TIME_FORMAT_24] is True
    assert first_settings[PATH_MICROPHONE_MUTE] is False
    assert first_numbers[PATH_DISPLAY_BRIGHTNESS].native_min_value == 1
    assert first_numbers[PATH_DISPLAY_BRIGHTNESS].native_max_value == 10
    assert first_numbers[PATH_MAX_VOLUME].native_step == 5
    assert first_numbers[PATH_MAX_BOOT_VOLUME].native_min_value == 0
    assert first_numbers[PATH_MAX_BOOT_VOLUME].native_max_value == 100
    assert first_numbers[PATH_MAX_BOOT_VOLUME].native_step == 1
    assert client.async_get_node.await_count == 5
    assert client.async_get_value.await_count == 0
    nodes[PATH_DISPLAY_BRIGHTNESS]["value"] = 6
    settings, numbers = await client._async_get_control_settings()
    assert numbers[PATH_DISPLAY_BRIGHTNESS].value == 6
    assert settings[PATH_DISPLAY_BRIGHTNESS] == 6
    assert client.async_get_node.await_count == 5
    assert client.async_get_value.await_count == 5


async def test_partial_metadata_is_not_cached_and_recovers(client, nodes):
    supported = nodes[PATH_DISPLAY_BRIGHTNESS]
    nodes[PATH_DISPLAY_BRIGHTNESS] = _node(PATH_DISPLAY_BRIGHTNESS, 5)
    client.async_get_node = AsyncMock(side_effect=lambda path: nodes[path])
    client.async_get_value = AsyncMock(side_effect=lambda path: nodes[path]["value"])
    _, numbers = await client._async_get_control_settings()
    assert PATH_DISPLAY_BRIGHTNESS not in numbers
    assert PATH_DISPLAY_BRIGHTNESS not in client._setting_metadata
    nodes[PATH_DISPLAY_BRIGHTNESS] = supported
    _, numbers = await client._async_get_control_settings()
    assert PATH_DISPLAY_BRIGHTNESS in numbers
    assert client.async_get_node.await_count == 6


async def test_optional_control_transient_failure_does_not_hide_other_features(
    client, nodes
):
    client.async_get_node = AsyncMock(side_effect=lambda path: nodes[path])
    await client._async_get_control_settings()

    async def read(path):
        if path == PATH_DISPLAY_BRIGHTNESS:
            raise CitationConnectionError("temporary failure")
        return nodes[path]["value"]

    client.async_get_value = AsyncMock(side_effect=read)
    settings, numbers = await client._async_get_control_settings()
    assert PATH_DISPLAY_BRIGHTNESS not in numbers
    assert PATH_DISPLAY_BRIGHTNESS not in settings
    assert settings[PATH_TIME_FORMAT_24] is True
    assert PATH_DISPLAY_BRIGHTNESS not in client._unsupported_paths
    client.async_get_value = AsyncMock(side_effect=lambda path: nodes[path]["value"])
    _, numbers = await client._async_get_control_settings()
    assert numbers[PATH_DISPLAY_BRIGHTNESS].value == 5


async def test_missing_controls_are_not_repeatedly_probed(client):
    client.async_get_node = AsyncMock(
        side_effect=CitationNodeNotFoundError("unsupported")
    )
    assert await client._async_get_control_settings() == ({}, {})
    assert await client._async_get_control_settings() == ({}, {})
    assert client.async_get_node.await_count == 5


@pytest.mark.parametrize(
    "path,value",
    [
        (PATH_TIME_FORMAT_24, 1),
        (PATH_MICROPHONE_MUTE, "false"),
        (PATH_DISPLAY_BRIGHTNESS, float("nan")),
        (PATH_MAX_BOOT_VOLUME, True),
        (PATH_MAX_BOOT_VOLUME, 101),
        (PATH_MAX_BOOT_VOLUME, -1),
    ],
)
async def test_malformed_control_values_remain_unavailable(client, nodes, path, value):
    nodes[path]["value"] = value
    client.async_get_node = AsyncMock(side_effect=lambda item: nodes[item])
    settings, numbers = await client._async_get_control_settings()
    assert path not in settings
    assert path not in numbers
    assert path not in client._setting_metadata


async def test_readonly_numeric_node_is_not_exposed_as_control(client, nodes):
    nodes[PATH_DISPLAY_BRIGHTNESS]["modifiable"] = False
    client.async_get_node = AsyncMock(side_effect=lambda path: nodes[path])
    settings, numbers = await client._async_get_control_settings()
    assert PATH_DISPLAY_BRIGHTNESS not in numbers
    assert PATH_DISPLAY_BRIGHTNESS not in settings


async def test_verified_write_independently_polls_immediately_and_after_delay(client):
    operations = []

    async def write(path, value):
        operations.append(("write", path, value))

    async def read(path):
        operations.append(("read", path))
        return 6

    client.async_set_value = AsyncMock(side_effect=write)
    client.async_get_value = AsyncMock(side_effect=read)
    with patch(
        "custom_components.harman_kardon_citation.verification.asyncio.sleep",
        AsyncMock(),
    ) as delay:
        await client.async_set_verified_value(PATH_DISPLAY_BRIGHTNESS, 6)
    assert operations == [
        ("write", PATH_DISPLAY_BRIGHTNESS, 6),
        ("read", PATH_DISPLAY_BRIGHTNESS),
        ("read", PATH_DISPLAY_BRIGHTNESS),
    ]
    delay.assert_awaited_once_with(0.5)


async def test_ambiguous_write_reconciles_without_replaying(client):
    client.async_set_value = AsyncMock(side_effect=CitationConnectionError("ack lost"))
    client.async_get_value = AsyncMock(return_value=True)
    with patch(
        "custom_components.harman_kardon_citation.verification.asyncio.sleep",
        AsyncMock(),
    ):
        await client.async_set_verified_value(PATH_TIME_FORMAT_24, True)
    client.async_set_value.assert_awaited_once_with(PATH_TIME_FORMAT_24, True)
    assert client.async_get_value.await_count == 2


@pytest.mark.parametrize("readbacks", [(5, 6), (6, 5), (5, 5), (True, 1)])
async def test_unpersisted_or_wrong_type_readbacks_raise(client, readbacks):
    client.async_set_value = AsyncMock()
    client.async_get_value = AsyncMock(side_effect=readbacks)
    with patch(
        "custom_components.harman_kardon_citation.verification.asyncio.sleep",
        AsyncMock(),
    ):
        with pytest.raises(CitationInvalidResponseError, match="did not persist"):
            await client.async_set_verified_value(
                PATH_DISPLAY_BRIGHTNESS, 6 if readbacks != (True, 1) else 1
            )
    client.async_set_value.assert_awaited_once()
    assert client.async_get_value.await_count == 2


async def test_failed_independent_read_never_claims_persistence_or_replays(client):
    client.async_set_value = AsyncMock()
    client.async_get_value = AsyncMock(side_effect=CitationConnectionError("offline"))
    with pytest.raises(
        CitationInvalidResponseError, match="Could not independently verify"
    ):
        await client.async_set_verified_value(PATH_DISPLAY_BRIGHTNESS, 6)
    client.async_set_value.assert_awaited_once()


async def test_same_path_setting_transactions_are_serialized(client):
    operations = []
    first_written = asyncio.Event()
    allow_read = asyncio.Event()
    current = 0

    async def write(path, value):
        nonlocal current
        current = value
        operations.append(("write", value))
        if value == 1:
            first_written.set()

    async def read(path):
        await allow_read.wait()
        operations.append(("read", current))
        return current

    client.async_set_value = AsyncMock(side_effect=write)
    client.async_get_value = AsyncMock(side_effect=read)
    with patch(
        "custom_components.harman_kardon_citation.verification.asyncio.sleep",
        AsyncMock(),
    ):
        first = asyncio.create_task(
            client.async_set_verified_value(PATH_DISPLAY_BRIGHTNESS, 1)
        )
        await first_written.wait()
        second = asyncio.create_task(
            client.async_set_verified_value(PATH_DISPLAY_BRIGHTNESS, 2)
        )
        assert client.async_set_value.await_count == 1
        allow_read.set()
        await asyncio.gather(first, second)
    assert operations == [
        ("write", 1),
        ("read", 1),
        ("read", 1),
        ("write", 2),
        ("read", 2),
        ("read", 2),
    ]


async def test_real_http_response_caches_device_clock_without_extra_request(
    socket_enabled,
):
    calls = []

    async def handler(request):
        calls.append(request.query["path"])
        return web.json_response(
            [{"type": "i32_", "i32_": 5}],
            headers={
                "Date": "Mon, 05 Oct 2026 01:02:03 GMT",
            },
        )

    app = web.Application()
    app.router.add_get("/api/getData", handler)
    with patch(
        "custom_components.harman_kardon_citation.api.monotonic",
        side_effect=[10, 10, 12],
    ):
        async with TestServer(app) as server, ClientSession() as session:
            client = CitationApiClient(server.host, session, server.port)
            assert client.device_time is None
            assert await client.async_get_value(PATH_DISPLAY_BRIGHTNESS) == 5
            assert client.device_time == datetime(2026, 10, 5, 1, 2, 3, tzinfo=UTC)
            assert client.device_time == datetime(2026, 10, 5, 1, 2, 5, tzinfo=UTC)
    assert calls == [PATH_DISPLAY_BRIGHTNESS]


def test_invalid_device_date_does_not_replace_known_clock(client):
    with patch(
        "custom_components.harman_kardon_citation.api.monotonic", return_value=10
    ):
        client._capture_device_time("Mon, 05 Oct 2026 01:02:03 GMT")
        known = client.device_time
        for header in (None, 123, "invalid", "Mon, 05 Oct 2026 01:02:03"):
            client._capture_device_time(header)
            assert client.device_time == known


def test_clock_offset_is_host_minus_speaker_without_new_requests(client):
    with (
        patch(
            "custom_components.harman_kardon_citation.api.monotonic", return_value=10
        ),
        patch("custom_components.harman_kardon_citation.api.datetime") as host_time,
    ):
        assert client.clock_offset_seconds is None
        client._capture_device_time("Mon, 05 Oct 2026 01:02:03 GMT")
        host_time.now.return_value = datetime(2026, 10, 5, 1, 3, 18, tzinfo=UTC)
        assert client.clock_offset_seconds == 75


def test_clock_observation_age_does_not_refresh_without_a_new_header(client):
    with patch(
        "custom_components.harman_kardon_citation.api.monotonic", return_value=10
    ) as timer:
        assert client.clock_sample_age_seconds is None
        client._capture_device_time("Mon, 05 Oct 2026 01:02:03 GMT")
        assert client.clock_sample_age_seconds == 0
        timer.return_value = 190
        client._capture_device_time("invalid")
        assert client.clock_sample_age_seconds == 180


async def test_cast_response_date_cannot_replace_direct_speaker_clock(client):
    response = MagicMock()
    response.status = 200
    response.headers = {"Date": "Mon, 05 Oct 2026 01:03:18 GMT"}
    response.json = AsyncMock(return_value={})
    response.__aenter__ = AsyncMock(return_value=response)
    client._session.get.return_value = response
    with patch(
        "custom_components.harman_kardon_citation.api.monotonic", return_value=10
    ):
        client._capture_device_time("Mon, 05 Oct 2026 01:02:03 GMT")
        await client._request_url("https://192.0.2.1:8443/setup/eureka_info", {})
        assert client.device_time == datetime(2026, 10, 5, 1, 2, 3, tzinfo=UTC)
