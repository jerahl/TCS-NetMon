# Spec 33 — Milestone agent ingestion, side by side

**Status:** built 2026-12-11 on `claude/milestone-agent`. GET only, no new dependency, migration 049. `[milestone_agent] enabled` defaults off.
**Owner decisions (2026-12-11):**
* Run the NetMonMilestoneAgent (a MIP SDK Windows service on the Milestone management host, MIMON) **alongside** the current Milestone collector for 1–2 weeks. Retire the camera poller only once the disagreements are explained.
* Keep per-camera ICMP ping, and later combine it with the agent's `no_connection`.
* Don't alert on "not recording". `not_reported` is its own state.
* **Keep raw agent records for 14 days.** This is an exception to CLAUDE.md §2 (no history beyond `state_events` and the 24 h ring buffer), bounded to the side-by-side, and capped in code.

## 1. Why

The Milestone collector learns camera health from the API Gateway's Events & State snapshot every 120 s. That gives a Communication state per camera, and spec 31 infers recorder faults from timestamps. The agent sits next to the recorders and reads their own status sessions through the MIP SDK. That gives `no_connection`, write and overflow errors, licensing, `stopped`, a "configured but not reported" state, storage `limited_by`, and retention held vs configured. None of these reach NetMon today.

## 2. The agent's API (as agreed with the agent session, 2026-12-11)

| | |
|---|---|
| Transport | HTTPS on 8471, internal-CA certificate (SAN `MiMon.tcs.tusc.k12.al.us`), only NetMon's address allowed (others get 403) |
| Auth | `Authorization: Bearer <64 hex>`, created at install, entered on the Settings page |
| Methods | GET only, JSON, gzip |
| Errors | `{"error", "detail"}`: 400, 401 (+ `WWW-Authenticate: Bearer`), 403, 404, 405, 500, and 503 `starting` (on `/v1/state` only, until the inventory is loaded) |

**`GET /v1/records?after=N&limit=L`** returns `{after, next, last, more, count, gap, epoch, acked, peek, records:[{seq, ts, kind, data}]}`.
* Only an **explicit `after=N`** acks, and the agent then deletes records `<= N`.
* `peek=true` never acks, and neither does a request without `after`. An `after` below the current ack is harmless.
* `more=true` means call again with `after=next`.
* `gap={from, to, count}` means records were dropped, after more than 7 days without a pull or more than 500 MB waiting. When that happens, resync from `/v1/state`.
* `epoch` is a GUID that lasts as long as the outbox. A new epoch means seqs have restarted.

