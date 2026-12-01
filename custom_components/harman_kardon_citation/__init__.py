"""Harman Kardon Citation integration."""

from __future__ import annotations

from homeassistant.const import CONF_HOST, CONF_PORT, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import CitationApiClient
from .const import DEFAULT_PORT
from .coordinator import CitationConfigEntry, CitationCoordinator
from .health import async_remove_health
from .services import async_setup_services, async_unload_services

PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.MEDIA_PLAYER,
    Platform.NUMBER,
    Platform.SENSOR,
    Platform.SWITCH,
]


async def async_setup_entry(hass: HomeAssistant, entry: CitationConfigEntry) -> bool:
    """Set up a Citation device from a config entry."""
    client = CitationApiClient(
        entry.data[CONF_HOST],
        async_get_clientsession(hass),
        entry.data.get(CONF_PORT, DEFAULT_PORT),
    )
    coordinator = CitationCoordinator(hass, entry, client)
    try:
        await coordinator.async_config_entry_first_refresh()
        entry.runtime_data = coordinator
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        coordinator.async_start_events()
        async_setup_services(hass)
    except ConfigEntryNotReady:
        # The passive outage grace period survives HA's normal setup retries.
        await coordinator.async_shutdown()
        raise
    except BaseException:
        await coordinator.async_shutdown()
        coordinator.health.async_close()
        raise
    return True


async def async_unload_entry(hass: HomeAssistant, entry: CitationConfigEntry) -> bool:
    """Unload a Citation config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_shutdown()
        entry.runtime_data.health.async_close()
        async_unload_services(hass, entry.entry_id)
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: CitationConfigEntry) -> None:
    """Remove notices even for an entry that never completed setup."""
    async_remove_health(hass, entry)
