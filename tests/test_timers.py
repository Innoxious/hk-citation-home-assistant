"""Native timer persistence, ownership, deadlines and shared transaction locks."""

import asyncio
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from custom_components.harman_kardon_citation import timers
from custom_components.harman_kardon_citation.alarms import CitationAlarmManager
from custom_components.harman_kardon_citation.api import (
    CitationConnectionError,
    CitationInvalidResponseError,
    CitationRows,
)
from custom_components.harman_kardon_citation.timers import CitationTimerManager

LOCAL_ID = "00000000-0000-0000-0000-000000000011"
GVA_ID = "00000000-0000-0000-0000-000000000012"
OTHER_TIMER_ID = "00000000-0000-0000-0000-000000000013"


class TimerSpeaker:
    """Separate mutable drafts and accepted deadlines as real firmware does."""

    def __init__(self):
        self.alerts = {
            "alarms": [{"id": GVA_ID, "name": "GVA Alarm", "informativeOnly": True}],
            "timers": [],
        }
        self.draft = {}
        self.id = None
        self.add_count = 0
        self.remove_count = 0
        self.ignore_add = False
        self.fail_after_add = False
        self.bad_field = False
        self.bad_duration = False
        self.bad_deadline = False
        self.unrelated_change = False
        self.read_count = 0
        self.clock_skew_seconds = 0

    @property
    def device_time(self):
        return datetime.now(UTC) - timedelta(seconds=self.clock_skew_seconds)

    async def async_get_rows_result(self, path):
        self.id = path.split("?id=", 1)[1] if "?id=" in path else None
        if self.id is not None:
            timer = next(t for t in self.alerts["timers"] if t["id"] == self.id)
            remaining = timer["duration"] + (3600 if self.bad_deadline else 0)
            hours, remainder = divmod(remaining, 3600)
            minute, second = divmod(remainder, 60)
            self.draft = {"time": f"{hours:02d}:{minute:02d}:{second:02d}"}
        else:
            self.draft = {}
        return CitationRows(path="alerts:timerView/1", rows=())

    async def async_set_value(self, path, value):
        if not self.bad_field:
            self.draft[path.rsplit("/", 1)[1]] = value

    async def async_get_value(self, path):
        if path == "settings:/alerts/data":
            self.read_count += 1
            return deepcopy(self.alerts)
        return self.draft.get(path.rsplit("/", 1)[1])

    async def async_activate(self, path):
        if path.endswith("/remove"):
            self.remove_count += 1
            self.alerts["timers"] = [
                timer for timer in self.alerts["timers"] if timer["id"] != self.id
            ]
            return {"xclass": "NsdkActionReply", "events": []}
        self.add_count += 1
        if self.ignore_add:
            return True
        hours, minutes, seconds = map(int, self.draft["time"].split(":"))
        duration = hours * 3600 + minutes * 60 + seconds
        deadline = self.device_time + timedelta(
            seconds=duration + (3600 if self.bad_deadline else 0)
        )
        self.alerts["timers"].append(
            {
                "id": LOCAL_ID,
                "name": self.draft["title"],
                "state": "active",
                "duration": duration + (1 if self.bad_duration else 0),
                "fireTime": {
                    "year": deadline.year,
                    "month": deadline.month,
                    "day": deadline.day,
                    "hour": deadline.hour,
                    "minute": deadline.minute,
                    "second": deadline.second,
                },
            }
        )
        if self.unrelated_change:
            self.alerts["alarms"][0]["name"] = "Changed"
        if self.fail_after_add:
            raise CitationConnectionError("Response lost after timer saved")
        return {"xclass": "NsdkActionReply", "events": []}


@pytest.fixture
def timer_speaker(monkeypatch, freezer):
    freezer.move_to("2026-10-05T08:00:00+00:00")
    monkeypatch.setattr(timers.asyncio, "sleep", AsyncMock())
    return TimerSpeaker()


async def test_start_and_cancel_verify_deadline_and_preserve_alerts(timer_speaker):
    before = deepcopy(timer_speaker.alerts)
    manager = CitationTimerManager(timer_speaker)
    result = await manager.async_start("Example timer", 1800)
    assert result["persisted"] and result["duration_seconds"] == 1800
    assert result["fire_time"]["minute"] == 30
    assert timer_speaker.add_count == 1
    removed = await manager.async_cancel(result["timer_id"])
    assert removed["persisted"] and removed["removed"]
    assert timer_speaker.alerts == before
    assert timer_speaker.remove_count == 1


async def test_start_timeout_reconciles_without_duplicate(timer_speaker):
    timer_speaker.fail_after_add = True
    result = await CitationTimerManager(timer_speaker).async_start("Example", 1800)
    assert result["persisted"]
    assert timer_speaker.add_count == 1


@pytest.mark.parametrize(
    "fault", ["ignore_add", "bad_duration", "bad_deadline", "unrelated_change"]
)
async def test_start_requires_stored_outcome(timer_speaker, fault):
    setattr(timer_speaker, fault, True)
    with pytest.raises(CitationInvalidResponseError, match="may have started.*inspect"):
        await CitationTimerManager(timer_speaker).async_start("Example", 1800)
    assert timer_speaker.add_count == 1


