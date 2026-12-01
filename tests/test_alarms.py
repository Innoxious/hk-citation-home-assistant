"""Native alarm outcomes, ownership boundaries and ambiguous writes."""

from copy import deepcopy
from unittest.mock import AsyncMock

import pytest

from custom_components.harman_kardon_citation import alarms
from custom_components.harman_kardon_citation.alarms import CitationAlarmManager
from custom_components.harman_kardon_citation.api import (
    CitationConnectionError,
    CitationInvalidResponseError,
    CitationRows,
)

LOCAL_ID = "00000000-0000-0000-0000-000000000001"
GVA_ID = "00000000-0000-0000-0000-000000000002"


class Speaker:
    """In-memory firmware storing accepted drafts separately from editor data."""

    def __init__(self):
        self.alerts = {
            "alarms": [{"id": GVA_ID, "name": "GVA Alarm", "informativeOnly": True}],
            "timers": [],
        }
        self.draft = {}
        self.id = None
        self.accept_count = 0
        self.fail_after_accept = False
        self.ignore_accept = False
        self.bad_repeat = False
        self.unrelated_change = False
        self.bad_field = False

    async def async_get_rows_result(self, path):
        if "?id=" in path:
            self.id = path.split("?id=")[1]
            alarm = next(a for a in self.alerts["alarms"] if a["id"] == self.id)
            self.draft = {
                "title": alarm["name"],
                "time": f"{alarm['nextFireTime']['hour']:02d}:{alarm['nextFireTime']['minute']:02d}",
                "repeat": alarm.get("_repeat", 0),
            }
        else:
            self.id = None
            self.draft = {"title": "Alarm", "time": "00:00", "repeat": 0}
        return CitationRows(path="alerts:alarmView/1", rows=())

    async def async_set_value(self, path, value):
        if not self.bad_field:
            self.draft[path.rsplit("/", 1)[1]] = value

    async def async_get_value(self, path):
        if path == "settings:/alerts/data":
            return deepcopy(self.alerts)
        return self.draft[path.rsplit("/", 1)[1]]

    async def async_activate(self, path):
        if path.endswith("/remove"):
            self.alerts["alarms"] = [
                a for a in self.alerts["alarms"] if a["id"] != self.id
            ]
            return True
        self.accept_count += 1
        if self.ignore_accept:
            return True
        hour, minute = map(int, self.draft["time"].split(":"))
        saved = {
            "id": self.id or LOCAL_ID,
            "name": self.draft["title"],
            "state": "active",
            "nextFireTime": {
                "year": 2026,
                "month": 10,
                "day": 5,
                "hour": hour,
                "minute": minute,
            },
            "recurrence": {
                "frequency": "none" if self.draft["repeat"] == 0 else "daily"
            },
            "_repeat": 99 if self.bad_repeat else self.draft["repeat"],
        }
        self.alerts["alarms"] = [
            a for a in self.alerts["alarms"] if a["id"] != saved["id"]
        ] + [saved]
        if self.unrelated_change:
            self.alerts["alarms"][0]["name"] = "Unexpected change"
        if self.fail_after_accept:
            raise CitationConnectionError("Connection lost after save")
        return {
            "xclass": "NsdkActionReply",
            "events": [{"rowsType": "remove", "path": "alerts:alarmView/1"}],
        }


@pytest.fixture
def speaker(monkeypatch, freezer):
    """Skip confirmation delays but retain separate reads and saved records."""
    monkeypatch.setattr(alarms.asyncio, "sleep", AsyncMock())
    freezer.move_to("2026-10-05T08:00:00+00:00")
    return Speaker()


