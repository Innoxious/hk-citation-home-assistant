"""Number entities for Harman Kardon Citation device settings."""

from __future__ import annotations

from dataclasses import dataclass
from math import isclose, isfinite

from homeassistant.components.number import (
    NumberDeviceClass,
    NumberEntity,
    NumberEntityDescription,
    NumberMode,
)
from homeassistant.const import PERCENTAGE, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import CitationNumberSetting
from .const import (
    PATH_ALERTS_MINIMUM_VOLUME,
    PATH_ALERTS_SNOOZE_TIME,
    PATH_DISPLAY_BRIGHTNESS,
    PATH_MAX_BOOT_VOLUME,
    PATH_MAX_VOLUME,
)
from .coordinator import CitationConfigEntry, CitationCoordinator
from .entity import CitationEntity, async_add_discovered_entities


@dataclass(frozen=True, kw_only=True)
class CitationNumberEntityDescription(NumberEntityDescription):
    """Describe a writable Citation numeric setting."""

    path: str


NUMBER_DESCRIPTIONS = (
    CitationNumberEntityDescription(
        key="alarm_minimum_volume",
        translation_key="alarm_minimum_volume",
        icon="mdi:volume-medium",
        native_unit_of_measurement=PERCENTAGE,
        mode=NumberMode.SLIDER,
        path=PATH_ALERTS_MINIMUM_VOLUME,
    ),
    CitationNumberEntityDescription(
        key="alarm_snooze_duration",
        translation_key="alarm_snooze_duration",
        icon="mdi:alarm-snooze",
        device_class=NumberDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        mode=NumberMode.SLIDER,
        path=PATH_ALERTS_SNOOZE_TIME,
    ),
    CitationNumberEntityDescription(
        key="display_brightness",
        translation_key="display_brightness",
        icon="mdi:brightness-6",
        mode=NumberMode.SLIDER,
        entity_category=EntityCategory.CONFIG,
        path=PATH_DISPLAY_BRIGHTNESS,
    ),
    CitationNumberEntityDescription(
        key="maximum_volume",
        translation_key="maximum_volume",
        icon="mdi:volume-high",
        native_unit_of_measurement=PERCENTAGE,
        mode=NumberMode.SLIDER,
        entity_category=EntityCategory.CONFIG,
        path=PATH_MAX_VOLUME,
    ),
    CitationNumberEntityDescription(
        key="startup_volume",
        translation_key="startup_volume",
        icon="mdi:volume-medium",
        native_unit_of_measurement=PERCENTAGE,
        mode=NumberMode.SLIDER,
        entity_category=EntityCategory.CONFIG,
        path=PATH_MAX_BOOT_VOLUME,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: CitationConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up supported Citation number entities."""
    coordinator = entry.runtime_data
    async_add_discovered_entities(
        coordinator,
        entry,
        async_add_entities,
        {
            description.key: (
                lambda description=description: (
                    description.path in coordinator.data.number_settings
                ),
                lambda description=description: CitationNumber(
                    coordinator, description
                ),
            )
            for description in NUMBER_DESCRIPTIONS
        },
    )


class CitationNumber(CitationEntity, NumberEntity):
    """A writable numeric Citation setting."""

    entity_description: CitationNumberEntityDescription

    def __init__(
        self,
        coordinator: CitationCoordinator,
        description: CitationNumberEntityDescription,
    ) -> None:
        """Initialize the number entity."""
        super().__init__(coordinator, description.key)
        self.entity_description = description
        # HA reads capability attributes even when an entity is unavailable.
        # Discovery normally supplies metadata immediately; retain valid defaults
        # for an entity constructed before its first successful optional read.
        self._native_limits = (0.0, 100.0, 1.0)
        self._cache_native_limits()

    def _cache_native_limits(self) -> tuple[float, float, float]:
        """Keep the last supported bounds/step through transient read failures."""
        if (setting := self._setting) is not None:
            self._native_limits = (
                setting.native_min_value,
                setting.native_max_value,
                setting.native_step,
            )
        return self._native_limits

    @property
    def available(self) -> bool:
        """Return whether this numeric setting is available."""
        return super().available and self._setting is not None

    @property
    def _setting(self) -> CitationNumberSetting | None:
        """Return the current setting metadata."""
        return self.coordinator.data.number_settings.get(self.entity_description.path)

    @property
    def native_value(self) -> int | float | None:
        """Return the current setting value."""
        setting = self._setting
        return None if setting is None else setting.value

    @property
    def native_min_value(self) -> float:
        """Return the setting minimum from device metadata."""
        return self._cache_native_limits()[0]

    @property
    def native_max_value(self) -> float:
        """Return the setting maximum from device metadata."""
        return self._cache_native_limits()[1]

    @property
    def native_step(self) -> float:
        """Return the setting step from device metadata."""
        return self._cache_native_limits()[2]

    async def async_set_native_value(self, value: float) -> None:
        """Write the setting and refresh state."""
        setting = self._setting
        if not self.available or setting is None:
            raise HomeAssistantError("The Citation numeric setting is unavailable")
        if (
            isinstance(value, bool)
            or not isinstance(value, int | float)
            or not isfinite(value)
        ):
            raise HomeAssistantError("The Citation numeric value must be finite")
        if not setting.native_min_value <= value <= setting.native_max_value:
            raise HomeAssistantError(
                "The Citation numeric value is outside the supported range"
            )
        steps = (value - setting.native_min_value) / setting.native_step
        if not isclose(steps, round(steps), abs_tol=1e-8):
            raise HomeAssistantError(
                "The Citation numeric value does not match the supported step"
            )
        if isinstance(setting.value, int):
            if not isclose(value, round(value), abs_tol=1e-8):
                raise HomeAssistantError(
                    "The Citation numeric setting requires a whole number"
                )
            write_value: int | float = round(value)
        else:
            write_value = value
        await self.async_run_command(
            self.coordinator.client.async_set_verified_value(
                self.entity_description.path, write_value
            )
        )
        await self.coordinator.async_request_refresh()
