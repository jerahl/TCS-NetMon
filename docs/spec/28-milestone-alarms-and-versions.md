# Spec 28 — Milestone alarms and recorder version drift

**Status:** built 2026-12-08 on `claude/milestone-alarms-versions`. Read-only, no new dependency, no write path. `[milestone] alarms_enabled` (default on) turns the alarm read off without a deploy.
**Origin:** XProtect 2026 R2 review, 2026-12-08. Probing the live gateway (`milestonegw`, product version 26.2.20486.1) turned up two things NetMon could not see:

* **32 High-priority "Gun Detection" alarms open in Milestone**, every one in state *New*, none assigned, the oldest from 2026-11-09. NetMon read Milestone's cameras, recorders and Events/State, but not its Alarm Manager, so a month of unhandled weapon-detection alarms was invisible here.
* **One recorder left behind by the upgrade.** `tran-bcd-ms` still reports 25.2.16119.1 while the other 21 report 26.2.20486.1. NetMon already stored every recorder's version and showed it in a column; nothing compared it against anything.

## 1. Milestone alarms (RESTful Alarms API)

### 1.1 Source

`GET /api/rest/v1/alarms?page=N&size=500&orderBy=desc:'time'` through the API Gateway, the same bearer token as the Config API. Documented at <https://doc.developer.milestonesys.com/mipvmsapi/api/alarms-rest/v1/> (XProtect 2023 R2+, out of beta in 2024 R2). GET only — the API also offers `PATCH /alarms/{id}` (acknowledge/assign/close) and `POST /alarms` (trigger); NetMon calls neither (CLAUDE.md §4.1).

Fields kept per alarm: `id`, `localId`, `name`, `message`, `sourceName`, `cameraId`, `state{level,name}`, `priority{level,name}`, `category.name`, `assignedTo.displayName`, `time`, `lastUpdatedTime`.

**States on this estate** (`/alarmStates`): New (1), In progress (4), On hold (9), Closed (11). **Priorities** (`/alarmPriorities`): High (1), Medium (2), Low (3) — a *lower* level is more urgent.

### 1.2 Which alarms

Every alarm whose state is not Closed. Server-side filtering is not used: the Alarms API silently ignores a filter parameter it does not recognise (`?state.level=notEquals:11` and `?stateLevel=lt:11` both returned the unfiltered list on 2026-12-08), so a wrong guess would read as "filtered" while returning everything. Instead the collector pages newest-first and drops Closed itself, stopping at an empty page or at `alarms_max_pages` (default 10 × 500 = 5,000 alarms). Hitting the cap is recorded (`alarms_truncated`) rather than silently treated as the whole list.

### 1.3 Storage

New table `milestone_alarms` (migration 045): one row per open alarm, replace-on-refresh, `updated_at` on every row, no history (Milestone keeps the history; NetMon is not a second Alarm Manager). `device_id` is the registry device for `cameraId` (cameras are registered by Milestone camera id in `devices.milestone_hardware_id`), NULL when the alarm's source is not a registered camera.

The table is replaced **only after a successful fetch**. A failed fetch keeps the previous rows, visibly aged by `updated_at`, and adds `"alarms"` to the overview's `degraded` list (§4.5). An empty successful fetch does clear the table — "no open alarms" is a real answer.

Counts go into the `milestone.overview` snapshot: `alarms_open`, `alarms_open_high`, `alarms_unassigned`, `alarms_oldest_open`, `alarms_truncated`, `alarms_at`.

### 1.4 UI

Surveillance → Alarms tab gains a read-only **Milestone alarms** card above NetMon's own surveillance alerts: priority, state, name, camera (linked to `#/camera/:id` when registered), when, assigned to, and age. No action buttons — acknowledging, assigning and closing stay in the Smart Client, which is where the operator also sees the video. The tab's badge counts both lists and goes red when any open High-priority Milestone alarm exists.

### 1.5 Not in this spec

* An alert rule for "High alarm unacknowledged for N minutes" (review item #2). It builds on the table here and needs its own shadow period.
* Subscribing to alarm events over the Events/State WebSocket. Polling every Milestone cycle (120 s) is enough for a dashboard; the ESS verbs stay the three in CLAUDE.md §3.

## 2. Recorder version drift

### 2.1 Rule

A recorder is **behind** when the first two parts of its `version` (major.minor — `26.2` of `26.2.20486.1`) differ from the management server's (`/sites` → `version`, `26.2.0.1`). Only major.minor is compared because the two sources format the build differently (`26.2.0.1` vs `26.2.20486.1`), so a full-string comparison would flag every recorder. A recorder or management server with no version reported is never flagged — unknown is not drift.

### 2.2 Where it shows

* `/api/surveillance/servers` adds `version_behind` (bool) per row.
* `/api/surveillance/summary` adds `servers_version_behind` (count) and `management_version`.
* Recording Servers tab: a warn pill beside the version of a behind recorder, with the management server's version in the tooltip; the tab kicker names the count.

Computed at read time from columns NetMon already has. No migration, no collector change, no alert.

## 3. Config

```ini
[milestone]
alarms_enabled = true       ; read open alarms each cycle (GET only)
alarms_max_pages = 10       ; × 500 alarms, newest first
```

## 4. Rollback

`alarms_enabled = false` stops the read; the table keeps its last rows, aging. Full removal: the rollback block in `migrations/045_milestone_alarms.sql`. Version drift has nothing to roll back — it is a read-time comparison.
