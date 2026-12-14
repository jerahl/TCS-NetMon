"""Milestone agent ingestion (spec 33) — side by side with the Milestone collector.

Two supervisor tasks, each with its own ``collector_health`` row:

* ``milestone_agent_records`` (every ~20 s) pulls ``/v1/records`` into the
  bounded ``milestone_agent_records`` table. The records and the cursor are
  written in ONE transaction, and the next request passes ``after`` = the
  committed cursor, which is what acks (deletes) them on the agent. A crash
  before commit therefore only re-fetches; inserts skip seqs already stored.
* ``milestone_agent_state`` (every ~5 min, at start-up, and straight after a
  gap or an epoch change) replaces the ``agent_*_state`` tables from
  ``/v1/state``, rebuilds ``milestone_agent_compare``, stores ``/v1/health`` and
  prunes raw records past ``raw_retention_days``.

**Side by side only.** Nothing here writes ``device_state``, ``state_events``,
``cameras`` or alerts. The compare table is how the owner decides when the
camera poller can go.

Ordering between the two: ``/v1/state`` carries ``outbox_last_seq``, and every
record with ``seq <= outbox_last_seq`` is already reflected in that state. A
``device_change`` record with a higher seq is newer and is applied to the
state row; one at or below it is history only.

    python -m netmon.collectors.milestone_agent --once        # peek: acks nothing
    python -m netmon.collectors.milestone_agent --once --ack  # a real pull
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Engine

from netmon import db
from netmon.collectors.base import Collector
from netmon.collectors import milestone_agent_status as status
from netmon.collectors import milestone_retention
from netmon.collectors.milestone_agent_client import AgentClient, AgentError
from netmon.snapshots import write_snapshot

log = logging.getLogger("netmon.collectors.milestone_agent")

SOURCE = "milestone_agent"
RECORDS_TASK = "milestone_agent_records"
STATE_TASK = "milestone_agent_state"
HEALTH_SNAPSHOT = "milestone_agent.health"
COMPARE_SNAPSHOT = "milestone_agent.compare"

#: The owner approved a 14-day raw window for the side-by-side (2026-12-11).
#: The setting may shorten it, never lengthen it.
MAX_RETENTION_DAYS = 14

#: Agent camera state → the value the current collector would write as
#: ``source_status``. States absent here are not comparable: ``disabled`` and
#: ``not_reported`` are their own states (not faults, not healthy), and
#: ``unknown`` means the agent has no data yet.
AGENT_TO_NETMON = {
    "ok": "up",
    "no_connection": "down",
    "stopped": "down",
    "error": "down",
    "not_licensed": "down",
    "recording_error": "recorder_fault",
}
NOT_COMPARABLE_AGENT = ("disabled", "not_reported", "unknown")
COMPARABLE_NETMON = ("up", "down", "recorder_fault")


# ---------------------------------------------------------------- helpers ---

def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def parse_ts(v: Any) -> datetime | None:
    """ISO-8601 UTC (``...Z``, up to 7 fractional digits) → naive UTC."""
    if not isinstance(v, str) or not v.strip():
        return None
    s = v.strip()
    if s.endswith("Z") or s.endswith("z"):
        s = s[:-1] + "+00:00"
    if "." in s:
        head, _, rest = s.partition(".")
        frac = "".join(ch for ch in rest if ch.isdigit())
        tz = rest[len(frac):]
        s = f"{head}.{frac[:6].ljust(6, '0')}{tz}"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _guid(v: Any) -> str | None:
    s = str(v or "").strip().lower()
    return s or None


def _flag(v: Any) -> int | None:
    if v is None:
        return None
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, (int, float)):
        return int(bool(v))
    s = str(v).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return 1
    if s in ("0", "false", "no", "off"):
        return 0
    return None


def _int(v: Any) -> int | None:
    try:
        return int(v) if v is not None and v != "" else None
    except (TypeError, ValueError):
        return None


def _float(v: Any) -> float | None:
    try:
        return float(v) if v is not None and v != "" else None
    except (TypeError, ValueError):
        return None


def _json(v: Any) -> str | None:
    return None if v is None else json.dumps(v, separators=(",", ":"), default=str)


def _setting_bool(v: Any, default: bool) -> bool:
    if v is None or str(v).strip() == "":
        return default
    return str(v).strip().lower() in ("1", "true", "yes", "on")


# ----------------------------------------------------------- row builders ---

def camera_rows(cameras: list[dict], device_ids: dict[str, int], state_seq: int,
                now: datetime) -> list[dict]:
    rows = []
    for c in cameras or []:
        cid = _guid(c.get("id"))
        if not cid:
            continue
        st = c.get("status") or {}
        rows.append({
            "camera_id": cid,
            "device_id": device_ids.get(cid),
            "name": (c.get("name") or None),
            "recorder_id": _guid(c.get("recorder_id")),
            "hardware_id": _guid(c.get("hardware_id")),
            "address": c.get("address") or None,
            "enabled": _flag(c.get("enabled")),
            "hardware_enabled": _flag(c.get("hardware_enabled")),
            "in_item_tree": _flag(c.get("in_item_tree")),
            "state": c.get("state") or None,
            "reported": _flag(c.get("reported")),
            "recording": _flag(st.get("recording")),
            "error_no_connection": _flag(st.get("error_no_connection")),
            "error_writing_gop": _flag(st.get("error_writing_gop")),
            "error_overflow": _flag(st.get("error_overflow")),
            "error_not_licensed": _flag(st.get("error_not_licensed")),
            "es_state": c.get("es_state") or None,
            "status_at": parse_ts(c.get("status_at")),
            "changed_at": parse_ts(c.get("changed_at")),
            "used_bytes": _int(c.get("used_bytes")),
            "status": _json(st or None),
            "retention": _json(c.get("retention")),
            "streams": _json(c.get("streams")),
            "state_seq": state_seq,
            "updated_at": now,
        })
    return rows


def hardware_rows(hardware: list[dict], state_seq: int, now: datetime) -> list[dict]:
    rows = []
    for h in hardware or []:
        hid = _guid(h.get("id"))
        if not hid:
            continue
        rows.append({
            "hardware_id": hid,
            "name": h.get("name") or None,
            "recorder_id": _guid(h.get("recorder_id")),
            "address": h.get("address") or None,
            "enabled": _flag(h.get("enabled")),
            "in_item_tree": _flag(h.get("in_item_tree")),
            "model": h.get("model") or None,
            "driver": h.get("driver") or None,
            "state": h.get("state") or None,
            "status": _json(h.get("status")),
            "state_seq": state_seq,
            "updated_at": now,
        })
    return rows


def recorder_rows(recorders: list[dict], device_ids: dict[str, int], now: datetime) -> list[dict]:
    rows = []
    for r in recorders or []:
        rid = _guid(r.get("recorder_id") or r.get("id"))
        if not rid:
            continue
        st = r.get("status") or {}
        rows.append({
            "recorder_id": rid,
            "device_id": device_ids.get(rid),
            "name": r.get("name") or None,
            "version": (str(st.get("version")) if st.get("version") is not None else None),
            "connection_state": (str(st.get("connection_state"))
                                 if st.get("connection_state") is not None else None),
            "status": _json(st or None),
            "config": _json(r.get("config")),
            "retention": _json(r.get("retention")),
            "updated_at": now,
        })
    return rows


def storage_rows(storages: list[dict], now: datetime) -> list[dict]:
    rows = []
    for s in storages or []:
        sid = _guid(s.get("id"))
        if not sid:
            continue
        st = s.get("status") or {}
        rows.append({
            "storage_id": sid,
            "recorder_id": _guid(s.get("recorder_id")),
            "name": s.get("name") or None,
            "tier": (st.get("tier") or s.get("tier") or None),
            "used_bytes": _int(st.get("used_bytes")),
            "free_bytes": _int(st.get("free_bytes")),
            "max_bytes": _int(st.get("max_bytes")),
            "disk_free_bytes": _int(st.get("disk_free_bytes")),
            "retain_days": _float(st.get("retain_days")),
            "used_pct_of_max": _float(st.get("used_pct_of_max")),
            "limited_by": st.get("limited_by") or None,
            "status": _json(st or None),
            "config": _json(s.get("config")),
            "updated_at": now,
        })
    return rows


def cleanup_rows(candidates: list[Any], now: datetime) -> list[dict]:
    rows: dict[str, dict] = {}
    for c in candidates or []:
        blob = json.dumps(c, sort_keys=True, default=str)
        key = hashlib.sha1(blob.encode()).hexdigest()
        kind = c.get("kind") if isinstance(c, dict) else None
        rows[key] = {"candidate_key": key, "kind": kind, "data": blob, "updated_at": now}
    return list(rows.values())


def compare_verdict(netmon_status: str | None, agent_state: str | None,
                    has_device: bool, has_agent: bool) -> tuple[str, str | None]:
    """One camera's side-by-side verdict and, when they differ, why."""
    if not has_agent:
        return "only_netmon", "camera not in the agent's state"
    if not has_device:
        return "only_agent", "no NetMon camera device with this GUID"
    if agent_state in NOT_COMPARABLE_AGENT or agent_state not in AGENT_TO_NETMON:
        return "not_comparable", f"agent: {agent_state or 'none'}"
    if netmon_status not in COMPARABLE_NETMON:
        return "not_comparable", f"netmon: {netmon_status or 'none'}"
    expected = AGENT_TO_NETMON[agent_state]
    if expected == netmon_status:
        return "agree", None
    return "disagree", f"netmon {netmon_status}, agent {agent_state}"


