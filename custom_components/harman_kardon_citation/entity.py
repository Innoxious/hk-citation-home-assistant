"""Base entity for the Harman Kardon Citation integration."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from inspect import iscoroutine
from typing import Any

from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import (
    CONNECTION_NETWORK_MAC,
    DeviceInfo,
    format_mac,
)
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import CitationApiError
from .const import DOMAIN
from .coordinator import CitationCoordinator


class CitationEntity(CoordinatorEntity[CitationCoordinator]):
    """Base class for Citation entities."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: CitationCoordinator, unique_suffix: str) -> None:
        """Initialize a Citation entity."""
        super().__init__(coordinator)
        device = coordinator.device
        mac = format_mac(device.mac_address)
        self._attr_unique_id = f"{mac}_{unique_suffix}"

    @property
    def device_info(self) -> DeviceInfo:
        """Expose refreshed identity metadata while retaining stable identifiers."""
        device = self.coordinator.device
        mac = format_mac(device.mac_address)
        return DeviceInfo(
            identifiers={(DOMAIN, device.serial_number)},
            connections={(CONNECTION_NETWORK_MAC, mac)},
            name=device.name,
            manufacturer="Harman Kardon",
            model=device.model,
            serial_number=device.serial_number,
            sw_version=device.software_version,
            configuration_url=self.coordinator.client.configuration_url,
        )

    async def async_run_command(
        self,
        command: Awaitable[Any],
        *,
        allow_unavailable: bool = False,
    ) -> None:
        """Guard physical commands and surface protocol failures to HA callers."""
        if not allow_unavailable and not self.coordinator.last_update_success:
            # Callers pass unscheduled coroutine objects. Close a rejected one
            # so no operation starts and Python emits no unawaited warning.
            if iscoroutine(command):
                command.close()
            raise HomeAssistantError("The Citation device is unavailable")
        try:
            await command
        except CitationApiError as err:
            raise HomeAssistantError(
                "The Citation device could not complete the command"
            ) from err


class CitationHealthEntity(CitationEntity):
    """Update passive diagnostics separately from unchanged player snapshots."""

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            self.coordinator.health.async_add_listener(self.async_write_ha_state)
        )

    @property
    def available(self) -> bool:
        # Last contact and disconnected state stay useful during an outage.
        return not self.coordinator.health.closed


def async_add_discovered_entities(
    coordinator: CitationCoordinator,
    entry: Any,
    async_add_entities: AddConfigEntryEntitiesCallback,
    candidates: dict[str, tuple[Callable[[], bool], Callable[[], CitationEntity]]],
) -> None:
    """Add each optional entity once when its capability is first observed.

    A failed initial optional request is not evidence that the device lacks the
    feature. The platform listener is removed when the config entry unloads.
    """
    pending = dict(candidates)

    @callback
    def async_discover() -> None:
        entities = []
        for key, (supported, create) in tuple(pending.items()):
            if supported():
                entities.append(create())
                del pending[key]
        if entities:
            async_add_entities(entities)

    async_discover()
    if pending:
        entry.async_on_unload(coordinator.async_add_listener(async_discover))
