"""Real HA coordinator lifecycle and local event listener regression tests."""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.harman_kardon_citation import async_setup_entry
from custom_components.harman_kardon_citation.api import (
    CitationApiClient,
    CitationApiError,
    CitationConnectionError,
    CitationDevice,
    CitationInvalidResponseError,
    CitationMultizoneState,
    CitationSnapshot,
)
from custom_components.harman_kardon_citation.button import (
    CitationRefreshMetadataButton,
)
from custom_components.harman_kardon_citation.config_flow import _normalize_host
from custom_components.harman_kardon_citation.const import DEFAULT_SCAN_INTERVAL, DOMAIN
from custom_components.harman_kardon_citation.coordinator import CitationCoordinator


@pytest.fixture
def citation_client():
    """A synthetic speaker with no network activity."""
    client = MagicMock(spec=CitationApiClient)
    client.host = "192.0.2.20"
    client.async_get_device = AsyncMock(
        return_value=CitationDevice(
            "Test Oasis",
            "Citation Oasis",
            "test-serial",
            "00:11:22:33:44:55",
            "1.0",
            "Pacific/Auckland",
        )
    )
    client.async_refresh_cast_state = AsyncMock()
    client.async_get_snapshot = AsyncMock(
        return_value=CitationSnapshot(
            volume=20,
            muted=False,
            player={},
            settings={},
            bluetooth=None,
            next_alarm=None,
            night_mode=None,
            multizone=CitationMultizoneState(available=False, memberships=()),
        )
    )
    client.async_event_subscribe = AsyncMock(return_value="test-queue")
    client.async_event_poll = AsyncMock()
    client.async_event_unsubscribe = AsyncMock()
    return client


