"""Recorder footage retention and storage headroom (spec 35).

Reads what the Milestone agent already sends (spec 33): the daily
``recorder_retention`` / ``camera_retention`` measurements and the 5-minute
storage status, as stored by :mod:`netmon.collectors.milestone_agent`. It writes
two device_state dimensions on each recording server, so the normal alert
engine, maintenance windows and notifications apply:

* ``retention``         ok / short / critical / unknown — days of footage the
                        recorder's median camera holds, against the target.
* ``storage_headroom``  ok / tight / unknown — the live storage is about to cut
                        footage by size or free disk before the days run out.

Cameras individually short on footage are listed per recorder in the
``milestone_agent.retention`` snapshot; they never raise alerts.

Missing or old measurements are ``unknown``, never ``ok`` (CLAUDE.md §4.5).
Pure functions first, then :func:`evaluate`, which does the I/O.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy.engine import Engine

from netmon import db
from netmon.snapshots import write_snapshot
from netmon.state import write_states

log = logging.getLogger("netmon.collectors.milestone_retention")

SOURCE = "milestone_agent"
SNAPSHOT = "milestone_agent.retention"
RETENTION = "retention"
HEADROOM = "storage_headroom"

OK, SHORT, CRITICAL, TIGHT, UNKNOWN = "ok", "short", "critical", "tight", "unknown"
_SEVERITY = {OK: "ok", SHORT: "warn", CRITICAL: "crit", TIGHT: "warn", UNKNOWN: "unknown"}


@dataclass(frozen=True)
class Policy:
    """Thresholds. Every one is a setting (``milestone_agent.retention_*``)."""
    target_days: float = 30.0
    warn_allowance_days: float = 1.0       # Milestone's deletion cycle sits ~29.3 on 30
    crit_allowance_days: float = 3.0
    camera_allowance_days: float = 2.0
    max_used_pct: float = 95.0             # of the storage's size limit
    disk_free_pct: float = 5.0
    projection_days: float = 33.0
    stale_hours: float = 36.0              # recorder_retention is daily
    new_camera_days: float = 30.0          # a newer camera cannot hold the target yet

    @classmethod
    def from_settings(cls, s: dict[str, Any] | None) -> "Policy":
        s = s or {}
        base = cls()

        def f(key: str, default: float) -> float:
            v = s.get(f"retention_{key}")
            try:
                return float(v) if v not in (None, "") else default
            except (TypeError, ValueError):
                return default
        return cls(**{k: f(k, v) for k, v in asdict(base).items()})


def _f(v: Any) -> float | None:
    try:
        return None if v is None or v == "" else float(v)
    except (TypeError, ValueError):
        return None


def _load(v: Any) -> dict:
    if isinstance(v, dict):
        return v
    if not v:
        return {}
    try:
        obj = json.loads(v)
    except (TypeError, ValueError):
        return {}
    return obj if isinstance(obj, dict) else {}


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


def target_days(policy: Policy, configured_days: Any) -> float:
    """30, or the recorder's configured retention when that is lower: a recorder
    deliberately set to 14 days is not short at 14."""
    c = _f(configured_days)
    return min(policy.target_days, c) if c and c > 0 else policy.target_days


def retention_verdict(policy: Policy, ret: dict | None, measured_at: datetime | None,
                      now: datetime) -> tuple[str, list[str], float]:
    """(value, reasons, target) for one recorder's ``recorder_retention``."""
    ret = ret or {}
    target = target_days(policy, ret.get("configured_days"))
    if not ret:
        return UNKNOWN, ["no retention measurement from the agent"], target
    if measured_at is None or now - measured_at > timedelta(hours=policy.stale_hours):
        when = measured_at.isoformat() if measured_at else "never"
        return UNKNOWN, [f"retention measurement is stale (last {when})"], target
    median = _f(ret.get("held_median_days"))
    if median is None:
        return UNKNOWN, ["no median days held (no cameras sampled)"], target
    if median < target - policy.crit_allowance_days:
        return CRITICAL, [f"median {median:.1f} d held, target {target:g} d"], target
    if median < target - policy.warn_allowance_days:
        return SHORT, [f"median {median:.1f} d held, target {target:g} d"], target
    return OK, [], target