async def test_draft_readback_failure_never_starts(timer_speaker):
    timer_speaker.bad_field = True
    with pytest.raises(CitationInvalidResponseError, match="draft field"):
        await CitationTimerManager(timer_speaker).async_start("Example", 1800)
    assert timer_speaker.add_count == 0


@pytest.mark.parametrize("seconds", [True, 0, -1, 86400, 1.5, float("nan"), "1800"])
async def test_invalid_duration_never_writes(timer_speaker, seconds):
    with pytest.raises(ValueError):
        await CitationTimerManager(timer_speaker).async_start("Example", seconds)
    assert timer_speaker.add_count == 0


@pytest.mark.parametrize(
    "ownership",
    [{"informativeOnly": True}, {"cancelPath": "googlecast:cancelAlarmTimer"}],
)
async def test_google_timer_cancellation_refused(timer_speaker, ownership):
    timer_speaker.alerts["timers"] = [{"id": OTHER_TIMER_ID, **ownership}]
    with pytest.raises(CitationInvalidResponseError, match="Google Assistant-owned"):
        await CitationTimerManager(timer_speaker).async_cancel(OTHER_TIMER_ID)
    assert timer_speaker.remove_count == 0


async def test_bad_timer_id_blocks_start(timer_speaker):
    timer_speaker.alerts["timers"] = [{"id": []}]
    with pytest.raises(CitationInvalidResponseError, match="identifier"):
        await CitationTimerManager(timer_speaker).async_start("Example", 1800)
    assert timer_speaker.add_count == 0


async def test_delayed_deadline_change_is_not_persistence(timer_speaker, monkeypatch):
    original_sleep = timers.asyncio.sleep

    async def change_deadline(delay):
        if delay == 1:
            timer_speaker.alerts["timers"][-1]["fireTime"]["minute"] += 1
        await original_sleep(delay)

    monkeypatch.setattr(timers.asyncio, "sleep", change_deadline)
    with pytest.raises(CitationInvalidResponseError, match="delayed stored readback"):
        await CitationTimerManager(timer_speaker).async_start("Example", 1800)


async def test_alarm_and_timer_managers_share_transaction_lock(timer_speaker):
    lock = asyncio.Lock()
    alarm_manager = CitationAlarmManager(timer_speaker, lock=lock)
    timer_manager = CitationTimerManager(
        timer_speaker, lock=alarm_manager.transaction_lock
    )
    await lock.acquire()
    task = asyncio.create_task(timer_manager.async_start("Example", 1800))
    tick = asyncio.Event()
    asyncio.get_running_loop().call_soon(tick.set)
    await tick.wait()
    assert timer_speaker.read_count == 0
    lock.release()
    assert (await task)["persisted"]


async def test_timer_cancel_does_not_ignore_another_timer_change(timer_speaker):
    manager = CitationTimerManager(timer_speaker)
    await manager.async_start("Example", 1800)
    timer_speaker.alerts["timers"].append({"id": OTHER_TIMER_ID, "name": "Other"})
    original = timer_speaker.async_activate

    async def remove_and_change(path):
        reply = await original(path)
        timer_speaker.alerts["timers"][0]["name"] = "Unexpected"
        return reply

    timer_speaker.async_activate = remove_and_change
    with pytest.raises(
        CitationInvalidResponseError, match="may have been removed.*Other stored alerts"
    ):
        await manager.async_cancel(LOCAL_ID)


async def test_timer_verification_tolerates_speaker_clock_skew(timer_speaker):
    timer_speaker.clock_skew_seconds = 75
    result = await CitationTimerManager(timer_speaker).async_start("Example", 1800)
    assert result["persisted"]


async def test_stored_timer_date_must_agree_with_speaker_countdown(timer_speaker):
    original = timer_speaker.async_activate

    async def corrupt_date(path):
        reply = await original(path)
        timer_speaker.alerts["timers"][-1]["fireTime"]["day"] += 1
        return reply

    timer_speaker.async_activate = corrupt_date
    with pytest.raises(CitationInvalidResponseError, match="deadline does not match"):
        await CitationTimerManager(timer_speaker).async_start("Example", 1800)


async def test_stale_countdown_fails_delayed_verification(timer_speaker):
    manager = CitationTimerManager(timer_speaker)
    manager._elapsed_seconds = lambda started: next(elapsed)
    elapsed = iter([0.1, 1.3])
    with pytest.raises(CitationInvalidResponseError, match="countdown does not match"):
        await manager.async_start("Example", 1800)


@pytest.mark.parametrize("operation", ["start", "cancel"])
async def test_timer_side_effect_disabling_other_alarm_reports_ambiguity(
    timer_speaker, operation
):
    manager = CitationTimerManager(timer_speaker)
    timer_speaker.alerts["alarms"][0]["state"] = "active"
    if operation == "cancel":
        await manager.async_start("Example", 1800)
    original = timer_speaker.async_activate

    async def disable_non_target(path):
        reply = await original(path)
        timer_speaker.alerts["alarms"][0]["state"] = "inactive"
        return reply

    timer_speaker.async_activate = disable_non_target
    with pytest.raises(
        CitationInvalidResponseError, match="may have.*Other stored alerts"
    ):
        if operation == "start":
            await manager.async_start("Example", 1800)
        else:
            await manager.async_cancel(LOCAL_ID)
    assert timer_speaker.add_count == 1
    assert timer_speaker.remove_count == (1 if operation == "cancel" else 0)