async def test_create_edit_remove_persist_and_preserve_other_alerts(speaker):
    before = deepcopy(speaker.alerts)
    manager = CitationAlarmManager(speaker)
    created = await manager.async_create("Example", "23:58", "daily")
    assert created["persisted"] and created["repeat"] == "daily"
    edited = await manager.async_update(
        created["alarm_id"], alarm_time="23:59", name="Edited"
    )
    assert edited["time"] == "23:59" and edited["name"] == "Edited"
    assert edited["repeat"] == "daily"
    removed = await manager.async_remove(created["alarm_id"])
    assert removed["persisted"] and removed["removed"]
    assert speaker.alerts == before


async def test_timeout_after_save_reconciles_without_duplicate_accept(speaker):
    speaker.fail_after_accept = True
    result = await CitationAlarmManager(speaker).async_create("Example", "23:58")
    assert result["persisted"]
    assert speaker.accept_count == 1


async def test_acknowledgement_without_stored_alarm_fails(speaker):
    speaker.ignore_accept = True
    with pytest.raises(CitationInvalidResponseError, match="not confirmed"):
        await CitationAlarmManager(speaker).async_create("Example", "23:58")
    assert speaker.accept_count == 1


async def test_mismatched_stored_repeat_fails(speaker):
    manager = CitationAlarmManager(speaker)
    await manager.async_create("Example", "23:58")
    speaker.bad_repeat = True
    with pytest.raises(CitationInvalidResponseError, match="repeat did not persist"):
        await manager.async_update(LOCAL_ID, repeat="daily")


async def test_draft_field_failure_never_accepts(speaker):
    speaker.bad_field = True
    with pytest.raises(CitationInvalidResponseError, match="draft field"):
        await CitationAlarmManager(speaker).async_create("Example", "23:58")
    assert speaker.accept_count == 0


async def test_unrelated_alarm_changes_fail_validation(speaker):
    speaker.unrelated_change = True
    with pytest.raises(CitationInvalidResponseError, match="Other stored alerts"):
        await CitationAlarmManager(speaker).async_create("Example", "23:58")


@pytest.mark.parametrize("operation", ["update", "remove"])
async def test_google_owned_alarms_are_refused(speaker, operation):
    manager = CitationAlarmManager(speaker)
    with pytest.raises(CitationInvalidResponseError, match="Google Assistant-owned"):
        if operation == "update":
            await manager.async_update(GVA_ID, name="Changed")
        else:
            await manager.async_remove(GVA_ID)
    assert speaker.accept_count == 0


@pytest.mark.parametrize(
    "when", ["7:30", "24:00", "12:60", "12:00:00", "", "23:59/accept"]
)
async def test_invalid_times_never_write(speaker, when):
    with pytest.raises(ValueError):
        await CitationAlarmManager(speaker).async_create("Example", when)
    assert speaker.accept_count == 0


async def test_update_requires_a_change(speaker):
    with pytest.raises(ValueError, match="at least one"):
        await CitationAlarmManager(speaker).async_update(LOCAL_ID)


async def test_malformed_stored_list_prevents_write(speaker):
    speaker.alerts = {"alarms": "invalid", "timers": []}
    with pytest.raises(CitationInvalidResponseError, match="malformed"):
        await CitationAlarmManager(speaker).async_create("Example", "23:58")
    assert speaker.accept_count == 0


@pytest.mark.parametrize("repeat", ["weekdays", "weekends", "saturday"])
async def test_unverified_first_fire_modes_never_write(speaker, repeat):
    with pytest.raises(ValueError, match="repeat"):
        await CitationAlarmManager(speaker).async_create("Example", "23:58", repeat)
    assert speaker.accept_count == 0


@pytest.mark.parametrize("bad", [None, "bad-id", LOCAL_ID])
async def test_malformed_or_duplicate_identifiers_block_writes(speaker, bad):
    speaker.alerts["alarms"].append({"id": bad})
    if bad == LOCAL_ID:
        speaker.alerts["alarms"].append({"id": LOCAL_ID})
    with pytest.raises(CitationInvalidResponseError, match="identifier"):
        await CitationAlarmManager(speaker).async_create("Example", "23:58")
    assert speaker.accept_count == 0


