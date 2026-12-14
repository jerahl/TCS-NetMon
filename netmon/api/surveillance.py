"""Surveillance (Milestone) API — Phase 10.4: read-only, viewer role, DB-only.

Serves the 013 camera/recording-server tables + `milestone.overview`
snapshot. The camera's "Linked Switch Port" is the FDB payoff computed at
query time: `cameras.mac ⋈ fdb_entries` → switch + port, zero source calls.
Live alarms need the Events/State WebSocket (⛔ D5); until then the Alarms
view is NetMon alerts scoped to surveillance devices (served from /api/alerts).
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.engine import Engine

from netmon import db
from netmon.api.deps import get_config, get_engine, require_role
from netmon.config import Config
from netmon.models.schemas import Role
from netmon.snapshot import SnapshotUnavailable, build_candidates
from netmon.snapshots import read_snapshot
from netmon.uplink import uplink_for_mac

log = logging.getLogger("netmon.api.surveillance")

# One semaphore per process, sized from config on first use. A camera wall asks
# for up to 48 stills at once; uncapped that is 48 simultaneous connections
# from the monitoring host into the camera VLAN.
_snap_sem: asyncio.Semaphore | None = None
_snap_sem_size = 0


def _semaphore(limit: int) -> asyncio.Semaphore:
    global _snap_sem, _snap_sem_size
    if _snap_sem is None or _snap_sem_size != limit:
        _snap_sem = asyncio.Semaphore(max(1, limit))
        _snap_sem_size = max(1, limit)
    return _snap_sem

router = APIRouter(prefix="/api/surveillance", tags=["surveillance"])


@router.get("/summary")
def summary(engine: Engine = Depends(get_engine), _user=Depends(require_role(Role.viewer))) -> dict:
    cam = db.fetch_one(
        engine,
        "SELECT COUNT(*) AS total, "
        " SUM(CASE WHEN c.enabled = 1 THEN 1 ELSE 0 END) AS enabled, "
        " MAX(c.updated_at) AS updated_at FROM cameras c") or {}
    # Recording state comes from device_state (the state machine), not cameras.enabled.
    rec = {r["value"]: r["n"] for r in db.fetch_all(
        engine, "SELECT value, COUNT(*) AS n FROM device_state "
                "WHERE dimension = 'recording' GROUP BY value")}
    srv = db.fetch_one(
        engine, "SELECT COUNT(*) AS total, SUM(storage_used_gb) AS used, "
                "SUM(storage_total_gb) AS total_gb FROM recording_servers") or {}
    srv_up = {r["value"]: r["n"] for r in db.fetch_all(
        engine, "SELECT value, COUNT(*) AS n FROM device_state d "
                "JOIN recording_servers rs ON rs.device_id = d.device_id "
                "WHERE d.dimension = 'source_status' GROUP BY value")}
    return {
        "cameras_total": cam.get("total") or 0,
        # Whether a camera is *actually* recording is not something NetMon can
        # measure (see the note in collectors/milestone.py). These stay None
        # rather than 0 for the same reason `storage_used_gb` does: a confident
        # zero reads as an estate-wide outage, and a confident 2,651 read as
        # health nobody had checked — which is how 234 cameras behind a full
        # recorder showed as "recording now" for a day.
        "cameras_recording": rec.get("up") if rec.get("up") else None,
        "cameras_not_recording": rec.get("down") if rec.get("down") else None,
        "cameras_recording_known": bool(rec.get("up") or rec.get("down")),
        "cameras_blind": rec.get("blind", 0),
        "servers_total": srv.get("total") or 0,
        "servers_up": srv_up.get("up", 0),
        "servers_down": srv_up.get("down", 0) + srv_up.get("blind", 0),
        # `used` stays None when unknown — never 0. The Config API exposes
        # configured size but not consumed space (that is the WinRM dependency,
        # OpenProject #111), and `or 0` here would let the UI divide a real
        # 1.8 PB total by a fabricated zero and report "0% used" across the
        # estate. An honest gap beats a confident wrong number (§4.5).
        "storage_used_gb": None if srv.get("used") is None else round(srv["used"], 1),
        "storage_total_gb": round(srv.get("total_gb") or 0, 1),
        "storage_used_known": srv.get("used") is not None,
        # Per-tier camera counts, so the filter chips can carry their own
        # numbers rather than the UI counting a list it has not fetched yet.
        "cameras_by_status": _camera_status_counts(engine),
        # Recorders on a different XProtect release from the management server
        # (spec 28 §2) — the upgrade that missed one.
        "servers_version_behind": _versions_behind(engine),
        # Spec 31: recorders failing at least one camera whose device is fine.
        "servers_recorder_fault": _recorders_with_fault(engine),
        # Spec 31 §6: recorders overflowing on at least one camera right now.
        "servers_overflowing": _recorders_overflowing(engine),
        # Open Milestone Alarm Manager alarms (spec 28 §1); None until the
        # collector has read them once, never a confident 0.
        **_milestone_alarm_counts(engine),
        "overview": read_snapshot(engine, "milestone.overview"),
        "updated_at": cam.get("updated_at"),
        # Environment facts the header and the XProtect roll-up show, lifted out
        # of the overview blob so the page reads fields rather than digging
        # through a payload. None where Milestone does not expose it — the page
        # renders "—" and says why (spec 20 §4).
        **_environment(engine),
    }


def _versions_behind(engine: Engine) -> int:
    mgmt = _environment(engine).get("version")
    return sum(1 for r in db.fetch_all(engine, "SELECT version FROM recording_servers")
               if version_behind(r["version"], mgmt))


def _milestone_alarm_counts(engine: Engine) -> dict:
    snap = read_snapshot(engine, "milestone.overview") or {}
    p = snap.get("payload") or {}
    if "alarms_open" not in p:
        return {"milestone_alarms_open": None, "milestone_alarms_high": None}
    return {"milestone_alarms_open": p.get("alarms_open"),
            "milestone_alarms_high": p.get("alarms_open_high")}


def _environment(engine: Engine) -> dict:
    """Management server, XProtect version and device-licence counts.

    All three come from the `milestone.overview` snapshot the collector writes
    (`/sites` and `/licenseDetails`). There is deliberately no
    `license_total`: XProtect Professional+ licenses per activated device, so
    the "used of total" ratio ZCD draws as a bar does not exist in either
    licence response. `license_activated` with `license_not_licensed` beside it
    is the whole truth available.
    """
    snap = read_snapshot(engine, "milestone.overview") or {}
    p = snap.get("payload") or {}
    return {
        "management_server": p.get("management_server"),
        "version": p.get("version"),
        "license_product": p.get("license_product"),
        "license_activated": p.get("license_activated"),
        "license_not_licensed": p.get("license_not_licensed"),
    }


_CAMERA_COLS = ("c.device_id, d.name, d.site, c.model, c.resolution, c.fps_target, "
                "c.codec, c.recording_mode, c.state_msg, c.ip, c.mac, c.enabled, "
                "c.recording_server_device_id, c.updated_at, "
                # Firmware and platform are in the LIST, not just the detail
                # view, because the camera-ops page decides eligibility from
                # them: "already on <version>" keys on `firmware`, and the
                # wrong-generation guard keys on `platform`. Without them both
                # checks silently evaluated `undefined` and every camera looked
                # eligible — which is why 50 already-flashed cameras kept being
                # offered the image they were already running (2026-09-09), and
                # why the firmware column rendered as "—". Two more columns off
                # a table already joined; the "keep the 2,651-row list narrow"
                # note below still holds for the rest.
                "c.firmware, c.platform, "
                "rs.name AS recording_server, "
                "st.value AS recording_state, "
                # What Milestone's Events/State interface says about the camera
                # (spec 19 §12), and the derived tier that says whether ICMP
                # agrees (§13). Both are needed: "down" alone cannot distinguish
                # a dead camera from one the platform simply cannot reach.
                "src.value AS source_status, "
                # When Milestone last confirmed that verdict. A `stale` row keeps
                # the time of its last confirmation (state.mark_stale), so the
                # page can say how old the last word from Milestone is.
                "src.updated_at AS source_updated_at, "
                "reach.value AS reachability")

_CAMERA_FROM = ("FROM cameras c JOIN devices d ON d.id = c.device_id "
                "LEFT JOIN devices rs ON rs.id = c.recording_server_device_id "
                "LEFT JOIN device_state st ON st.device_id = c.device_id AND st.dimension = 'recording' "
                "LEFT JOIN device_state src ON src.device_id = c.device_id "
                "  AND src.dimension = 'source_status' "
                "LEFT JOIN device_state reach ON reach.device_id = c.device_id "
                "  AND reach.dimension = 'reachability'")


def _camera_status_counts(engine: Engine) -> dict:
    """Cameras per reachability tier, plus the blind count.

    `blind` is tracked separately from the tiers because it is the source
    saying "I cannot tell", not a verdict — folding it into `down` would report
    an outage NetMon has no evidence for (spec 19 §13).
    """
    out = {r["tier"] or "unknown": r["n"] for r in db.fetch_all(
        engine,
        "SELECT reach.value AS tier, COUNT(*) AS n FROM cameras c "
        "JOIN devices d ON d.id = c.device_id "
        "LEFT JOIN device_state reach ON reach.device_id = c.device_id "
        "  AND reach.dimension = 'reachability' "
        "WHERE d.enabled = 1 GROUP BY reach.value")}
    out["blind"] = db.fetch_one(
        engine,
        "SELECT COUNT(*) AS n FROM cameras c JOIN device_state s "
        "  ON s.device_id = c.device_id AND s.dimension = 'source_status' "
        "WHERE s.value = 'blind'")["n"]
    out["down"] = sum(out.get(k, 0) for k in
                      ("down_confirmed", "down_source_only", "down_network_only"))
    return out


@router.get("/common-cause")
def common_cause(hours: int = 48, min_cameras: int = 5, window_s: int = 120,
                 engine: Engine = Depends(get_engine),
                 _user=Depends(require_role(Role.viewer))) -> list[dict]:
    """Cameras that changed state together — i.e. one fault, not N faults.

    On 2026-09-11 at 19:49:14 all 234 cameras behind NHS-BCD-DVR went
    `source_status = down` **in the same second**, because the recorder had
    filled up. Every page showed that as 234 down cameras, which sends an
    operator to the cameras; the cameras were answering ICMP the whole time.

    Cameras do not fail simultaneously. A cluster this tight is the shared
    thing behind them — the recorder, its storage, or its uplink — so this
    endpoint reports the *cluster*, attributed to the recording server where
    NetMon knows it and to the site otherwise.

    Read-only over `state_events`, which is append-only, so this is history
    rather than a new judgement: it says what happened together, and leaves
    naming the cause to the operator looking at the recorder it points to.
    """
    hours = max(1, min(int(hours), 24 * 30))
    min_cameras = max(2, min(int(min_cameras), 500))
    window_s = max(1, min(int(window_s), 3600))
    since = datetime.now(timezone.utc) - timedelta(hours=hours)

    rows = db.fetch_all(
        engine,
        "SELECT ev.occurred_at AS at, ev.new_value AS new_value, "
        "       ev.device_id AS device_id, d.site AS site, "
        "       c.recording_server_device_id AS rs_id, rs.name AS rs_name "
        "FROM state_events ev "
        "JOIN devices d ON d.id = ev.device_id "
        "JOIN cameras c ON c.device_id = ev.device_id "
        "LEFT JOIN devices rs ON rs.id = c.recording_server_device_id "
        "WHERE ev.dimension = 'source_status' AND ev.occurred_at >= :since "
        "  AND ev.new_value IN ('down', 'blind') "
        "ORDER BY ev.occurred_at",
        {"since": since},
    )

    # Group by (recorder-or-site, new_value), then split into time windows.
    # Done in Python rather than SQL because the bucketing is a sliding window,
    # not a fixed one: a fixed DATE_FORMAT bucket splits a cluster that happens
    # to straddle a minute boundary, which is exactly the case worth catching.
    buckets: dict[tuple, list[dict]] = {}
    for row in rows:
        key = (row["rs_id"] or f"site:{row['site']}", row["new_value"])
        buckets.setdefault(key, []).append(row)

    out: list[dict] = []
    for (_key, new_value), events in buckets.items():
        run: list[dict] = []
        for ev in events + [None]:
            if run and (ev is None
                        or (_as_dt(ev["at"]) - _as_dt(run[0]["at"])).total_seconds() > window_s):
                if len({r["device_id"] for r in run}) >= min_cameras:
                    out.append(_cluster(run, new_value, window_s))
                run = []
            if ev is not None:
                run.append(ev)
    out.sort(key=lambda c: (c["cameras"], c["at"]), reverse=True)
    return out[:50]


def _cluster(run: list[dict], new_value: str, window_s: int) -> dict:
    first, last = _as_dt(run[0]["at"]), _as_dt(run[-1]["at"])
    span = (last - first).total_seconds()
    return {
        "at": run[0]["at"],
        "new_value": new_value,
        "cameras": len({r["device_id"] for r in run}),
        "span_s": round(span, 1),
        "site": run[0]["site"],
        "recording_server_device_id": run[0]["rs_id"],
        "recording_server": run[0]["rs_name"],
        # The sentence an operator should read before opening anything. A
        # sub-second span is the strongest form of the signal: nothing that
        # happens to 200 separate devices happens to them in the same second.
        "reading": (
            f"{len({r['device_id'] for r in run})} cameras went {new_value} "
            + ("in the same second" if span < 1 else f"within {round(span)}s")
            + (f", all behind {run[0]['rs_name']}" if run[0]["rs_name"]
               else f", all at {run[0]['site']}")
            + " — that is one fault, not "
            + f"{len({r['device_id'] for r in run})}."
        ),
    }


def _as_dt(value):
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    dt = datetime.fromisoformat(str(value))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


@router.get("/sites")
def camera_sites(
    engine: Engine = Depends(get_engine),
    _user=Depends(require_role(Role.viewer)),
) -> list[dict]:
    """Cameras rolled up by site, for the overview grid.

    Counts each failure shape separately rather than summing them into one
    "down". A site with 12 cameras Milestone cannot reach has a different
    problem from one with 12 genuinely dead, and a single number cannot say
    which — see spec 19 §13.
    """
    return [dict(r) for r in db.fetch_all(engine, """
        SELECT d.site AS site,
               COUNT(*) AS total,
               SUM(CASE WHEN reach.value = 'up' THEN 1 ELSE 0 END) AS up,
               SUM(CASE WHEN reach.value = 'down_confirmed' THEN 1 ELSE 0 END) AS down_confirmed,
               SUM(CASE WHEN reach.value = 'down_source_only' THEN 1 ELSE 0 END) AS down_source_only,
               SUM(CASE WHEN reach.value = 'down_network_only' THEN 1 ELSE 0 END) AS down_network_only,
               SUM(CASE WHEN reach.value = 'recorder_fault' THEN 1 ELSE 0 END) AS recorder_fault,
               SUM(CASE WHEN src.value = 'blind' THEN 1 ELSE 0 END) AS blind,
               SUM(CASE WHEN rec.value = 'up' THEN 1 ELSE 0 END) AS recording
        FROM cameras c
        JOIN devices d ON d.id = c.device_id
        LEFT JOIN device_state reach ON reach.device_id = c.device_id
             AND reach.dimension = 'reachability'
        LEFT JOIN device_state src ON src.device_id = c.device_id
             AND src.dimension = 'source_status'
        LEFT JOIN device_state rec ON rec.device_id = c.device_id
             AND rec.dimension = 'recording'
        WHERE d.enabled = 1
        GROUP BY d.site ORDER BY d.site""")]


@router.get("/site-context")
def site_context(
    engine: Engine = Depends(get_engine),
    _user=Depends(require_role(Role.viewer)),
) -> list[dict]:
    """Per-site recorders, configured storage and network device counts.

    Split from `/sites` rather than joined into it: that query already groups
    2,662 cameras by site, and adding aggregates over different tables would
    make one slow query out of two fast ones. The Sites tab (S6) and the
    overview both stitch them by site name.

    Two independent queries stitched here rather than one join, for the same
    reason and one more: a site can have recorders and no switches, switches and
    no recorders, or neither while still having cameras — an inner join would
    silently drop whichever half is missing, and the Sites tab's job is to show
    every school that has cameras. Missing halves become zeros, never absent
    rows.

    Recorder names ride along because the ZCD row names the recording server
    rather than counting it: at a school with one recorder the count is noise
    and the hostname is the answer to "who records this".
    """
    rows: dict[str, dict] = {}

    # One row per recorder, folded up here rather than with GROUP_CONCAT: that
    # function's ORDER BY/SEPARATOR spelling is MariaDB's and SQLite parses
    # neither, and the tests run on SQLite. 22 rows do not need SQL to
    # concatenate them.
    for r in db.fetch_all(engine, """
        SELECT d.site AS site, d.name AS name,
               rs.storage_total_gb AS storage_total_gb,
               rs.retention_days AS retention_days
        FROM recording_servers rs JOIN devices d ON d.id = rs.device_id
        WHERE d.enabled = 1 ORDER BY d.site, d.name"""):
        row = rows.setdefault(r["site"], {"site": r["site"], "recorders": 0,
                                          "names": [], "storage_total_gb": None,
                                          "retention_days": None})
        row["recorders"] += 1
        row["names"].append(r["name"])
        if r["storage_total_gb"] is not None:
            row["storage_total_gb"] = (row["storage_total_gb"] or 0) + r["storage_total_gb"]
        # Retention is the longest any recorder at the school keeps, and it is
        # cumulative from the moment of recording — MAX, never SUM (spec 19 §8).
        if r["retention_days"] is not None:
            row["retention_days"] = max(row["retention_days"] or 0, r["retention_days"])

    # Switches and APs per site, from the registry rather than from any
    # collector: this is "what is installed here", which is a registry fact and
    # is true even while XIQ is blind.
    for r in db.fetch_all(engine, """
        SELECT site,
               SUM(CASE WHEN device_type = 'switch' THEN 1 ELSE 0 END) AS switches,
               SUM(CASE WHEN device_type = 'ap' THEN 1 ELSE 0 END) AS aps
        FROM devices
        WHERE enabled = 1 AND device_type IN ('switch', 'ap')
        GROUP BY site"""):
        rows.setdefault(r["site"], {"site": r["site"]}).update(
            {"switches": r["switches"] or 0, "aps": r["aps"] or 0})

    out = []
    for site in sorted(rows, key=lambda s: (s is None, s or "")):
        row = rows[site]
        out.append({
            "site": site,
            "recorders": row.get("recorders") or 0,
            "recorder_names": ", ".join(row.get("names") or []) or None,
            "storage_total_gb": row.get("storage_total_gb"),
            "retention_days": row.get("retention_days"),
            "switches": row.get("switches") or 0,
            "aps": row.get("aps") or 0,
        })
    return out


@router.get("/camera-groups")
def camera_groups(
    engine: Engine = Depends(get_engine),
    _user=Depends(require_role(Role.viewer)),
) -> list[dict]:
    """The Milestone camera tree with per-group health (migration 026).

    This is the navigation axis the surveillance team actually uses — XProtect's
    own groups, named by school code — as distinct from `devices.site`, which is
    how the network is organised. The two agree closely here but are not the
    same thing, and the tree must show what Milestone says.

    Labels come from the existing site vocabulary with no new mapping:
    `camera_groups.name` is the school code, which is exactly `sites.name`, so
    `display_name` ("Paul W. Bryant High") and `group_key` (the value in
    `devices.site`) join straight off it.

    Health is counted per group the same way the site tiles count it — each
    failure shape separately, blind apart from down (spec 19 §13) — because a
    collapsed group still has to confess a problem (CLAUDE.md §4.5).
    """
    return [dict(r) for r in db.fetch_all(engine, """
        SELECT g.id, g.name, g.parent_id, g.path, g.description,
               g.camera_count AS milestone_camera_count, g.updated_at,
               s.display_name AS site_display_name, s.group_key AS site,
               COUNT(m.device_id) AS total,
               SUM(CASE WHEN reach.value = 'up' THEN 1 ELSE 0 END) AS up,
               SUM(CASE WHEN reach.value = 'down_confirmed' THEN 1 ELSE 0 END) AS down_confirmed,
               SUM(CASE WHEN reach.value = 'down_source_only' THEN 1 ELSE 0 END) AS down_source_only,
               SUM(CASE WHEN reach.value = 'down_network_only' THEN 1 ELSE 0 END) AS down_network_only,
               SUM(CASE WHEN reach.value = 'recorder_fault' THEN 1 ELSE 0 END) AS recorder_fault,
               SUM(CASE WHEN src.value = 'blind' THEN 1 ELSE 0 END) AS blind,
               SUM(CASE WHEN rec.value = 'up' THEN 1 ELSE 0 END) AS recording
        FROM camera_groups g
        LEFT JOIN camera_group_members m ON m.group_id = g.id
        LEFT JOIN devices d ON d.id = m.device_id AND d.enabled = 1
        LEFT JOIN sites s ON s.name = g.name
        LEFT JOIN device_state reach ON reach.device_id = m.device_id
             AND reach.dimension = 'reachability'
        LEFT JOIN device_state src ON src.device_id = m.device_id
             AND src.dimension = 'source_status'
        LEFT JOIN device_state rec ON rec.device_id = m.device_id
             AND rec.dimension = 'recording'
        GROUP BY g.id, g.name, g.parent_id, g.path, g.description, g.camera_count,
                 g.updated_at, s.display_name, s.group_key
        ORDER BY g.path, g.name""")]


@router.get("/cameras")
def cameras(
    engine: Engine = Depends(get_engine),
    _user=Depends(require_role(Role.viewer)),
    q: str | None = None,
    site: str | None = None,
    status: str | None = None,
    group: str | None = None,
) -> list[dict]:
    """Cameras, optionally narrowed by search, site, or status.

    ``status`` accepts a reachability tier (`down_confirmed`,
    `down_source_only`, `down_network_only`, `up`, `unknown`) or the shorthand
    ``down``, which means *any* tier where something says down. The shorthand
    exists because "show me what is down" is the question an operator actually
    asks, and answering it with only `down_confirmed` would hide the cameras the
    platform cannot reach.

    ``group`` narrows to one Milestone camera group (migration 026); ``site``
    narrows by the network site resolver. They are different axes and both are
    offered, because the surveillance team files cameras by group while the
    network is organised by site.
    """
    conds, params = [], {}
    if q:
        conds.append("(d.name LIKE :q OR c.ip LIKE :q OR c.model LIKE :q OR c.mac LIKE :q)")
        params["q"] = f"%{q}%"
    if site:
        conds.append("d.site = :site")
        params["site"] = site
    if group:
        # Milestone group membership (migration 026). An EXISTS rather than a
        # join because 25 cameras belong to two groups and a join would return
        # them twice.
        conds.append("EXISTS (SELECT 1 FROM camera_group_members m "
                     "WHERE m.device_id = c.device_id AND m.group_id = :group)")
        params["group"] = group
    if status:
        if status == "down":
            conds.append("reach.value IN ('down_confirmed', 'down_source_only', "
                         "'down_network_only')")
        elif status == "blind":
            conds.append("src.value = 'blind'")
        else:
            conds.append("reach.value = :status")
            params["status"] = status
    where = f"WHERE {' AND '.join(conds)}" if conds else ""
    rows = [dict(r) for r in db.fetch_all(
        engine, f"SELECT {_CAMERA_COLS} {_CAMERA_FROM} {where} ORDER BY d.site, d.name", params)]

    # Milestone group membership, attached in one extra query rather than a
    # correlated subquery per row: the Cameras page buckets 2,662 cameras into
    # the group tree client-side, and 25 of them are in two groups, so the
    # field is a list. One read of ~2,700 membership rows beats a join that
    # would duplicate camera rows and a subquery that would run per camera.
    if rows:
        members: dict[int, list[str]] = {}
        for m in db.fetch_all(engine, "SELECT group_id, device_id FROM camera_group_members"):
            members.setdefault(int(m["device_id"]), []).append(m["group_id"])
        for r in rows:
            r["group_ids"] = members.get(int(r["device_id"]), [])
        _attach_view_counts(engine, rows)
    return rows


def _attach_view_counts(engine: Engine, rows: list[dict]) -> None:
    """``view_count`` — how many Smart Client views show each camera (migration 043).

    ``0`` means the last view walk found the camera in no shared view, so
    nobody is watching it. ``None`` means NetMon does not know: the walk has
    never succeeded (no `camera_views` rows). Never 0 by default — an empty
    table must not read as "every camera is unwatched" (§4.5).
    ``views_updated_at`` carries the walk's age so the page can badge staleness.
    ``view_names`` lists each view's path ('NHS/Athletics/Gym', falling back to
    the bare name), sorted; ``None`` alongside an unknown ``view_count``.
    """
    meta = db.fetch_one(engine, "SELECT COUNT(*) AS n, MAX(updated_at) AS at FROM camera_views")
    if not meta or not int(meta["n"] or 0):
        for r in rows:
            r["view_count"] = None
            r["view_names"] = None
            r["views_updated_at"] = None
        return
    names: dict[int, list[str]] = {}
    for m in db.fetch_all(
            engine,
            "SELECT m.device_id, v.name, v.path FROM camera_view_members m "
            "JOIN camera_views v ON v.id = m.view_id"):
        names.setdefault(int(m["device_id"]), []).append(m["path"] or m["name"] or "?")
    for r in rows:
        mine = sorted(names.get(int(r["device_id"]), []), key=str.lower)
        r["view_count"] = len(mine)
        r["view_names"] = mine
        r["views_updated_at"] = meta["at"]


@router.get("/cameras/automation")
def cameras_automation(
    engine: Engine = Depends(get_engine),
    _user=Depends(require_role(Role.viewer)),
) -> list[dict]:
    """The latest automation workflow run for every camera that has one.

    Feeds the Cameras page's problems view: next to "this camera is down" it
    shows what the remediation workflow last did about it — escalated, cycled
    PoE, refused by a guard and why. One row per camera, the newest run only.

    ``result`` / ``result_detail`` / ``result_decision`` come from the run's
    decisive step: the last action or alert step, else the last step that is not
    the trigger or the closing stop. ``pending_proposals`` counts actions
    waiting in the approval queue for the camera.

    Declared before ``/cameras/{device_id}`` so "automation" is not read as an id.
    The newest run per device is found by grouping on (device_id, status), which
    the ``idx_wf_runs_device`` index answers as a loose scan (~40 ms over 1.9M
    runs); grouping on device_id alone scans every run (~2 s).
    """
    latest: dict[int, int] = {}
    for r in db.fetch_all(
            engine,
            "SELECT device_id, status, MAX(id) AS id FROM workflow_runs "
            "WHERE device_id IS NOT NULL GROUP BY device_id, status"):
        d = int(r["device_id"])
        latest[d] = max(latest.get(d, 0), int(r["id"]))
    cams = {int(r["device_id"]) for r in db.fetch_all(engine, "SELECT device_id FROM cameras")}
    run_ids = [rid for dev, rid in latest.items() if dev in cams]
    if not run_ids:
        return []

    keys = {f"r{i}": rid for i, rid in enumerate(run_ids)}
    ph = ", ".join(":" + k for k in keys)
    runs = db.fetch_all(
        engine,
        "SELECT r.id AS run_id, r.device_id, r.workflow_id, w.name AS workflow, "
        "       w.title AS workflow_title, r.status, r.shadow, r.trigger_reason, "
        "       r.message, r.started_at, r.finished_at, r.resume_at "
        "FROM workflow_runs r LEFT JOIN workflows w ON w.id = r.workflow_id "
        f"WHERE r.id IN ({ph})", keys)
    steps: dict[int, list[dict]] = {}
    for st in db.fetch_all(
            engine,
            "SELECT run_id, seq, node_kind, label, decision, detail "
            f"FROM workflow_run_steps WHERE run_id IN ({ph}) ORDER BY run_id, seq", keys):
        steps.setdefault(int(st["run_id"]), []).append(st)
    pending = {int(p["device_id"]): int(p["n"]) for p in db.fetch_all(
        engine,
        "SELECT device_id, COUNT(*) AS n FROM action_proposals "
        "WHERE status = 'pending' AND device_id IS NOT NULL GROUP BY device_id")}

    out = []
    for r in runs:
        trail = steps.get(int(r["run_id"]), [])
        decisive = ([s for s in trail if s["node_kind"] in ("action", "alert")]
                    or [s for s in trail if s["node_kind"] not in ("trigger", "stop")])
        last = decisive[-1] if decisive else None
        r["result"] = last["label"] if last else None
        r["result_decision"] = last["decision"] if last else None
        r["result_detail"] = last["detail"] if last else None
        r["pending_proposals"] = pending.get(int(r["device_id"]), 0)
        out.append(r)
    return out


@router.get("/cameras/{device_id}")
def camera_detail(
    device_id: int,
    engine: Engine = Depends(get_engine),
    _user=Depends(require_role(Role.viewer)),
) -> dict:
    # Columns the detail page needs and the list does not: `hardware_id` to find
    # the other cameras on the same physical device, `http_port` because six
    # cameras here sit on a non-default port, and serial/vendor (migration 025).
    # Selecting them only here keeps the 2,651-row list query narrow.
    # `firmware` moved into _CAMERA_COLS — the camera-ops list needs it to tell
    # an already-updated camera from one that still needs the image.
    row = db.fetch_one(
        engine,
        f"SELECT {_CAMERA_COLS}, c.hardware_id, c.http_port, c.bitrate_mode, "
        f"c.serial, c.vendor "
        f"{_CAMERA_FROM} WHERE c.device_id = :d", {"d": device_id})
    if row is None:
        raise HTTPException(status_code=404, detail="camera not found")
    out = dict(row)
    _attach_view_counts(engine, [out])
    # Spec 31 §6: is this camera's recorder overflowing on it, or when it last did.
    out["feed_overflow"] = db.fetch_one(
        engine, "SELECT in_overflow, state_at, updated_at FROM camera_feed_overflow "
                "WHERE device_id = :d", {"d": device_id})

    # Every state dimension this camera carries, so the page can show which
    # probe said what rather than one collapsed verdict.
    out["state"] = {r["dimension"]: {"value": r["value"], "severity": r["severity"],
                                     "source": r["source"], "updated_at": r["updated_at"]}
                    for r in db.fetch_all(
                        engine,
                        "SELECT dimension, value, severity, source, updated_at "
                        "FROM device_state WHERE device_id = :d", {"d": device_id})}

    # Milestone does expose a camera MAC — in hardwareDriverSettings, one
    # resource below /hardware (migration 025). It is the better key: on the
    # first 155 cameras backfilled, 152 were found in the FDB against 124 whose
    # IP PacketFence had seen. PacketFence stays as the fallback for cameras the
    # backfill has not reached, and as the independent second opinion on which
    # port is the access port.
    #
    # Either way the MAC goes through the same access-port logic the AP page
    # uses — trunk-avoidance included, because a camera's MAC appears on every
    # uplink in its path just as an AP's does.
    out["pf"] = None
    out["switch_port"] = None
    if out.get("ip"):
        out["pf"] = db.fetch_one(
            engine,
            "SELECT mac, computername, owner, role, reg_status, vlan, last_switch, "
            "       last_port, conn_method, online, last_seen, updated_at "
            "FROM pf_nodes WHERE ip = :ip ORDER BY updated_at DESC LIMIT 1",
            {"ip": out["ip"]})
    mac = out.get("mac") or (out["pf"] or {}).get("mac")
    if mac:
        out["switch_port"] = uplink_for_mac(engine, mac, out["pf"])

    # Other cameras on the same physical device. 61 hardware records here carry
    # more than one (up to eleven on an AXIS M3007), and they share a network
    # interface — so a fault on one is a fault on all of them, which is only
    # obvious if the page says they exist.
    # Which Milestone group(s) this camera is filed under — the tree the
    # Cameras page navigates by, and worth stating on the detail page because a
    # camera can be in two (25 are here) and because its group is how the
    # surveillance team refers to it.
    out["groups"] = [dict(r) for r in db.fetch_all(
        engine,
        "SELECT g.id, g.name, s.display_name AS site_display_name "
        "FROM camera_group_members m JOIN camera_groups g ON g.id = m.group_id "
        "LEFT JOIN sites s ON s.name = g.name "
        "WHERE m.device_id = :d ORDER BY g.name", {"d": device_id})]

    # This camera's own transition history. `state_events` is NetMon's real
    # history (CLAUDE.md §6) and it is per-device, which is what lets the detail
    # page show a 24h reachability strip and a recent-events list where ZCD's
    # equivalents render empty sparklines — per-camera *series* would need
    # 2,662 series in a ring buffer deliberately kept low-cardinality (D3), so
    # transitions are the honest unit here.
    out["events"] = [dict(r) for r in db.fetch_all(
        engine,
        "SELECT dimension, old_value, new_value, severity, source, occurred_at "
        "FROM state_events WHERE device_id = :d "
        "ORDER BY occurred_at DESC LIMIT 60", {"d": device_id})]

    out["siblings"] = []
    if out.get("hardware_id"):
        out["siblings"] = [dict(r) for r in db.fetch_all(
            engine,
            "SELECT c.device_id, d.name, st.value AS recording_state "
            "FROM cameras c JOIN devices d ON d.id = c.device_id "
            "LEFT JOIN device_state st ON st.device_id = c.device_id "
            "  AND st.dimension = 'recording' "
            "WHERE c.hardware_id = :hw AND c.device_id != :d ORDER BY d.name",
            {"hw": out["hardware_id"], "d": device_id})]
    return out


@router.get("/cameras/{device_id}/snapshot")
async def camera_snapshot(
    device_id: int,
    request: Request,
    size: str = "M",
    engine: Engine = Depends(get_engine),
    cfg: Config = Depends(get_config),
    _user=Depends(require_role(Role.viewer)),
) -> Response:
    """A still from one camera, proxied (spec 11 D7 / spec 20 S4).

    Browsers strip embedded credentials from `<img>` subrequests, so the page
    cannot fetch this itself; proxying it server-side is also what keeps the
    camera login off the browser.

    **SSRF posture.** The caller passes a NetMon `device_id` and nothing else —
    never a URL, host or address. The target is rebuilt from the `cameras` row,
    so the proxy can only ever reach an address Milestone registered for a
    camera, and only for a device whose `device_type` is `camera`. `size` is
    whitelisted (`netmon.snapshot.normalise_size`).

    **What it tries.** Up to two schemes (https, then http) and up to two
    passwords for the one configured account, because neither the stored scheme
    nor a single password holds across 2,651 cameras. The order is a preference,
    not a sweep: a transport failure moves to the other scheme, a 401 moves to
    the other password, any other answer is the answer, and whatever worked is
    remembered per camera so a refreshing wall pays the discovery once.

    Every failure answers with a reason in `X-NetMon-Reason` so the tile can say
    why it is empty instead of showing a broken image: a blank frame that might
    mean "camera down" and might mean "proxy disabled" is the thing this whole
    page is built to avoid.
    """
    conf = cfg.camera_snapshot
    if not conf.enabled:
        return _snap_error(503, "camera snapshot proxy is disabled "
                                "([camera_snapshot] enabled = false)")
    if not conf.user:
        return _snap_error(503, "no camera account configured")

    row = db.fetch_one(
        engine,
        "SELECT c.ip, c.http_port, c.https_enabled, c.https_port, c.vendor, c.channel "
        "FROM cameras c JOIN devices d ON d.id = c.device_id "
        "WHERE c.device_id = :d AND d.device_type = 'camera' AND d.enabled = 1",
        {"d": device_id})
    if row is None:
        # Also the answer for a device_id that is a switch: the join, not a
        # separate check, is what makes that impossible to forget.
        return _snap_error(404, "no such camera")

    try:
        targets = build_candidates(dict(row), size=size,
                                   channel_param=conf.channel_param)
    except SnapshotUnavailable as exc:
        return _snap_error(exc.status, exc.reason)
    targets = _ordered_schemes(targets, device_id)

    creds = _credentials(conf, device_id)
    if not creds:
        return _snap_error(503, "no camera password configured")

    resp = None
    failure: Exception | None = None
    timeout = httpx.Timeout(conf.timeout_s, connect=conf.connect_timeout_s)
    async with _semaphore(conf.max_concurrent):
        # Every candidate for a camera shares `verify`: the certificates on this
        # network are self-signed, and the field exists so that is a decision
        # rather than an omission.
        async with httpx.AsyncClient(timeout=timeout, verify=targets[0].verify,
                                     follow_redirects=False) as client:
            for target in targets:
                for which, password in creds:
                    # Basic first, then Digest: Bosch and Axis both answer 401
                    # with a challenge, and httpx picks the scheme from it.
                    try:
                        resp = await client.get(
                            target.url,
                            auth=httpx.DigestAuth(conf.user, password),
                            headers={"Accept": "image/jpeg,image/*"})
                    except httpx.HTTPError as exc:
                        # A transport failure is about the scheme and port, not
                        # the password, so stop cycling credentials against a
                        # socket that is not there and try the other scheme.
                        failure, resp = exc, None
                        break
                    # Any HTTP answer — 401 included — proves this scheme is the
                    # one the camera speaks. Worth remembering even when the
                    # password was wrong.
                    _remember_scheme(device_id, target.scheme)
                    if resp.status_code != 401:
                        _remember_credential(device_id, which)
                        break
                if resp is not None:
                    # A camera answered. The other scheme would answer the same
                    # way at best, so this is the answer.
                    break

    if resp is None:
        # The class is the diagnosis: ConnectTimeout means the camera is not
        # answering, ConnectError means the address is wrong or the port closed.
        # Both are useful on the tile; neither is "camera down". Naming the
        # schemes matters now that both were tried — otherwise the reader cannot
        # tell a wrong scheme from an unreachable camera.
        _forget_scheme(device_id)
        schemes = " and ".join(t.scheme for t in targets)
        return _snap_error(504, f"{type(failure).__name__} fetching the still "
                                f"over {schemes}")

    if resp.status_code == 401:
        _forget_credential(device_id)
        tried = "both configured passwords" if len(creds) > 1 else "the configured account"
        return _snap_error(502, f"camera rejected {tried}")
    if resp.status_code >= 400:
        return _snap_error(502, f"camera answered HTTP {resp.status_code}")
    ctype = resp.headers.get("content-type", "")
    if not ctype.lower().startswith("image/"):
        # A login page returned with 200 is the usual cause, and rendering it as
        # an image would show a broken tile with no explanation.
        return _snap_error(502, f"camera returned {ctype or 'no content type'}, not an image")

    return Response(content=resp.content, media_type=ctype,
                    headers={"Cache-Control": f"private, max-age={conf.cache_s}"})


# What last worked for a camera, by device_id: which scheme answered and which
# password it accepted. Both exist because the proxy now tries more than one of
# each — the estate is not on one password (a rotation reaches the cameras that
# were up for it) and not on one scheme (2,651 cameras, 64% claiming TLS, and
# the claim is not reliable). Remembering the winner is what keeps trying both
# from multiplying the request count: a camera wall asks for up to 48 stills at
# once and refreshes, and rediscovering the same dead socket or the same 401
# every time would mean two connections per tile forever.
#
# Process-local and purely an optimisation: an empty map costs one extra
# attempt per camera, a wrong entry self-corrects on the next fetch, and
# neither is ever persisted.
_snap_scheme: dict[int, str] = {}
_snap_cred: dict[int, str] = {}


def _ordered_schemes(targets: list, device_id: int) -> list:
    """The candidates, with the scheme this camera last answered on first."""
    last = _snap_scheme.get(device_id)
    if last:
        targets = sorted(targets, key=lambda t: t.scheme != last)
    return targets


def _credentials(conf, device_id: int) -> list[tuple[str, str]]:
    """The passwords to try for this camera, best guess first.

    Empty passwords are dropped rather than sent: a blank credential produces
    the same 401 as a wrong one while looking, in the reason header, like a
    rejected account.
    """
    by_name = {"primary": conf.password, "backup": conf.password_backup}
    order = ["primary", "backup"]
    last = _snap_cred.get(device_id)
    if last in order:
        order.sort(key=lambda name: name != last)
    return [(name, by_name[name]) for name in order if by_name[name]]


def _remember_scheme(device_id: int, scheme: str) -> None:
    _snap_scheme[device_id] = scheme


def _forget_scheme(device_id: int) -> None:
    _snap_scheme.pop(device_id, None)


def _remember_credential(device_id: int, which: str) -> None:
    _snap_cred[device_id] = which


def _forget_credential(device_id: int) -> None:
    _snap_cred.pop(device_id, None)


def _snap_error(status: int, reason: str) -> Response:
    """An empty body plus a reason header.

    Deliberately not JSON: this endpoint sits behind an `<img>`, so the browser
    discards the body either way. The header is what the page reads to explain
    the empty frame.

    HTTP headers are latin-1, and these reasons are prose written for an
    operator — the em dashes and arrows in them raised UnicodeEncodeError
    inside Starlette, turning an explanatory 501 into a 500 with no
    explanation. Sanitising here rather than flattening the messages keeps the
    prose readable everywhere else it is used.
    """
    safe = (reason.replace("—", "-").replace("–", "-")
                  .replace("’", "'").replace("“", '"').replace("”", '"')
                  .encode("ascii", "replace").decode("ascii"))
    return Response(status_code=status, content=b"",
                    headers={"X-NetMon-Reason": safe, "Cache-Control": "no-store"})


@router.get("/servers")
def servers(engine: Engine = Depends(get_engine), _user=Depends(require_role(Role.viewer))) -> list[dict]:
    rows = _server_rows(engine)
    mgmt = _environment(engine).get("version")
    for r in rows:
        r["version_behind"] = version_behind(r.get("version"), mgmt)
    return rows


def _major_minor(version: str | None) -> tuple[str, str] | None:
    parts = str(version or "").strip().split(".")
    return (parts[0], parts[1]) if len(parts) >= 2 and parts[0] and parts[1] else None


def version_behind(recorder: str | None, management: str | None) -> bool:
    """A recorder is behind when its XProtect major.minor differs from the
    management server's (spec 28 §2). Only major.minor: `/sites` says
    "26.2.0.1" where a recorder says "26.2.20486.1" for the same release, so a
    full comparison would flag the whole estate. Unknown on either side is
    never drift."""
    a, b = _major_minor(recorder), _major_minor(management)
    return bool(a and b and a != b)


def _server_rows(engine: Engine) -> list[dict]:
    # Channel counts come from the cameras table, not from the Config API:
    # `cameraCount`/`recordingCameraCount` are NULL for all 22 recorders on this
    # deployment, and the camera→recorder link is already stored, so counting is
    # both cheaper and true. COALESCE keeps whatever a future XProtect reports.
    return [dict(r) for r in db.fetch_all(
        engine,
        "SELECT rs.device_id, d.name, d.site, rs.hostname, rs.role, rs.version, "
        "COALESCE(rs.chans_total, cnt.total) AS chans_total, "
        "COALESCE(rs.chans_recording, cnt.recording) AS chans_recording, "
        "rs.storage_used_gb, rs.storage_total_gb, rs.retention_days, rs.updated_at, "
        # The four Events/State verdicts (migration 027). Descriptive: only
        # comm_state feeds device_state, and `states_at` lets the UI age the set
        # rather than implying every verdict is current — half the estate reads
        # "Service Available Critical" with a timestamp months old.
        "rs.comm_state, rs.cpu_state, rs.retention_state, rs.service_state, rs.states_at, "
        "st.value AS status, "
        # iDRAC hardware (spec 27). hw_state carries `blind`; the row's own
        # updated_at ages the facts. No iDRAC configured → all NULL → "—".
        "hws.value AS hw_state, hws.updated_at AS hw_state_at, hw.drives_total AS hw_drives_total, "
        "hw.drives_bad AS hw_drives_bad, hw.drives_predicted AS hw_drives_predicted, "
        "hw.updated_at AS hw_updated_at, "
        "COALESCE(cnt.cameras_recorder_fault, 0) AS cameras_recorder_fault, "
        "COALESCE(cnt.cameras_overflowing, 0) AS cameras_overflowing, "
        "COALESCE(cnt.cameras_overflowed_24h, 0) AS cameras_overflowed_24h "
        "FROM recording_servers rs JOIN devices d ON d.id = rs.device_id "
        "LEFT JOIN device_state st ON st.device_id = rs.device_id AND st.dimension = 'source_status' "
        "LEFT JOIN device_state hws ON hws.device_id = rs.device_id AND hws.dimension = 'hardware' "
        "LEFT JOIN server_hardware hw ON hw.device_id = rs.device_id "
        "LEFT JOIN (SELECT c.recording_server_device_id AS rsid, COUNT(*) AS total, "
        "                  SUM(CASE WHEN stx.value = 'up' THEN 1 ELSE 0 END) AS recording, "
        # Spec 31: cameras whose device talks but this recorder failed them.
        "                  SUM(CASE WHEN srx.value = 'recorder_fault' THEN 1 ELSE 0 END) "
        "                      AS cameras_recorder_fault, "
        # Spec 31 §6: overflowing now, and any overflow begun or ended in 24 h.
        "                  SUM(CASE WHEN fo.in_overflow = 1 THEN 1 ELSE 0 END) AS cameras_overflowing, "
        "                  SUM(CASE WHEN fo.in_overflow = 1 OR fo.state_at >= :since "
        "                      THEN 1 ELSE 0 END) AS cameras_overflowed_24h "
        "           FROM cameras c "
        "           LEFT JOIN device_state stx ON stx.device_id = c.device_id "
        "                AND stx.dimension = 'recording' "
        "           LEFT JOIN device_state srx ON srx.device_id = c.device_id "
        "                AND srx.dimension = 'source_status' "
        "           LEFT JOIN camera_feed_overflow fo ON fo.device_id = c.device_id "
        "           WHERE c.recording_server_device_id IS NOT NULL "
        "           GROUP BY c.recording_server_device_id) cnt "
        "  ON cnt.rsid = rs.device_id "
        "ORDER BY d.site, d.name",
        {"since": datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=24)})]


def _recorders_overflowing(engine: Engine) -> int:
    """Recorders currently overflowing on at least one camera (spec 31 §6)."""
    row = db.fetch_one(
        engine,
        "SELECT COUNT(DISTINCT c.recording_server_device_id) AS n FROM cameras c "
        "JOIN devices d ON d.id = c.device_id AND d.enabled = 1 "
        "JOIN camera_feed_overflow fo ON fo.device_id = c.device_id "
        "WHERE fo.in_overflow = 1 AND c.recording_server_device_id IS NOT NULL")
    return int((row or {}).get("n") or 0)


def _recorders_with_fault(engine: Engine) -> int:
    """Recorders with at least one camera in `recorder_fault` (spec 31)."""
    row = db.fetch_one(
        engine,
        "SELECT COUNT(DISTINCT c.recording_server_device_id) AS n FROM cameras c "
        "JOIN devices d ON d.id = c.device_id AND d.enabled = 1 "
        "JOIN device_state s ON s.device_id = c.device_id AND s.dimension = 'source_status' "
        "WHERE s.value = 'recorder_fault' AND c.recording_server_device_id IS NOT NULL")
    return int((row or {}).get("n") or 0)


@router.get("/milestone-alarms")
def milestone_alarms(engine: Engine = Depends(get_engine),
                     _user=Depends(require_role(Role.viewer))) -> dict:
    """Open alarms from Milestone's Alarm Manager (spec 28), most urgent first.

    Read-only: NetMon never acknowledges, assigns or closes a Milestone alarm —
    that stays in the Smart Client, next to the video. ``read_at`` is when the
    collector last read the list successfully; rows carry their own
    ``updated_at`` so a stalled read shows its age rather than passing as
    current (§4.5)."""
    rows = [dict(r) for r in db.fetch_all(
        engine,
        "SELECT a.id, a.local_id, a.name, a.message, a.source_name, a.camera_id, "
        "a.device_id, d.name AS camera_name, d.site, a.state_level, a.state_name, "
        "a.priority_level, a.priority_name, a.category_name, a.assigned_to, "
        "a.alarm_time, a.last_updated, a.updated_at "
        "FROM milestone_alarms a LEFT JOIN devices d ON d.id = a.device_id "
        "ORDER BY COALESCE(a.priority_level, 99), a.alarm_time DESC")]
    snap = read_snapshot(engine, "milestone.overview") or {}
    p = snap.get("payload") or {}
    return {
        "rows": rows,
        "read_at": p.get("alarms_at"),
        "truncated": bool(p.get("alarms_truncated")),
        "degraded": "alarms" in (p.get("degraded") or []),
    }


@router.get("/storage")
def storage(engine: Engine = Depends(get_engine), _user=Depends(require_role(Role.viewer))) -> list[dict]:
    """Per-server storage volumes (the subset the Config API exposes)."""
    return [dict(r) for r in db.fetch_all(
        engine,
        "SELECT d.name, rs.hostname, rs.storage_used_gb, rs.storage_total_gb, "
        "rs.retention_days, rs.updated_at FROM recording_servers rs "
        "JOIN devices d ON d.id = rs.device_id "
        "WHERE rs.storage_total_gb IS NOT NULL ORDER BY d.name")]


@router.get("/hardware")
def hardware(engine: Engine = Depends(get_engine), _user=Depends(require_role(Role.viewer))) -> dict:
    """Recorder hardware from the iDRACs (spec 27): one row per matched recorder,
    plus the collector's last view of unmatched / failed iDRACs."""
    rows = []
    for r in db.fetch_all(
        engine,
        "SELECT hw.*, d.name, d.site, hws.value AS state, hws.updated_at AS state_at "
        "FROM server_hardware hw JOIN devices d ON d.id = hw.device_id "
        "LEFT JOIN device_state hws ON hws.device_id = hw.device_id AND hws.dimension = 'hardware' "
        "ORDER BY d.site, d.name"):
        row = dict(r)
        try:
            row["detail"] = json.loads(row.get("detail") or "{}")
        except (TypeError, ValueError):
            row["detail"] = {}
        rows.append(row)
    snap = read_snapshot(engine, "idrac.overview")
    return {"rows": rows,
            "overview": (snap or {}).get("payload"),
            "overview_ok": (snap or {}).get("ok"),
            "overview_at": (snap or {}).get("updated_at")}


