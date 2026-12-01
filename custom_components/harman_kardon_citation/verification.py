"""Independent stored-value checks for physical setting writes."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from .api import CitationApiError, CitationInvalidResponseError

if TYPE_CHECKING:
    from .api import CitationApiClient

VERIFICATION_DELAY = 0.5


def _matches(actual: Any, expected: Any) -> bool:
    """Do not confuse protocol booleans with numeric values."""
    return type(actual) is type(expected) and actual == expected


async def async_verify_setting_write(
    client: CitationApiClient,
    path: str,
    value: Any,
) -> None:
    """Write once, then verify immediate and delayed independent stored reads.

    A missing acknowledgement can follow an applied write. Reconcile it using
    direct getData requests, never by replaying the write. Both readbacks must
    agree before a physical setting command is reported as successful.
    """
    write_error: CitationApiError | None = None
    try:
        await client.async_set_value(path, value)
    except CitationApiError as err:
        write_error = err
    try:
        immediate = await client.async_get_value(path)
        await asyncio.sleep(VERIFICATION_DELAY)
        delayed = await client.async_get_value(path)
    except CitationApiError as err:
        raise CitationInvalidResponseError(
            f"Could not independently verify the write to {path}; inspect before retrying"
        ) from err
    if not _matches(immediate, value) or not _matches(delayed, value):
        raise CitationInvalidResponseError(
            f"The write to {path} did not persist in independent readbacks"
        ) from write_error
