"""Sensors for Harman Kardon Citation devices."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, ClassVar

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import CitationAlerts, CitationNightMode, parse_alert_time
from .coordinator import CitationConfigEntry, CitationCoordinator
from .entity import CitationEntity, CitationHealthEntity, async_add_discovered_entities


@dataclass(frozen=True, kw_only=True)
class CitationNightModeSensorDescription(SensorEntityDescription):
    """Describe a Google Cast night-mode sensor."""

    value_fn: Callable[[CitationNightMode], Any]


@dataclass(frozen=True, kw_only=True)
class CitationUrlSensorDescription(SensorEntityDescription):
    """Describe a device web URL sensor."""

    value_fn: Callable[[CitationCoordinator], str]


SENSOR_DESCRIPTIONS = (
    CitationNightModeSensorDescription(
        key="night_mode_display_brightness",
        translation_key="night_mode_display_brightness",
        icon="mdi:brightness-6",
        native_unit_of_measurement=PERCENTAGE,
        value_fn=lambda value: round(value.led_brightness * 100),
    ),
    CitationNightModeSensorDescription(
        key="night_mode_max_volume",
        translation_key="night_mode_max_volume",
        icon="mdi:volume-high",
        native_unit_of_measurement=PERCENTAGE,
        value_fn=lambda value: round(value.volume * 100),
    ),
    CitationNightModeSensorDescription(
        key="night_mode_start",
        translation_key="night_mode_start",
        icon="mdi:clock-start",
        value_fn=lambda value: value.start_time,
    ),
    CitationNightModeSensorDescription(
        key="night_mode_end",
        translation_key="night_mode_end",
        icon="mdi:clock-end",
        value_fn=lambda value: value.end_time,
    ),
)

URL_SENSOR_DESCRIPTIONS = (
    CitationUrlSensorDescription(
        key="webclient_url",
        translation_key="webclient_url",
        icon="mdi:web",
        value_fn=lambda coordinator: coordinator.client.webclient_url,
    ),
    CitationUrlSensorDescription(
        key="main_page_url",
        translation_key="main_page_url",
        icon="mdi:web-box",
        value_fn=lambda coordinator: coordinator.client.main_page_url,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: CitationConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Citation sensors."""
    coordinator = entry.runtime_data
    entities: list[CitationEntity] = [
        CitationGroupSensor(coordinator),
        CitationGroupRoleSensor(coordinator),
        CitationStereoChannelSensor(coordinator),
        CitationClockOffsetSensor(coordinator),
        CitationLastSuccessfulContactSensor(coordinator),
        *(
            CitationUrlSensor(coordinator, description)
            for description in URL_SENSOR_DESCRIPTIONS
        ),
    ]
    async_add_entities(entities)
    candidates = {
        "alarms": (
            lambda: coordinator.data.alerts.available,
            lambda: CitationNextAlarmSensor(coordinator),
        ),
        "enabled_alarm_count": (
            lambda: coordinator.data.alerts.available,
            lambda: CitationEnabledAlarmCountSensor(coordinator),
        ),
        "alarm_status": (
            lambda: coordinator.data.alerts.available,
            lambda: CitationAlarmStatusSensor(coordinator),
        ),
        "active_timer_count": (
            lambda: coordinator.data.alerts.available,
            lambda: CitationActiveTimerCountSensor(coordinator),
        ),
        "next_timer": (
            lambda: coordinator.data.alerts.available,
            lambda: CitationNextTimerSensor(coordinator),
        ),
    }
    candidates.update(
        {
            description.key: (
                lambda: coordinator.data.night_mode is not None,
                lambda description=description: CitationNightModeSensor(
                    coordinator, description
                ),
            )
            for description in SENSOR_DESCRIPTIONS
        }
    )
    async_add_discovered_entities(coordinator, entry, async_add_entities, candidates)


class CitationClockOffsetSensor(CitationHealthEntity, SensorEntity):
    """Report HA-minus-speaker seconds estimated from existing HTTP responses."""

    _attr_translation_key = "clock_offset"
    _attr_icon = "mdi:clock-alert-outline"
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: CitationCoordinator) -> None:
        super().__init__(coordinator, "clock_offset")

    @property
    def native_value(self) -> float | None:
        health = self.coordinator.health
        if not health.connected or not health.clock_sample_fresh:
            return None
        return health.clock_offset_seconds

    @property
    def extra_state_attributes(self) -> dict[str, str]:
        return {
            "source": "HTTP Date",
            "positive_offset": "speaker behind Home Assistant",
        }


class CitationLastSuccessfulContactSensor(CitationHealthEntity, SensorEntity):
    """Keep the last successful state read or event heartbeat during an outage."""

    _attr_translation_key = "last_successful_contact"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: CitationCoordinator) -> None:
        super().__init__(coordinator, "last_successful_contact")

    @property
    def native_value(self) -> datetime | None:
        return self.coordinator.health.last_successful_contact


