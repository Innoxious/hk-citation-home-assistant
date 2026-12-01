"""Exercise alarm actions through HA's real service and device registries."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError, ServiceNotFound
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.harman_kardon_citation import (
    async_setup_entry,
    async_unload_entry,
)
from custom_components.harman_kardon_citation.api import (
    CitationApiClient,
    CitationConnectionError,
    CitationDevice,
    CitationInvalidResponseError,
)
from custom_components.harman_kardon_citation.const import DOMAIN
from custom_components.harman_kardon_citation.coordinator import CitationCoordinator
from custom_components.harman_kardon_citation.services import (
    SERVICES,
    async_setup_services,
    async_unload_services,
)

ALARM_ID = "01234567-89ab-cdef-0123-456789abcdef"


def _loaded_device(hass, *, serial="test-serial", state=ConfigEntryState.LOADED):
    """Create an actual config-entry/device relationship without network setup."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=serial,
        data={"host": "192.0.2.10"},
        state=state,
    )
    entry.add_to_hass(hass)
    client = MagicMock(spec=CitationApiClient)
    client.host = "192.0.2.10"
    coordinator = CitationCoordinator(hass, entry, client)
    coordinator.device = CitationDevice(
        name="Test Oasis",
        model="Citation Oasis",
        serial_number=serial,
        mac_address="00:11:22:33:44:55",
        software_version="1.0",
        timezone="Pacific/Auckland",
    )
    coordinator.last_update_success = True
    coordinator.async_request_refresh = AsyncMock()
    coordinator.async_shutdown = AsyncMock()
    entry.runtime_data = coordinator
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, serial)},
    )
    return SimpleNamespace(entry=entry, coordinator=coordinator, device=device)


@pytest.fixture
def alarm_services(hass):
    """Only replace alarm transactions; let HA validate and dispatch every call."""
    target = _loaded_device(hass)
    with patch(
        "custom_components.harman_kardon_citation.services.CitationAlarmManager",
        autospec=True,
    ) as manager_type:
        manager = manager_type.return_value
        manager.async_create.return_value = {
            "alarm_id": ALARM_ID,
            "name": "Wake up",
            "time": "07:30",
            "repeat": "daily",
            "persisted": True,
        }
        manager.async_update.return_value = {
            "alarm_id": ALARM_ID,
            "time": "08:00",
            "persisted": True,
        }
        manager.async_remove.return_value = {
            "alarm_id": ALARM_ID,
            "removed": True,
            "persisted": True,
        }
        async_setup_services(hass)
        yield SimpleNamespace(target=target, manager=manager, manager_type=manager_type)
        async_unload_services(hass, target.entry.entry_id)


async def _call(hass, service, data, *, response=True):
    return await hass.services.async_call(
        DOMAIN,
        service,
        data,
        blocking=True,
        return_response=response,
    )


async def test_services_register_and_resolve_selected_device(hass, alarm_services):
    assert all(hass.services.has_service(DOMAIN, service) for service in SERVICES)
    response = await _call(
        hass,
        "create_alarm",
        {
            "device_id": alarm_services.target.device.id,
            "name": "Wake up",
            "time": "07:30",
            "repeat": "daily",
        },
    )
    alarm_services.manager_type.assert_called_once_with(
        alarm_services.target.coordinator.client, "Pacific/Auckland"
    )
    alarm_services.manager.async_create.assert_awaited_once_with(
        "Wake up", "07:30", "daily"
    )
    assert response == alarm_services.manager.async_create.return_value
    assert response["persisted"] is True
    alarm_services.target.coordinator.async_request_refresh.assert_awaited_once()


async def test_create_defaults_and_optional_response(hass, alarm_services):
    response = await _call(
        hass,
        "create_alarm",
        {
            "device_id": alarm_services.target.device.id,
            "time": "07:30",
        },
        response=False,
    )
    assert response is None
    alarm_services.manager.async_create.assert_awaited_once_with(
        "Home Assistant alarm",
        "07:30",
        "once",
    )


