"""Native timer transactions with stored deadline and removal verification."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime
from typing import Any

from .alarms import CitationAlarmManager
from .api import (
    CitationApiClient,
    CitationApiError,
    CitationInvalidResponseError,
    parse_alert_time,
)

MAX_TIMER_SECONDS = 24 * 60 * 60 - 1


def validate_timer_duration(value: int) -> int:
    """Accept whole seconds representable by the device's HH:MM:SS editor."""
    if type(value) is not int or not 1 <= value <= MAX_TIMER_SECONDS:
        raise ValueError(f"Timer duration must be 1–{MAX_TIMER_SECONDS} whole seconds")
    return value


class CitationTimerManager:
    """Serialize a speaker's timer drafts without replaying ambiguous actions."""

    def __init__(
        self,
        client: CitationApiClient,
        timezone: str = "UTC",
        *,
        lock: asyncio.Lock | None = None,
    ) -> None:
        self.client = client
        self._timezone = timezone
        self._alerts = CitationAlarmManager(client, timezone, lock=lock)
        self._lock = self._alerts.transaction_lock

    @property
    def timezone(self) -> str:
        """Return the speaker timezone used to interpret stored timer deadlines."""
        return self._timezone

    @timezone.setter
    def timezone(self, value: str) -> None:
        self._timezone = value
        self._alerts.timezone = value

    async def _editor(self, timer_id: str | None = None) -> str:
        path = "alerts:timerView"
        if timer_id is not None:
            path += f"?id={timer_id}"
        result = await self.client.async_get_rows_result(path)
        if not re.fullmatch(r"alerts:timerView/\d+", result.path):
            raise CitationInvalidResponseError(
                "Timer editor did not return a valid handle"
            )
        return result.path

    @staticmethod
    def _local_timer(payload: dict[str, Any], timer_id: str) -> dict[str, Any]:
        matches = [timer for timer in payload["timers"] if timer.get("id") == timer_id]
        if len(matches) != 1:
            raise CitationInvalidResponseError(
                "The requested timer does not exist uniquely"
            )
        timer = matches[0]
        if timer.get("informativeOnly") is True or str(
            timer.get("cancelPath") or ""
        ).startswith("googlecast:"):
            raise CitationInvalidResponseError(
                "Google Assistant-owned timers cannot be changed by this integration"
            )
        return timer

    def _matches(self, timer: dict[str, Any], name: str, seconds: int) -> bool:
        when = parse_alert_time(timer.get("fireTime"), self.timezone)
        return (
            timer.get("name") == name
            and type(timer.get("duration")) is int
            and timer["duration"] == seconds
            and isinstance(timer.get("state"), str)
            and timer["state"] in {"active", "ringing"}
            and when is not None
        )

    async def _confirm_remaining(
        self, timer: dict[str, Any], seconds: int, started: float
    ) -> None:
        """Check the countdown without assuming synchronized speaker and host clocks."""
        handle = await self._editor(timer["id"])
        remaining = await self.client.async_get_value(handle + "/time")
        if not isinstance(remaining, str) or not re.fullmatch(
            r"\d{2}:[0-5]\d:[0-5]\d", remaining
        ):
            raise CitationInvalidResponseError(
                "Stored timer remaining time is malformed"
            )
        hours, minutes, second = map(int, remaining.split(":"))
        value = hours * 3600 + minutes * 60 + second
        elapsed = self._elapsed_seconds(started)
        if (
            not max(0, seconds - elapsed - 2)
            <= value
            <= min(seconds, max(0, seconds - elapsed + 1))
        ):
            raise CitationInvalidResponseError(
                "Stored timer countdown does not match the requested duration"
            )
        device_time = getattr(self.client, "device_time", None)
        when = parse_alert_time(timer.get("fireTime"), self.timezone)
        if isinstance(device_time, datetime) and when is not None:
            if abs((when - device_time).total_seconds() - value) > 3:
                raise CitationInvalidResponseError(
                    "Stored timer deadline does not match its countdown"
                )

    @staticmethod
    def _elapsed_seconds(started: float) -> float:
        return asyncio.get_running_loop().time() - started

    async def _confirm_started(
        self, before: dict[str, Any], name: str, seconds: int, started: float
    ) -> dict[str, Any]:
        old_ids = {item["id"] for item in before["timers"]}
        found = None
        for attempt in range(4):
            after = await self._alerts._read()
            candidates = [
                timer
                for timer in after["timers"]
                if timer["id"] not in old_ids and self._matches(timer, name, seconds)
            ]
            if len(candidates) == 1:
                found = candidates[0]
                break
            if attempt < 3:
                await asyncio.sleep(0.5)
        if found is None:
            raise CitationInvalidResponseError(
                "Timer start was not confirmed in stored alerts"
            )
        self._local_timer(after, found["id"])
        await self._confirm_remaining(found, seconds, started)
        await asyncio.sleep(1)
        delayed = await self._alerts._read()
        saved = self._local_timer(delayed, found["id"])
        if not self._matches(saved, name, seconds) or saved.get(
            "fireTime"
        ) != found.get("fireTime"):
            raise CitationInvalidResponseError(
                "Timer deadline did not survive delayed stored readback"
            )
        await self._confirm_remaining(saved, seconds, started)
        self._alerts._check_other_alerts(before, delayed, saved["id"], kind="timers")
        return {
            "timer_id": saved["id"],
            "name": name,
            "duration_seconds": seconds,
            "fire_time": saved["fireTime"],
            "persisted": True,
        }

    async def async_start(self, name: str, duration_seconds: int) -> dict[str, Any]:
        """Start one timer and confirm its stored duration and absolute deadline."""
        seconds = validate_timer_duration(duration_seconds)
        if not isinstance(name, str) or not name.strip() or len(name) > 80:
            raise ValueError("Timer name is invalid")
        async with self._lock:
            before = await self._alerts._read()
            handle = await self._editor()
            hours, remainder = divmod(seconds, 3600)
            minutes, second = divmod(remainder, 60)
            for suffix, value in (
                ("title", name),
                ("time", f"{hours:02d}:{minutes:02d}:{second:02d}"),
            ):
                await self._alerts._write_field(handle, suffix, value)
            started = asyncio.get_running_loop().time()
            try:
                await self.client.async_activate(handle + "/add")
            except CitationApiError:
                # Acceptance may have succeeded before the response was lost.
                pass
            try:
                return await self._confirm_started(before, name, seconds, started)
            except CitationApiError as err:
                raise CitationInvalidResponseError(
                    "Timer may have started; persistence could not be verified; "
                    f"inspect the speaker before retrying: {err}"
                ) from err

    async def async_cancel(self, timer_id: str) -> dict[str, Any]:
        """Stop and remove one local timer, checking absence twice."""
        async with self._lock:
            before = await self._alerts._read()
            self._local_timer(before, timer_id)
            handle = await self._editor(timer_id)
            try:
                await self.client.async_activate(handle + "/remove")
            except CitationApiError:
                pass
            try:
                for attempt in range(4):
                    after = await self._alerts._read()
                    if not any(timer["id"] == timer_id for timer in after["timers"]):
                        break
                    if attempt == 3:
                        raise CitationInvalidResponseError(
                            "Timer cancellation was not confirmed"
                        )
                    await asyncio.sleep(0.5)
                await asyncio.sleep(1)
                delayed = await self._alerts._read()
                if any(timer["id"] == timer_id for timer in delayed["timers"]):
                    raise CitationInvalidResponseError(
                        "Timer cancellation did not persist"
                    )
                self._alerts._check_other_alerts(
                    before, delayed, timer_id, kind="timers"
                )
            except CitationApiError as err:
                raise CitationInvalidResponseError(
                    "Timer may have been removed; persistence could not be verified; "
                    f"inspect the speaker before retrying: {err}"
                ) from err
            return {"timer_id": timer_id, "removed": True, "persisted": True}
