"""Button entities for Harman Kardon Citation devices."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import PATH_STANDBY
from .coordinator import CitationConfigEntry, CitationCoordinator
from .entity import CitationEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: CitationConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Citation button entities."""
    async_add_entities(
        [
            CitationStandbyButton(entry.runtime_data),
            CitationNextSourceButton(entry.runtime_data),
            CitationRefreshMetadataButton(entry.runtime_data),
        ]
    )


class CitationStandbyButton(CitationEntity, ButtonEntity):
    """Put a Citation device into network standby."""

    _attr_translation_key = "standby"
    _attr_icon = "mdi:power-sleep"

    def __init__(self, coordinator: CitationCoordinator) -> None:
        """Initialize the standby button."""
        super().__init__(coordinator, "standby")

    async def async_press(self) -> None:
        """Put the device into network standby."""
        await self.async_run_command(
            self.coordinator.client.async_activate(PATH_STANDBY)
        )


class CitationNextSourceButton(CitationEntity, ButtonEntity):
    """Cycle a Citation device to its next local source."""

    _attr_translation_key = "next_source"
    _attr_icon = "mdi:input"

    def __init__(self, coordinator: CitationCoordinator) -> None:
        """Initialize the source button."""
        super().__init__(coordinator, "next_source")

    @property
    def available(self) -> bool:
        """Offer cycling only when multiple verified local inputs are known."""
        return super().available and len(self.coordinator.source_controller.options) > 1

    async def async_press(self) -> None:
        """Cycle only the local inputs confirmed by source discovery."""
        await self.async_run_command(self.coordinator.async_next_source())
        await self.coordinator.async_request_refresh()


class CitationRefreshMetadataButton(CitationEntity, ButtonEntity):
    """Deliberately refresh cached identity, group and Cast night-mode metadata."""

    _attr_translation_key = "refresh_metadata"
    _attr_icon = "mdi:refresh"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: CitationCoordinator) -> None:
        """Initialize the metadata refresh button."""
        super().__init__(coordinator, "refresh_metadata")

    @property
    def available(self) -> bool:
        """Keep explicit identity/connection recovery available while loaded."""
        return True

    async def async_press(self) -> None:
        """Refresh metadata only on an explicit user request."""
        await self.async_run_command(
            self.coordinator.async_refresh_metadata(),
            allow_unavailable=True,
        )
