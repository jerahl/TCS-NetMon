# Spec 35 — Alert when a recorder holds less than 30 days of footage

**Status:** built 2026-12-14 on `claude/recorder-retention-alert`. Migration 050 adds two dimensions and three enabled alert rules. No new dependency, no source write, and no change on the agent side.
**Owner decision (2026-12-14):**
- Each recorder keeps 30 days in live storage with no archive. Live retention is 30 days, with a per-recorder max size about 25% above the 30-day need.
- The owner approved the alert and this plan ("yes").

## 1. What can cut footage short

Milestone deletes by **size** as well as age. Footage is lost before 30 days in two ways:
- the storage reaches its max size;
- the disk fills.

The alert has to catch the effect, which is fewer days held, and also the cause, which is storage running out of room. The cause shows first.

## 2. Inputs (all already in the agent feed, spec 33)

| Agent data | Cadence | Used for |
|---|---|---|
| `recorder_retention` / `/v1/state recorders[].retention` | daily, and on agent start | configured days; held min, median and max days |
| `storage_status` / `/v1/state storages[]` | 5 min | tier; used, max and disk-free bytes; used % of max; `limited_by`; retain days |
| `camera_retention` / `/v1/state cameras[].retention` | daily | per-camera oldest start, retention days, hours since last recording, error |

The time of a recorder's measurement is the `ts` of its latest `recorder_retention` record. Raw records are kept for 14 days.

## 3. Rules

Both dimensions are written on the recording server's device after every state cycle (300 s). Source is `milestone_agent`.

### `retention` (alerts)

- **Target:** `target_days` (30), or the recorder's `configured_days` if that is lower. A recorder deliberately set to fewer days is not short at its own setting. Today 21 recorders are configured for 61 days (archive) and TMS for 30, so the target is 30 for all of them before and after the change.

| Value | When | Rule | Severity |
|---|---|---|---|
| `ok` | median held ≥ target − 1 | — | — |
| `short` | median < target − 1 | `recorder_retention_short` | warn, no hold |
| `critical` | median < target − 3 | `recorder_retention_critical` | crit, no hold |
| `unknown` | no measurement, no median, or measurement older than 36 h | none (shown, never `ok`) | — |

- **Why the 1-day allowance:** Milestone deletes in cycles, so a 30-day recorder sits at about 29.3–30. TMS measured 29.33.
- **Clearing:** the alert clears when the median is back at or above target − 1.

### `storage_headroom` (alert: `recorder_storage_tight`, warn, held 30 min)

`tight` when **any** live-tier storage meets one of these:

- `limited_by = max_size` and `used_pct_of_max ≥ 95`;
- disk free under 5%;
- projected days under 33;
- the storage reports `available = false`.

**Disk size and write rate:**
- The disk size isn't reported, so it is taken as `used + disk_free`. That is an underestimate if other data shares the disk, so it errs toward warning.
- The write rate is `used ÷ min(retain_days, median held)`.
- The projection is `min(max_bytes, disk size) ÷ rate`.

`unknown` when no live storage is reported.

**Deliberately not a trigger:** `limited_by = disk` on its own. On 2026-12-14 it was true on 18 of 22 recorders, because their max size is set larger than the disk, and all of them had at least 20% free.

### Cameras short on footage (shown, never alerted)

- **Listed when:** a camera's reach is under target − 2 days. Reach = `retention_days + last_recorded_hours_ago / 24`. Without the second term, a motion-only camera looks short by however long it has been idle: TMS drops from 64 cameras to 20 under 29 days.
- **Skipped:**
  - cameras with no recordings or with a measurement error;
  - disabled cameras;
  - cameras whose NetMon registry row is less than 30 days old, because they can't hold 30 days yet.
- **Why target − 2 and not target − 1:** a 30-day recorder sits at about 29.3.

## 4. Output

- **`device_state`:** `retention` and `storage_headroom` on each recording server that has a `device_id`, through `write_states`, so transitions land in `state_events`.
- **Snapshot `milestone_agent.retention`:** policy, summary counts, and one row per recorder with target, held days, verdicts with reasons, live storages (free %, projection) and the short-camera list.
- **`GET /api/surveillance/retention?recorder=`** (viewer role): the snapshot, optionally narrowed to one recorder by id, device id or name.
- **Thresholds:** the `milestone_agent.retention_*` settings (target, warning, critical and camera allowances, max %, disk free %, projection days). They take effect on restart, like the rest of the section.

## 5. Failure behaviour (CLAUDE.md §4.5)

- If evaluation raises, the `milestone_agent_state` task fails, and the previous verdicts keep their old `updated_at`.
- A missing or stale measurement is `unknown`, which no rule matches. The retention view shows it with its reason.

## 6. State on 2026-12-14 (dry run, before the archive change)

- **Retention:** all 22 recorders `ok`. Lowest is TMS at 29.33 against a warning point below 29.
- **Headroom:** all 22 `ok`. The tightest are EMS (projected 37.6 d, 20% disk free) and WMS (38.3 d, 22% free).
- **Short cameras:** 26 across 12 recorders. RQS has 6; TMS and VES have 4 each.
- **After the archive is removed:** the projection changes. The MiMon sizing puts EMS at about 51 d and WMS at about 35 d at a full school month's rate, so WMS stays close to the 33-day line.

## 7. Rollback

See `migrations/050_recorder_retention_alert.sql`. Disabling the three rules stops the alerts without a deploy.
