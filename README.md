# Harman Kardon Citation for Home Assistant

![Harman Kardon Citation Oasis](assets/citation-oasis.jpg)

Local control and alarm management for Harman Kardon Citation speakers using
their StreamSDK HTTP API. Requires Home Assistant **2026.9.4 or newer**.
**Tested device:** Harman Kardon Citation Oasis DAB. Other Citation models are
unverified.

<!-- ha-marketplace:exclude-start -->
## Installation

[![Open in Home Assistant](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=Innoxious&repository=hk-citation-home-assistant&category=integration)

- **Marketplace (Home Assistant 2026.11 or newer).** Go to **Settings →
  Marketplace → Add from link**, connect GitHub when prompted, and enter
  `https://github.com/Innoxious/hk-citation-home-assistant`. Choose **Integration**
  if prompted, then open **Harman Kardon Citation** and select **Install**.
- **HACS (Home Assistant 2026.9.4 through 2026.10).** Open **HACS → ⋮ → Custom
  repositories**, add the same URL with category **Integration**, then download
  **Harman Kardon Citation** and restart Home Assistant.
- **Manual.** Download the source ZIP from the [latest release](https://github.com/Innoxious/hk-citation-home-assistant/releases/latest).
  Copy `custom_components/harman_kardon_citation` into the `custom_components`
  folder in your Home Assistant configuration directory, then restart Home
  Assistant. For a manual upgrade, replace the component folder and restart.
  Keep the existing integration entry to retain its entities and automations.

<!-- ha-marketplace:exclude-end -->

## Set up your speaker

After installation, go to **Settings → Devices & services**. Set up the
discovered speaker, or select **Add integration → Harman Kardon Citation** and
enter the speaker's local IP address. Automatic discovery uses Google Cast mDNS.

## Features

New in 0.7.0:

- Clock offset, last successful contact, connection and event-listener diagnostics.
- Automatic repair notices for sustained clock drift or prolonged loss of speaker state.
- Passive health checks using existing requests, including offline setup retries.

Added in 0.6.0:

- Display brightness and a 24-hour clock switch.
- Maximum playback volume and maximum startup volume controls.
- Read-only reported microphone mute.
- Native `start_timer` / `cancel_timer` actions, a timer count and next-timer deadline.
- Direct AUX/DAB selection on supported Oasis devices, with actual player-state checks.
- An included Oasis product image for Home Assistant’s integration icon and logo.

Writable settings require both immediate and delayed independent speaker reads.
Source and playback actions verify actual player state rather than action acknowledgements.
Maximum startup volume is a stored boot-time cap; reboot behavior has not been tested.


- Verified local playback resume/pause/stop, volume and mute controls.
- A next-source button cycling the verified AUX/DAB inputs.
- The existing network-standby action and metadata refresh button.
- Native alarm creation, editing and removal, with stored-schedule confirmation.
- Next-alarm timestamp, enabled-alarm count and alarm status.
- Alarm minimum volume and snooze duration where supported by device metadata.
- DAB alarm setting and Cast night-mode/group information where available.
- Local event updates, reconnect/resynchronization and a 60-second fallback poll.
- A diagnostic **Refresh metadata** button and recursively redacted diagnostics.

Cast setup metadata is read once during setup and on explicit metadata refresh.
It is not polled in the normal update loop: HK/JBL devices have a history of
problems with repeated Cast setup polling. Night-mode and group information is
therefore a cached snapshot until metadata is explicitly refreshed.

## Alarm actions

These actions target exactly one Citation device. Time is in the **speaker's
local timezone**, in `HH:MM` 24-hour format. Configure its timezone and time
synchronization correctly before using an alarm.

```yaml
action: harman_kardon_citation.create_alarm
data:
  device_id: YOUR_CITATION_DEVICE_ID
  name: Wake up
  time: "07:30"
  repeat: daily
response_variable: alarm_result
```

Repeat choices: `once` or `daily`. Creation returns an `alarm_id` plus the saved
time, repeat mode and `persisted: true` only after independent stored readback.
Scripts can capture the action response with `response_variable`.

```yaml
action: harman_kardon_citation.update_alarm
data:
  device_id: YOUR_CITATION_DEVICE_ID
  alarm_id: "00000000-0000-0000-0000-000000000001"
  time: "08:00"
  repeat: once
```

An update requires at least one of `name`, `time` or `repeat`.

```yaml
action: harman_kardon_citation.remove_alarm
data:
  device_id: YOUR_CITATION_DEVICE_ID
  alarm_id: "00000000-0000-0000-0000-000000000001"
```

Only **locally created alarms** can be edited or removed. Assistant-owned
`GVA Alarm` records are informational and remain protected. The integration
does not replace the complete stored-alert list and never automatically replays
an ambiguous save request. If a write cannot be confirmed, the action fails;
inspect the speaker's stored alarms before retrying creation.

Creation, renaming, time/repeat editing and cleanup were verified through the
installed HA actions on Oasis, with independent immediate and delayed speaker
readback. External alarm creation reached HA through the event listener in
2.8 seconds, ahead of the 60-second fallback interval. Speaker reboot durability
and actual alarm ringing remain unverified. Weekday-specific repeats are
withheld: the tested firmware saves a weekend recurrence but schedules its first
fire on the current weekday. The native editor exposes no date field to correct
that first occurrence. Alarm enable/disable, skip-next and snooze/dismiss are
not exposed without an independently verifiable local action.

## Timer actions

```yaml
action: harman_kardon_citation.start_timer
data:
  device_id: YOUR_CITATION_DEVICE_ID
  name: Tea
  duration_seconds: 180
response_variable: timer_result
```

Durations are whole seconds from 1 to 86399. The response contains `timer_id`,
`duration_seconds`, the speaker's stored `fire_time`, and `persisted: true` only
after separate stored-list and countdown verification. Keep the returned ID:

```yaml
action: harman_kardon_citation.cancel_timer
data:
  device_id: YOUR_CITATION_DEVICE_ID
  timer_id: "00000000-0000-0000-0000-000000000001"
```

Cancellation stops and removes that local timer, confirming absence twice.
Alarm and timer transactions share a per-speaker lock, and ambiguous start
requests are never replayed automatically. Google-owned alerts remain protected.

The **Next timer** sensor exposes a timestamp for countdown displays and the
next timer's ID, name, duration and reported state. Its timestamp compensates
for an observed speaker clock offset using the local HTTP Date header; this
uses existing requests and makes no extra Cast calls. The **Timers** count
reflects stored active/ringing records. The tested firmware can retain an
`active` record after its countdown expires; that flag alone does not prove
that audio is ringing. Timer expiry sound still needs reliable validation.

## Troubleshooting and limitations

Use a DHCP reservation for the speaker. Home Assistant retries setup when the
speaker is offline and marks entities unavailable after failed local updates.
Optional features are added when first detected; failure of one optional
endpoint does not make playback unavailable.

### Clock and connection health

The device page includes four diagnostic entities:

- **Clock offset**, in seconds, estimated from the speaker's HTTP `Date` header.
  Positive values mean the speaker is behind HA; negative values mean it is ahead.
  Missing or stale observations and an unavailable speaker show an unknown value.
- **Last successful contact**, the latest complete state read or successful event
  heartbeat, including an empty heartbeat. It stays visible during an outage
  while the integration is loaded; its history starts again when HA restarts.
- **Connection**, whether a complete speaker-state read has succeeded. Optional
  event-listener failure alone does not turn this off.
- **Event listener**, whether local event polling has succeeded. When disconnected,
  the existing 60-second state poll remains the fallback.

An HA repair notice appears when fresh HTTP clock observations show an offset
of at least **60 seconds** in the same direction across at least **two minutes**.
Observations older than three minutes cannot confirm clock drift. A fresh reading
within **30 seconds** clears the notice; this separate threshold prevents flapping.
Native alarms use the speaker clock. This estimate does not verify external time
synchronization or the physical display, and the integration does not set the clock.

A separate repair notice appears after **five minutes** without a successful
complete state read. Its grace period survives HA's automatic setup retries,
including a speaker that is offline during startup. Check power, Wi-Fi and the
configured IP address; use **Reconfigure** if the address changed. This notice
clears when state reading recovers. Neither notice creates extra speaker requests
or extra Cast setup polling. Notices are removed on unload, disable or removal
and are re-evaluated after HA restarts.

Initially offline entries cannot load new diagnostic entities until the speaker
is identified successfully, but their prolonged-outage repair notice still works.

Use **Refresh metadata** after changing Cast grouping or night-mode settings.
Its cached data is not a live group-membership guarantee. Group playback routing
uses the last known unambiguous leader; refreshing is appropriate after a group
change. Speaker-local volume controls remain local.

Local AUX/DAB playback resumes by reselecting the retained input: the firmware's
raw play/resume command stopped playback during testing. Play is offered only
when that local input can be resumed. Cast/AirPlay resume is withheld until it
can be validated; pause/stop verify the actual reported state. Group routing
applies only to active Cast playback, rather than cached group membership alone.

Source selection can start playback and may unmute the speaker on this firmware.
Bluetooth passed to the Citation source action incorrectly selected AUX during
validation, so it is not offered as a selectable local input. Radio preset
actions and a wireless-charging state were not discovered; neither is exposed.

The device HTTP API has no authentication, so use it on a trusted local network.
Diagnostics redact addresses, identifiers, credentials and personal labels.
Do not publish raw device settings dumps or household HA configuration.

## Development

```bash
python3.14 -m venv .venv
.venv/bin/python -m pip install -r requirements-test.txt
.venv/bin/python -m pytest tests
.venv/bin/ruff check .
.venv/bin/ruff format --check .
```

Tests use real Home Assistant APIs with synthetic speaker data and mocked
network effects. CI runs the tests, Ruff checks and Home Assistant's hassfest
validation. Hardware checks also independently read the speaker after writes
and restore original values after synthetic validation.

## Protocol references

The local web UI bundles `/jsapi/nsdk-api.js`. Alarm editing begins at
`alerts:alarmView` (the `alerts:` root has no slash), which redirects to a
short-lived editor handle. The integration serializes transactions, writes and
reads draft fields, accepts once, then verifies the resulting stored alarm and
repeat settings through a fresh editor. Event queues live under `/api/event/`;
their poll timeout is expressed in seconds.

This project is independent of Harman Kardon and Google.
