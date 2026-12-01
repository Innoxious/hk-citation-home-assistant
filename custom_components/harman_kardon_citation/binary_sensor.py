"""Binary sensors for Harman Kardon Citation devices."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import PATH_MICROPHONE_MUTE
from .coordinator import CitationConfigEntry, CitationCoordinator
from .entity import CitationEntity, CitationHealthEntity, async_add_discovered_entities


async def async_setup_entry(
    hass: HomeAssistant,
    entry: CitationConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Citation night-mode binary sensors."""
    coordinator = entry.runtime_data
    async_add_entities(
        [CitationConnection(coordinator), CitationEventListener(coordinator)]
    )
    async_add_discovered_entities(
        coordinator,
        entry,
        async_add_entities,
        {
            "microphone_muted": (
                lambda: isinstance(
                    coordinator.data.settings.get(PATH_MICROPHONE_MUTE), bool
                ),
                lambda: CitationMicrophoneMuted(coordinator),
            ),
            "night_mode_enabled": (
                lambda: coordinator.data.night_mode is not None,
                lambda: CitationNightModeEnabled(coordinator),
            ),
            "night_mode_do_not_disturb": (
                lambda: coordinator.data.night_mode is not None,
                lambda: CitationNightModeDoNotDisturb(coordinator),
            ),
        },
    )


class CitationConnection(CitationHealthEntity, BinarySensorEntity):
    """Report usable main-state connectivity independently of optional events."""

    _attr_translation_key = "connection"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: CitationCoordinator) -> None:
        super().__init__(coordinator, "connection")

    @property
    def is_on(self) -> bool:
        return self.coordinator.health.connected


class CitationEventListener(CitationHealthEntity, BinarySensorEntity):
    """Report whether local event polling has completed successfully."""

    _attr_translation_key = "event_listener"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: CitationCoordinator) -> None:
        super().__init__(coordinator, "event_listener")

    @property
    def is_on(self) -> bool:
        return self.coordinator.health.event_listener_connected


class CitationNightModeBinarySensor(CitationEntity, BinarySensorEntity):
    """A night-mode sensor with feature-specific availability."""

    @property
    def available(self) -> bool:
        """Return whether the optional night-mode feature has current data."""
        return super().available and self.coordinator.data.night_mode is not None


class CitationNightModeEnabled(CitationNightModeBinarySensor):
    """Report whether the Google night-mode schedule is enabled."""

    _attr_translation_key = "night_mode_enabled"
    _attr_icon = "mdi:weather-night"

    def __init__(self, coordinator: CitationCoordinator) -> None:
        """Initialize the binary sensor."""
        super().__init__(coordinator, "night_mode_enabled")

    @property
    def is_on(self) -> bool | None:
        """Return whether night mode is enabled."""
        night_mode = self.coordinator.data.night_mode
        return night_mode.enabled if night_mode is not None else None


class CitationNightModeDoNotDisturb(CitationNightModeBinarySensor):
    """Report the night-mode do-not-disturb setting."""

    _attr_translation_key = "night_mode_do_not_disturb"
    _attr_icon = "mdi:minus-circle-off"

    def __init__(self, coordinator: CitationCoordinator) -> None:
        """Initialize the binary sensor."""
        super().__init__(coordinator, "night_mode_do_not_disturb")

    @property
    def is_on(self) -> bool | None:
        """Return the do-not-disturb setting."""
        night_mode = self.coordinator.data.night_mode
        return night_mode.do_not_disturb if night_mode is not None else None


class CitationMicrophoneMuted(CitationEntity, BinarySensorEntity):
    """Read the speaker's reported microphone mute flag without writing it."""

    _attr_translation_key = "microphone_muted"
    _attr_icon = "mdi:microphone-off"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: CitationCoordinator) -> None:
        super().__init__(coordinator, "microphone_muted")

    @property
    def available(self) -> bool:
        return super().available and isinstance(
            self.coordinator.data.settings.get(PATH_MICROPHONE_MUTE),
            bool,
        )

    @property
    def is_on(self) -> bool | None:
        value = self.coordinator.data.settings.get(PATH_MICROPHONE_MUTE)
        return value if isinstance(value, bool) else None