# ------------------------------------------------------------------ core ---

class AgentCore:
    """Shared by the two tasks: one client, one cursor, one engine."""

    def __init__(self, engine: Engine, client: AgentClient, *, page_limit: int = 1000,
                 max_pages: int = 20, retention_days: int = MAX_RETENTION_DAYS,
                 peek: bool = False,
                 retention_policy: milestone_retention.Policy | None = None,
                 state_source: str = status.ESS,
                 stale_after_s: float = status.STALE_AFTER_S,
                 recorder_fault_hold_s: float = status.RECORDER_FAULT_HOLD_S) -> None:
        self.engine = engine
        #: Spec 36: "agent" makes this the only writer of Milestone
        #: source_status; "ess" keeps it in shadow.
        self.state_source = state_source
        self.stale_after_s = float(stale_after_s)
        self.recorder_fault_hold_s = max(0.0, float(recorder_fault_hold_s))
        self.retention_policy = retention_policy or milestone_retention.Policy()
        self.client = client
        self.page_limit = max(1, min(int(page_limit), 1000))
        self.max_pages = max(1, int(max_pages))
        self.retention_days = max(1, min(int(retention_days), MAX_RETENTION_DAYS))
        #: Standalone debugging: read with peek=true and never move the cursor.
        self.peek = peek

    # -- cursor ---------------------------------------------------------------

    def cursor(self) -> dict:
        row = db.fetch_one(self.engine, "SELECT * FROM milestone_agent_cursor WHERE id = 1")
        if row is None:
            db.execute(self.engine,
                       "INSERT INTO milestone_agent_cursor (id, epoch, last_seq, state_seq, "
                       "resync_pending, updated_at) VALUES (1, NULL, 0, 0, 1, :now)",
                       {"now": _now()})
            row = db.fetch_one(self.engine, "SELECT * FROM milestone_agent_cursor WHERE id = 1")
        return row or {}

    def _update_cursor(self, **values: Any) -> None:
        self.cursor()                         # the row may not exist yet
        values["updated_at"] = _now()
        sets = ", ".join(f"{k} = :{k}" for k in values)
        db.execute(self.engine, f"UPDATE milestone_agent_cursor SET {sets} WHERE id = 1", values)

    def resync_pending(self) -> bool:
        return bool(self.cursor().get("resync_pending"))

    # -- records --------------------------------------------------------------

    async def pull_records(self) -> int:
        cur = self.cursor()
        epoch = _guid(cur.get("epoch"))
        after = int(cur.get("last_seq") or 0)
        if after > 0:
            # `after` acks on the agent. Sent to a NEW outbox (reinstalled,
            # seqs restarted) our old cursor would delete records we never
            # stored, so confirm the epoch before the first acking request.
            health = await self.client.health()
            live = _guid(((health.get("outbox") or {}).get("epoch")) or health.get("epoch"))
            if live and live != epoch:
                after = self._new_epoch(epoch, live)
                epoch = live
        stored = 0
        for _ in range(self.max_pages):
            resp = await self.client.records(after, self.page_limit, peek=self.peek)
            resp_epoch = _guid(resp.get("epoch"))
            if resp_epoch and resp_epoch != epoch:
                if epoch is not None and after > 0:
                    # Changed between the health check and this call. Nothing
                    # from this reply is trusted; the next cycle starts at 0.
                    self._new_epoch(epoch, resp_epoch)
                    break
                epoch = resp_epoch
                if not self.peek:
                    self._update_cursor(epoch=epoch)
            gap = resp.get("gap")
            if gap and not self.peek:
                log.warning("milestone agent reported a gap: %s", gap)
                self._update_cursor(gap_from=_int(gap.get("from")), gap_to=_int(gap.get("to")),
                                    gap_count=_int(gap.get("count")), gap_at=_now(),
                                    resync_pending=1)
            records = [r for r in (resp.get("records") or []) if _int(r.get("seq")) is not None]
            if records:
                stored += len(records) if self.peek else self._store(epoch or "", records)
                after = max(after, max(int(r["seq"]) for r in records))
            if not resp.get("more") or not records:
                break
        return stored

    def _new_epoch(self, old: str | None, new: str) -> int:
        """A new outbox: its seqs restart, so the cursor means nothing there."""
        log.warning("milestone agent epoch %s -> %s: cursor reset, resync queued", old, new)
        if not self.peek:
            self._update_cursor(epoch=new, last_seq=0, state_seq=0, resync_pending=1)
        return 0

    def _store(self, epoch: str, records: list[dict]) -> int:
        """Insert new records, apply device changes, advance the cursor: one txn."""
        now = _now()
        seqs = [int(r["seq"]) for r in records]
        top = max(seqs)
        with self.engine.begin() as conn:
            have = {int(r[0]) for r in conn.execute(
                text("SELECT seq FROM milestone_agent_records WHERE epoch = :e "
                     "AND seq BETWEEN :lo AND :hi"),
                {"e": epoch, "lo": min(seqs), "hi": top})}
            fresh = [r for r in records if int(r["seq"]) not in have]
            if fresh:
                conn.execute(
                    text("INSERT INTO milestone_agent_records (epoch, seq, ts, kind, data, "
                         "received_at) VALUES (:epoch, :seq, :ts, :kind, :data, :received_at)"),
                    [{"epoch": epoch, "seq": int(r["seq"]), "ts": parse_ts(r.get("ts")),
                      "kind": str(r.get("kind") or "unknown")[:48],
                      "data": _json(r.get("data")), "received_at": now} for r in fresh])
            state_seq = int(conn.execute(text(
                "SELECT state_seq FROM milestone_agent_cursor WHERE id = 1")).scalar() or 0)
            changed: set[str] = set()
            for r in fresh:
                if r.get("kind") == "device_change" and int(r["seq"]) > state_seq:
                    cam = _apply_device_change(conn, int(r["seq"]), r.get("data") or {},
                                               r.get("ts"))
                    if cam:
                        changed.add(cam)
            conn.execute(text("UPDATE milestone_agent_cursor SET last_seq = :s, "
                              "updated_at = :now WHERE id = 1 AND last_seq < :s"),
                         {"s": top, "now": now})
        if changed and self.state_source == status.AGENT:
            # After the commit: the verdict reads the row just moved.
            status.write(self.engine, changed, self.recorder_fault_hold_s)
        return len(fresh)

    def sweep_stale(self) -> int:
        """Agent mode: lapse verdicts not re-confirmed in time. Runs before any
        I/O in both tasks, so an unreachable agent still ages its readings."""
        if self.state_source != status.AGENT:
            return 0
        return status.sweep_stale(self.engine, self.stale_after_s)

    def promote_held(self) -> int:
        """Agent mode: recorder faults whose hold has just run out."""
        if self.state_source != status.AGENT:
            return 0
        return status.promote_held(self.engine, self.recorder_fault_hold_s)

    # -- state ----------------------------------------------------------------

    async def sync_state(self) -> int:
        health = None
        try:
            health = await self.client.health()
        except AgentError as exc:
            write_snapshot(self.engine, HEALTH_SNAPSHOT, None, SOURCE, ok=False)
            log.warning("milestone agent /v1/health failed: %s", exc)
        if health is not None:
            write_snapshot(self.engine, HEALTH_SNAPSHOT, health, SOURCE)

        state = await self.client.state()     # raises → stale rows stay (§4.5)
        if not state.get("cameras"):
            # An empty camera list would replace-on-refresh every row away.
            # Treat it as a failed read so the last good state stays visible.
            raise AgentError("/v1/state returned no cameras")
        now = _now()
        state_seq = int(_int(state.get("outbox_last_seq")) or 0)
        devices = self._device_ids()
        cams = camera_rows(state.get("cameras") or [], devices, state_seq, now)
        written = db.replace_rows(self.engine, "agent_camera_state", ["camera_id"], cams)
        written += db.replace_rows(self.engine, "agent_hardware_state", ["hardware_id"],
                                   hardware_rows(state.get("hardware") or [], state_seq, now))
        written += db.replace_rows(self.engine, "agent_recorder_state", ["recorder_id"],
                                   recorder_rows(state.get("recorders") or [], devices, now))
        written += db.replace_rows(self.engine, "agent_storage_state", ["storage_id"],
                                   storage_rows(state.get("storages") or [], now))
        written += db.replace_rows(
            self.engine, "agent_cleanup_candidates", ["candidate_key"],
            cleanup_rows(state.get("cleanup_candidates") or state.get("cleanup") or [], now))
        self._update_cursor(state_seq=state_seq, resync_pending=0)
        self.build_compare(now)
        # Spec 35: after the state it reads is in place. Raises → the task fails
        # loudly and the previous verdicts keep their old updated_at.
        milestone_retention.evaluate(self.engine, self.retention_policy, now)
        # Spec 36: write camera/recorder status, or compare it in shadow.
        if self.state_source == status.AGENT:
            written += status.write(self.engine, hold_s=self.recorder_fault_hold_s)
            written += status.write_overflow(self.engine, now)
        else:
            status.shadow(self.engine, now)
        self.prune(now)
        return written

    def _device_ids(self) -> dict[str, int]:
        return {str(r["g"]).lower(): int(r["id"]) for r in db.fetch_all(
            self.engine,
            "SELECT id, milestone_hardware_id AS g FROM devices "
            "WHERE milestone_hardware_id IS NOT NULL AND milestone_hardware_id <> '' "
            "AND device_type IN ('camera', 'recording_server') AND retired_at IS NULL")}

    def build_compare(self, now: datetime | None = None) -> dict:
        now = now or _now()
        netmon = {str(r["g"]).lower(): r for r in db.fetch_all(
            self.engine,
            "SELECT d.id, d.milestone_hardware_id AS g, "
            " MAX(CASE WHEN s.dimension = 'source_status' THEN s.value END) AS status, "
            " MAX(CASE WHEN s.dimension = 'source_status' THEN s.severity END) AS severity, "
            " MAX(CASE WHEN s.dimension = 'ping' THEN s.value END) AS ping "
            "FROM devices d LEFT JOIN device_state s ON s.device_id = d.id "
            "WHERE d.device_type = 'camera' AND d.enabled = 1 AND d.retired_at IS NULL "
            "AND d.milestone_hardware_id IS NOT NULL AND d.milestone_hardware_id <> '' "
            "GROUP BY d.id, d.milestone_hardware_id")}
        agent = {r["camera_id"]: r for r in db.fetch_all(
            self.engine, "SELECT camera_id, state FROM agent_camera_state")}
        rows = []
        for cid in sorted(set(netmon) | set(agent)):
            n, a = netmon.get(cid), agent.get(cid)
            verdict, reason = compare_verdict(n and n["status"], a and a["state"],
                                              n is not None, a is not None)
            rows.append({"camera_id": cid, "device_id": n and int(n["id"]),
                         "netmon_status": n and n["status"], "netmon_severity": n and n["severity"],
                         "ping": n and n["ping"], "agent_state": a and a["state"],
                         "verdict": verdict, "reason": reason, "updated_at": now})
        db.replace_rows(self.engine, "milestone_agent_compare", ["camera_id"], rows)
        summary: dict[str, Any] = {"verdicts": {}, "agent_states": {}, "disagreements": {}}
        for r in rows:
            summary["verdicts"][r["verdict"]] = summary["verdicts"].get(r["verdict"], 0) + 1
            if r["agent_state"]:
                k = r["agent_state"]
                summary["agent_states"][k] = summary["agent_states"].get(k, 0) + 1
            if r["verdict"] == "disagree":
                summary["disagreements"][r["reason"]] = summary["disagreements"].get(r["reason"], 0) + 1
        summary["generated_at"] = now.isoformat() + "Z"
        write_snapshot(self.engine, COMPARE_SNAPSHOT, summary, SOURCE)
        return summary

    def prune(self, now: datetime | None = None) -> int:
        cutoff = (now or _now()) - timedelta(days=self.retention_days)
        return db.execute(self.engine,
                          "DELETE FROM milestone_agent_records WHERE received_at < :c",
                          {"c": cutoff})


