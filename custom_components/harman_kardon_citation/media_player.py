"""Media player entity for Harman Kardon Citation devices."""

from __future__ import annotations

from math import isfinite
from typing import Any

from homeassistant.components.media_player import (
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import PATH_MUTE, PATH_VOLUME, SOURCE_NAMES
from .coordinator import CitationConfigEntry
from .entity import CitationEntity
from .sources import CitationSourceController, player_source

SUPPORTED_FEATURES = (
    MediaPlayerEntityFeature.PLAY
    | MediaPlayerEntityFeature.PAUSE
    | MediaPlayerEntityFeature.STOP
    | MediaPlayerEntityFeature.VOLUME_SET
    | MediaPlayerEntityFeature.VOLUME_STEP
    | MediaPlayerEntityFeature.VOLUME_MUTE
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: CitationConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the Citation media player."""
    async_add_entities([CitationMediaPlayer(entry.runtime_data)])


def _media_metadata(player: dict[str, Any]) -> dict[str, Any]:
    """Extract the nested StreamSDK media metadata object."""
    media_roles = player.get("mediaRoles")
    if not isinstance(media_roles, dict):
        return {}
    media_data = media_roles.get("mediaData")
    if not isinstance(media_data, dict):
        return {}
    metadata = media_data.get("metaData")
    return metadata if isinstance(metadata, dict) else media_data


class CitationMediaPlayer(CitationEntity, MediaPlayerEntity):
    """Representation of a Harman Kardon Citation device."""

    _attr_name = None
    _attr_media_content_type = MediaType.MUSIC
    _attr_volume_step = 0.01

    def __init__(self, coordinator) -> None:
        """Initialize the media player."""
        super().__init__(coordinator, "media_player")
        self._attr_unique_id = self.coordinator.device.serial_number

    @property
    def supported_features(self) -> MediaPlayerEntityFeature:
        """Advertise source selection only for discovered, validated local inputs."""
        features = SUPPORTED_FEATURES & ~MediaPlayerEntityFeature.PLAY
        controller = getattr(self.coordinator, "source_controller", None)
        if (
            isinstance(controller, CitationSourceController)
            and player_source(self.coordinator.data.player)
            in controller.options.values()
        ):
            features |= MediaPlayerEntityFeature.PLAY
        if self.source_list:
            features |= MediaPlayerEntityFeature.SELECT_SOURCE
        return features

    @property
    def source_list(self) -> list[str] | None:
        """Return cached hardware-appropriate local input choices."""
        controller = getattr(self.coordinator, "source_controller", None)
        if (
            not isinstance(controller, CitationSourceController)
            or not controller.options
        ):
            return None
        return list(controller.options)

    @property
    def state(self) -> MediaPlayerState:
        """Return the current playback state."""
        player_state = str(self.coordinator.data.player.get("state", "")).casefold()
        if player_state in {"play", "playing"}:
            return MediaPlayerState.PLAYING
        if player_state in {"pause", "paused"}:
            return MediaPlayerState.PAUSED
        if player_state in {"buffering", "transitioning"}:
            return MediaPlayerState.BUFFERING
        return MediaPlayerState.IDLE

    @property
    def volume_level(self) -> float:
        """Return the current volume as a value from 0 to 1."""
        return self.coordinator.data.volume / 100

    @property
    def is_volume_muted(self) -> bool:
        """Return whether audio output is muted."""
        return self.coordinator.data.muted

    @property
    def source(self) -> str | None:
        """Return the active audio service or local source."""
        metadata = _media_metadata(self.coordinator.data.player)
        source_id = metadata.get("serviceID") or metadata.get("serviceId")
        if not isinstance(source_id, str):
            return None
        return SOURCE_NAMES.get(source_id.casefold(), source_id)

    @property
    def media_title(self) -> str | None:
        """Return the current media title."""
        metadata = _media_metadata(self.coordinator.data.player)
        value = metadata.get("title") or metadata.get("name")
        return str(value) if value else None

    @property
    def media_artist(self) -> str | None:
        """Return the current media artist."""
        metadata = _media_metadata(self.coordinator.data.player)
        value = metadata.get("artist") or metadata.get("artistName")
        return str(value) if value else None

    @property
    def media_album_name(self) -> str | None:
        """Return the current album name."""
        metadata = _media_metadata(self.coordinator.data.player)
        value = metadata.get("album") or metadata.get("albumName")
        return str(value) if value else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return useful device-specific state attributes."""
        attributes: dict[str, Any] = {}
        if self.coordinator.data.bluetooth is not None:
            attributes["bluetooth_connected"] = self.coordinator.data.bluetooth.get(
                "connected"
            )
        return attributes

    async def async_set_volume_level(self, volume: float) -> None:
        """Set the volume level."""
        if (
            isinstance(volume, bool)
            or not isinstance(volume, int | float)
            or not isfinite(volume)
        ):
            raise HomeAssistantError("The Citation volume must be a finite number")
        if not 0 <= volume <= 1:
            raise HomeAssistantError("The Citation volume must be between 0 and 1")
        await self.async_run_command(
            self.coordinator.client.async_set_verified_value(
                PATH_VOLUME, round(volume * 100)
            )
        )
        await self.coordinator.async_refresh()

    async def async_volume_up(self) -> None:
        """Increase the volume by one percent."""
        await self.async_set_volume_level(
            min(1, self.volume_level + self._attr_volume_step)
        )

    async def async_volume_down(self) -> None:
        """Decrease the volume by one percent."""
        await self.async_set_volume_level(
            max(0, self.volume_level - self._attr_volume_step)
        )

    async def async_mute_volume(self, mute: bool) -> None:
        """Mute or unmute audio output."""
        await self.async_run_command(
            self.coordinator.client.async_set_verified_value(PATH_MUTE, mute)
        )
        await self.coordinator.async_refresh()

    async def async_select_source(self, source: str) -> None:
        """Select a validated local input and read back the resulting player state."""
        await self.async_run_command(self.coordinator.async_select_source(source))

    async def async_media_play(self) -> None:
        """Resume playback."""
        await self.async_run_command(self.coordinator.async_player_control("play"))

    async def async_media_pause(self) -> None:
        """Pause playback."""
        await self.async_run_command(self.coordinator.async_player_control("pause"))

    async def async_media_stop(self) -> None:
        """Stop playback."""
        await self.async_run_command(self.coordinator.async_player_control("stop"))