async def test_update_routes_named_fields_and_returns_persistence(hass, alarm_services):
    response = await _call(
        hass,
        "update_alarm",
        {
            "device_id": alarm_services.target.device.id,
            "alarm_id": ALARM_ID,
            "time": "08:00",
            "name": "Morning",
            "repeat": "daily",
        },
    )
    alarm_services.manager.async_update.assert_awaited_once_with(
        ALARM_ID,
        name="Morning",
        alarm_time="08:00",
        repeat="daily",
    )
    assert response == alarm_services.manager.async_update.return_value
    alarm_services.target.coordinator.async_request_refresh.assert_awaited_once()


async def test_remove_routes_id_and_returns_persistence(hass, alarm_services):
    response = await _call(
        hass,
        "remove_alarm",
        {
            "device_id": alarm_services.target.device.id,
            "alarm_id": ALARM_ID,
        },
    )
    alarm_services.manager.async_remove.assert_awaited_once_with(ALARM_ID)
    assert response == {"alarm_id": ALARM_ID, "removed": True, "persisted": True}
    alarm_services.target.coordinator.async_request_refresh.assert_awaited_once()


async def test_registration_is_idempotent_and_keeps_existing_managers(
    hass, alarm_services
):
    data = {"device_id": alarm_services.target.device.id, "time": "07:30"}
    await _call(hass, "create_alarm", data)
    cached = hass.data[DOMAIN]["alarm_managers"][alarm_services.target.entry.entry_id]
    async_setup_services(hass)
    assert (
        hass.data[DOMAIN]["alarm_managers"][alarm_services.target.entry.entry_id]
        is cached
    )
    await _call(hass, "create_alarm", data)
    assert alarm_services.manager.async_create.await_count == 2


async def test_missing_device_rejected_before_transaction(hass, alarm_services):
    with pytest.raises(HomeAssistantError, match="does not exist"):
        await _call(
            hass, "create_alarm", {"device_id": "not-a-device", "time": "07:30"}
        )
    alarm_services.manager.async_create.assert_not_awaited()


async def test_unrelated_device_cannot_target_citation_entry(hass, alarm_services):
    entry = MockConfigEntry(domain="unrelated", data={})
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={("unrelated", "private-id")},
    )
    with pytest.raises(HomeAssistantError, match="one loaded Citation device"):
        await _call(hass, "create_alarm", {"device_id": device.id, "time": "07:30"})
    alarm_services.manager.async_create.assert_not_awaited()


async def test_multiple_loaded_entries_on_one_device_refused(hass, alarm_services):
    other = _loaded_device(hass, serial="other-serial")
    # Modern HA has one owner per device; emulate a legacy ambiguous entry only
    # at lookup, keeping service dispatch and config-entry resolution real.
    device = SimpleNamespace(
        config_entries={
            alarm_services.target.entry.entry_id,
            other.entry.entry_id,
        }
    )
    with patch.object(dr.async_get(hass), "async_get", return_value=device):
        with pytest.raises(HomeAssistantError, match="one loaded Citation device"):
            await _call(
                hass,
                "create_alarm",
                {
                    "device_id": alarm_services.target.device.id,
                    "time": "07:30",
                },
            )
    alarm_services.manager.async_create.assert_not_awaited()


async def test_entry_not_loaded_rejected_before_transaction(hass, alarm_services):
    offline = _loaded_device(
        hass, serial="offline-serial", state=ConfigEntryState.SETUP_RETRY
    )
    with pytest.raises(HomeAssistantError, match="one loaded Citation device"):
        await _call(
            hass, "create_alarm", {"device_id": offline.device.id, "time": "07:30"}
        )
    alarm_services.manager.async_create.assert_not_awaited()


