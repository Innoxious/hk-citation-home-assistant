"""Data coordinator for Harman Kardon Citation devices."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    CitationApiClient,
    CitationApiError,
    CitationDevice,
    CitationInvalidResponseError,
    CitationSnapshot,
)
from .const import (
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_TIMEOUT,
    DOMAIN,
    PATH_ALERTS,
    PATH_ALERTS_MINIMUM_VOLUME,
    PATH_ALERTS_SNOOZE_TIME,
    PATH_DAB_ALARM,
    PATH_DISPLAY_BRIGHTNESS,
    PATH_LOCAL_SOURCE,
    PATH_MAX_BOOT_VOLUME,
    PATH_MAX_VOLUME,
    PATH_MICROPHONE_MUTE,
    PATH_MUTE,
    PATH_PLAYER_DATA,
    PATH_TIME_FORMAT_24,
    PATH_VOLUME,
)
from .health import async_get_health
from .sources import (
    CitationSourceController,
    async_run_verified_player_action,
    player_source,
)

_LOGGER = logging.getLogger(__name__)

_EVENT_PATHS = [
    PATH_VOLUME,
    PATH_PLAYER_DATA,
    PATH_MUTE,
    PATH_LOCAL_SOURCE,
    PATH_DISPLAY_BRIGHTNESS,
    PATH_TIME_FORMAT_24,
    PATH_MAX_VOLUME,
    PATH_MAX_BOOT_VOLUME,
    PATH_MICROPHONE_MUTE,
    PATH_DAB_ALARM,
    PATH_ALERTS,
    PATH_ALERTS_MINIMUM_VOLUME,
    PATH_ALERTS_SNOOZE_TIME,
]
_EVENT_POLL_TIMEOUT = 30
_EVENT_MIN_POLL_INTERVAL = 1.0
_EVENT_MAX_BACKOFF = 60.0
_EVENT_MAX_IDLE_BACKOFF = float(_EVENT_POLL_TIMEOUT)


class CitationCoordinator(DataUpdateCoordinator[CitationSnapshot]):
    """Coordinate polling and commands for one Citation device."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        client: CitationApiClient,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"{DOMAIN}_{client.host}",
            update_interval=DEFAULT_SCAN_INTERVAL,
            always_update=False,
            request_refresh_debouncer=Debouncer(
                hass, _LOGGER, cooldown=1.0, immediate=True
            ),
        )
        self.client = client
        self.health = async_get_health(hass, config_entry)
        self.source_controller = CitationSourceController(client)
        self.device: CitationDevice
        self._event_task: asyncio.Task[None] | None = None
        self._identity_mismatch = False

    async def _async_setup(self) -> None:
        """Identify the device with HA's automatic setup retry handling."""
        try:
            device = await self.client.async_get_device()
            if (
                self.config_entry is not None
                and self.config_entry.unique_id is not None
                and format_mac(device.mac_address)
                != format_mac(self.config_entry.unique_id)
            ):
                raise CitationInvalidResponseError(
                    "The configured address belongs to a different Citation device; "
                    "reconfigure the host address"
                )
            self.device = device
        except CitationApiError as err:
            self.health.async_record_failure()
            raise UpdateFailed(str(err)) from err
        self.name = f"{DOMAIN}_{self.device.serial_number}"
        self.health.device_name = self.device.name
        await self.source_controller.async_discover(self.device.model)
        # HK/JBL Cast setup endpoints should not be repeatedly polled.
        # A failure here leaves optional features unavailable until manual refresh.
        await self.client.async_refresh_cast_state()

    async def async_refresh_metadata(self) -> None:
        """Explicitly refresh identity and optional Cast configuration."""
        device = await self.client.async_get_device()
        if device.serial_number != self.device.serial_number or format_mac(
            device.mac_address
        ) != format_mac(self.device.mac_address):
            error = CitationInvalidResponseError(
                "The configured address belongs to a different Citation device; "
                "reconfigure the host address"
            )
            self._identity_mismatch = True
            self.last_update_success = False
            self.last_exception = error
            self.health.async_record_failure()
            self.async_update_listeners()
            raise error
        await self.client.async_refresh_cast_state()
        self._identity_mismatch = False
        catalog_changed = await self.source_controller.async_discover(device.model)
        identity_changed = self.device != device
        self.device = device
        self.health.device_name = device.name
        if identity_changed:
            registry = dr.async_get(self.hass)
            if registered := registry.async_get_device(
                identifiers={(DOMAIN, device.serial_number)}
            ):
                registry.async_update_device(
                    registered.id,
                    name=device.name,
                    model=device.model,
                    sw_version=device.software_version,
                )
        await self.async_refresh()
        if identity_changed or catalog_changed:
            # Snapshot equality does not include identity or source metadata.
            self.async_update_listeners()

    @callback
    def async_start_events(self) -> None:
        """Start one event listener after all platforms have set up."""
        if self._event_task is None and not self._shutdown_requested:
            assert self.config_entry is not None
            self._event_task = self.config_entry.async_create_background_task(
                self.hass,
                self._async_listen_events(),
                name=f"{self.name} - events",
            )

    async def async_shutdown(self) -> None:
        """Stop polling, cancel the listener, and release its subscriptions."""
        await super().async_shutdown()
        if self._event_task is not None:
            task, self._event_task = self._event_task, None
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def _async_unsubscribe(self, queue: str) -> None:
        """Attempt bounded subscription cleanup, including on cancellation."""
        try:
            async with asyncio.timeout(DEFAULT_TIMEOUT):
                await self.client.async_event_unsubscribe(queue, _EVENT_PATHS)
        except CitationApiError, TimeoutError:
            _LOGGER.debug("Could not release event queue for %s", self.client.host)

    async def _async_listen_events(self) -> None:
        """Long poll local changes, resynchronizing after queue reconnection."""
        backoff = 1.0
        while not self._shutdown_requested:
            queue: str | None = None
            try:
                queue = await self.client.async_event_subscribe(_EVENT_PATHS)
                idle_backoff = _EVENT_MIN_POLL_INTERVAL
                # Events can be missed while disconnected; never reuse old state.
                await self.async_request_refresh()
                while not self._shutdown_requested:
                    started = self.hass.loop.time()
                    events = await self.client.async_event_poll(
                        queue, timeout=_EVENT_POLL_TIMEOUT
                    )
                    self.health.async_set_event_listener(True)
                    self.health.async_record_contact()
                    backoff = 1.0
                    if events:
                        # Snapshot parsing remains the single source of truth.
                        await self.async_request_refresh()
                    elapsed = self.hass.loop.time() - started
                    if events or elapsed >= _EVENT_POLL_TIMEOUT / 2:
                        # Received changes or completed a substantial long poll.
                        idle_backoff = _EVENT_MIN_POLL_INTERVAL
                        delay = _EVENT_MIN_POLL_INTERVAL - elapsed
                    else:
                        # Firmware that ignores the long-poll timeout must not
                        # fall back to tens of thousands of idle requests daily.
                        delay = idle_backoff - elapsed
                        idle_backoff = min(idle_backoff * 2, _EVENT_MAX_IDLE_BACKOFF)
                    if delay > 0:
                        await asyncio.sleep(delay)
            except CitationApiError as err:
                self.health.async_set_event_listener(False)
                _LOGGER.debug(
                    "Event subscription for %s failed: %s", self.client.host, err
                )
                # Refresh determines connectivity; an unsupported event endpoint
                # alone must not make otherwise reachable entities unavailable.
                await self.async_request_refresh()
            finally:
                self.health.async_set_event_listener(False)
                if queue is not None:
                    await self._async_unsubscribe(queue)
            if not self._shutdown_requested:
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, _EVENT_MAX_BACKOFF)

    async def _async_update_data(self) -> CitationSnapshot:
        """Fetch current state from the device."""
        if self._identity_mismatch:
            self.health.async_record_failure()
            raise UpdateFailed(
                "Device identity has changed; verify the configured host address "
                "and refresh metadata"
            )
        try:
            snapshot = await self.client.async_get_snapshot()
            if not self.source_controller.discovered:
                if await self.source_controller.async_discover(self.device.model):
                    # Notify after the coordinator has stored the fresh snapshot.
                    self.hass.loop.call_soon(self.async_update_listeners)
            self.health.async_record_snapshot(
                self.client.clock_offset_seconds, self.client.clock_sample_age_seconds
            )
            return snapshot
        except CitationApiError as err:
            self.health.async_record_failure()
            raise UpdateFailed(str(err)) from err

    async def async_player_control(self, control: str) -> None:
        """Send a playback command through an elected group leader when possible."""
        if not self.last_update_success:
            raise CitationApiError("The Citation device is unavailable")
        expected_states = {
            "play": {"play", "playing"},
            "pause": {"pause", "paused"},
            "stop": {"stop", "stopped", "idle"},
        }
        if control not in expected_states:
            raise CitationInvalidResponseError("Unsupported Citation playback control")
        current_source = player_source(self.data.player)
        local_label = next(
            (
                label
                for label, source_id in self.source_controller.options.items()
                if source_id == current_source
            ),
            None,
        )
        if control == "play":
            if local_label is None:
                raise CitationInvalidResponseError(
                    "The Citation device has no verified resumable local source"
                )
            # On Oasis, raw play/resume controls attempt an empty directory.
            # Reselecting the retained live input resumes it and is verified.
            await self.source_controller.async_select_source(local_label)
            await self.async_refresh()
            return
        membership = (
            self.data.multizone.selected if current_source == "googlecast" else None
        )
        if membership is None or membership.leader_host is None:
            await async_run_verified_player_action(
                self.client,
                self.client.async_player_control(control),
                lambda player: (
                    str(player.get("state", "")).casefold() in expected_states[control]
                ),
                f"playback control {control}",
            )
            await self.async_refresh()
            return

        client = self.client
        if membership.leader_host != client.host:
            client = client.clone_for_host(membership.leader_host)
        await async_run_verified_player_action(
            client,
            client.async_player_control(control),
            lambda player: (
                str(player.get("state", "")).casefold() in expected_states[control]
            ),
            f"playback control {control}",
        )
        await asyncio.gather(
            *(
                coordinator.async_request_refresh()
                for coordinator in self._group_coordinators(membership.uuid)
            )
        )

    async def async_select_source(self, source: str) -> None:
        """Select and verify a speaker-local source, never a group leader's input."""
        if not self.last_update_success:
            raise CitationApiError("The Citation device is unavailable")
        await self.source_controller.async_select_source(source)
        await self.async_refresh()

    async def async_next_source(self) -> None:
        """Cycle the discovered input list using independently verified selection."""
        if not self.last_update_success:
            raise CitationApiError("The Citation device is unavailable")
        options = self.source_controller.options
        if not options:
            raise CitationInvalidResponseError("No supported Citation inputs available")
        before = player_source(await self.client.async_get_value(PATH_PLAYER_DATA))
        labels = list(options)
        current = next(
            (index for index, label in enumerate(labels) if options[label] == before),
            -1,
        )
        await self.source_controller.async_select_source(
            labels[(current + 1) % len(labels)]
        )
        await self.async_refresh()

    def _group_coordinators(self, group_uuid: str) -> list[CitationCoordinator]:
        """Return loaded coordinators that report membership in a group."""
        coordinators: list[CitationCoordinator] = []
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            coordinator = getattr(entry, "runtime_data", None)
            if not isinstance(coordinator, CitationCoordinator):
                continue
            if any(
                membership.uuid == group_uuid
                for membership in coordinator.data.multizone.memberships
            ):
                coordinators.append(coordinator)
        return coordinators


type CitationConfigEntry = ConfigEntry[CitationCoordinator]