def _apply_device_change(conn, seq: int, data: dict, ts: Any = None) -> str | None:
    """A device_change newer than the last /v1/state: move that row's state.

    Only the fields the record names are touched, and only when ``to`` carries
    a ``state``; anything else waits for the next /v1/state.
    """
    to = data.get("to") or {}
    new_state = to.get("state") if isinstance(to, dict) else None
    dev = _guid(data.get("device_id"))
    if not dev or not new_state:
        return None
    table, key = {"camera": ("agent_camera_state", "camera_id"),
                  "hardware": ("agent_hardware_state", "hardware_id")}.get(
        str(data.get("device_kind") or ""), (None, None))
    if table is None:
        return None
    extra = ", changed_at = :changed" if table == "agent_camera_state" else ""
    # Milestone's own status time; the record's ts only when it is missing.
    res = conn.execute(text(f"UPDATE {table} SET state = :state, state_seq = :seq{extra} "
                            f"WHERE {key} = :id AND (state_seq IS NULL OR state_seq < :seq)"),
                       {"state": str(new_state)[:24], "seq": seq, "id": dev,
                        "changed": parse_ts(data.get("device_time")) or parse_ts(ts)})
    if table == "agent_camera_state" and res.rowcount:
        return dev
    return None


# ----------------------------------------------------------------- tasks ---