class CitationMultizoneSensor(CitationEntity, SensorEntity):
    """Base class for a value from the Cast multizone state."""

    @property
    def available(self) -> bool:
        """Return whether the multizone endpoint is available."""
        return super().available and self.coordinator.data.multizone.available


class CitationGroupSensor(CitationMultizoneSensor):
    """Report the device's unambiguous Cast group."""

    _attr_translation_key = "group"
    _attr_icon = "mdi:speaker-multiple"

    def __init__(self, coordinator: CitationCoordinator) -> None:
        """Initialize the group sensor."""
        super().__init__(coordinator, "group")

    @property
    def native_value(self) -> str | None:
        """Return the selected group name."""
        membership = self.coordinator.data.multizone.selected
        return membership.name if membership is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return group identifiers and ambiguous memberships."""
        memberships = self.coordinator.data.multizone.memberships
        attributes: dict[str, Any] = {"membership_count": len(memberships)}
        if len(memberships) == 1:
            attributes["group_uuid"] = memberships[0].uuid
        elif len(memberships) > 1:
            attributes["group_names"] = [item.name for item in memberships]
            attributes["group_uuids"] = [item.uuid for item in memberships]
        return attributes


class CitationGroupRoleSensor(CitationMultizoneSensor):
    """Report the device's role in its Cast group."""

    _attr_translation_key = "group_role"
    _attr_icon = "mdi:account-network"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options: ClassVar[list[str]] = [
        "ungrouped",
        "leader",
        "follower",
        "unknown",
        "ambiguous",
    ]

    def __init__(self, coordinator: CitationCoordinator) -> None:
        """Initialize the group-role sensor."""
        super().__init__(coordinator, "group_role")

    @property
    def native_value(self) -> str:
        """Return the current group role."""
        memberships = self.coordinator.data.multizone.memberships
        if not memberships:
            return "ungrouped"
        if len(memberships) > 1:
            return "ambiguous"
        return memberships[0].role.value


class CitationStereoChannelSensor(CitationMultizoneSensor):
    """Report a confirmed multichannel group assignment."""

    _attr_translation_key = "stereo_channel"
    _attr_icon = "mdi:speaker"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options: ClassVar[list[str]] = ["left", "right", "mono"]

    def __init__(self, coordinator: CitationCoordinator) -> None:
        """Initialize the stereo-channel sensor."""
        super().__init__(coordinator, "stereo_channel")

    @property
    def native_value(self) -> str | None:
        """Return a channel only when Cast confirms a multichannel group."""
        membership = self.coordinator.data.multizone.selected
        if (
            membership is None
            or not membership.multichannel
            or membership.channel not in self._attr_options
        ):
            return None
        return membership.channel


class CitationAlarmSensor(CitationEntity, SensorEntity):
    """Base class for alarm data from the alerts payload."""

    @property
    def available(self) -> bool:
        """Return whether the alerts payload is available."""
        return super().available and self.coordinator.data.alerts.available


def _alarm_state_counts(alerts: CitationAlerts) -> dict[str, int]:
    """Return counts of raw alarm states."""
    return dict(
        Counter(
            str(alarm.get("state", "unknown")).casefold()
            for alarm in alerts.alarms
            if isinstance(alarm, dict)
        )
    )


def _alerts_attributes(alerts: CitationAlerts) -> dict[str, Any]:
    """Return alarm summary attributes."""
    attributes: dict[str, Any] = {
        "alarm_count": len(alerts.alarms),
        "enabled_alarm_count": alerts.enabled_alarm_count,
        "timer_count": len(alerts.timers),
        "states": _alarm_state_counts(alerts),
    }
    return attributes


class CitationNextAlarmSensor(CitationAlarmSensor):
    """Expose the next active alarm as a timestamp."""

    _attr_translation_key = "next_alarm"
    _attr_icon = "mdi:alarm"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator: CitationCoordinator) -> None:
        """Initialize the next-alarm sensor."""
        super().__init__(coordinator, "next_alarm")

    @property
    def native_value(self) -> Any:
        """Return the next active alarm time."""
        alarm = self.coordinator.data.alerts.next_alarm
        if alarm is None:
            return None
        timezone = (
            self.coordinator.device.timezone or self.coordinator.hass.config.time_zone
        )
        return parse_alert_time(alarm.get("nextFireTime"), timezone)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the next alarm details."""
        alerts = self.coordinator.data.alerts
        attributes = _alerts_attributes(alerts)
        alarm = alerts.next_alarm
        if alarm is not None:
            attributes.update(
                {
                    key: alarm[key]
                    for key in (
                        "id",
                        "name",
                        "title",
                        "state",
                        "enabled",
                        "recurrence",
                        "fireTime",
                        "informativeOnly",
                        "isMediaAlarm",
                    )
                    if key in alarm
                }
            )
        return attributes


class CitationEnabledAlarmCountSensor(CitationAlarmSensor):
    """Expose the number of enabled alarms."""

    _attr_translation_key = "enabled_alarm_count"
    _attr_icon = "mdi:alarm-check"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: CitationCoordinator) -> None:
        """Initialize the enabled-alarm-count sensor."""
        super().__init__(coordinator, "enabled_alarm_count")

    @property
    def native_value(self) -> int:
        """Return the enabled alarm count."""
        return self.coordinator.data.alerts.enabled_alarm_count

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return alarm summary details."""
        return _alerts_attributes(self.coordinator.data.alerts)


