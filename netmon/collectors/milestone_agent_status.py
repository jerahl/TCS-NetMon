"""Milestone camera and recorder status from the agent (spec 36).

``[milestone] state_source`` picks who writes Milestone ``source_status``:

* ``ess`` (default) — the Milestone collector's Events & State snapshot and the
  live ESS stream, as before. The agent runs in **shadow**: after every state
  sync it works out the verdict it *would* write, compares it with what NetMon
  shows, and logs each disagreement that holds for two syncs in a row (and its
  resolution). Nothing is written to ``device_state``.
* ``agent`` — the agent is the only writer. Full verdicts after every state
  sync; single-camera updates from ``device_change`` records as they arrive,
  timed by Milestone's own ``device_time``. No ESS, no fallback: if the agent
  goes quiet, its verdicts lapse to ``stale`` after ``stale_after_s`` (900 s)
  and nothing is marked down (CLAUDE.md §4.5).

Pure mapping first, then the I/O.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy.engine import Engine

from netmon import db
from netmon.snapshots import read_snapshot, write_snapshot
from netmon.state import mark_stale, write_states

log = logging.getLogger("netmon.collectors.milestone_agent_status")

SOURCE = "milestone_agent"
DIMENSION = "source_status"
SHADOW_SNAPSHOT = "milestone_agent.shadow"
ESS, AGENT = "ess", "agent"
STALE_AFTER_S = 900.0
#: A camera must sit in `recording_error` this long before it reads
#: `recorder_fault` (owner, 2026-12-14). On the first afternoon of agent-only
#: status, BHS, EMS, SKY and WMS cameras flipped ok <-> recording_error about
#: 6,400 times an hour, each spell a few minutes; showing every one made the
#: status unreadable. Until the hold is met the camera keeps its last verdict.
#: Recovery to `ok` is never held.
RECORDER_FAULT_HOLD_S = 300.0
#: Verdicts that lapse to ``stale`` when the agent stops confirming them.
STALEABLE = ("up", "down", "recorder_fault")
#: A disagreement is logged once it holds for this many state syncs in a row,
#: so the ESS's 2-minute cadence against the agent's 5-minute one does not log
#: every camera that changed in between.
SHADOW_CONFIRM = 2
SHADOW_RESOLVED_KEEP_H = 48

# Agent camera state → NetMon source_status (spec 33's precedence already
# collapses the flags into one state). `disabled` writes nothing: a disabled
# camera is the Config API's business (spec 30), not an outage.
CAMERA_VERDICT: dict[str, tuple[str, str]] = {
    "ok": ("up", "ok"),
    "recording_error": ("recorder_fault", "warn"),   # spec 31: the recorder failed
    "no_connection": ("down", "crit"),
    "stopped": ("down", "crit"),
    "error": ("down", "crit"),
    "not_licensed": ("down", "crit"),
    "not_reported": ("unknown", "unknown"),
    "unknown": ("unknown", "unknown"),
}


def state_source(settings: dict[str, Any] | None) -> str:
    v = str((settings or {}).get("state_source") or ESS).strip().lower()
    if v not in (ESS, AGENT):
        log.warning("milestone state_source=%r is not 'ess' or 'agent' — using 'ess'", v)
        return ESS
    return v


def camera_verdict(state: Any) -> tuple[str, str] | None:
    if state is None or str(state) == "disabled":
        return None
    return CAMERA_VERDICT.get(str(state), ("unknown", "unknown"))


def recorder_verdict(connection_state: Any) -> tuple[str, str] | None:
    if connection_state is None or str(connection_state).strip() == "":
        return None
    up = str(connection_state).strip().lower() == "connected"
    return ("up", "ok") if up else ("down", "crit")


def _utc(v: Any) -> datetime | None:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# --- I/O ---------------------------------------------------------------------

def held(verdict: tuple[str, str], changed_at: datetime | None, hold_s: float,
         now: datetime) -> bool:
    """True while a ``recorder_fault`` is younger than the hold.

    No change time → not held: the fault cannot be timed, and hiding it
    indefinitely would be the worse error."""
    return (verdict[0] == "recorder_fault" and hold_s > 0 and changed_at is not None
            and now - changed_at < timedelta(seconds=hold_s))


def verdicts(engine: Engine, camera_ids: set[str] | None = None, hold_s: float = 0.0,
             now: datetime | None = None
             ) -> tuple[list[tuple[int, str, str, str, str]], dict[tuple[int, str], datetime]]:
    """State rows (and Milestone's change time per row) from the agent tables.

    ``camera_ids`` narrows to some cameras and leaves recorders out — the
    ``device_change`` path. A ``recorder_fault`` still inside ``hold_s`` is
    left out, so the camera keeps whatever it showed before."""
    now = _utc(now) or datetime.now(timezone.utc)
    rows: list[tuple[int, str, str, str, str]] = []
    times: dict[tuple[int, str], datetime] = {}
    cams = db.fetch_all(engine, "SELECT camera_id, device_id, state, changed_at "
                                "FROM agent_camera_state WHERE device_id IS NOT NULL")
    for c in cams:
        if camera_ids is not None and str(c["camera_id"]).lower() not in camera_ids:
            continue
        v = camera_verdict(c["state"])
        if v is None:
            continue
        dev = int(c["device_id"])
        at = _utc(c["changed_at"])
        if held(v, at, hold_s, now):
            continue
        rows.append((dev, DIMENSION, v[0], v[1], SOURCE))
        if at:
            times[(dev, DIMENSION)] = at
    if camera_ids is None:
        for r in db.fetch_all(engine, "SELECT device_id, connection_state "
                                      "FROM agent_recorder_state WHERE device_id IS NOT NULL"):
            v = recorder_verdict(r["connection_state"])
            if v is not None:
                rows.append((int(r["device_id"]), DIMENSION, v[0], v[1], SOURCE))
    return rows, times


def write(engine: Engine, camera_ids: set[str] | None = None,
          hold_s: float = RECORDER_FAULT_HOLD_S) -> int:
    """Agent mode: write the verdicts. Returns how many changed."""
    rows, times = verdicts(engine, camera_ids, hold_s)
    return write_states(engine, rows, event_times=times)


def promote_held(engine: Engine, hold_s: float = RECORDER_FAULT_HOLD_S,
                 now: datetime | None = None) -> int:
    """Agent mode: show faults whose hold has run out since the last write.

    Runs every records cycle (5 s), so a fault that holds reads
    `recorder_fault` within seconds of the hold, not at the next 5-minute
    state sync. Its event time is when the fault began."""
    now = _utc(now) or datetime.now(timezone.utc)
    due = {str(r["camera_id"]).lower() for r in db.fetch_all(
        engine,
        "SELECT a.camera_id FROM agent_camera_state a "
        "LEFT JOIN device_state s ON s.device_id = a.device_id "
        " AND s.dimension = 'source_status' "
        "WHERE a.device_id IS NOT NULL AND a.state = 'recording_error' "
        "AND (s.value IS NULL OR s.value <> 'recorder_fault')")}
    if not due:
        return 0
    rows, times = verdicts(engine, due, hold_s, now)
    return write_states(engine, rows, event_times=times) if rows else 0


def write_overflow(engine: Engine, now: datetime) -> int:
    """Agent mode: ``camera_feed_overflow`` from the agent's overflow flag.

    The agent reports the flag, not when it last flipped, so ``state_at`` is
    left empty rather than invented."""
    naive = now.replace(tzinfo=None) if now.tzinfo else now
    rows = [{"device_id": int(r["device_id"]), "in_overflow": int(r["error_overflow"]),
             "state_at": None, "updated_at": naive}
            for r in db.fetch_all(engine, "SELECT device_id, error_overflow FROM agent_camera_state "
                                          "WHERE device_id IS NOT NULL AND error_overflow IS NOT NULL")]
    if not rows:
        return 0
    return db.replace_rows(engine, "camera_feed_overflow", ["device_id"], rows)


def sweep_stale(engine: Engine, stale_after_s: float, now: datetime | None = None) -> int:
    """Agent mode: verdicts the agent has not re-confirmed in time → ``stale``."""
    now = now or datetime.now(timezone.utc)
    flipped = mark_stale(engine, DIMENSION, SOURCE, now - timedelta(seconds=stale_after_s),
                         values=STALEABLE)
    if flipped:
        log.warning("milestone agent: %d status reading(s) not re-confirmed in %ds — "
                    "marked stale, not down", len(flipped), int(stale_after_s))
    return len(flipped)


def shadow(engine: Engine, now: datetime | None = None) -> dict[str, Any]:
    """ESS mode: compare what the agent would write with what NetMon shows."""
    now = _utc(now) or datetime.now(timezone.utc)
    rows, _ = verdicts(engine)
    agent = {r[0]: r[2] for r in rows}
    current: dict[int, tuple[str | None, str | None]] = {}
    ids = sorted(agent)
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        ph = ", ".join(f":d{j}" for j in range(len(chunk)))
        for r in db.fetch_all(
                engine,
                f"SELECT s.device_id, s.value, s.source, d.name FROM device_state s "
                f"JOIN devices d ON d.id = s.device_id "
                f"WHERE s.dimension = 'source_status' AND s.device_id IN ({ph})",
                {f"d{j}": v for j, v in enumerate(chunk)}):
            current[int(r["device_id"])] = (r["value"], r["name"])
    names = {k: v[1] for k, v in current.items()}

    prev_snap = read_snapshot(engine, SHADOW_SNAPSHOT) or {}
    prev = (prev_snap.get("payload") or {})
    prev_open = {int(k): v for k, v in (prev.get("open") or {}).items()}
    resolved = [r for r in (prev.get("resolved") or [])
                if (_utc(r.get("resolved_at")) or now) > now - timedelta(hours=SHADOW_RESOLVED_KEEP_H)]

    open_: dict[int, dict[str, Any]] = {}
    for dev, a in agent.items():
        n = (current.get(dev) or (None, None))[0]
        if n == a:
            continue
        p = prev_open.get(dev)
        same = p and p.get("netmon") == n and p.get("agent") == a
        entry = {"name": names.get(dev), "netmon": n, "agent": a,
                 "first_seen": p["first_seen"] if same else now.isoformat(),
                 "seen": (int(p.get("seen") or 0) + 1) if same else 1}
        if entry["seen"] == SHADOW_CONFIRM:
            log.info("agent shadow: disagree device %s (%s) netmon=%s agent=%s since %s",
                     dev, entry["name"], n, a, entry["first_seen"])
        open_[dev] = entry
    for dev, p in prev_open.items():
        if dev in open_ or int(p.get("seen") or 0) < SHADOW_CONFIRM:
            continue
        log.info("agent shadow: resolved device %s (%s) was netmon=%s agent=%s since %s",
                 dev, p.get("name"), p.get("netmon"), p.get("agent"), p.get("first_seen"))
        resolved.append({**p, "device_id": dev, "resolved_at": now.isoformat()})

    confirmed = {d: e for d, e in open_.items() if e["seen"] >= SHADOW_CONFIRM}
    pairs: dict[str, int] = {}
    for e in confirmed.values():
        key = f"{e['netmon']}->{e['agent']}"
        pairs[key] = pairs.get(key, 0) + 1
    payload = {"generated_at": now.isoformat(), "compared": len(agent),
               "agree": len(agent) - len(open_), "pending": len(open_) - len(confirmed),
               "disagree": len(confirmed), "pairs": pairs,
               "open": {str(k): v for k, v in open_.items()}, "resolved": resolved[-500:]}
    write_snapshot(engine, SHADOW_SNAPSHOT, payload, SOURCE)
    return payload
