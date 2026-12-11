# Spec 34 — Registering cameras Milestone added after the last seed

**Status:** built 2026-12-11 on `claude/milestone-auto-register`. No migration, no new dependency, no source write. `[milestone] register_new` defaults on and can be switched off without a deploy.
**Owner decision (2026-12-11):** "change NetMon so it registers new Milestone cameras automatically".

## 1. The gap

NetMon's registry (`devices`) came only from `netmon-seed`. The Milestone collector writes state only for devices whose `milestone_hardware_id` matches, so a camera added in Milestone after the last seed was never monitored. That meant no state, no ping, no alerts and no automation for it.

The Milestone agent side-by-side (spec 33) found **13 enabled, working cameras** like this on 2026-12-11: 4 on ALB-BCD-DVR, 6 on WFS-BCD-DVR, and one each on NMS, TMS and UP.

## 2. Rule

Each Milestone cycle, after a successful `/recordingServers` and `/cameras` read and before any state write:

* **Register:** a camera or recording server whose GUID matches no `devices` row in any state (enabled, disabled, retired or missing) is inserted as `enabled = 1`, with `snmp_capable = 0`, `site` NULL, and the Milestone name.
  * Disabled, retired and missing rows belong to spec 30 and the operator, and are never re-created or edited here. A retired camera that reappears is still handled by spec 30.
  * GUIDs compare case-insensitively.
* **Name:** `devices.name` is unique, so a taken name gets the GUID's first block: `Name [abcdef12]`.
* **Cap:** at most `register_max` (200) new devices a cycle. A bigger batch is logged as a warning and reported as `capped`, and the rest wait for later cycles.
* **Same cycle:** the registry is re-read, so the new camera gets its state, its `cameras` row and its address (`_sync_camera_addresses`) in the cycle that found it.
* **Site:** once the `cameras` row carries the recorder link, the new camera takes, in order:
  1. The site that at least 95% of at least 5 sited, unretired cameras on its recorder share. On 2026-12-11, 20 of 22 recorders are 100% one site and the other two are 99%.
  2. Otherwise, the recorder device's own site.
  3. Otherwise, `Unassigned`.
  * There is no name or subnet guessing (siteresolve's rule: an honest `Unassigned` beats a wrong school).
  * If the recorder link is unknown, because the hardware endpoint is degraded, the site stays NULL and is retried next cycle.
  * A new recording server gets `Unassigned`.

`milestone.overview.registration` reports `{pending, registered, capped}` for the last cycle, and the log carries one INFO line per device added and per site placed.

## 3. What it doesn't do

* It doesn't remove or rename devices. Retirement stays with spec 30.
* It doesn't change alert rules. A new camera is covered by the existing camera rules the moment it has state, which is the point.
* The live ESS stream (`ess_live`) maps hardware to devices once per connection, so a new camera's live deltas start at the next reconnect. The 120 s snapshot covers it in the meantime.
* It doesn't fix the two duplicate camera entries in Milestone (bhs-cam-102, ems-cam-73). The agent flags those as `ip_used_by_multiple_enabled`, and they should be removed in Milestone. Until then they register as devices like any other camera.

## 4. Config

`[milestone]`, also on the Settings page, both requiring a restart:

| Key | Default |
|---|---|
| `register_new` | `true` |
| `register_max` | `200` |

The collector's constructor defaults to off, so tests and standalone use don't register by accident.

## 5. Rollback

Set `register_new = false`. To remove what it added, delete the devices it logged (`milestone: registered new …`). Their `device_state`, `state_events` and `cameras` rows cascade or age out as for any device.
