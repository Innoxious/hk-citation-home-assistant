"""Passive clock and connection diagnostics with actionable repair notices."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from math import isfinite
from time import monotonic
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later

from .const import DOMAIN

CLOCK_WARNING_SECONDS = 60
CLOCK_CLEAR_SECONDS = 30
CLOCK_CONFIRMATION_SECONDS = 120
CLOCK_MAX_SAMPLE_AGE = 180
CONNECTION_GRACE_SECONDS = 300
_HEALTH_DATA = f"{DOMAIN}_health"
_ACTIVE_STATES = {
    ConfigEntryState.LOADED,
    ConfigEntryState.SETUP_IN_PROGRESS,
    ConfigEntryState.SETUP_RETRY,
}


class CitationHealth:
    """Keep health through setup retries, without extra requests or polling."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.device_name = entry.title
        self.connected = False
        self.event_listener_connected = False
        self.last_successful_contact: datetime | None = None
        self.clock_offset_seconds: float | None = None
        self.closed = False
        self._close_pending = False
        self._listeners: set[Callable[[], None]] = set()
        self._connection_cancel: Callable[[], None] | None = None
        self._clock_observed_at: float | None = None
        self._drift_started: float | None = None
        self._drift_sign: bool | None = None
        self._clock_issue_offset: int | None = None
        self._remove_state_listener = entry.async_on_state_change(
            self._async_entry_state_changed
        )
        self._remove_update_listener = entry.add_update_listener(
            self._async_entry_updated
        )
        self._remove_stop_listener = hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STOP, self._async_stop
        )

    @callback
    def _async_stop(self, _event: Any) -> None:
        # Nonpersistent issues are re-evaluated on boot. Keep stored ignore
        # choices; deleting the issue here would undo the user's dismissal.
        self.async_close(clear_issues=False)

    def issue_id(self, kind: str) -> str:
        """Scope notices independently to each speaker."""
        return f"{kind}_{self.entry.entry_id}"

    @property
    def device_label(self) -> str:
        """Use the household's HA device label even during an offline setup."""
        devices = dr.async_entries_for_config_entry(
            dr.async_get(self.hass), self.entry.entry_id
        )
        if len(devices) == 1:
            return devices[0].name_by_user or devices[0].name or self.device_name
        return self.device_name

    @callback
    def async_add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    @callback
    def _async_notify(self) -> None:
        for listener in tuple(self._listeners):
            listener()

    @callback
    def async_record_contact(self) -> None:
        """Record a successful state read or event heartbeat, including empties."""
        if not self.closed:
            self.last_successful_contact = datetime.now(UTC)
            self._async_notify()

    @callback
    def async_set_event_listener(self, connected: bool) -> None:
        if not self.closed and self.event_listener_connected != connected:
            self.event_listener_connected = connected
            self._async_notify()

    @property
    def clock_sample_fresh(self) -> bool:
        return (
            self._clock_observed_at is not None
            and monotonic() - self._clock_observed_at <= CLOCK_MAX_SAMPLE_AGE
        )

    @callback
    def async_record_snapshot(self, offset: Any, sample_age: Any) -> None:
        """Only a complete snapshot establishes usable speaker connectivity."""
        if self.closed:
            return
        self.connected = True
        if self._connection_cancel is not None:
            self._connection_cancel()
            self._connection_cancel = None
        ir.async_delete_issue(
            self.hass, DOMAIN, self.issue_id("connection_unavailable")
        )
        self._async_observe_clock(offset, sample_age)
        self.async_record_contact()

    @callback
    def _async_observe_clock(self, offset: Any, sample_age: Any) -> None:
        now = monotonic()
        if (
            type(offset) not in {int, float}
            or not isfinite(offset)
            or type(sample_age) not in {int, float}
            or not isfinite(sample_age)
            or not 0 <= sample_age <= CLOCK_MAX_SAMPLE_AGE
        ):
            self.clock_offset_seconds = None
            self._drift_started = None
            return
        observed_at = now - sample_age
        self.clock_offset_seconds = round(offset, 1)
        previous = self._clock_observed_at
        if previous is not None and observed_at <= previous + 0.001:
            return  # An extrapolated old Date header is not another observation.
        self._clock_observed_at = observed_at
        if abs(offset) <= CLOCK_CLEAR_SECONDS:
            self._drift_started = None
            self._clock_issue_offset = None
            ir.async_delete_issue(self.hass, DOMAIN, self.issue_id("clock_drift"))
            return
        if abs(offset) < CLOCK_WARNING_SECONDS:
            self._drift_started = None
            return
        if (
            self._drift_started is None
            or self._drift_sign != (offset > 0)
            or previous is None
            or observed_at - previous > CLOCK_MAX_SAMPLE_AGE
        ):
            self._drift_started = observed_at
            self._drift_sign = offset > 0
            return
        if observed_at - self._drift_started < CLOCK_CONFIRMATION_SECONDS:
            return
        rounded = round(offset)
        if (
            self._clock_issue_offset is None
            or abs(rounded - self._clock_issue_offset) >= 5
        ):
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                self.issue_id("clock_drift"),
                is_fixable=False,
                is_persistent=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="clock_drift",
                translation_placeholders={
                    "device_name": self.device_label,
                    "offset_seconds": str(rounded),
                },
            )
            self._clock_issue_offset = rounded

    @callback
    def async_record_failure(self) -> None:
        """Allow transient failures; preserve the grace period across retries."""
        if self.closed:
            return
        self.connected = False
        self._drift_started = None
        if self._connection_cancel is None:
            self._connection_cancel = async_call_later(
                self.hass, CONNECTION_GRACE_SECONDS, self._async_connection_issue
            )
        self._async_notify()

    @callback
    def _async_connection_issue(self, _now: datetime) -> None:
        if (
            self.closed
            or self.connected
            or self.entry.disabled_by is not None
            or self.entry.state not in _ACTIVE_STATES
        ):
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self.issue_id("connection_unavailable"),
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key="connection_unavailable",
            translation_placeholders={"device_name": self.device_label},
        )

    @callback
    def _async_entry_state_changed(self) -> None:
        if self.entry.disabled_by is not None or self.entry.state not in _ACTIVE_STATES:
            # ConfigEntry iterates its listener list directly. Remove ours later.
            self._close_pending = True
            self.hass.loop.call_soon(self.async_close)

    async def _async_entry_updated(
        self, hass: HomeAssistant, entry: ConfigEntry
    ) -> None:
        if entry.disabled_by is not None:
            self.async_close()

    @callback
    def async_close(self, *, clear_issues: bool = True) -> None:
        """Cancel notice timers and clean up on unload, disable, removal or stop."""
        if self.closed:
            return
        self.closed = True
        if self._connection_cancel is not None:
            self._connection_cancel()
            self._connection_cancel = None
        self._remove_state_listener()
        self._remove_update_listener()
        self._remove_stop_listener()
        if clear_issues:
            for kind in ("clock_drift", "connection_unavailable"):
                ir.async_delete_issue(self.hass, DOMAIN, self.issue_id(kind))
        monitors = self.hass.data.get(_HEALTH_DATA, {})
        if monitors.get(self.entry.entry_id) is self:
            monitors.pop(self.entry.entry_id)
        self._listeners.clear()


@callback
def async_get_health(hass: HomeAssistant, entry: ConfigEntry) -> CitationHealth:
    """One passive monitor survives a speaker's failed setup attempts."""
    monitors = hass.data.setdefault(_HEALTH_DATA, {})
    if (
        entry.entry_id not in monitors
        or monitors[entry.entry_id]._close_pending
        or monitors[entry.entry_id].closed
    ):
        monitors[entry.entry_id] = CitationHealth(hass, entry)
    return monitors[entry.entry_id]


@callback
def async_remove_health(hass: HomeAssistant, entry: ConfigEntry) -> None:
    if monitor := hass.data.get(_HEALTH_DATA, {}).get(entry.entry_id):
        monitor.async_close()
