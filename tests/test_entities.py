"""Entity capability recovery, state privacy and service error behavior."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.components.diagnostics import REDACTED
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import PlatformData

from custom_components.harman_kardon_citation import (
    binary_sensor,
    number,
    sensor,
    switch,
)
from custom_components.harman_kardon_citation.api import (
    CitationAlerts,
    CitationApiError,
    CitationDevice,
    CitationMultizoneState,
    CitationNightMode,
    CitationNumberSetting,
    CitationSnapshot,
)
from custom_components.harman_kardon_citation.button import (
    CitationNextSourceButton,
    CitationRefreshMetadataButton,
    CitationStandbyButton,
)
from custom_components.harman_kardon_citation.const import (
    DOMAIN,
    PATH_ALERTS_MINIMUM_VOLUME,
    PATH_DAB_ALARM,
    PATH_MICROPHONE_MUTE,
    PATH_VOLUME,
)
from custom_components.harman_kardon_citation.diagnostics import (
    _redact_private_data,
    async_get_config_entry_diagnostics,
)
from custom_components.harman_kardon_citation.media_player import CitationMediaPlayer


@pytest.fixture
def coordinator():
    """Provide a coordinator with controllable feature payloads and listeners."""
    value = SimpleNamespace(
        data=CitationSnapshot(
            volume=50,
            muted=False,
            player={},
            settings={},
            bluetooth=None,
            next_alarm=None,
            night_mode=None,
            multizone=CitationMultizoneState(available=False, memberships=()),
        ),
        device=CitationDevice(
            name="Bedroom",
            model="Citation Oasis",
            serial_number="serial",
            mac_address="01:02:03:04:05:06",
            software_version="1.0",
            timezone="Pacific/Auckland",
        ),
        client=MagicMock(
            configuration_url="http://192.0.2.1/main.fcgi",
            webclient_url="http://192.0.2.1/webclientAmp/",
            main_page_url="http://192.0.2.1/main.fcgi",
            async_set_value=AsyncMock(),
            async_activate=AsyncMock(),
            async_next_source=AsyncMock(),
        ),
        hass=SimpleNamespace(config=SimpleNamespace(time_zone="Pacific/Auckland")),
        last_update_success=True,
        health=SimpleNamespace(
            connected=True,
            event_listener_connected=False,
            clock_offset_seconds=None,
            last_successful_contact=None,
        ),
        source_controller=SimpleNamespace(options={"Aux": "aux", "DAB": "dab"}),
        async_request_refresh=AsyncMock(),
        async_refresh=AsyncMock(),
        async_player_control=AsyncMock(),
        async_next_source=AsyncMock(),
        async_refresh_metadata=AsyncMock(),
        listeners=[],
    )

    def add_listener(listener):
        value.listeners.append(listener)
        return lambda: value.listeners.remove(listener)

    value.async_add_listener = add_listener
    # Entity behavior is isolated here; verification gets independent client tests.
    value.client.async_set_verified_value = value.client.async_set_value
    return value


def _make_entry(coordinator):
    entry = SimpleNamespace(
        runtime_data=coordinator,
        unload_callbacks=[],
        data={"host": "192.0.2.1"},
        options={},
        entry_id="private-entry-id",
        title="Bedroom",
    )
    entry.async_on_unload = entry.unload_callbacks.append
    return entry


def _night_mode():
    return CitationNightMode(
        enabled=True,
        do_not_disturb=True,
        led_brightness=0.5,
        volume=0.4,
        start_hour=22,
        length_hours=8,
        days=(0, 1),
    )


def _setting():
    return CitationNumberSetting(
        path=PATH_ALERTS_MINIMUM_VOLUME,
        value=10,
        native_min_value=0,
        native_max_value=100,
        native_step=5,
    )


def _available_alerts():
    alarm = {
        "id": "private-alarm-id",
        "name": "Wake up",
        "state": "active",
        "nextFireTime": {"year": 2030, "month": 1, "day": 1, "hour": 7},
        "recurrence": {"type": "daily"},
        "fireTime": {"hour": 7},
        "informativeOnly": True,
        "userData": {"private": "data"},
        "cancelPath": "googlecast:private-control",
    }
    return CitationAlerts(
        available=True,
        alarms=(alarm,),
        timers=(),
        next_alarm=alarm,
        enabled_alarm_count=1,
        status="active",
    )


@pytest.mark.parametrize("platform", [sensor, binary_sensor, number, switch])
async def test_optional_entities_discovered_after_failed_first_read(
    coordinator, platform
):
    """Transient first-read failures must not suppress features until reload."""
    entry = _make_entry(coordinator)
    added = []
    await platform.async_setup_entry(None, entry, lambda values: added.extend(values))
    initial_count = len(added)
    assert coordinator.listeners
    coordinator.data = replace(
        coordinator.data,
        night_mode=_night_mode(),
        alerts=_available_alerts(),
        number_settings={PATH_ALERTS_MINIMUM_VOLUME: _setting()},
        settings={PATH_DAB_ALARM: True, PATH_MICROPHONE_MUTE: True},
    )
    for listener in coordinator.listeners:
        listener()
    assert len(added) > initial_count
    discovered_count = len(added)
    for listener in coordinator.listeners:
        listener()
    assert len(added) == discovered_count
    assert len({entity.unique_id for entity in added}) == discovered_count
    for callback in entry.unload_callbacks:
        callback()
    assert not coordinator.listeners


@pytest.mark.parametrize(
    "entity_factory",
    [
        lambda c: sensor.CitationNightModeSensor(c, sensor.SENSOR_DESCRIPTIONS[0]),
        binary_sensor.CitationNightModeEnabled,
        binary_sensor.CitationNightModeDoNotDisturb,
        binary_sensor.CitationMicrophoneMuted,
        lambda c: switch.CitationSwitch(c, switch.SWITCH_DESCRIPTIONS[0]),
        lambda c: number.CitationNumber(c, number.NUMBER_DESCRIPTIONS[0]),
        sensor.CitationNextAlarmSensor,
    ],
)
def test_optional_feature_has_its_own_availability(coordinator, entity_factory):
    """A successful shared update cannot make a missing feature available."""
    entity = entity_factory(coordinator)
    assert not entity.available
    coordinator.data = replace(
        coordinator.data,
        night_mode=_night_mode(),
        alerts=_available_alerts(),
        number_settings={PATH_ALERTS_MINIMUM_VOLUME: _setting()},
        settings={PATH_DAB_ALARM: True, PATH_MICROPHONE_MUTE: True},
    )
    assert entity.available
    coordinator.last_update_success = False
    assert not entity.available


async def test_number_unavailable_write_raises(coordinator):
    entity = number.CitationNumber(coordinator, number.NUMBER_DESCRIPTIONS[0])
    with pytest.raises(HomeAssistantError, match="unavailable"):
        await entity.async_set_native_value(10)
    coordinator.client.async_set_value.assert_not_called()


@pytest.mark.parametrize("value", [-1, 101, 13, float("nan"), float("inf"), True])
async def test_number_rejects_invalid_values_before_writing(coordinator, value):
    coordinator.data = replace(
        coordinator.data,
        number_settings={PATH_ALERTS_MINIMUM_VOLUME: _setting()},
    )
    entity = number.CitationNumber(coordinator, number.NUMBER_DESCRIPTIONS[0])
    with pytest.raises(HomeAssistantError):
        await entity.async_set_native_value(value)
    coordinator.client.async_set_value.assert_not_called()


async def test_number_valid_write_preserves_integer_type(coordinator):
    coordinator.data = replace(
        coordinator.data,
        number_settings={PATH_ALERTS_MINIMUM_VOLUME: _setting()},
    )
    entity = number.CitationNumber(coordinator, number.NUMBER_DESCRIPTIONS[0])
    await entity.async_set_native_value(15.0)
    coordinator.client.async_set_value.assert_awaited_once_with(
        PATH_ALERTS_MINIMUM_VOLUME, 15
    )
    coordinator.async_request_refresh.assert_awaited_once()


async def test_switch_unavailable_write_raises(coordinator):
    entity = switch.CitationSwitch(coordinator, switch.SWITCH_DESCRIPTIONS[0])
    with pytest.raises(HomeAssistantError, match="unavailable"):
        await entity.async_turn_on()
    coordinator.client.async_set_value.assert_not_called()


@pytest.mark.parametrize(
    "entity_factory,method",
    [
        (CitationStandbyButton, "async_press"),
        (CitationNextSourceButton, "async_press"),
        (CitationRefreshMetadataButton, "async_press"),
        (CitationMediaPlayer, "async_media_play"),
        (CitationMediaPlayer, "async_media_pause"),
        (CitationMediaPlayer, "async_media_stop"),
    ],
)
async def test_command_errors_surface_as_home_assistant_errors(
    coordinator, entity_factory, method
):
    for operation in (
        coordinator.client.async_activate,
        coordinator.client.async_next_source,
        coordinator.async_refresh_metadata,
        coordinator.async_next_source,
        coordinator.async_player_control,
    ):
        operation.side_effect = CitationApiError("device failure")
    with pytest.raises(HomeAssistantError):
        await getattr(entity_factory(coordinator), method)()


async def test_setting_write_errors_surface_as_home_assistant_errors(coordinator):
    coordinator.data = replace(
        coordinator.data,
        number_settings={PATH_ALERTS_MINIMUM_VOLUME: _setting()},
        settings={PATH_DAB_ALARM: True, PATH_MICROPHONE_MUTE: True},
    )
    coordinator.client.async_set_value.side_effect = CitationApiError("device failure")
    with pytest.raises(HomeAssistantError):
        await number.CitationNumber(
            coordinator, number.NUMBER_DESCRIPTIONS[0]
        ).async_set_native_value(15)
    with pytest.raises(HomeAssistantError):
        await switch.CitationSwitch(
            coordinator, switch.SWITCH_DESCRIPTIONS[0]
        ).async_turn_on()
    with pytest.raises(HomeAssistantError):
        await CitationMediaPlayer(coordinator).async_set_volume_level(0.5)
    with pytest.raises(HomeAssistantError):
        await CitationMediaPlayer(coordinator).async_mute_volume(True)


@pytest.mark.parametrize("volume", [-0.1, 1.1, float("nan"), float("inf"), True])
async def test_volume_rejects_invalid_values(coordinator, volume):
    with pytest.raises(HomeAssistantError):
        await CitationMediaPlayer(coordinator).async_set_volume_level(volume)
    coordinator.client.async_set_value.assert_not_called()


async def test_volume_step_at_limit_is_bounded(coordinator):
    coordinator.data = replace(coordinator.data, volume=100)
    player = CitationMediaPlayer(coordinator)
    await player.async_volume_up()
    coordinator.client.async_set_value.assert_awaited_once_with(PATH_VOLUME, 100)
    coordinator.client.async_set_value.reset_mock()
    coordinator.data = replace(coordinator.data, volume=0)
    await player.async_volume_down()
    coordinator.client.async_set_value.assert_awaited_once_with(PATH_VOLUME, 0)


def test_alarm_attributes_keep_summary_and_automation_fields_only(coordinator):
    alerts = _available_alerts()
    coordinator.data = replace(
        coordinator.data, alerts=alerts, next_alarm=alerts.next_alarm
    )
    next_alarm = sensor.CitationNextAlarmSensor(coordinator)
    assert next_alarm.native_value.tzinfo is not None
    attrs = next_alarm.extra_state_attributes
    assert attrs["id"] == "private-alarm-id"
    assert attrs["name"] == "Wake up"
    assert attrs["recurrence"] == {"type": "daily"}
    assert "userData" not in attrs
    assert "cancelPath" not in attrs
    assert "nextFireTime" not in attrs
    for entity in (
        sensor.CitationEnabledAlarmCountSensor(coordinator),
        sensor.CitationAlarmStatusSensor(coordinator),
    ):
        attrs = entity.extra_state_attributes
        assert attrs["alarm_count"] == 1
        assert "alarms" not in attrs
        assert "timers" not in attrs
    assert "next_alarm" not in CitationMediaPlayer(coordinator).extra_state_attributes


def test_private_redaction_is_recursive_and_does_not_mutate_input():
    original = {
        "device": {"primary_MAC": "private-mac", "serialNumber": "private-serial"},
        "items": [
            {
                "id": "alarm-id",
                "name": "Wake up",
                "password": "secret",
                "nested": {"refresh_token": "token", "leaderHost": "192.0.2.1"},
                "time": "07:30",
                "duration": "00:07:30",
                "deviceName": "My personal device",
                "recurrence": [1, 2, 3],
            }
        ],
        "network": {
            "value": "http://192.0.2.1/path",
            "ipv6": "2001:db8::1",
            "endpoint": "2001:db8::1",
        },
    }
    result = _redact_private_data(original)
    assert result["device"]["primary_MAC"] == REDACTED
    assert result["device"]["serialNumber"] == REDACTED
    assert result["items"][0]["id"] == REDACTED
    assert result["items"][0]["name"] == REDACTED
    assert result["items"][0]["password"] == REDACTED
    assert result["items"][0]["nested"]["refresh_token"] == REDACTED
    assert result["items"][0]["nested"]["leaderHost"] == REDACTED
    assert result["network"]["value"] == REDACTED
    assert result["network"]["ipv6"] == REDACTED
    assert result["items"][0]["time"] == "07:30"
    assert result["items"][0]["duration"] == "00:07:30"
    assert result["items"][0]["deviceName"] == REDACTED
    assert result["network"]["endpoint"] == REDACTED
    assert result["items"][0]["recurrence"] == [1, 2, 3]
    assert original["items"][0]["password"] == "secret"


async def test_diagnostics_redacts_raw_alarm_details(coordinator):
    coordinator.data = replace(coordinator.data, alerts=_available_alerts())
    result = await async_get_config_entry_diagnostics(None, _make_entry(coordinator))
    assert result["config_entry"]["data"]["host"] == REDACTED
    assert result["device"]["name"] == REDACTED
    assert result["device"]["mac_address"] == REDACTED
    assert result["snapshot"]["alerts"]["alarms"][0]["id"] == REDACTED
    assert result["snapshot"]["alerts"]["alarms"][0]["name"] == REDACTED
    assert result["snapshot"]["alerts"]["alarms"][0]["recurrence"] == {"type": "daily"}


async def test_metadata_refresh_button_and_device_info(coordinator):
    await CitationRefreshMetadataButton(coordinator).async_press()
    coordinator.async_refresh_metadata.assert_awaited_once()
    player = CitationMediaPlayer(coordinator)
    identifiers = player.device_info["identifiers"]
    coordinator.device = replace(
        coordinator.device, name="New name", software_version="2.0"
    )
    assert player.device_info["identifiers"] == identifiers
    assert player.device_info["name"] == "New name"
    assert player.device_info["sw_version"] == "2.0"


@pytest.mark.parametrize("description", number.NUMBER_DESCRIPTIONS)
def test_number_capabilities_survive_transient_metadata_failure(
    hass, coordinator, description
):
    """Real HA NumberEntity capability rendering must work while unavailable."""
    setting = replace(
        _setting(),
        path=description.path,
        native_min_value=5,
        native_max_value=60,
        native_step=5,
    )
    coordinator.data = replace(
        coordinator.data, number_settings={description.path: setting}
    )
    entity = number.CitationNumber(coordinator, description)
    entity.hass = hass
    entity.platform_data = PlatformData(hass, domain="number", platform_name=DOMAIN)
    initial = entity.capability_attributes
    assert initial["min"] == 5
    assert initial["max"] == 60
    assert initial["step"] == 5
    coordinator.data = replace(coordinator.data, number_settings={})
    assert not entity.available
    assert entity.native_value is None
    assert entity.capability_attributes == initial

    updated = replace(setting, native_min_value=10, native_max_value=80, native_step=10)
    coordinator.data = replace(
        coordinator.data, number_settings={description.path: updated}
    )
    assert entity.available
    refreshed = entity.capability_attributes
    assert refreshed["min"] == 10
    assert refreshed["max"] == 80
    assert refreshed["step"] == 10
    coordinator.data = replace(coordinator.data, number_settings={})
    assert not entity.available
    assert entity.native_value is None
    assert entity.capability_attributes == refreshed


@pytest.mark.parametrize(
    "entity_factory,method,args",
    [
        (CitationStandbyButton, "async_press", ()),
        (CitationNextSourceButton, "async_press", ()),
        (CitationMediaPlayer, "async_media_play", ()),
        (CitationMediaPlayer, "async_media_pause", ()),
        (CitationMediaPlayer, "async_media_stop", ()),
        (CitationMediaPlayer, "async_set_volume_level", (0.5,)),
        (CitationMediaPlayer, "async_mute_volume", (True,)),
    ],
)
async def test_unavailable_device_blocks_unscheduled_physical_commands(
    coordinator,
    entity_factory,
    method,
    args,
):
    coordinator.last_update_success = False
    with pytest.raises(HomeAssistantError, match="unavailable"):
        await getattr(entity_factory(coordinator), method)(*args)
    for operation in (
        coordinator.client.async_activate,
        coordinator.client.async_next_source,
        coordinator.client.async_set_value,
        coordinator.async_next_source,
        coordinator.async_player_control,
    ):
        operation.assert_not_awaited()
    coordinator.async_request_refresh.assert_not_awaited()


async def test_metadata_button_can_recover_unavailable_device(coordinator):
    coordinator.last_update_success = False
    button = CitationRefreshMetadataButton(coordinator)
    assert button.available
    await button.async_press()
    coordinator.async_refresh_metadata.assert_awaited_once()


def test_microphone_sensor_reports_only_current_boolean_flag(coordinator):
    entity = binary_sensor.CitationMicrophoneMuted(coordinator)
    assert not entity.available
    assert entity.is_on is None
    for value in (False, True):
        coordinator.data = replace(
            coordinator.data, settings={PATH_MICROPHONE_MUTE: value}
        )
        assert entity.available
        assert entity.is_on is value
    coordinator.data = replace(coordinator.data, settings={PATH_MICROPHONE_MUTE: 1})
    assert not entity.available
    assert entity.is_on is None
    coordinator.client.async_set_value.assert_not_called()


async def test_next_source_button_uses_verified_coordinator_route(coordinator):
    await CitationNextSourceButton(coordinator).async_press()
    coordinator.async_next_source.assert_awaited_once()
    coordinator.client.async_next_source.assert_not_awaited()


@pytest.mark.parametrize(
    "options,expected",
    [
        ({}, False),
        ({"Aux": "aux"}, False),
        ({"Aux": "aux", "DAB": "dab"}, True),
    ],
)
def test_next_source_button_requires_multiple_verified_inputs(
    coordinator, options, expected
):
    coordinator.source_controller.options = options
    button = CitationNextSourceButton(coordinator)
    assert button.available is expected
    coordinator.last_update_success = False
    assert not button.available