class MilestoneAgentRecords(Collector):
    name = RECORDS_TASK
    interval_s = 5.0
    timeout_s = 120.0

    def __init__(self, engine: Engine, core: AgentCore, interval_s: float = 5.0) -> None:
        super().__init__(engine)
        self.core = core
        self.interval_s = float(interval_s)

    async def run_once(self) -> int:
        self.core.sweep_stale()
        n = await self.core.pull_records()
        self.core.promote_held()
        if self.core.resync_pending():
            # A gap or a new epoch: the raw stream is incomplete, so take the
            # agent's state now rather than waiting for the 5-minute task.
            try:
                await self.core.sync_state()
            except AgentError as exc:
                log.warning("milestone agent resync deferred: %s", exc)
        return n


class MilestoneAgentState(Collector):
    name = STATE_TASK
    interval_s = 300.0
    timeout_s = 180.0

    def __init__(self, engine: Engine, core: AgentCore, interval_s: float = 300.0) -> None:
        super().__init__(engine)
        self.core = core
        self.interval_s = float(interval_s)

    async def run_once(self) -> int:
        self.core.sweep_stale()
        return await self.core.sync_state()


def build(engine: Engine, cfg: Any, *, peek: bool = False
          ) -> tuple[MilestoneAgentRecords, MilestoneAgentState]:
    t = cfg.sources.get("milestone_agent")
    s = t.settings if t else {}
    m = cfg.sources.get("milestone")
    ms = m.settings if m else {}
    client = AgentClient(
        s.get("base_url", ""), s.get("token", ""),
        verify_ssl=_setting_bool(s.get("verify_ssl"), True),
        ca_file=s.get("ca_file", ""),
        timeout=float(s.get("timeout_s") or 30))
    core = AgentCore(engine, client,
                     page_limit=int(s.get("page_limit") or 1000),
                     max_pages=int(s.get("max_pages") or 20),
                     retention_days=int(s.get("raw_retention_days") or MAX_RETENTION_DAYS),
                     peek=peek,
                     retention_policy=milestone_retention.Policy.from_settings(s),
                     state_source=status.state_source(ms),
                     stale_after_s=float(s.get("stale_after_s") or status.STALE_AFTER_S),
                     recorder_fault_hold_s=float(
                         s.get("recorder_fault_hold_s", status.RECORDER_FAULT_HOLD_S)
                         if s.get("recorder_fault_hold_s") not in (None, "")
                         else status.RECORDER_FAULT_HOLD_S))
    return (MilestoneAgentRecords(engine, core, float(s.get("records_interval_s") or 5)),
            MilestoneAgentState(engine, core, float(s.get("state_interval_s") or 300)))


def main(argv: list[str] | None = None) -> int:
    from netmon import settings as settings_engine
    from netmon.config import load_config

    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--once", action="store_true", required=True)
    p.add_argument("--ack", action="store_true",
                   help="a real pull that acks records (default: peek, acks nothing)")
    p.add_argument("--config", default=None)
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    cfg = load_config(args.config)
    engine = db.make_engine(cfg.db.url)
    cfg = settings_engine.overlay_config(cfg, engine)
    records, state = build(engine, cfg, peek=not args.ack)

    async def _run() -> None:
        if args.ack:
            await records.run_guarded()
        else:
            n = await records.core.pull_records()
            print(f"peek: {n} record(s) readable, none acked")
        await state.run_guarded()

    asyncio.run(_run())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
