# Spec 36 — Milestone camera and recorder status from the agent only

**Status:** step 1 built 2026-12-14 on `claude/milestone-agent-state`. This adds the switch and a shadow comparison. No migration, no new dependency, no source write.
**Owner decision (2026-12-14):** "Netmon just needs to move to using only MiMon." The Events & State (ESS) snapshot timed out 100–500 times a day; the agent's own calls never did.

## 1. Switch

`[milestone] state_source` (setting; restart):

| Value | Who writes Milestone `source_status` | ESS |
|---|---|---|
| `ess` (default, step 1) | The Milestone collector (ESS snapshot every 120 s, plus the live stream if `ess_live`). The agent compares in **shadow** and writes nothing. | on |
| `agent` (step 2) | The Milestone agent only. | **off**: no snapshot, no live stream, and their two Status rows are deleted at start |

The Milestone Config API reader is unchanged in both modes: inventory, registration (spec 34), addresses, missing-camera retirement (spec 30), alarms, groups and views. In `agent` mode it writes no status. A Config API outage never blinds devices there, because status is no longer its to give.

## 2. Mapping (agent → NetMon)

| Agent | `source_status` | Severity | Replaces (ESS) |
|---|---|---|---|
| camera `ok` | up | ok | CommunicationStarted |
| `recording_error` | recorder_fault | warn | camera down + device communicating later (spec 31) |
| `no_connection`, `stopped`, `error`, `not_licensed` | down | crit | CommunicationError / Stopped |
| `not_reported`, `unknown`, an unrecognised state | unknown | unknown | camera absent from getState |
| `disabled` | *(not written; spec 30's business)* | | |
| recorder `connection_state` Connected / anything else | up / down | ok / crit | recorder Communication state |
| camera `error_overflow` | `camera_feed_overflow.in_overflow` | | FeedOverflowBegin/Stopped |

**Dropped:**
- Recorder *CPU Usage* and *Service Available*. They were descriptive only and never alerted, and the agent doesn't report them.
- `camera_feed_overflow.state_at`. The agent gives the flag, not when it flipped, so the column is left empty rather than invented.

## 3. Timing

- **Full verdicts:** after every `/v1/state` sync (300 s).
- **Single-camera changes:** from `device_change` records.
  - The agent writes them within about a second of the recorder reporting, because it holds a status long-poll on each recorder.
  - NetMon now pulls records every **5 s** by default (`records_interval_s`, was 20; each call takes about 50 ms).
- **Change time:** `state_events.occurred_at` is Milestone's `device_time`, falling back to the record's `ts`. `updated_at` is always when NetMon heard, which is what staleness reads.

## 4. When the agent goes quiet (CLAUDE.md §4.5)

- **Stale, not down:** in `agent` mode, both agent tasks first lapse every agent verdict (up, down or recorder_fault) not re-confirmed within `stale_after_s` (900 s) to `stale`. This runs even if the agent can't be reached. Nothing is marked down, and there is no ESS fallback.
- **Partial failure:** if `/v1/state` fails while records still flow, the full re-confirmation stops and the readings age to `stale` the same way.

## 5. Shadow (step 1)

- **What it does:** after every state sync, `ess` mode computes the agent verdict for every linked camera and recorder and compares it with the current `source_status` (whoever wrote it).
- **What gets logged:** a difference that holds for **two syncs in a row** is logged (`agent shadow: disagree device …`), so the ESS's 2-minute cadence doesn't log every in-between change. Its end is logged too (`agent shadow: resolved …`).
- **Snapshot `milestone_agent.shadow`:**
  - counts: compared, agree, pending, disagree;
  - `netmon->agent` pairs;
  - open differences with `first_seen`;
  - the last 48 h of resolved ones.
- **Where it shows:** `GET /api/surveillance/agent-compare` returns it as `shadow`.

**Dry run on live data, 2026-12-14:**
- 2,564 verdicts; 2,555 agree and 9 differ.
- 7 are NetMon up vs agent recorder_fault, 1 is recorder_fault vs down, and 1 is up vs down.
- All 22 recorders agree.

## 6. Steps

1. **This change:** deploy with `state_source = ess` and `records_interval_s = 5`. Review a day of shadow log with the owner.
2. **Switch:** set `state_source = agent` and restart. No deploy is needed.
3. **Later:** remove the ESS code (`ws_milestone.py`, `ess_live.py`, the ESS parts of `milestone.py`) once `agent` mode has run clean.

**Rollback:** set `state_source = ess` and restart.
