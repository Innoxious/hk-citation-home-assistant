"""Passive health, repair grace periods, recovery and HA diagnostic entities."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.harman_kardon_citation import async_remove_entry
from custom_components.harman_kardon_citation import health as health_module
from custom_components.harman_kardon_citation.api import (
    CitationApiClient,
    CitationConnectionError,
    CitationDevice,
    CitationMultizoneState,
    CitationSnapshot,
)
from custom_components.harman_kardon_citation.binary_sensor import (
    CitationConnection,
    CitationEventListener,
)
from custom_components.harman_kardon_citation.const import DOMAIN
from custom_components.harman_kardon_citation.coordinator import CitationCoordinator
from custom_components.harman_kardon_citation.health import async_get_health
from custom_components.harman_kardon_citation.sensor import (
    CitationClockOffsetSensor,
    CitationLastSuccessfulContactSensor,
)


@pytest.fixture
def health(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Test Oasis",
        data={"host": "192.0.2.20"},
        state=ConfigEntryState.SETUP_IN_PROGRESS,
    )
    entry.add_to_hass(hass)
    monitor = async_get_health(hass, entry)
    yield monitor
    monitor.async_close()


@pytest.fixture
def clock(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(health_module, "monotonic", lambda: now[0])
    return now


def issue(health, kind="clock_drift"):
    return ir.async_get(health.hass).async_get_issue(DOMAIN, health.issue_id(kind))


@pytest.mark.parametrize("offset", [75.0, -75.0])
async def test_clock_notice_requires_fresh_sustained_drift(health, clock, offset):
    health.async_record_snapshot(offset, 0.0)
    assert issue(health) is None
    clock[0] = 119
    health.async_record_snapshot(offset, 0.0)
    assert issue(health) is None
    clock[0] = 120
    health.async_record_snapshot(offset, 0.0)
    notice = issue(health)
    assert notice.translation_key == "clock_drift"
    assert notice.translation_placeholders["offset_seconds"] == str(round(offset))
    assert not notice.is_fixable
    assert not notice.is_persistent


async def test_old_extrapolated_header_cannot_confirm_drift(health, clock):
    health.async_record_snapshot(75.0, 0.0)
    clock[0] = 120
    health.async_record_snapshot(75.0, 120.0)
    assert issue(health) is None
    clock[0] = 181
    health.async_record_snapshot(75.0, 181.0)
    assert health.clock_offset_seconds is None
    assert not health.clock_sample_fresh
    assert issue(health) is None


async def test_clock_notice_hysteresis_and_automatic_resolution(health, clock):
    health.async_record_snapshot(75, 0)
    clock[0] = 120
    health.async_record_snapshot(75, 0)
    assert issue(health)
    clock[0] = 121
    health.async_record_snapshot(45, 0)
    assert issue(health)  # Do not flap around the warning threshold.
    clock[0] = 122
    health.async_record_snapshot(30, 0)
    assert issue(health) is None


async def test_shutdown_preserves_ignored_notice_across_restart(health, clock):
    health.async_record_snapshot(75, 0)
    clock[0] = 120
    health.async_record_snapshot(75, 0)
    registry = ir.async_get(health.hass)
    registry.async_ignore(DOMAIN, health.issue_id("clock_drift"), True)
    health._async_stop(None)
    dismissed_version = issue(health).dismissed_version
    assert dismissed_version is not None
    restarted = async_get_health(health.hass, health.entry)
    try:
        clock[0] = 130
        restarted.async_record_snapshot(75, 0)
        clock[0] = 250
        restarted.async_record_snapshot(75, 0)
        assert issue(restarted).dismissed_version == dismissed_version
    finally:
        restarted.async_close()


async def test_clock_direction_change_restarts_confirmation(health, clock):
    health.async_record_snapshot(75, 0)
    clock[0] = 120
    health.async_record_snapshot(-75, 0)
    assert issue(health) is None
    clock[0] = 240
    health.async_record_snapshot(-75, 0)
    assert issue(health).translation_placeholders["offset_seconds"] == "-75"


async def test_long_clock_observation_gap_restarts_confirmation(health, clock):
    health.async_record_snapshot(75, 0)
    clock[0] = 181
    health.async_record_snapshot(75, 0)
    assert issue(health) is None
    clock[0] = 301
    health.async_record_snapshot(75, 0)
    assert issue(health)


@pytest.mark.parametrize(
    ("offset", "age"),
    [
        (None, None),
        (True, 0),
        (float("nan"), 0),
        (float("inf"), 0),
        (75, -1),
        (75, True),
        (75, float("nan")),
        (75, 181),
    ],
)
async def test_invalid_clock_sample_does_not_create_notice(health, clock, offset, age):
    health.async_record_snapshot(offset, age)
    clock[0] = 120
    health.async_record_snapshot(offset, age)
    assert health.clock_offset_seconds is None
    assert issue(health) is None
    assert health.connected  # Missing clock metadata does not break playback.


async def test_connection_notice_grace_recovery_and_retry_state(health, freezer):
    health.async_record_failure()
    assert issue(health, "connection_unavailable") is None
    original = datetime.now(UTC)
    freezer.tick(timedelta(seconds=299))
    async_fire_time_changed(health.hass, original + timedelta(seconds=299))
    await health.hass.async_block_till_done()
    assert issue(health, "connection_unavailable") is None
    # Another setup attempt reuses the monitor and cannot restart its grace.
    assert async_get_health(health.hass, health.entry) is health
    health.async_record_failure()
    freezer.tick(timedelta(seconds=2))
    async_fire_time_changed(health.hass, original + timedelta(seconds=301))
    await health.hass.async_block_till_done()
    notice = issue(health, "connection_unavailable")
    assert notice.translation_key == "connection_unavailable"
    health.async_record_snapshot(None, None)
    assert issue(health, "connection_unavailable") is None
    assert health.connected


async def test_transient_outage_cancels_notice_timer(health, freezer):
    health.async_record_failure()
    health.async_record_snapshot(None, None)
    freezer.tick(timedelta(seconds=301))
    async_fire_time_changed(health.hass, datetime.now(UTC))
    await health.hass.async_block_till_done()
    assert issue(health, "connection_unavailable") is None


async def test_last_contact_heartbeat_does_not_claim_main_state_recovered(health):
    health.async_record_snapshot(None, None)
    health.async_record_failure()
    health.async_record_contact()
    assert health.last_successful_contact is not None
    assert not health.connected


async def test_removing_never_loaded_entry_cleans_timer_and_notices(
    health, clock, freezer
):
    health.async_record_snapshot(75, 0)
    clock[0] = 120
    health.async_record_snapshot(75, 0)
    health.async_record_failure()
    await async_remove_entry(health.hass, health.entry)
    assert health.closed
    assert issue(health) is None
    freezer.tick(timedelta(seconds=301))
    async_fire_time_changed(health.hass, datetime.now(UTC))
    await health.hass.async_block_till_done()
    assert issue(health, "connection_unavailable") is None


async def test_disable_cleans_health_without_requiring_loaded_entry(health):
    health.async_record_failure()
    # Integration code (and its monitor) only runs after the component is set up.
    health.hass.config.components.add(DOMAIN)
    health.entry._async_set_state(health.hass, ConfigEntryState.SETUP_RETRY, None)
    await health.hass.config_entries.async_set_disabled_by(
        health.entry.entry_id, ConfigEntryDisabler.USER
    )
    await health.hass.async_block_till_done()
    assert health.closed


async def test_immediate_reload_cannot_reuse_a_monitor_pending_cleanup(health):
    health.async_record_failure()
    health.entry._async_set_state(health.hass, ConfigEntryState.NOT_LOADED, None)
    health.entry._async_set_state(health.hass, ConfigEntryState.SETUP_IN_PROGRESS, None)
    restarted = async_get_health(health.hass, health.entry)
    assert restarted is not health
    try:
        await health.hass.async_block_till_done()
        assert health.closed
        assert not restarted.closed
        assert async_get_health(health.hass, health.entry) is restarted
        restarted.async_record_snapshot(None, None)
        assert restarted.connected
    finally:
        restarted.async_close()


async def test_notices_are_scoped_to_each_speaker(health, clock):
    other = MockConfigEntry(
        domain=DOMAIN, data={}, state=ConfigEntryState.SETUP_IN_PROGRESS
    )
    other.add_to_hass(health.hass)
    second = async_get_health(health.hass, other)
    try:
        health.async_record_snapshot(75, 0)
        second.async_record_snapshot(-90, 0)
        clock[0] = 120
        health.async_record_snapshot(75, 0)
        second.async_record_snapshot(-90, 0)
        assert issue(health) and issue(second)
        health.async_record_snapshot(0, 0)
        # Same observed sample was already consumed; use a later fresh sample.
        clock[0] = 121
        health.async_record_snapshot(0, 0)
        assert issue(health) is None
        assert issue(second)
    finally:
        second.async_close()


async def test_diagnostics_keep_disconnect_and_last_contact_visible(health, clock):
    device = CitationDevice(
        "Test", "HK Citation Oasis", "serial", "00:11:22:33:44:55", "1.0", "UTC"
    )
    coordinator = SimpleNamespace(device=device, health=health)
    connection = CitationConnection(coordinator)
    listener = CitationEventListener(coordinator)
    timestamp = CitationLastSuccessfulContactSensor(coordinator)
    offset = CitationClockOffsetSensor(coordinator)
    health.async_record_snapshot(75, 0)
    health.async_set_event_listener(True)
    contact = timestamp.native_value
    assert connection.is_on and listener.is_on
    assert offset.native_value == 75
    health.async_record_failure()
    health.async_set_event_listener(False)
    assert not connection.is_on and not listener.is_on
    assert connection.available and timestamp.available
    assert timestamp.native_value == contact
    assert offset.native_value is None


async def test_equal_player_snapshot_updates_only_health_listeners(hass, health, clock):
    client = MagicMock(spec=CitationApiClient)
    client.host = "192.0.2.20"
    client.async_get_device = AsyncMock(
        return_value=CitationDevice(
            "Test", "HK Citation Oasis", "serial", "00:11:22:33:44:55", "1.0", "UTC"
        )
    )
    client.async_refresh_cast_state = AsyncMock()
    client.clock_offset_seconds = 75.0
    client.clock_sample_age_seconds = 0.0
    client.async_get_snapshot = AsyncMock(
        return_value=CitationSnapshot(
            volume=20,
            muted=False,
            player={},
            settings={},
            bluetooth=None,
            next_alarm=None,
            night_mode=None,
            multizone=CitationMultizoneState(False, ()),
        )
    )
    coordinator = CitationCoordinator(hass, health.entry, client)
    await coordinator.async_config_entry_first_refresh()
    player_updated = MagicMock()
    health_updated = MagicMock()
    remove_player = coordinator.async_add_listener(player_updated)
    remove_health = health.async_add_listener(health_updated)
    try:
        clock[0] = 120
        await coordinator.async_refresh()
        player_updated.assert_not_called()
        health_updated.assert_called_once()
        assert issue(health)
        assert client.async_get_snapshot.await_count == 2
        client.async_refresh_cast_state.assert_awaited_once()
        client.async_get_snapshot.side_effect = CitationConnectionError("offline")
        await coordinator.async_refresh()
        assert not health.connected
        assert not coordinator.last_update_success
        client.async_get_snapshot.side_effect = None
        client.clock_offset_seconds = 0.0
        clock[0] = 121
        await coordinator.async_refresh()
        assert health.connected and coordinator.last_update_success
        assert issue(health) is None
    finally:
        remove_player()
        remove_health()
        await coordinator.async_shutdown()


async def test_optional_event_failure_does_not_trigger_connection_notice(
    health, freezer
):
    health.async_record_snapshot(None, None)
    health.async_set_event_listener(True)
    health.async_set_event_listener(False)
    freezer.tick(timedelta(seconds=301))
    async_fire_time_changed(health.hass, datetime.now(UTC))
    await health.hass.async_block_till_done()
    assert health.connected
    assert issue(health, "connection_unavailable") is None
