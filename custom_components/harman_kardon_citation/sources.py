"""Validated speaker-local Citation inputs and independent playback readback."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from .api import (
    CitationApiClient,
    CitationApiError,
    CitationInvalidResponseError,
    CitationNodeNotFoundError,
    decode_typed_value,
)
from .const import PATH_CONNECTED_SOURCES, PATH_LOCAL_SOURCE, PATH_PLAYER_DATA

# These input arguments were independently validated on Citation Oasis.
# Bluetooth passed to streamAudioSource instead selected AUX on that firmware.
_OASIS_INPUTS = {"aux": "Aux", "dab": "DAB"}
_VERIFY_ATTEMPTS = 20
_VERIFY_RETRY_DELAY = 0.25
_VERIFY_STABLE_DELAY = 0.5


def player_source(player: Any) -> str | None:
    """Extract the actually active source, never the write-only action value."""
    if not isinstance(player, dict):
        return None
    roles = player.get("mediaRoles")
    if not isinstance(roles, dict):
        return None
    media = roles.get("mediaData")
    if not isinstance(media, dict):
        return None
    metadata = media.get("metaData", media)
    if not isinstance(metadata, dict):
        return None
    source = metadata.get("serviceID") or metadata.get("serviceId")
    return source.casefold() if isinstance(source, str) and source else None


async def async_verify_player(
    client: CitationApiClient,
    predicate: Callable[[dict[str, Any]], bool],
    description: str,
) -> dict[str, Any]:
    """Require a matching fresh read and a second independent delayed read."""
    for attempt in range(_VERIFY_ATTEMPTS):
        value = await client.async_get_value(PATH_PLAYER_DATA)
        if isinstance(value, dict) and predicate(value):
            await asyncio.sleep(_VERIFY_STABLE_DELAY)
            delayed = await client.async_get_value(PATH_PLAYER_DATA)
            if isinstance(delayed, dict) and predicate(delayed):
                return delayed
        if attempt + 1 < _VERIFY_ATTEMPTS:
            await asyncio.sleep(_VERIFY_RETRY_DELAY)
    raise CitationInvalidResponseError(
        f"The Citation device did not confirm {description}"
    )


async def async_run_verified_player_action(
    client: CitationApiClient,
    action: Awaitable[Any],
    predicate: Callable[[dict[str, Any]], bool],
    description: str,
) -> dict[str, Any]:
    """Reconcile actual state even if an action acknowledgement is lost."""
    write_error: CitationApiError | None = None
    try:
        await action
    except CitationApiError as err:
        write_error = err
    try:
        return await async_verify_player(client, predicate, description)
    except CitationApiError:
        if write_error is not None:
            raise CitationInvalidResponseError(
                f"The Citation device did not confirm {description} after "
                "an ambiguous action response"
            ) from write_error
        raise


class CitationSourceController:
    """Cache only hardware-appropriate input choices with known action semantics."""

    def __init__(self, client: CitationApiClient) -> None:
        self.client = client
        self.options: dict[str, str] = {}
        self.discovered = False

    async def async_discover(self, model: str) -> bool:
        """Discover supported inputs without treating shared Amp nodes as Oasis ports."""
        before = self.options.copy()
        if "oasis" not in model.casefold():
            self.options = {}
            self.discovered = True
            return before != self.options
        try:
            action = await self.client.async_get_node(PATH_LOCAL_SOURCE)
            rows = await self.client.async_get_rows(PATH_CONNECTED_SOURCES)
            if not isinstance(action, dict) or action.get("type") != "action":
                raise CitationInvalidResponseError("Missing local-source action")
            options = {}
            for row in rows:
                if not isinstance(row, dict) or not isinstance(row.get("path"), str):
                    continue
                source = row["path"].rsplit("/", 1)[-1].casefold()
                if (
                    source in _OASIS_INPUTS
                    and decode_typed_value(row.get("value")) is True
                ):
                    options[_OASIS_INPUTS[source]] = source
        except CitationNodeNotFoundError:
            self.options = {}
            self.discovered = True
        except CitationApiError:
            # Preserve known capabilities through a transient metadata outage.
            # Initial or failed discovery retries on local fallback updates.
            self.discovered = False
        else:
            self.options = dict(sorted(options.items()))
            self.discovered = True
        return before != self.options

    async def async_select_source(self, source: str) -> None:
        """Select a known local input and verify its actual player metadata twice."""
        if source not in self.options:
            raise CitationInvalidResponseError("Unsupported Citation source")
        source_id = self.options[source]
        # One activation only: a missing/ambiguous acknowledgement is not replayed.
        await async_run_verified_player_action(
            self.client,
            self.client.async_activate(PATH_LOCAL_SOURCE, {"source": source_id}),
            lambda player: (
                player_source(player) == source_id
                and str(player.get("state", "")).casefold() in {"playing", "play"}
            ),
            f"source {source}",
        )
