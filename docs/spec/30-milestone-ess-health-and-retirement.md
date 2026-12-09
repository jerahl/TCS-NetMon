# Spec 30 — Events & State snapshot health, and retiring cameras Milestone dropped

**Status:** built 2026-12-09 on `claude/ess-degraded-orphans`. No new dependency, no source writes (both changes touch only NetMon's own tables).
**Origin:** Milestone status check, 2026-12-09.

## 1. The snapshot gets its own NetMon Status row

Each Milestone cycle (120 s) opens the Events & State WebSocket and asks `getState` for every camera's Communication state. That snapshot is what re-confirms unchanged cameras; without it they age to `stale` after `ess_stale_after_s` (30 min).

The cycle deliberately survives a failed snapshot (ESS is enrichment), so a failure was only a log warning plus `"ess"` in that one cycle's `degraded` list. NetMon Status shows `collector_health`, not `degraded`. On 2026-12-09 the snapshot timed out 7–12 times an hour from 08:00, and three fresh connections in a row hung for 50 s, while NetMon Status showed the Milestone collector healthy with 0 failures.

Now:

* **`collector_health` row `milestone_ess_snapshot`**, written every cycle the ESS is enabled. Success records the number of camera verdicts; failure records the reason (`TimeoutError`, `ConnectionClosedError: …`, or "answered getState with no states") and increments `consecutive_failures`. NetMon Status lists it like any collector, so a sustained failure reads `error` with a growing count.
* **`milestone.overview` gains `ess_snapshots_1h` and `ess_snapshot_failures_1h`**, so an intermittent problem stays visible right after a success resets the row.

## 2. Cameras Milestone no longer lists

Camera devices are created by Registry → Import from Milestone and were never removed. When Milestone drops a camera, its `cameras` row is pruned but the device stays enabled with whatever status it last had. On 2026-12-09, 109 such devices still read `blind` from an estate-wide blinding on 2026-12-08 09:00 that nothing would ever clear. That inflated the blind count from 46 to 155, and kept them pinged, alerted on (`source_blind`) and eligible for camera automation.

After every successful, non-empty camera list:

| Situation | Action |
|---|---|
| Registered camera (enabled) absent from the list | `milestone_missing_since` stamped on first absence; `source_status = removed` (severity `unknown`, source `milestone`). |
| Absent longer than `retire_missing_after_s` (default 86,400 = 24 h) | **Retired:** `enabled = 0`, `retired_at`, `retired_reason = "not in Milestone's camera list since …"`. Disabled devices drop out of every page, the poller, the alert engine and automation. |
| Camera listed again | Stamp cleared. If this collector retired it (`retired_at` set), it is re-enabled. |
| Camera an operator disabled (`retired_at` NULL) | Never touched. |

* `removed` matches no alert rule (`source_blind` is `eq blind`, `device_source_down` is `eq down`), so those alerts clear.
* **Guard:** if more than max(25, 10%) of enabled registered cameras are absent at once, the list is treated as suspect: nothing is marked, and `"retire_guard"` goes into `degraded`. A partial or short list must never look like a mass removal.
* `retire_missing_after_s = 0` marks cameras `removed` but never retires them.

Migration 047 adds `devices.milestone_missing_since`, `retired_at` and `retired_reason`.

## 3. Config

```ini
[milestone]
retire_missing_after_s = 86400
```

## 4. Rollback

`retire_missing_after_s = 0` stops retirements. To undo retirements and remove the columns, use the rollback block in `migrations/047_camera_retirement.sql`. The snapshot health row needs no rollback; delete it from `collector_health` if unwanted.