@pytest.fixture
def setup_entry(hass):
    """Entry in the state required by HA's first-refresh setup API."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"host": "192.0.2.20"},
        state=ConfigEntryState.SETUP_IN_PROGRESS,
    )
    entry.add_to_hass(hass)
    return entry


async def test_offline_identity_retries_and_recovers(
    hass, setup_entry, citation_client
):
    """Initial identity failures become retryable and do not spawn listeners."""
    citation_client.async_get_device.side_effect = CitationConnectionError("offline")
    coordinator = CitationCoordinator(hass, setup_entry, citation_client)
    with pytest.raises(ConfigEntryNotReady):
        await coordinator.async_config_entry_first_refresh()
    citation_client.async_refresh_cast_state.assert_not_awaited()
    assert coordinator._event_task is None
    await coordinator.async_shutdown()

    citation_client.async_get_device.side_effect = None
    recovered = CitationCoordinator(hass, setup_entry, citation_client)
    await recovered.async_config_entry_first_refresh()
    assert recovered.last_update_success
    citation_client.async_refresh_cast_state.assert_awaited_once()
    await recovered.async_shutdown()


async def test_setup_rejects_reused_address_before_loading_controls(
    hass, citation_client
):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="aabbccddeeff",
        data={"host": "192.0.2.20"},
        state=ConfigEntryState.SETUP_IN_PROGRESS,
    )
    entry.add_to_hass(hass)
    coordinator = CitationCoordinator(hass, entry, citation_client)
    with pytest.raises(ConfigEntryNotReady, match="different Citation device"):
        await coordinator.async_config_entry_first_refresh()
    citation_client.async_refresh_cast_state.assert_not_awaited()
    citation_client.async_get_snapshot.assert_not_awaited()
    assert coordinator._event_task is None
    await coordinator.async_shutdown()


async def test_setup_compares_normalized_mac_identity(hass, citation_client):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="001122334455",
        data={"host": "192.0.2.20"},
        state=ConfigEntryState.SETUP_IN_PROGRESS,
    )
    entry.add_to_hass(hass)
    coordinator = CitationCoordinator(hass, entry, citation_client)
    await coordinator.async_config_entry_first_refresh()
    assert coordinator.last_update_success
    await coordinator.async_shutdown()


@pytest.mark.parametrize(
    "changed",
    [
        {"serial_number": "different-serial"},
        {"mac_address": "aa:bb:cc:dd:ee:ff"},
    ],
)
async def test_refresh_rejects_different_device_without_rebinding(
    hass, setup_entry, citation_client, changed
):
    coordinator = CitationCoordinator(hass, setup_entry, citation_client)
    await coordinator.async_config_entry_first_refresh()
    original_device = coordinator.device
    citation_client.async_get_device.return_value = replace(original_device, **changed)
    with pytest.raises(CitationInvalidResponseError, match="different Citation device"):
        await coordinator.async_refresh_metadata()
    assert coordinator.device == original_device
    citation_client.async_refresh_cast_state.assert_awaited_once()
    citation_client.async_get_snapshot.assert_awaited_once()
    with pytest.raises(HomeAssistantError) as caught:
        await CitationRefreshMetadataButton(coordinator).async_press()
    assert isinstance(caught.value.__cause__, CitationInvalidResponseError)
    assert coordinator.device == original_device
    assert not coordinator.last_update_success
    assert coordinator._identity_mismatch
    await coordinator.async_refresh()
    citation_client.async_get_snapshot.assert_awaited_once()
    assert not coordinator.last_update_success
    with pytest.raises(CitationApiError, match="unavailable"):
        await coordinator.async_player_control("play")
    citation_client.async_player_control.assert_not_called()

    citation_client.async_get_device.return_value = original_device
    await coordinator.async_refresh_metadata()
    assert not coordinator._identity_mismatch
    assert coordinator.last_update_success
    assert citation_client.async_get_snapshot.await_count == 2
    await coordinator.async_shutdown()


async def test_equal_snapshots_skip_updates_and_never_poll_cast(
    hass, setup_entry, citation_client
):
    """Stable snapshots cause no state writes and normal refreshes use local API."""
    coordinator = CitationCoordinator(hass, setup_entry, citation_client)
    await coordinator.async_config_entry_first_refresh()
    updated = MagicMock()
    remove = coordinator.async_add_listener(updated)
    await coordinator.async_refresh()
    await coordinator.async_refresh()
    updated.assert_not_called()
    citation_client.async_refresh_cast_state.assert_awaited_once()
    assert DEFAULT_SCAN_INTERVAL.total_seconds() == 60
    assert coordinator.always_update is False
    remove()
    await coordinator.async_shutdown()


async def test_poll_failure_marks_unavailable_and_recovers(
    hass, setup_entry, citation_client
):
    """Coordinator availability follows the main local API, including recovery."""
    coordinator = CitationCoordinator(hass, setup_entry, citation_client)
    await coordinator.async_config_entry_first_refresh()
    citation_client.async_get_snapshot.side_effect = CitationConnectionError("offline")
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    citation_client.async_get_snapshot.side_effect = None
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    await coordinator.async_shutdown()


async def test_explicit_metadata_refresh_is_only_repeat_cast_read(
    hass, setup_entry, citation_client
):
    coordinator = CitationCoordinator(hass, setup_entry, citation_client)
    await coordinator.async_config_entry_first_refresh()
    await coordinator.async_refresh_metadata()
    assert citation_client.async_refresh_cast_state.await_count == 2
    assert citation_client.async_get_device.await_count == 2
    await coordinator.async_shutdown()


async def test_metadata_identity_change_updates_registry_and_listeners(
    hass, setup_entry, citation_client
):
    coordinator = CitationCoordinator(hass, setup_entry, citation_client)
    await coordinator.async_config_entry_first_refresh()
    registry = dr.async_get(hass)
    device = registry.async_get_or_create(
        config_entry_id=setup_entry.entry_id,
        identifiers={(DOMAIN, "test-serial")},
        name="Test Oasis",
        sw_version="1.0",
    )
    updated = MagicMock()
    remove = coordinator.async_add_listener(updated)
    citation_client.async_get_device.return_value = replace(
        coordinator.device, name="Renamed Oasis", software_version="1.1"
    )
    await coordinator.async_refresh_metadata()
    refreshed = registry.async_get(device.id)
    assert refreshed.name == "Renamed Oasis"
    assert refreshed.sw_version == "1.1"
    updated.assert_called_once()
    remove()
    await coordinator.async_shutdown()


async def test_listener_cancellation_cleans_queue(hass, setup_entry, citation_client):
    """Unload interrupts a long poll and releases its subscription."""
    coordinator = CitationCoordinator(hass, setup_entry, citation_client)
    poll_started = asyncio.Event()

    async def poll(*args, **kwargs):
        poll_started.set()
        await asyncio.Future()

    citation_client.async_event_poll.side_effect = poll
    coordinator.async_request_refresh = AsyncMock()
    coordinator.async_start_events()
    await asyncio.wait_for(poll_started.wait(), 1)
    task = coordinator._event_task
    await coordinator.async_shutdown()
    assert task.done()
    assert coordinator._event_task is None
    citation_client.async_event_unsubscribe.assert_awaited_once()
    coordinator.async_start_events()
    assert coordinator._event_task is None


async def test_empty_event_heartbeat_updates_passive_health(
    hass, setup_entry, citation_client, monkeypatch
):
    """A quiet working stream is connected without refreshing player state."""
    monkeypatch.setattr(
        "custom_components.harman_kardon_citation.coordinator._EVENT_MIN_POLL_INTERVAL",
        0.001,
    )
    coordinator = CitationCoordinator(hass, setup_entry, citation_client)
    await coordinator.async_config_entry_first_refresh()
    waiting = asyncio.Event()
    calls = 0

    async def poll(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return []
        waiting.set()
        await asyncio.Future()

    citation_client.async_event_poll.side_effect = poll
    coordinator.async_request_refresh = AsyncMock()
    previous = coordinator.health.last_successful_contact
    coordinator.async_start_events()
    try:
        await asyncio.wait_for(waiting.wait(), 1)
        assert coordinator.health.event_listener_connected
        assert coordinator.health.connected
        assert coordinator.health.last_successful_contact >= previous
        citation_client.async_get_snapshot.assert_awaited_once()
        # Only the existing resynchronization on subscription requested a refresh.
        coordinator.async_request_refresh.assert_awaited_once()
    finally:
        await coordinator.async_shutdown()
    assert not coordinator.health.event_listener_connected


async def test_event_error_keeps_successful_main_state_healthy(
    hass, setup_entry, citation_client
):
    coordinator = CitationCoordinator(hass, setup_entry, citation_client)
    await coordinator.async_config_entry_first_refresh()
    failed = asyncio.Event()

    async def poll(*args, **kwargs):
        failed.set()
        raise CitationApiError("event endpoint unavailable")

    citation_client.async_event_poll.side_effect = poll
    coordinator.async_start_events()
    try:
        await asyncio.wait_for(failed.wait(), 1)
        await hass.async_block_till_done()
        assert not coordinator.health.event_listener_connected
        assert coordinator.health.connected
        assert coordinator.last_update_success
        assert coordinator.health._connection_cancel is None
    finally:
        await coordinator.async_shutdown()
    citation_client.async_event_unsubscribe.assert_awaited_once()
    coordinator.async_start_events()
    assert coordinator._event_task is None


async def test_event_reconnect_resynchronizes_without_cast(
    hass, setup_entry, citation_client
):
    """Reconnect gets a new queue, releases the old one and refreshes state."""
    coordinator = CitationCoordinator(hass, setup_entry, citation_client)
    coordinator.async_request_refresh = AsyncMock()
    citation_client.async_event_subscribe.side_effect = ["old-queue", "new-queue"]
    reconnected = asyncio.Event()
    original_sleep = asyncio.sleep
    delays = []

    async def skip_sleep(delay):
        delays.append(delay)
        await original_sleep(0)

    async def poll(queue, **kwargs):
        if queue == "old-queue":
            raise CitationConnectionError("queue expired")
        reconnected.set()
        await asyncio.Future()

    citation_client.async_event_poll.side_effect = poll
    with patch(
        "custom_components.harman_kardon_citation.coordinator.asyncio.sleep", skip_sleep
    ):
        coordinator.async_start_events()
        await asyncio.wait_for(reconnected.wait(), 1)
        await coordinator.async_shutdown()
    assert citation_client.async_event_subscribe.await_count == 2
    assert coordinator.async_request_refresh.await_count == 3
    assert delays == [1.0]
    assert citation_client.async_event_unsubscribe.await_count == 2
    citation_client.async_refresh_cast_state.assert_not_awaited()


async def test_empty_immediate_polls_do_not_spin(hass, setup_entry, citation_client):
    coordinator = CitationCoordinator(hass, setup_entry, citation_client)
    coordinator.async_request_refresh = AsyncMock()
    slept = asyncio.Event()
    sleep_delays = []

    async def block_sleep(delay):
        sleep_delays.append(delay)
        slept.set()
        await asyncio.Future()

    citation_client.async_event_poll.return_value = []
    with patch(
        "custom_components.harman_kardon_citation.coordinator.asyncio.sleep",
        block_sleep,
    ):
        coordinator.async_start_events()
        await asyncio.wait_for(slept.wait(), 1)
        await coordinator.async_shutdown()
    assert 0.9 < sleep_delays[0] <= 1
    citation_client.async_event_poll.assert_awaited_once()


async def test_immediate_empty_poll_backoff_is_bounded_and_resets_on_events(
    hass, setup_entry, citation_client
):
    coordinator = CitationCoordinator(hass, setup_entry, citation_client)
    coordinator.async_request_refresh = AsyncMock()
    sleep_delays = []
    complete = asyncio.Event()
    original_sleep = asyncio.sleep
    # The seventh response contains a change and resets adaptive idle throttling.
    citation_client.async_event_poll.side_effect = [
        [],
        [],
        [],
        [],
        [],
        [],
        [{"path": "player:volume"}],
        [],
    ]

    async def throttle(delay):
        sleep_delays.append(delay)
        if len(sleep_delays) == 8:
            complete.set()
            await asyncio.Future()
        await original_sleep(0)

    with patch(
        "custom_components.harman_kardon_citation.coordinator.asyncio.sleep", throttle
    ):
        coordinator.async_start_events()
        await asyncio.wait_for(complete.wait(), 1)
        await coordinator.async_shutdown()
    assert sleep_delays == pytest.approx([1, 2, 4, 8, 16, 30, 1, 1], abs=0.1)
    assert coordinator.async_request_refresh.await_count == 2
    assert citation_client.async_event_poll.await_count == 8


async def test_failed_platform_setup_leaves_no_event_task(
    hass, setup_entry, citation_client
):
    """Platform failure tears down pending coordinator refresh work."""
    with (
        patch(
            "custom_components.harman_kardon_citation.CitationApiClient",
            return_value=citation_client,
        ),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            AsyncMock(side_effect=RuntimeError("platform failed")),
        ),
    ):
        with pytest.raises(RuntimeError, match="platform failed"):
            await async_setup_entry(hass, setup_entry)
    assert setup_entry.runtime_data._shutdown_requested
    assert setup_entry.runtime_data._event_task is None
    citation_client.async_event_subscribe.assert_not_awaited()


@pytest.mark.parametrize(
    ("entered", "expected"),
    [
        ("192.0.2.1", "192.0.2.1"),
        (" oasis.local ", "oasis.local"),
        ("http://OASIS.local/", "oasis.local"),
        ("https://oasis.local:8443", "oasis.local"),
        ("2001:db8::1", "2001:db8::1"),
        ("http://[2001:db8::1]/", "2001:db8::1"),
    ],
)
def test_host_normalization(entered, expected):
    assert _normalize_host(entered) == expected


@pytest.mark.parametrize(
    "entered",
    [
        "",
        "bad host",
        "http://user:secret@oasis.local",
        "file:///etc/passwd",
        "oasis.local/api",
        "oasis.local?token=secret",
        "[::1",
        "-bad.local",
        "oasis.local:bad",
        "http://oasis.local:99999",
        "http://oasis.local/#foo",
    ],
)
def test_host_validation_rejects_invalid_destinations(entered):
    with pytest.raises(ValueError):
        _normalize_host(entered)