**`GET /v1/state`** returns `{generated_at, epoch, outbox_last_seq, cameras, hardware, devices, recorders, storages, cleanup_candidates}`.
* `outbox_last_seq` is read before the state is taken, and every record with `seq <= outbox_last_seq` is already reflected in the state.
* GUIDs are lower-case "d" format: the camera id, `hardware_id`, and `recorder_id` (the recording-server Config API id, checked 22/22 against NetMon's `devices.milestone_hardware_id`), plus storage `id`.

**`GET /v1/health`** returns `{status, agent, session, event_server, watch, workers, outbox{epoch, last_seq, acked_seq, pending, dropped_through}, state}`.

**Camera and hardware states, in precedence order:** disabled > not_reported > unknown > no_connection > recording_error > not_licensed > error > stopped > ok.
* Only `ok` is healthy, and `stopped` is a fault.
* `disabled` and `not_reported` are neither faults nor healthy.
* `unknown` means there is no data yet.
* `recording=false` never moves a device out of `ok`, because recording follows motion.

**Record kinds:**
* `device_change` (with `data.device_kind`; `from.state`/`to.state` from status alone, precedence disabled > no_connection > recording_error > not_licensed > error > stopped > ok, never not_reported or unknown. Builds before 2026-12-11 lack them, and NetMon then waits for the next state poll)
* `snapshot`, `event_tally` (every 2 min)
* `event_server_connection`
* `recorder_status`, `storage_status`, `status_summary` (every 5 min)
* `status_call`, `watch_session`, `watch_summary`, `config_changed`
* daily `config_*`, `cleanup_candidate`, `storage_check`, `storage_drive`, `camera_retention`, `recorder_retention`
* agent lifecycle

Unknown kinds are stored, never rejected.

**Not in v1:** MAC, serial and firmware per hardware, Smart Client groups and views, and alarms. The API Gateway collector keeps all of these. Automation, the DHCP MAC check (spec 29) and site resolution depend on the MAC and IP, so the camera poller can't retire before agent v2.

## 3. What NetMon does

Two supervisor tasks in `netmon.service`, each with its own NetMon Status row (`collector_health`):

| Task | Interval | Does |
|---|---|---|
| `milestone_agent_records` | 20 s | Pull `/v1/records` pages (up to 20 a cycle) into `milestone_agent_records` |
| `milestone_agent_state` | 300 s, and inline after a gap or new epoch | `/v1/health` → `snapshot_cache['milestone_agent.health']`; `/v1/state` → `agent_*_state`; rebuild `milestone_agent_compare`; prune raw records |

**Ack discipline.**
* Each page's records and the cursor (`milestone_agent_cursor.last_seq`) commit in one transaction. The next request sends `after` = that committed value, and only that request acks.
* A crash before commit re-fetches the same seqs, and the insert skips seqs already stored, keyed `(epoch, seq)`.
* The collector never relies on the agent's implicit resume.

**Epoch.**
* With a non-zero cursor, the records task reads `/v1/health` `outbox.epoch` before its first acking request. Sending the old `after` to a new outbox would delete records NetMon never stored.
* A new epoch resets the cursor to 0, clears `state_seq`, and queues a resync.

**Gap.** The gap is recorded on the cursor (`gap_from`, `gap_to`, `gap_count`, `gap_at`) and logged, and a resync is queued and run inline.

**Ordering.**
* `state_seq` is the last state's `outbox_last_seq`.
* A `device_change` with a higher seq whose `to` carries a `state` updates that camera or hardware row, but only if the row's own `state_seq` is older.
* Other fields wait for the next `/v1/state`.

**Fail loud, never stale.**
* An error leaves the previous rows in place, with their `updated_at`.
* A state with no cameras counts as a failed read, because replace-on-refresh would otherwise empty the table.
* A failed health read stores `ok=false` on the snapshot.

**Side by side only.** Nothing writes `device_state`, `state_events`, `cameras`, `recording_servers` or alerts. *Amended by spec 35 (2026-12-14):* recording servers get two agent-only dimensions, `retention` and `storage_headroom`, which drive alerts; camera state is unchanged.

## 4. The comparison

`milestone_agent_compare` has one row per camera GUID across enabled, unretired NetMon camera devices and the agent's cameras. It's rebuilt after each state pull.

| Agent state | Compared with NetMon `source_status` |
|---|---|
| ok | up |
| no_connection, stopped, error, not_licensed | down |
| recording_error | recorder_fault (spec 31) |
| disabled, not_reported, unknown | not comparable |

The verdict is one of the following. The reason text says which side said what, and ping travels with the row.
* `agree`
* `disagree`
* `only_netmon`: no agent row
* `only_agent`: no NetMon camera with that GUID
* `not_comparable`: the agent state is in the last table row, or NetMon is `stale`, `blind` or has no state

`GET /api/surveillance/agent-compare?verdict=…&limit=…` (viewer) returns the rows plus the summary counts (`snapshot_cache['milestone_agent.compare']`), the agent's health and the cursor. Each carries its own age.

Baseline at agreement time (agent, 2026-12-11): cameras 2,678 (ok 2,420, not_reported 113, no_connection 8, recording_error 1, disabled 136) and hardware 2,491. NetMon has 2,659 camera devices. The compare table is what explains the difference.

## 5. Data (migration 049)

* **`milestone_agent_cursor`** is a single row: `epoch`, `last_seq`, `state_seq`, `resync_pending`, and the last gap.
* **`milestone_agent_records`** has key `(epoch, seq)`, plus `ts` (agent clock, UTC), `kind`, `data` (JSON as received) and `received_at`. It's pruned past `raw_retention_days`, which defaults to 14, is capped at 14 in the settings validation and is capped again in code.
* **The `agent_*_state` tables** (camera, hardware, recorder, storage, cleanup_candidates) are replace-on-refresh, as in spec 10.
* **`milestone_agent_compare`** is replace-on-refresh.

Rollback is in the migration header. Records already acked exist only here, so dropping the table loses them.

## 6. Config

`[milestone_agent]` is also on the Settings page, and every key needs a restart:

| Key | Default | Notes |
|---|---|---|
| `enabled` | `false` | |
| `base_url` | | |
| `token` | | A **secret**, sealed in the DB, write-only |
| `verify_ssl` | `true` | |
| `ca_file` | | PEM root of the internal CA. Builds `ssl.create_default_context(cafile=…)`, which keeps hostname checking. A bad path fails loudly at start-up. |
| `records_interval_s` | 20 | |
| `state_interval_s` | 300 | |
| `page_limit` | 1000 | |
| `max_pages` | 20 | |
| `timeout_s` | 30 | |
| `raw_retention_days` | 14 | Maximum 14 |

The CA root goes in `/etc/netmon/tcs-domain-ca-root.pem`. Check its SHA-1 fingerprint, `C5:3B:9D:E2:BC:1D:FC:79:BE:15:96:EB:2A:26:E6:F1:2C:E5:A7:00`, before trusting it.

## 7. Rollout (each step needs the owner's OK)

1. Merge this branch.
2. Apply migration 049.
3. Copy and verify the CA PEM.
4. Set `base_url`, `ca_file` and `token` on the Settings page, then set `enabled = true`.
5. Restart `netmon.service`.
6. Check NetMon Status for the two rows, then `/api/surveillance/agent-compare`.
7. Compare for 1–2 weeks and explain every class of disagreement.
8. Then decide, as a separate change, how to combine ping with `no_connection`, and whether to retire the camera poller. That waits on agent v2 for MAC, serial and firmware.

Debugging without side effects: `python -m netmon.collectors.milestone_agent --once` reads with `peek=true` and acks nothing. It does refresh the state tables. `--ack` does a real pull.

## Next session

* Watch the compare for the first week, and sort disagreements into classes with a cause each.
* A small Surveillance tile for the compare counts. The API exists, and NetMon Status already shows the two task rows.
* Agent v2 (MAC, serial, firmware), then a spec for moving automation, the DHCP MAC check and site resolution onto it.
* After the side-by-side, either drop `milestone_agent_records` or the owner re-approves its window.