_AGENT_VERDICTS = ("agree", "disagree", "only_netmon", "only_agent", "not_comparable")


@router.get("/agent-compare")
def agent_compare(verdict: str | None = None, limit: int = 500,
                  engine: Engine = Depends(get_engine),
                  _user=Depends(require_role(Role.viewer))) -> dict:
    """Side by side (spec 33): the Milestone collector's camera verdict next to
    the Milestone agent's, one row per camera, filtered by ``verdict``.

    ``summary`` is the last compare run's counts; ``health`` is the agent's own
    /v1/health as last read. Both carry their age (§4.5) — a stalled agent
    shows as old, never as agreement."""
    if verdict is not None and verdict not in _AGENT_VERDICTS:
        raise HTTPException(status_code=400, detail=f"verdict must be one of {_AGENT_VERDICTS}")
    limit = max(1, min(int(limit), 5000))
    where, params = "", {"lim": limit}
    if verdict:
        where, params["v"] = "WHERE c.verdict = :v", verdict
    rows = [dict(r) for r in db.fetch_all(
        engine,
        "SELECT c.camera_id, c.device_id, d.name AS camera_name, d.site, c.netmon_status, "
        "c.netmon_severity, c.ping, c.agent_state, a.es_state, a.address AS agent_address, "
        "a.recorder_id, c.verdict, c.reason, c.updated_at "
        "FROM milestone_agent_compare c "
        "LEFT JOIN devices d ON d.id = c.device_id "
        "LEFT JOIN agent_camera_state a ON a.camera_id = c.camera_id "
        f"{where} ORDER BY c.verdict, d.name LIMIT :lim", params)]
    summary = read_snapshot(engine, "milestone_agent.compare") or {}
    health = read_snapshot(engine, "milestone_agent.health") or {}
    cursor = db.fetch_one(engine, "SELECT epoch, last_seq, state_seq, resync_pending, gap_from, "
                                  "gap_to, gap_count, gap_at, updated_at "
                                  "FROM milestone_agent_cursor WHERE id = 1")
    shadow = read_snapshot(engine, "milestone_agent.shadow") or {}
    return {"rows": rows, "summary": summary.get("payload"),
            "shadow": shadow.get("payload"), "shadow_at": shadow.get("updated_at"),
            "summary_at": summary.get("updated_at"), "health": health.get("payload"),
            "health_ok": health.get("ok"), "health_at": health.get("updated_at"),
            "cursor": cursor}