def storage_assessment(policy: Policy, storage: dict, held_median_days: float | None
                       ) -> dict[str, Any]:
    """Headroom of one live storage: reasons it is tight, and the projection.

    Disk size is not reported, so it is taken as ``used + disk_free`` — exact
    when the disk holds only this storage, an underestimate otherwise (so it
    errs toward warning). The daily write rate is ``used ÷ days held`` (capped
    at the storage's own retain days, since older footage leaves the live tier).
    """
    status = _load(storage.get("status"))
    used = _f(storage.get("used_bytes"))
    max_b = _f(storage.get("max_bytes"))
    disk_free = _f(storage.get("disk_free_bytes"))
    used_pct = _f(storage.get("used_pct_of_max"))
    limited_by = storage.get("limited_by")
    retain = _f(storage.get("retain_days"))
    reasons: list[str] = []

    if status.get("available") is False:
        reasons.append("storage reported unavailable")
    if limited_by == "max_size" and used_pct is not None and used_pct >= policy.max_used_pct:
        reasons.append(f"{used_pct:.0f}% of its size limit")
    disk_cap = (used + disk_free) if used is not None and disk_free is not None else None
    free_pct = (100.0 * disk_free / disk_cap) if disk_cap else None
    if free_pct is not None and free_pct < policy.disk_free_pct:
        reasons.append(f"disk {free_pct:.1f}% free")

    projected = None
    days = min(d for d in (retain, held_median_days) if d) if (retain or held_median_days) else None
    caps = [c for c in (max_b, disk_cap) if c]
    if used and days and caps:
        projected = min(caps) / (used / days)
        if projected < policy.projection_days:
            reasons.append(f"projected {projected:.1f} d at the current write rate")
    return {
        "storage_id": storage.get("storage_id"), "name": storage.get("name"),
        "used_bytes": used, "max_bytes": max_b, "disk_free_bytes": disk_free,
        "used_pct_of_max": used_pct, "limited_by": limited_by,
        "disk_free_pct": round(free_pct, 1) if free_pct is not None else None,
        "projected_days": round(projected, 1) if projected is not None else None,
        "reasons": reasons,
    }


def camera_reach_days(ret: dict | None) -> float | None:
    """How far back a camera's footage reaches, in days, as of the measurement.

    ``retention_days`` runs oldest → newest recording; a motion-only camera
    that last recorded hours ago would look short by that much, so the gap
    since its last recording is added back.
    """
    ret = ret or {}
    if ret.get("error") or not ret.get("oldest_start"):
        return None
    days = _f(ret.get("retention_days"))
    if days is None:
        return None
    return days + (_f(ret.get("last_recorded_hours_ago")) or 0.0) / 24.0


# --- I/O ---------------------------------------------------------------------

def _retention_measured_at(engine: Engine, now: datetime) -> dict[str, datetime]:
    """Recorder name (lower-case) → time of its latest recorder_retention record."""
    out: dict[str, datetime] = {}
    for r in db.fetch_all(
            engine,
            "SELECT ts, received_at, data FROM milestone_agent_records "
            "WHERE kind = 'recorder_retention' AND received_at >= :since",
            {"since": now - timedelta(days=14)}):
        name = str(_load(r["data"]).get("recorder") or "").lower()
        at = _utc(r["ts"]) or _utc(r["received_at"])
        if name and at and (name not in out or at > out[name]):
            out[name] = at
    return out


