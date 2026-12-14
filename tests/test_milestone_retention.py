"""Spec 35: recorder footage retention + storage headroom from the Milestone agent."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from netmon import db
from netmon.collectors import milestone_retention as mr
from netmon.migrate import discover_migrations
from netmon.settings import REGISTRY
from tests.conftest import create_core_tables

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
P = mr.Policy()
REC = "cccccccc-0000-0000-0000-000000000001"
REC2 = "cccccccc-0000-0000-0000-000000000002"
TB = 10 ** 12


def ret(median, configured=61, **kw):
    return {"recorder": "rec1", "configured_days": configured, "held_median_days": median,
            "held_min_days": median - 1, "held_max_days": median + 1, **kw}


# ------------------------------------------------------------------ verdict ---

@pytest.mark.parametrize("median,configured,expected", [
    (30.0, 61, "ok"),
    (29.33, 30, "ok"),          # TMS: Milestone's deletion cycle, not a shortfall
    (29.0, 61, "ok"),           # exactly target - 1 clears
    (28.9, 61, "short"),
    (27.0, 61, "short"),        # exactly target - 3 is still only short
    (26.9, 61, "critical"),
    (13.5, 14, "ok"),           # configured lower than 30 → its own target
    (12.9, 14, "short"),
])
def test_retention_verdict_thresholds(median, configured, expected):
    value, reasons, target = mr.retention_verdict(P, ret(median, configured), NOW, NOW)
    assert value == expected
    assert target == min(30, configured)
    assert bool(reasons) == (expected != "ok")


def test_missing_or_stale_retention_is_unknown_never_ok():
    assert mr.retention_verdict(P, None, NOW, NOW)[0] == "unknown"
    assert mr.retention_verdict(P, ret(40), None, NOW)[0] == "unknown"
    old = NOW - timedelta(hours=37)
    value, reasons, _ = mr.retention_verdict(P, ret(40), old, NOW)
    assert value == "unknown" and "stale" in reasons[0]
    assert mr.retention_verdict(P, ret(40), NOW - timedelta(hours=35), NOW)[0] == "ok"
    assert mr.retention_verdict(P, {"configured_days": 30, "held_median_days": None},
                                NOW, NOW)[0] == "unknown"


def test_policy_reads_settings_and_ignores_junk():
    p = mr.Policy.from_settings({"retention_target_days": "21",
                                 "retention_projection_days": 40,
                                 "retention_disk_free_pct": "nope"})
    assert p.target_days == 21 and p.projection_days == 40 and p.disk_free_pct == 5
    assert mr.Policy.from_settings(None) == mr.Policy()


# ------------------------------------------------------------------ storage ---

def storage(**kw):
    base = {"storage_id": "s1", "name": "Local", "used_bytes": 20 * TB, "max_bytes": 90 * TB,
            "disk_free_bytes": 60 * TB, "used_pct_of_max": 22.0, "limited_by": "disk",
            "retain_days": 30, "status": json.dumps({"available": True})}
    base.update(kw)
    return base


def test_disk_as_the_limit_is_not_tight_on_its_own():
    # 18 of 22 recorders today: max size larger than the disk, plenty free.
    a = mr.storage_assessment(P, storage(), 30)
    assert a["reasons"] == [] and a["disk_free_pct"] == 75.0
    assert a["projected_days"] == 120.0          # 80 TB disk / (20 TB / 30 d)


def test_size_limit_percent_counts_only_when_the_size_limit_binds():
    hot = storage(limited_by="max_size", used_pct_of_max=96.0, max_bytes=21 * TB)
    assert any("size limit" in r for r in mr.storage_assessment(P, hot, 30)["reasons"])
    disk = storage(limited_by="disk", used_pct_of_max=96.0)
    assert not any("size limit" in r for r in mr.storage_assessment(P, disk, 30)["reasons"])


def test_low_disk_free_is_tight():
    a = mr.storage_assessment(P, storage(used_bytes=48 * TB, disk_free_bytes=2 * TB,
                                         max_bytes=None), 40)
    assert any("disk 4.0% free" in r for r in a["reasons"])


def test_projection_uses_the_smaller_capacity_and_days_held():
    # WMS-like: 28 TB cap, 21 TB used over 30 days → 0.7 TB/day → 40 days.
    a = mr.storage_assessment(P, storage(used_bytes=21 * TB, max_bytes=28 * TB,
                                         disk_free_bytes=8 * TB, limited_by="max_size",
                                         used_pct_of_max=75.0), 38)
    assert a["projected_days"] == 40.0 and a["reasons"] == []
    # Held fewer days than the storage's retain_days → that is the rate window.
    b = mr.storage_assessment(P, storage(used_bytes=21 * TB, max_bytes=28 * TB,
                                         disk_free_bytes=8 * TB, limited_by="max_size",
                                         used_pct_of_max=75.0), 20)
    assert b["projected_days"] == pytest.approx(26.7, abs=0.05)
    assert any("projected" in r for r in b["reasons"])


def test_unavailable_storage_is_tight():
    a = mr.storage_assessment(P, storage(status=json.dumps({"available": False})), 30)
    assert "storage reported unavailable" in a["reasons"]


# ------------------------------------------------------------------ cameras ---

def test_camera_reach_adds_back_the_time_since_it_last_recorded():
    assert mr.camera_reach_days({"oldest_start": "x", "retention_days": 27.0,
                                 "last_recorded_hours_ago": 48}) == 29.0
    assert mr.camera_reach_days({"oldest_start": "x", "retention_days": 27.0}) == 27.0
    assert mr.camera_reach_days({"oldest_start": "x", "retention_days": 5, "error": "x"}) is None
    assert mr.camera_reach_days({"retention_days": None}) is None     # no recordings
    assert mr.camera_reach_days(None) is None


# --------------------------------------------------------------- evaluate() ---

def _engine(tmp_path):
    e = db.make_engine(f"sqlite:///{tmp_path / 'ret.db'}")
    create_core_tables(e)
    old = NOW - timedelta(days=200)
    new = NOW - timedelta(days=3)
    with e.begin() as c:
        c.execute(text(
            "INSERT INTO devices (id, name, device_type, created_at) VALUES "
            "(9, 'rec1', 'recording_server', :old), (8, 'rec2', 'recording_server', :old), "
            "(1, 'cam-ok', 'camera', :old), (2, 'cam-short', 'camera', :old), "
            "(3, 'cam-motion', 'camera', :old), (4, 'cam-new', 'camera', :new), "
            "(5, 'cam-err', 'camera', :old)"), {"old": old, "new": new})
    return e


def _seed(e, *, median=29.4, used=20 * TB, free=60 * TB, measured=NOW):
    now = NOW
    with e.begin() as c:
        c.execute(text("DELETE FROM agent_recorder_state"))
        c.execute(text("DELETE FROM agent_storage_state"))
        c.execute(text("DELETE FROM agent_camera_state"))
        c.execute(text("DELETE FROM milestone_agent_records"))
        c.execute(text(
            "INSERT INTO agent_recorder_state (recorder_id, device_id, name, retention, "
            "updated_at) VALUES (:r, 9, 'rec1.example', :ret, :now), "
            "(:r2, 8, 'rec2.example', NULL, :now)"),
            {"r": REC, "r2": REC2, "now": now,
             "ret": json.dumps(ret(median, 30, recorder="rec1.example"))})
        c.execute(text(
            "INSERT INTO agent_storage_state (storage_id, recorder_id, name, tier, used_bytes, "
            "max_bytes, disk_free_bytes, retain_days, used_pct_of_max, limited_by, status, "
            "updated_at) VALUES "
            "('s-live', :r, 'Local', 'live', :u, :m, :f, 30, 20, 'disk', '{}', :now), "
            "('s-arch', :r, 'Archive', 'archive', :m, :m, NULL, 61, 100, 'max_size', '{}', :now)"),
            {"r": REC, "u": used, "m": 90 * TB, "f": free, "now": now})
        cams = [
            ("c1", 1, {"oldest_start": "x", "retention_days": 29.5, "last_recorded_hours_ago": 1}),
            ("c2", 2, {"oldest_start": "x", "retention_days": 20.0, "last_recorded_hours_ago": 1}),
            ("c3", 3, {"oldest_start": "x", "retention_days": 26.0, "last_recorded_hours_ago": 72}),
            ("c4", 4, {"oldest_start": "x", "retention_days": 3.0, "last_recorded_hours_ago": 1}),
            ("c5", 5, {"oldest_start": "x", "retention_days": 1.0, "error": "timeout"}),
        ]
        for cid, dev, r in cams:
            c.execute(text(
                "INSERT INTO agent_camera_state (camera_id, device_id, name, recorder_id, "
                "enabled, retention, updated_at) VALUES (:c, :d, :c, :r, 1, :ret, :now)"),
                {"c": cid, "d": dev, "r": REC, "ret": json.dumps(r), "now": now})
        c.execute(text(
            "INSERT INTO milestone_agent_records (epoch, seq, ts, kind, data, received_at) "
            "VALUES ('e', 1, :ts, 'recorder_retention', :d, :ts)"),
            {"ts": measured, "d": json.dumps({"recorder": "rec1.example"})})


def _state(e, dev, dim):
    r = db.fetch_one(e, "SELECT value, severity, source FROM device_state "
                        "WHERE device_id = :d AND dimension = :dim", {"d": dev, "dim": dim})
    return (r["value"], r["severity"]) if r else None


def test_evaluate_writes_states_and_lists_only_real_short_cameras(tmp_path):
    e = _engine(tmp_path)
    _seed(e)
    out = mr.evaluate(e, P, NOW)
    assert _state(e, 9, "retention") == ("ok", "ok")
    assert _state(e, 9, "storage_headroom") == ("ok", "ok")
    # rec2 reported nothing: unknown on both, never ok.
    assert _state(e, 8, "retention") == ("unknown", "unknown")
    assert _state(e, 8, "storage_headroom") == ("unknown", "unknown")
    rec1 = next(r for r in out["recorders"] if r["name"] == "rec1.example")
    # c2 is short; c3 reaches 29 d once its 3-day idle gap is added back;
    # c4 is too new; c5 measured with an error.
    assert [c["device_id"] for c in rec1["cameras_short_list"]] == [2]
    assert rec1["storages"][0]["name"] == "Local"            # live tier only
    assert out["summary"]["retention"] == {"ok": 1, "short": 0, "critical": 0, "unknown": 1}
    snap = db.fetch_one(e, "SELECT payload FROM snapshot_cache "
                           "WHERE `key` = 'milestone_agent.retention'")
    assert json.loads(snap["payload"])["summary"]["cameras_short"] == 1


def test_evaluate_short_critical_tight_and_stale(tmp_path):
    e = _engine(tmp_path)
    _seed(e, median=28.0)
    mr.evaluate(e, P, NOW)
    assert _state(e, 9, "retention") == ("short", "warn")
    _seed(e, median=26.0, used=48 * TB, free=2 * TB)
    mr.evaluate(e, P, NOW)
    assert _state(e, 9, "retention") == ("critical", "crit")
    assert _state(e, 9, "storage_headroom") == ("tight", "warn")
    _seed(e, median=31.0, measured=NOW - timedelta(days=2))
    mr.evaluate(e, P, NOW)
    assert _state(e, 9, "retention") == ("unknown", "unknown")
    transitions = [r["new_value"] for r in db.fetch_all(
        e, "SELECT new_value FROM state_events WHERE device_id = 9 "
           "AND dimension = 'retention' ORDER BY id")]
    assert transitions == ["short", "critical", "unknown"]


def test_rules_raise_and_clear_alerts_through_the_engine(tmp_path):
    import asyncio
    from netmon.config import EngineConfig
    from netmon.engine.engine import AlertEngine

    e = _engine(tmp_path)
    with e.begin() as c:
        for name, dim, val, sev, hold in [
                ("recorder_retention_short", "retention", "short", "warn", 0),
                ("recorder_retention_critical", "retention", "critical", "crit", 0),
                ("recorder_storage_tight", "storage_headroom", "tight", "warn", 1800)]:
            c.execute(text(
                "INSERT INTO alert_rules (name, dimension, device_types, `condition`, severity, "
                "min_duration_s, enabled) VALUES (:n, :d, 'recording_server', :c, :s, :h, 1)"),
                {"n": name, "d": dim, "c": json.dumps({"op": "eq", "value": val}),
                 "s": sev, "h": hold})
    eng = AlertEngine(e, EngineConfig())

    def open_rules():
        return {r["name"] for r in db.fetch_all(
            e, "SELECT r.name FROM alerts a JOIN alert_rules r ON r.id = a.rule_id "
               "WHERE a.closed_at IS NULL")}

    _seed(e, median=28.0)
    mr.evaluate(e, P, datetime.now(timezone.utc))
    asyncio.run(eng.run_once())
    assert open_rules() == {"recorder_retention_short"}
    _seed(e, median=29.5)
    mr.evaluate(e, P, datetime.now(timezone.utc))
    asyncio.run(eng.run_once())
    assert open_rules() == set()


# ------------------------------------------------------ migration / settings ---

def test_050_extends_all_three_enums_and_seeds_three_enabled_rules():
    sql = {m.version: m for m in discover_migrations()}["050"].path.read_text()
    for table in ("device_state", "alert_rules", "state_events"):
        assert f"ALTER TABLE {table}\n  MODIFY dimension" in sql
    assert sql.count("'hardware','retention',\n                        'storage_headroom') NOT NULL") == 3
    assert sql.count("'recording_server'") == 3
    assert "'warn', 0, 1)" in sql and "'crit', 0, 1)" in sql and "'warn', 1800, 1)" in sql
    assert "rollback:" in sql


def test_settings_registry_has_the_thresholds():
    keys = {d.key: d for d in REGISTRY}
    for k, v in {"target_days": 30, "warn_allowance_days": 1, "crit_allowance_days": 3,
                 "camera_allowance_days": 2, "max_used_pct": 95, "disk_free_pct": 5,
                 "projection_days": 33}.items():
        assert keys[f"milestone_agent.retention_{k}"].default == v


def test_retention_endpoint(tmp_path):
    from netmon.api.surveillance import recorder_retention

    e = _engine(tmp_path)
    assert recorder_retention(engine=e, _user=None)["recorders"] == []
    _seed(e)
    mr.evaluate(e, P, NOW)
    out = recorder_retention(engine=e, _user=None)
    assert {r["name"] for r in out["recorders"]} == {"rec1.example", "rec2.example"}
    one = recorder_retention(recorder="9", engine=e, _user=None)
    assert [r["name"] for r in one["recorders"]] == ["rec1.example"]
    assert out["policy"]["target_days"] == 30 and out["ok"]
