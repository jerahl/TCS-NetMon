# Spec 31 — Recorder fault: a camera error its device has outlived

**Status:** built 2026-12-09 on `claude/recorder-fault`. GET and the existing Events & State verbs only, no new dependency. §1–5 need no migration; §6 adds migration 048.
**Owner decisions (2026-12-09):** infer it from data NetMon already reads, not from the Recorder Status Service (SOAP over POST, declined). Show the camera as a **recorder fault**, not down, with the problem flagged on its recorder.

## 1. The case

10.108.18.41 - Camera 1 (WFS) showed `down_source_only` in NetMon and up in the Smart Client. The Management Client named the cause: **writing to database failed**. That's the recorder failing the camera, not the camera being down.

Milestone's Events & State carries only a bare camera `CommunicationError`, with no reason field. Neither the Events API (`/api/rest/v1/events`) nor any Events & State type carries the database-write flag; it lives in the Recorder Status Service, which needs SOAP over POST. What Events & State *does* show is the contradiction:

| State | Time (UTC) |
|---|---|
| camera `CommunicationError` | 2026-12-08 20:46:18.246 |
| hardware `CommunicationStartedHardware` | 2026-12-08 20:46:18.262 |
| camera RecordingStopped, LiveClientFeedRequested | 2026-12-09 |

## 2. Rule

A camera whose own Communication state is `CommunicationError` or `CommunicationStopped` is a **recorder fault** when its device (`cameras.hardware_id`) reported `CommunicationStartedHardware` or `CommunicationStartedHw` **after** the camera's state. Otherwise it stays down.

* Device in error, device started before the camera failed, or no device state: down, unchanged.
* Unparseable times: the camera's own verdict stands.
* Both device families (`…Hardware`, `…Hw`) are read; the newest state wins.

`netmon.collectors.milestone.camera_verdict` is the one implementation. The 120 s cycle uses it on its snapshot, and `ess_live` uses it on every camera or device event and on its connect snapshot, so either side changing re-decides the camera.

## 3. What it changes

* **Events & State subscription** adds the `hardware` resource type, narrowed to the six device Communication states. Live on 2026-12-09, the snapshot completed in 3.9 s with them included.
* **`source_status = recorder_fault`** (severity `warn`), and a new reachability tier, **`recorder_fault`** (warn), whatever ping says. No alert rule matches it (`device_source_down` is `eq down`), it isn't `down_source_only`, and it doesn't feed camera automation.
* **UI:** the camera shows "Recorder fault". The Cameras page gains a "Recorder fault" status filter. The Recording Servers tab shows "N recorder fault" on the recorder, linked to that filter, and the tab's kicker, badge and overview tile count recorders failing cameras. The cameras tile names recorder faults separately.
* **API:** `/api/surveillance/servers` adds `cameras_recorder_fault`; `/summary` adds `servers_recorder_fault`; the site and group roll-ups add a `recorder_fault` count.

Dry run on 2026-12-09: 3 cameras reclassified (WFS 10.108.18.41, CHS AXIS 10.32.18.162 Camera 2, NHS-SW-17). The other 23 camera errors stayed down.

## 4. Limits

This is an inference. It catches a recorder failing a camera whose device has since reported in. It won't catch a write failure that starts while the device stays connected with no Communication change. Only the Recorder Status Service's `ErrorWritingGop`-style flags would, which needs owner sign-off for SOAP POST.

## 5. Rollback

Revert the commit. No schema change; existing `recorder_fault` rows are rewritten by the next snapshot.

## 6. Feed overflow (added 2026-12-09)

**Why:** a direct read of Milestone's SQL databases (`netmon_ro`, a spike only, no code shipped) found the Log Server recorded **58,096 "Media overflow" events across 900 cameras** in the week to 2026-12-04, when recorder logging to the Log Server stopped with the 2026 R2 upgrade. Overflow is the recorder failing to keep up writing a camera's video. Events & State publishes it as a stateful pair, `FeedOverflowBegin` / `FeedOverflowStopped`. 298 cameras carried one on 2026-12-09.

**Collection:** the 120 s cycle's snapshot subscription adds those two camera event types (`ess_camera_cycle_wanted`). `ess_live` does not subscribe to them: at about 6 events a minute estate-wide, the live stream would spend its writes on churn, and two minutes is current enough for a recorder trend.

**Storage:** migration 048, `camera_feed_overflow`. One row per camera with an overflow state: `in_overflow`, `state_at` (UTC time of that state: since when it's overflowing, or when the last overflow ended), `updated_at`. Replaced only after a successful snapshot; a failed one leaves the rows aging.

**Surfaces:**
* `/api/surveillance/servers` adds `cameras_overflowing` (now) and `cameras_overflowed_24h` (overflowing now, or a state change within 24 h). `/summary` adds `servers_overflowing`.
* The Recording Servers tab shows "N overflowing" (warn) and "M overflowed 24h", and the kicker and tab badge count recorders overflowing.
* The camera page shows a "feed: overflowing" pill, or "last overflow … ago".
* No alert rule: it's a recorder-capacity signal, shown on the recorder.

**SQL access, for the record:** the system log (`SurveillanceLogServerV2.LogServer.MessageInstance_Active`) is readable but has had no recorder entries since 2026-12-04 21:57 UTC. Fixing the recorders' logging to the Log Server is a Milestone-side task. NetMon takes no SQL Server dependency.

