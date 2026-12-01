"""Switch entities for Harman Kardon Citation device settings."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import PATH_DAB_ALARM, PATH_TIME_FORMAT_24
from .coordinator import CitationConfigEntry, CitationCoordinator
from .entity import CitationEntity, async_add_discovered_entities


@dataclass(frozen=True, kw_only=True)
class CitationSwitchEntityDescription(SwitchEntityDescription):
    """Describe a writable Citation boolean setting."""

    path: str


SWITCH_DESCRIPTIONS = (
    CitationSwitchEntityDescription(
        key="dab_alarm",
        translation_key="dab_alarm",
        icon="mdi:alarm",
        path=PATH_DAB_ALARM,
    ),
    CitationSwitchEntityDescription(
        key="clock_24_hour",
        translation_key="clock_24_hour",
        icon="mdi:clock-digital",
        entity_category=EntityCategory.CONFIG,
        path=PATH_TIME_FORMAT_24,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: CitationConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up supported Citation switch entities."""
    coordinator = entry.runtime_data
    async_add_discovered_entities(
        coordinator,
        entry,
        async_add_entities,
        {
            description.key: (
                lambda description=description: isinstance(
                    coordinator.data.settings.get(description.path), bool
                ),
                lambda description=description: CitationSwitch(
                    coordinator, description
                ),
            )
            for description in SWITCH_DESCRIPTIONS
        },
    )


class CitationSwitch(CitationEntity, SwitchEntity):
    """A writable boolean Citation setting."""

    entity_description: CitationSwitchEntityDescription

    def __init__(
        self,
        coordinator: CitationCoordinator,
        description: CitationSwitchEntityDescription,
    ) -> None:
        """Initialize the switch entity."""
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def available(self) -> bool:
        """Return whether this boolean setting has current valid data."""
        return super().available and isinstance(
            self.coordinator.data.settings.get(self.entity_description.path), bool
        )

    @property
    def is_on(self) -> bool | None:
        """Return the current setting state."""
        value = self.coordinator.data.settings.get(self.entity_description.path)
        return value if isinstance(value, bool) else None

    async def async_turn_on(self, **kwargs) -> None:
        """Enable the setting."""
        await self._async_set_state(True)

    async def async_turn_off(self, **kwargs) -> None:
        """Disable the setting."""
        await self._async_set_state(False)

    async def _async_set_state(self, state: bool) -> None:
        """Write the setting and refresh state."""
        if not self.available:
            raise HomeAssistantError("The Citation switch is unavailable")
        await self.async_run_command(
            self.coordinator.client.async_set_verified_value(
                self.entity_description.path, state
            )
        )
        await self.coordinator.async_request_refresh()