@pytest.mark.parametrize("runtime", ["failed-update", "wrong-runtime"])
async def test_unavailable_coordinator_rejected_before_transaction(
    hass, alarm_services, runtime
):
    if runtime == "failed-update":
        alarm_services.target.coordinator.last_update_success = False
    else:
        alarm_services.target.entry.runtime_data = object()
    with pytest.raises(HomeAssistantError, match="unavailable"):
        await _call(
            hass,
            "create_alarm",
            {
                "device_id": alarm_services.target.device.id,
                "time": "07:30",
            },
        )
    alarm_services.manager.async_create.assert_not_awaited()
    alarm_services.target.coordinator.async_request_refresh.assert_not_awaited()


@pytest.mark.parametrize(
    "service,method",
    [
        ("update_alarm", "async_update"),
        ("remove_alarm", "async_remove"),
    ],
)
async def test_google_owned_alarm_error_surfaces_to_caller(
    hass, alarm_services, service, method
):
    getattr(alarm_services.manager, method).side_effect = CitationInvalidResponseError(
        "Google Assistant-owned alarms cannot be edited by this integration"
    )
    with pytest.raises(HomeAssistantError, match="Google Assistant-owned"):
        await _call(
            hass,
            service,
            {
                "device_id": alarm_services.target.device.id,
                "alarm_id": ALARM_ID,
                **({"time": "08:00"} if service == "update_alarm" else {}),
            },
        )
    alarm_services.target.coordinator.async_request_refresh.assert_not_awaited()


@pytest.mark.parametrize(
    "error",
    [
        CitationConnectionError("offline"),
        CitationInvalidResponseError("Alarm save was not confirmed in stored alerts"),
        ValueError("Alarm time is invalid"),
        TypeError("Malformed alarm data"),
    ],
)
async def test_transaction_errors_become_ha_service_errors(hass, alarm_services, error):
    alarm_services.manager.async_create.side_effect = error
    with pytest.raises(HomeAssistantError, match=str(error)):
        await _call(
            hass,
            "create_alarm",
            {
                "device_id": alarm_services.target.device.id,
                "time": "07:30",
            },
        )
    alarm_services.target.coordinator.async_request_refresh.assert_not_awaited()


@pytest.mark.parametrize(
    "invalid_id",
    [
        "not-a-uuid",
        "../accept",
        ALARM_ID + "&repeat=1",
        ALARM_ID + "/remove",
        ALARM_ID + "?id=other",
        ALARM_ID + "\n",
        "",
        [ALARM_ID],
    ],
)
@pytest.mark.parametrize("service", ["update_alarm", "remove_alarm"])
async def test_alarm_id_schema_rejects_path_injection(
    hass, alarm_services, invalid_id, service
):
    with pytest.raises(vol.Invalid):
        await _call(
            hass,
            service,
            {
                "device_id": alarm_services.target.device.id,
                "alarm_id": invalid_id,
                **({"time": "08:00"} if service == "update_alarm" else {}),
            },
        )
    alarm_services.manager.async_update.assert_not_awaited()
    alarm_services.manager.async_remove.assert_not_awaited()


@pytest.mark.parametrize(
    "updates",
    [
        {"device_id": ["one", "two"]},
        {"device_id": {"target": "one"}},
        {"time": "24:00"},
        {"time": "7:30"},
        {"time": "07:60"},
        {"time": "07:30:00"},
        {"repeat": "invalid"},
        {"name": ""},
        {"name": "a" * 81},
        {"entity_id": ["sensor.one", "sensor.two"]},
    ],
)
async def test_create_schema_rejects_invalid_fields_and_multiple_targets(
    hass, alarm_services, updates
):
    data = {"device_id": alarm_services.target.device.id, "time": "07:30"}
    data.update(updates)
    with pytest.raises(vol.Invalid):
        await _call(hass, "create_alarm", data)
    alarm_services.manager.async_create.assert_not_awaited()