class CitationAlarmStatusSensor(CitationAlarmSensor):
    """Expose an aggregate alarm status."""

    _attr_translation_key = "alarm_status"
    _attr_icon = "mdi:alarm-light"

    def __init__(self, coordinator: CitationCoordinator) -> None:
        """Initialize the alarm-status sensor."""
        super().__init__(coordinator, "alarm_status")

    @property
    def native_value(self) -> str:
        """Return the current aggregate alarm status."""
        return self.coordinator.data.alerts.status

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return concise alarm and timer summaries."""
        return _alerts_attributes(self.coordinator.data.alerts)


def _scheduled_timers(
    coordinator: CitationCoordinator,
) -> list[tuple[Any, dict[str, Any]]]:
    """Select timers with a real deadline, retaining ringing timers for dismissal."""
    timezone = coordinator.device.timezone or coordinator.hass.config.time_zone
    scheduled = []
    for timer in coordinator.data.alerts.timers:
        if not isinstance(timer, dict):
            continue
        state = timer.get("state")
        if not isinstance(state, str) or state.casefold() not in {"active", "ringing"}:
            continue
        if when := parse_alert_time(timer.get("fireTime"), timezone):
            when = when.astimezone(UTC)
            # Timer duration follows the speaker clock. Present its deadline on
            # HA's clock so a slow speaker does not show an expired countdown.
            device_time = getattr(
                getattr(coordinator, "client", None), "device_time", None
            )
            if isinstance(device_time, datetime) and device_time.tzinfo is not None:
                when += datetime.now(UTC) - device_time
            scheduled.append((when, timer))
    now = datetime.now(UTC)
    # Firmware can retain expired "active" records. Keep those available for
    # cleanup, but do not let them hide a running timer's countdown.
    return sorted(
        scheduled,
        key=lambda item: (
            0
            if str(item[1].get("state", "")).casefold() == "ringing"
            else 1
            if item[0] > now
            else 2,
            item[0],
        ),
    )


class CitationActiveTimerCountSensor(CitationAlarmSensor):
    """Expose active and ringing timers with valid stored deadlines."""

    _attr_translation_key = "active_timer_count"
    _attr_icon = "mdi:timer-outline"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: CitationCoordinator) -> None:
        super().__init__(coordinator, "active_timer_count")

    @property
    def native_value(self) -> int:
        return len(_scheduled_timers(self.coordinator))


class CitationNextTimerSensor(CitationAlarmSensor):
    """Report a timer deadline; HA can display the countdown without extra polls."""

    _attr_translation_key = "next_timer"
    _attr_icon = "mdi:timer-sand"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator: CitationCoordinator) -> None:
        super().__init__(coordinator, "next_timer")

    @property
    def native_value(self) -> Any:
        scheduled = _scheduled_timers(self.coordinator)
        return scheduled[0][0] if scheduled else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        scheduled = _scheduled_timers(self.coordinator)
        if not scheduled:
            return {}
        timer = scheduled[0][1]
        return {
            key: timer[key]
            for key in ("id", "name", "state", "duration")
            if key in timer
        }


class CitationUrlSensor(CitationEntity, SensorEntity):
    """Expose a Citation device web interface URL."""

    entity_description: CitationUrlSensorDescription
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        coordinator: CitationCoordinator,
        description: CitationUrlSensorDescription,
    ) -> None:
        """Initialize the URL sensor."""
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> str:
        """Return the web URL."""
        return self.entity_description.value_fn(self.coordinator)


class CitationNightModeSensor(CitationEntity, SensorEntity):
    """A value from the Google Cast night-mode configuration."""

    entity_description: CitationNightModeSensorDescription

    def __init__(
        self,
        coordinator: CitationCoordinator,
        description: CitationNightModeSensorDescription,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def available(self) -> bool:
        """Return whether the optional night-mode feature has current data."""
        return super().available and self.coordinator.data.night_mode is not None

    @property
    def native_value(self) -> Any:
        """Return the current night-mode value."""
        night_mode = self.coordinator.data.night_mode
        if night_mode is None:
            return None
        return self.entity_description.value_fn(night_mode)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Expose scheduled weekdays on the start-time sensor."""
        if self.entity_description.key != "night_mode_start":
            return None
        night_mode = self.coordinator.data.night_mode
        if night_mode is None:
            return None
        return {"days": list(night_mode.days)}