async def test_nullable_cancel_path_is_local(speaker):
    manager = CitationAlarmManager(speaker)
    await manager.async_create("Example", "23:58")
    speaker.alerts["alarms"][-1]["cancelPath"] = None
    result = await manager.async_remove(LOCAL_ID)
    assert result["persisted"]


async def test_unrelated_once_alarm_date_is_protected(speaker):
    before = {
        "alarms": [
            {
                "id": GVA_ID,
                "fireTime": {"year": 2026, "month": 10, "day": 6},
                "recurrence": {"frequency": "none"},
            }
        ],
        "timers": [],
    }
    after = deepcopy(before)
    after["alarms"][0]["fireTime"]["day"] = 7
    with pytest.raises(CitationInvalidResponseError, match="Other stored alerts"):
        CitationAlarmManager._check_other_alerts(before, after, LOCAL_ID)


async def test_read_failure_after_accept_reports_ambiguous_save(speaker):
    original = speaker.async_get_value

    async def fail_after_write(path):
        if speaker.accept_count and path == "settings:/alerts/data":
            raise CitationConnectionError("Disconnected")
        return await original(path)

    speaker.async_get_value = fail_after_write
    with pytest.raises(
        CitationInvalidResponseError, match="may have been saved.*inspect"
    ):
        await CitationAlarmManager(speaker).async_create("Example", "23:58")
    assert speaker.accept_count == 1


@pytest.mark.parametrize("new_state", ["inactive", "disabled", "snoozed", "ringing"])
def test_unverified_non_target_state_changes_are_protected(new_state):
    before = {
        "alarms": [{"id": GVA_ID, "state": "active", "informativeOnly": True}],
        "timers": [],
    }
    after = deepcopy(before)
    after["alarms"][0]["state"] = new_state
    with pytest.raises(CitationInvalidResponseError, match="Other stored alerts"):
        CitationAlarmManager._check_other_alerts(before, after, LOCAL_ID)


def test_edited_once_alarm_authoritative_next_date_is_protected():
    before = {
        "alarms": [
            {
                "id": GVA_ID,
                "state": "active",
                "recurrence": {"frequency": "none"},
                "fireTime": {"hour": 7, "minute": 30, "second": 0},
                "nextFireTime": {
                    "year": 2026,
                    "month": 10,
                    "day": 6,
                    "hour": 7,
                    "minute": 30,
                    "second": 0,
                },
            }
        ],
        "timers": [],
    }
    after = deepcopy(before)
    after["alarms"][0]["nextFireTime"]["day"] = 7
    with pytest.raises(CitationInvalidResponseError, match="Other stored alerts"):
        CitationAlarmManager._check_other_alerts(before, after, LOCAL_ID)


def test_demonstrated_google_recurring_date_rollover_is_allowed():
    before = {
        "alarms": [
            {
                "id": GVA_ID,
                "state": "active",
                "informativeOnly": True,
                "recurrence": {"frequency": "daily", "values": [1, 2, 3, 4, 7]},
                "fireTime": {
                    "year": 2026,
                    "month": 10,
                    "day": 5,
                    "hour": 7,
                    "minute": 30,
                },
                "nextFireTime": {
                    "year": 2026,
                    "month": 10,
                    "day": 5,
                    "hour": 7,
                    "minute": 30,
                },
            }
        ],
        "timers": [],
    }
    after = deepcopy(before)
    after["alarms"][0]["fireTime"]["day"] = 6
    after["alarms"][0]["nextFireTime"]["day"] = 6
    CitationAlarmManager._check_other_alerts(before, after, LOCAL_ID)
    after["alarms"][0]["nextFireTime"]["hour"] = 8
    with pytest.raises(CitationInvalidResponseError, match="Other stored alerts"):
        CitationAlarmManager._check_other_alerts(before, after, LOCAL_ID)