async def test_unload_removes_service_registration_and_cached_manager(
    hass, alarm_services
):
    await _call(
        hass,
        "create_alarm",
        {
            "device_id": alarm_services.target.device.id,
            "time": "07:30",
        },
    )
    assert hass.data[DOMAIN]["alarm_managers"]
    async_unload_services(hass, alarm_services.target.entry.entry_id)
    assert not any(hass.services.has_service(DOMAIN, service) for service in SERVICES)
    assert DOMAIN not in hass.data
    with pytest.raises(ServiceNotFound):
        await _call(
            hass,
            "create_alarm",
            {
                "device_id": alarm_services.target.device.id,
                "time": "07:30",
            },
        )


async def test_unload_one_entry_preserves_actions_for_other_loaded_device(
    hass, alarm_services
):
    other = _loaded_device(hass, serial="other-serial")
    for device in (alarm_services.target.device, other.device):
        await _call(hass, "create_alarm", {"device_id": device.id, "time": "07:30"})
    async_unload_services(hass, alarm_services.target.entry.entry_id)
    assert all(hass.services.has_service(DOMAIN, service) for service in SERVICES)
    managers = hass.data[DOMAIN]["alarm_managers"]
    assert alarm_services.target.entry.entry_id not in managers
    assert other.entry.entry_id in managers
    await _call(hass, "create_alarm", {"device_id": other.device.id, "time": "07:30"})


async def test_integration_unload_hook_removes_services_only_after_platform_success(
    hass, alarm_services
):
    with patch.object(
        hass.config_entries, "async_unload_platforms", AsyncMock(return_value=False)
    ):
        assert not await async_unload_entry(hass, alarm_services.target.entry)
    assert all(hass.services.has_service(DOMAIN, service) for service in SERVICES)
    alarm_services.target.coordinator.async_shutdown.assert_not_awaited()
    with patch.object(
        hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)
    ):
        assert await async_unload_entry(hass, alarm_services.target.entry)
    alarm_services.target.coordinator.async_shutdown.assert_awaited_once()
    assert not any(hass.services.has_service(DOMAIN, service) for service in SERVICES)


async def test_integration_setup_hook_registers_actions_after_platforms(hass):
    target = _loaded_device(hass)
    target.coordinator.async_config_entry_first_refresh = AsyncMock()
    target.coordinator.async_start_events = MagicMock()
    assert not any(hass.services.has_service(DOMAIN, service) for service in SERVICES)
    with (
        patch(
            "custom_components.harman_kardon_citation.CitationApiClient",
            return_value=target.coordinator.client,
        ),
        patch(
            "custom_components.harman_kardon_citation.CitationCoordinator",
            return_value=target.coordinator,
        ),
        patch.object(
            hass.config_entries, "async_forward_entry_setups", AsyncMock()
        ) as platforms,
    ):
        assert await async_setup_entry(hass, target.entry)
    target.coordinator.async_config_entry_first_refresh.assert_awaited_once()
    platforms.assert_awaited_once()
    target.coordinator.async_start_events.assert_called_once()
    assert all(hass.services.has_service(DOMAIN, service) for service in SERVICES)
    async_unload_services(hass, target.entry.entry_id)


async def test_alarm_manager_uses_device_timezone_and_refreshes_it(
    hass, alarm_services
):
    data = {"device_id": alarm_services.target.device.id, "time": "07:30"}
    await _call(hass, "create_alarm", data)
    assert alarm_services.manager.timezone == "Pacific/Auckland"
    alarm_services.target.coordinator.device = replace(
        alarm_services.target.coordinator.device,
        timezone="Europe/London",
    )
    await _call(hass, "create_alarm", data)
    assert alarm_services.manager.timezone == "Europe/London"