def evaluate(engine: Engine, policy: Policy, now: datetime | None = None) -> dict[str, Any]:
    """Assess every recorder, write the two dimensions, publish the snapshot."""
    now = _utc(now) or datetime.now(timezone.utc)
    recorders = db.fetch_all(
        engine, "SELECT recorder_id, device_id, name, retention FROM agent_recorder_state")
    storages = db.fetch_all(
        engine, "SELECT storage_id, recorder_id, name, tier, used_bytes, max_bytes, "
                "disk_free_bytes, retain_days, used_pct_of_max, limited_by, status "
                "FROM agent_storage_state")
    cameras = db.fetch_all(
        engine,
        "SELECT c.camera_id, c.device_id, c.name, c.recorder_id, c.retention, "
        "d.name AS device_name, d.created_at "
        "FROM agent_camera_state c JOIN devices d ON d.id = c.device_id "
        "WHERE c.enabled = 1 AND d.retired_at IS NULL")
    measured = _retention_measured_at(engine, now)

    live: dict[str, list[dict]] = {}
    for s in storages:
        if str(s.get("tier") or "").lower() == "live":
            live.setdefault(str(s.get("recorder_id") or "").lower(), []).append(s)

    cams_by_rec: dict[str, list[dict]] = {}
    for c in cameras:
        cams_by_rec.setdefault(str(c.get("recorder_id") or "").lower(), []).append(c)

    rows: list[tuple[int, str, str, str, str]] = []
    report: list[dict[str, Any]] = []
    new_cutoff = now - timedelta(days=policy.new_camera_days)
    for rec in recorders:
        rid = str(rec["recorder_id"]).lower()
        name = rec.get("name") or rid
        ret = _load(rec.get("retention"))
        at = measured.get(str(name).lower())
        value, reasons, target = retention_verdict(policy, ret, at, now)
        median = _f(ret.get("held_median_days"))

        stores = [storage_assessment(policy, s, median) for s in live.get(rid, [])]
        if not stores:
            head, head_reasons = UNKNOWN, ["no live storage reported"]
        else:
            head_reasons = [f"{s['name']}: {r}" if len(stores) > 1 else r
                            for s in stores for r in s["reasons"]]
            head = TIGHT if head_reasons else OK

        short: list[dict[str, Any]] = []
        for c in cams_by_rec.get(rid, []):
            created = _utc(c.get("created_at"))
            if created is not None and created > new_cutoff:
                continue
            cret = _load(c.get("retention"))
            reach = camera_reach_days(cret)
            if reach is not None and reach < target - policy.camera_allowance_days:
                short.append({"camera_id": c["camera_id"], "device_id": c["device_id"],
                              "name": c.get("device_name") or c.get("name"),
                              "reach_days": round(reach, 2),
                              "last_recorded_hours_ago": _f(cret.get("last_recorded_hours_ago"))})
        short.sort(key=lambda x: x["reach_days"])

        if rec.get("device_id") is not None:
            dev = int(rec["device_id"])
            rows.append((dev, RETENTION, value, _SEVERITY[value], SOURCE))
            rows.append((dev, HEADROOM, head, _SEVERITY[head], SOURCE))
        report.append({
            "recorder_id": rec["recorder_id"], "device_id": rec.get("device_id"),
            "name": name, "configured_days": _f(ret.get("configured_days")),
            "target_days": target, "held_median_days": median,
            "held_min_days": _f(ret.get("held_min_days")),
            "held_max_days": _f(ret.get("held_max_days")),
            "measured_at": at.isoformat() if at else None,
            "retention": value, "retention_reasons": reasons,
            "storage_headroom": head, "headroom_reasons": head_reasons,
            "storages": stores,
            "cameras_short": len(short), "cameras_short_list": short,
        })

    changed = write_states(engine, rows)
    report.sort(key=lambda r: str(r["name"]).lower())
    summary = {v: sum(1 for r in report if r["retention"] == v)
               for v in (OK, SHORT, CRITICAL, UNKNOWN)}
    payload = {
        "generated_at": now.isoformat(), "policy": asdict(policy),
        "summary": {"retention": summary,
                    "headroom": {v: sum(1 for r in report if r["storage_headroom"] == v)
                                 for v in (OK, TIGHT, UNKNOWN)},
                    "cameras_short": sum(r["cameras_short"] for r in report)},
        "recorders": report,
    }
    write_snapshot(engine, SNAPSHOT, payload, SOURCE)
    if changed:
        log.info("recorder retention: %d state change(s); %s", changed, summary)
    return payload