@router.get("/retention")
def recorder_retention(recorder: str | None = None,
                       engine: Engine = Depends(get_engine),
                       _user=Depends(require_role(Role.viewer))) -> dict:
    """Recorder footage retention and storage headroom (spec 35).

    One row per recorder: target, days held, verdicts with reasons, live
    storages with their projection, and the cameras short on footage.
    ``recorder`` narrows to one recorder (id, device id or name). The payload's
    ``generated_at`` and ``updated_at`` show its age; ``ok`` false means the
    last evaluation failed and this is the previous one (§4.5)."""
    snap = read_snapshot(engine, "milestone_agent.retention")
    if not snap:
        return {"recorders": [], "summary": None, "policy": None, "generated_at": None,
                "updated_at": None, "ok": None}
    payload = snap.get("payload") or {}
    rows = payload.get("recorders") or []
    if recorder:
        key = recorder.strip().lower()
        rows = [r for r in rows if key in (str(r.get("recorder_id") or "").lower(),
                                           str(r.get("device_id") or ""),
                                           str(r.get("name") or "").lower())]
    return {"recorders": rows, "summary": payload.get("summary"),
            "policy": payload.get("policy"), "generated_at": payload.get("generated_at"),
            "updated_at": snap.get("updated_at"), "ok": snap.get("ok")}