async def test_alarm_manager_falls_back_to_ha_timezone(hass, alarm_services):
    alarm_services.target.coordinator.device = replace(
        alarm_services.target.coordinator.device,
        timezone=None,
    )
    await _call(
        hass,
        "create_alarm",
        {
            "device_id": alarm_services.target.device.id,
            "time": "07:30",
        },
    )
    alarm_services.manager_type.assert_called_once_with(
        alarm_services.target.coordinator.client,
        hass.config.time_zone,
    )
    assert alarm_services.manager.timezone == hass.config.time_zone


@pytest.fixture
def timer_services(hass, alarm_services):
    with patch(
        "custom_components.harman_kardon_citation.services.CitationTimerManager",
        autospec=True,
    ) as factory:
        manager = factory.return_value
        manager.async_start.return_value = {
            "timer_id": ALARM_ID,
            "duration_seconds": 1800,
            "persisted": True,
        }
        manager.async_cancel.return_value = {
            "timer_id": ALARM_ID,
            "removed": True,
            "persisted": True,
        }
        yield SimpleNamespace(alarm=alarm_services, manager=manager, factory=factory)


async def test_timer_actions_share_alarm_transaction_lock_and_cache(
    hass, timer_services
):
    target = timer_services.alarm.target
    result = await _call(
        hass, "start_timer", {"device_id": target.device.id, "duration_seconds": 1800}
    )
    timer_services.factory.assert_called_once_with(
        target.coordinator.client,
        "Pacific/Auckland",
        lock=timer_services.alarm.manager.transaction_lock,
    )
    timer_services.manager.async_start.assert_awaited_once_with(
        "Home Assistant timer", 1800
    )
    assert result["persisted"]
    result = await _call(
        hass, "cancel_timer", {"device_id": target.device.id, "timer_id": ALARM_ID}
    )
    timer_services.manager.async_cancel.assert_awaited_once_with(ALARM_ID)
    assert result["removed"]
    timer_services.factory.assert_called_once()
    assert target.coordinator.async_request_refresh.await_count == 2
    async_unload_services(hass, target.entry.entry_id)
    assert DOMAIN not in hass.data


@pytest.mark.parametrize("duration", [True, 1.5, "10", 0, -1, 86400])
async def test_timer_duration_schema_rejects_invalid_values(
    hass, timer_services, duration
):
    with pytest.raises(vol.Invalid):
        await _call(
            hass,
            "start_timer",
            {
                "device_id": timer_services.alarm.target.device.id,
                "duration_seconds": duration,
            },
        )
    timer_services.manager.async_start.assert_not_awaited()


async def test_timer_ownership_and_unverified_outcome_failures_surface(
    hass, timer_services
):
    timer_services.manager.async_cancel.side_effect = CitationInvalidResponseError(
        "Google Assistant-owned timers cannot be changed"
    )
    with pytest.raises(HomeAssistantError, match="Google Assistant-owned"):
        await _call(
            hass,
            "cancel_timer",
            {"device_id": timer_services.alarm.target.device.id, "timer_id": ALARM_ID},
        )
    timer_services.manager.async_start.side_effect = CitationConnectionError(
        "Timer may have started; inspect before retrying"
    )
    with pytest.raises(HomeAssistantError, match="inspect before retrying"):
        await _call(
            hass,
            "start_timer",
            {
                "device_id": timer_services.alarm.target.device.id,
                "duration_seconds": 1800,
            },
        )
    timer_services.alarm.target.coordinator.async_request_refresh.assert_not_awaited()


async def test_cached_timer_timezone_updates_with_device_metadata(hass, timer_services):
    target = timer_services.alarm.target
    await _call(
        hass, "start_timer", {"device_id": target.device.id, "duration_seconds": 1800}
    )
    target.coordinator.device = replace(
        target.coordinator.device, timezone="Europe/London"
    )
    await _call(
        hass, "cancel_timer", {"device_id": target.device.id, "timer_id": ALARM_ID}
    )
    assert timer_services.manager.timezone == "Europe/London"
