"""Serialized native alarm transactions with independent persistence checks."""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime
from typing import Any

from .api import (
    CitationApiClient,
    CitationApiError,
    CitationInvalidResponseError,
    parse_alert_time,
)
from .const import PATH_ALERTS

# Restricted recurrence firmware can schedule its first fire on an excluded day.
# Expose only modes whose first-fire semantics have been verified.
REPEAT_MODES = {"once": 0, "daily": 1}


def validate_alarm_time(value: str) -> str:
    """Require an unambiguous 24-hour speaker-local time."""
    if not isinstance(value, str) or not re.fullmatch(
        r"(?:[01]\d|2[0-3]):[0-5]\d", value
    ):
        raise ValueError("Alarm time must be HH:MM in 24-hour format")
    return value


class CitationAlarmManager:
    """Own one speaker's short-lived alarm editor transactions."""

    def __init__(
        self,
        client: CitationApiClient,
        timezone: str = "UTC",
        *,
        lock: asyncio.Lock | None = None,
    ) -> None:
        self.client = client
        self.timezone = timezone
        self._lock = lock if lock is not None else asyncio.Lock()

    @property
    def transaction_lock(self) -> asyncio.Lock:
        """Share editor transaction serialization with the speaker's timer manager."""
        return self._lock

    async def _read(self) -> dict[str, Any]:
        payload = await self.client.async_get_value(PATH_ALERTS)
        if not isinstance(payload, dict) or any(
            not isinstance(payload.get(key), list)
            or any(not isinstance(item, dict) for item in payload[key])
            for key in ("alarms", "timers")
        ):
            raise CitationInvalidResponseError("Stored alarm list is malformed")
        ids = []
        for alarm in (*payload["alarms"], *payload["timers"]):
            alarm_id = alarm.get("id")
            if not isinstance(alarm_id, str) or not re.fullmatch(
                r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}", alarm_id
            ):
                raise CitationInvalidResponseError(
                    "Stored alert identifier is malformed"
                )
            if (
                "informativeOnly" in alarm
                and not isinstance(alarm["informativeOnly"], bool)
            ) or (
                alarm.get("cancelPath") is not None
                and not isinstance(alarm["cancelPath"], str)
            ):
                raise CitationInvalidResponseError(
                    "Stored alert ownership fields are malformed"
                )
            ids.append(alarm_id)
        if len(ids) != len(set(ids)):
            raise CitationInvalidResponseError(
                "Stored alert identifiers are duplicated"
            )
        return payload

    async def _editor(self, alarm_id: str | None = None) -> str:
        path = "alerts:alarmView"
        if alarm_id is not None:
            path += f"?id={alarm_id}"
        result = await self.client.async_get_rows_result(path)
        if not re.fullmatch(r"alerts:alarmView/\d+", result.path):
            raise CitationInvalidResponseError(
                "Alarm editor did not return a valid handle"
            )
        return result.path

    async def _write_field(self, handle: str, suffix: str, value: str | int) -> None:
        path = f"{handle}/{suffix}"
        await self.client.async_set_value(path, value)
        if await self.client.async_get_value(path) != value:
            raise CitationInvalidResponseError("Alarm draft field failed readback")

    @staticmethod
    def _local_alarm(payload: dict[str, Any], alarm_id: str) -> dict[str, Any]:
        matches = [alarm for alarm in payload["alarms"] if alarm.get("id") == alarm_id]
        if len(matches) != 1:
            raise CitationInvalidResponseError(
                "The requested alarm does not exist uniquely"
            )
        alarm = matches[0]
        if alarm.get("informativeOnly") is True or str(
            alarm.get("cancelPath") or ""
        ).startswith("googlecast:"):
            raise CitationInvalidResponseError(
                "Google Assistant-owned alarms cannot be edited by this integration"
            )
        return alarm

    def _matches(self, alarm: dict[str, Any], name: str, alarm_time: str) -> bool:
        fire = alarm.get("nextFireTime")
        when = parse_alert_time(fire, self.timezone)
        device_time = getattr(self.client, "device_time", None)
        now = device_time if isinstance(device_time, datetime) else datetime.now(UTC)
        hour, minute = map(int, alarm_time.split(":"))
        return (
            alarm.get("name") == name
            and alarm.get("state") == "active"
            and isinstance(fire, dict)
            and fire.get("hour") == hour
            and fire.get("minute") == minute
            and when is not None
            and when > now
        )

    @staticmethod
    def _check_other_alerts(
        before: dict[str, Any],
        after: dict[str, Any],
        changed_id: str,
        *,
        kind: str = "alarms",
    ) -> None:
        def configuration(item: dict[str, Any]) -> dict[str, Any]:
            recurrence = item.get("recurrence")
            google_recurring = (
                item.get("informativeOnly") is True
                and isinstance(recurrence, dict)
                and recurrence.get("frequency") == "daily"
            )
            ignored = {"remaining", "remainingTime", "elapsed", "timestamp"}
            value = {key: part for key, part in item.items() if key not in ignored}
            # Native expiry did not change the stored "active" state. Preserve
            # state rather than assuming disable/enable is a benign lifecycle
            # transition; an unexpected concurrent change is an ambiguous result.
            # Google recurring alarm dates can roll forward autonomously;
            # dates on one-time and native alarms remain schedule configuration.
            if google_recurring:
                for field in ("fireTime", "nextFireTime"):
                    if isinstance(value.get(field), dict):
                        value[field] = {
                            key: part
                            for key, part in value[field].items()
                            if key not in {"year", "month", "day"}
                        }
            return value

        old = {
            item.get("id"): configuration(item)
            for item in before["alarms"]
            if kind != "alarms" or item.get("id") != changed_id
        }
        new = {
            item.get("id"): configuration(item)
            for item in after["alarms"]
            if kind != "alarms" or item.get("id") != changed_id
        }
        if old != new or [
            configuration(item)
            for item in before["timers"]
            if kind != "timers" or item.get("id") != changed_id
        ] != [
            configuration(item)
            for item in after["timers"]
            if kind != "timers" or item.get("id") != changed_id
        ]:
            raise CitationInvalidResponseError(
                "Other stored alerts changed during the alarm transaction; inspect the speaker"
            )

    async def _confirm_saved(
        self,
        before: dict[str, Any],
        alarm_id: str | None,
        name: str,
        alarm_time: str,
        repeat: str,
        unchanged_schedule: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        old_ids = {item.get("id") for item in before["alarms"]}
        found: dict[str, Any] | None = None
        for attempt in range(4):
            after = await self._read()
            matches = [
                item
                for item in after["alarms"]
                if (
                    item.get("id") == alarm_id
                    if alarm_id
                    else item.get("id") not in old_ids
                )
                and self._matches(item, name, alarm_time)
            ]
            if len(matches) == 1 and isinstance(matches[0].get("id"), str):
                found = matches[0]
                break
            if attempt < 3:
                await asyncio.sleep(0.5)
        if found is None:
            raise CitationInvalidResponseError(
                "Alarm save was not confirmed in stored alerts; inspect before retrying"
            )
        saved_id = found["id"]
        recurrence = found.get("recurrence")
        if (
            not isinstance(recurrence, dict)
            or recurrence.get("frequency") != ("none" if repeat == "once" else "daily")
            or recurrence.get("values", []) not in ([], list(range(1, 8)))
        ):
            raise CitationInvalidResponseError("Saved alarm recurrence did not persist")
        # Read a NEW editor from the saved alarm, rather than the discarded draft.
        handle = await self._editor(saved_id)
        if (
            await self.client.async_get_value(handle + "/repeat")
            != REPEAT_MODES[repeat]
        ):
            raise CitationInvalidResponseError("Saved alarm repeat did not persist")
        await asyncio.sleep(1)
        delayed = await self._read()
        saved = self._local_alarm(delayed, saved_id)
        if not self._matches(saved, name, alarm_time) or saved.get(
            "recurrence"
        ) != found.get("recurrence"):
            raise CitationInvalidResponseError(
                "Alarm did not survive delayed stored readback"
            )
        if unchanged_schedule is not None and any(
            saved.get(key) != unchanged_schedule.get(key)
            for key in ("nextFireTime", "recurrence")
        ):
            raise CitationInvalidResponseError(
                "Renaming the alarm unexpectedly changed its saved schedule"
            )
        self._check_other_alerts(before, delayed, saved_id)
        return {
            "alarm_id": saved_id,
            "name": name,
            "time": alarm_time,
            "repeat": repeat,
            "next_fire_time": saved.get("nextFireTime"),
            "persisted": True,
        }

    async def async_create(
        self, name: str, alarm_time: str, repeat: str = "once"
    ) -> dict[str, Any]:
        """Create one native alarm, never retrying acceptance on ambiguity."""
        validate_alarm_time(alarm_time)
        if (
            not isinstance(name, str)
            or not name.strip()
            or len(name) > 80
            or repeat not in REPEAT_MODES
        ):
            raise ValueError("Alarm name or repeat is invalid")
        async with self._lock:
            before = await self._read()
            handle = await self._editor()
            for suffix, value in (
                ("title", name),
                ("time", alarm_time),
                ("repeat", REPEAT_MODES[repeat]),
            ):
                await self._write_field(handle, suffix, value)
            try:
                await self.client.async_activate(handle + "/accept")
            except CitationApiError:
                # A timeout can occur after the speaker saves. Reconcile once;
                # replaying acceptance would risk a duplicate alarm.
                pass
            return await self._confirm_saved_outcome(
                before, None, name, alarm_time, repeat
            )

    async def _confirm_saved_outcome(self, *args, **kwargs) -> dict[str, Any]:
        """Explain ambiguous outcomes without replaying a physical write."""
        try:
            return await self._confirm_saved(*args, **kwargs)
        except CitationApiError as err:
            raise CitationInvalidResponseError(
                "Alarm may have been saved; persistence could not be verified; "
                f"inspect the speaker before retrying: {err}"
            ) from err

    async def async_update(
        self,
        alarm_id: str,
        *,
        name: str | None = None,
        alarm_time: str | None = None,
        repeat: str | None = None,
    ) -> dict[str, Any]:
        """Edit a local alarm and confirm saved values independently."""
        if all(value is None for value in (name, alarm_time, repeat)):
            raise ValueError("Provide at least one alarm field to change")
        if alarm_time is not None:
            validate_alarm_time(alarm_time)
        if name is not None and (
            not isinstance(name, str) or not name.strip() or len(name) > 80
        ):
            raise ValueError("Alarm name is invalid")
        if repeat is not None and repeat not in REPEAT_MODES:
            raise ValueError("Alarm repeat is invalid")
        async with self._lock:
            before = await self._read()
            alarm = self._local_alarm(before, alarm_id)
            handle = await self._editor(alarm_id)
            saved_repeat = await self.client.async_get_value(handle + "/repeat")
            mode = repeat or next(
                (key for key, value in REPEAT_MODES.items() if value == saved_repeat),
                None,
            )
            fire = alarm.get("nextFireTime", {})
            when = (
                alarm_time or f"{fire.get('hour', -1):02d}:{fire.get('minute', -1):02d}"
            )
            title = name if name is not None else alarm.get("name")
            if mode is None or not isinstance(title, str):
                raise CitationInvalidResponseError(
                    "Existing alarm fields are malformed"
                )
            validate_alarm_time(when)
            for suffix, value in (
                ("title", name),
                ("time", alarm_time),
                ("repeat", REPEAT_MODES[repeat] if repeat is not None else None),
            ):
                if value is not None:
                    await self._write_field(handle, suffix, value)
            try:
                await self.client.async_activate(handle + "/accept")
            except CitationApiError:
                pass
            return await self._confirm_saved_outcome(
                before,
                alarm_id,
                title,
                when,
                mode,
                unchanged_schedule=alarm
                if alarm_time is None and repeat is None
                else None,
            )

    async def async_remove(self, alarm_id: str) -> dict[str, Any]:
        """Delete a local alarm, confirming absence and other alerts twice."""
        async with self._lock:
            before = await self._read()
            self._local_alarm(before, alarm_id)
            handle = await self._editor(alarm_id)
            try:
                await self.client.async_activate(handle + "/remove")
            except CitationApiError:
                pass
            try:
                for attempt in range(4):
                    after = await self._read()
                    if not any(item.get("id") == alarm_id for item in after["alarms"]):
                        break
                    if attempt == 3:
                        raise CitationInvalidResponseError(
                            "Alarm removal was not confirmed"
                        )
                    await asyncio.sleep(0.5)
                await asyncio.sleep(1)
                delayed = await self._read()
                if any(item.get("id") == alarm_id for item in delayed["alarms"]):
                    raise CitationInvalidResponseError("Alarm removal did not persist")
                self._check_other_alerts(before, delayed, alarm_id)
            except CitationApiError as err:
                raise CitationInvalidResponseError(
                    "Alarm may have been removed; persistence could not be verified; "
                    f"inspect the speaker before retrying: {err}"
                ) from err
            return {"alarm_id": alarm_id, "removed": True, "persisted": True}
