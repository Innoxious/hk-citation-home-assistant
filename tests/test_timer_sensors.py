"""Timer deadline sensors, state filtering and private attribute summaries."""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from custom_components.harman_kardon_citation.sensor import (
    CitationActiveTimerCountSensor,
    CitationNextTimerSensor,
)


@pytest.fixture(autouse=True)
def stable_clock(freezer):
    freezer.move_to("2026-10-04T21:00:00+00:00")


def coordinator(timers, available=True):
    return SimpleNamespace(
        device=SimpleNamespace(
            mac_address="00:11:22:33:44:55", timezone="Pacific/Auckland"
        ),
        data=SimpleNamespace(
            alerts=SimpleNamespace(timers=timers, available=available)
        ),
        hass=SimpleNamespace(config=SimpleNamespace(time_zone="Pacific/Auckland")),
        last_update_success=True,
    )


def timer(timer_id, hour, state="active"):
    return {
        "id": timer_id,
        "name": "Example",
        "state": state,
        "duration": 1800,
        "fireTime": {"year": 2026, "month": 10, "day": 5, "hour": hour, "minute": 0},
        "userData": {"secret": "private"},
    }


def test_timer_deadline_timezone_sorting_and_summary():
    c = coordinator([timer("later", 12), timer("next", 11)])
    count = CitationActiveTimerCountSensor(c)
    deadline = CitationNextTimerSensor(c)
    assert count.native_value == 2
    assert deadline.native_value == datetime(2026, 10, 4, 22, tzinfo=UTC)
    assert deadline.extra_state_attributes == {
        "id": "next",
        "name": "Example",
        "state": "active",
        "duration": 1800,
    }
    assert count.available and deadline.available


def test_timer_invalid_dates_and_states_do_not_break_entities():
    malformed = timer("malformed", 11)
    malformed["fireTime"]["month"] = 99
    badstate = timer("badstate", 11)
    badstate["state"] = ["active"]
    c = coordinator(
        [
            malformed,
            badstate,
            timer("stopped", 10, "stopped"),
            None,
            timer("ringing", 9, "ringing"),
        ]
    )
    assert CitationActiveTimerCountSensor(c).native_value == 1
    assert CitationNextTimerSensor(c).extra_state_attributes["id"] == "ringing"


def test_empty_and_unavailable_timer_feature():
    c = coordinator([])
    assert CitationActiveTimerCountSensor(c).native_value == 0
    assert CitationNextTimerSensor(c).native_value is None
    assert CitationNextTimerSensor(c).extra_state_attributes == {}
    c.data.alerts.available = False
    assert not CitationActiveTimerCountSensor(c).available
    assert not CitationNextTimerSensor(c).available


def test_timer_deadline_compensates_observed_speaker_clock(freezer):
    from datetime import timedelta

    freezer.move_to("2026-10-04T21:00:00+00:00")
    c = coordinator([timer("next", 11)])
    c.client = SimpleNamespace(device_time=datetime.now(UTC) - timedelta(seconds=75))
    assert CitationNextTimerSensor(c).native_value == datetime(
        2026, 10, 4, 22, 1, 15, tzinfo=UTC
    )


def test_expired_stored_timer_does_not_hide_future_countdown():
    c = coordinator([timer("expired", 9), timer("running", 11)])
    assert CitationActiveTimerCountSensor(c).native_value == 2
    assert CitationNextTimerSensor(c).extra_state_attributes["id"] == "running"
    c.data.alerts.timers = [timer("expired", 9)]
    assert CitationNextTimerSensor(c).extra_state_attributes["id"] == "expired"


def test_clock_correction_crossing_dst_uses_elapsed_utc_time(freezer):
    from datetime import timedelta

    freezer.move_to("2026-04-04T13:00:00+00:00")
    stored = timer("dst", 2)
    stored["fireTime"] = {
        "year": 2026,
        "month": 4,
        "day": 5,
        "hour": 2,
        "minute": 59,
        "second": 30,
    }
    c = coordinator([stored])
    c.client = SimpleNamespace(device_time=datetime.now(UTC) - timedelta(seconds=75))
    assert CitationNextTimerSensor(c).native_value == datetime(
        2026, 4, 4, 14, 0, 45, tzinfo=UTC
    )
