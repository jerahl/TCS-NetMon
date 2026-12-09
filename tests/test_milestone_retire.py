"""Spec 30 — ESS snapshot health row, and retiring cameras Milestone dropped."""

import asyncio
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from netmon import db
from netmon.collectors.milestone import ESS_SNAPSHOT_HEALTH, MilestoneCollector
from netmon.migrate import discover_migrations
from netmon.snapshots import read_snapshot
from tests.test_milestone import FakeMs, _engine


def _fake(cams=("CAM1",)):
    f = FakeMs()
    f.servers = [{"id": "RS1", "hostName": "nvr-1.tcs", "running": True}]
    f.cameras_data = [{"id": c, "recordingEnabled": True} for c in cams]
    return f


def _health(e):
    return db.fetch_one(e, "SELECT * FROM collector_health WHERE name = :n",
                        {"n": ESS_SNAPSHOT_HEALTH})


def _dev(e, hw):
    return db.fetch_one(e, "SELECT d.*, s.value AS status FROM devices d LEFT JOIN device_state s "
                           "ON s.device_id = d.id AND s.dimension = 'source_status' "
                           "WHERE d.milestone_hardware_id = :h", {"h": hw})


def _add_cams(e, *hws):
    with e.begin() as c:
        for hw in hws:
            c.execute(text("INSERT INTO devices (name, site, device_type, enabled, "
                           "milestone_hardware_id) VALUES (:n, 'BHS', 'camera', 1, :h)"),
                      {"n": f"cam-{hw}", "h": hw})


# ------------------------------------------------------- §1 snapshot health ---

def test_failed_snapshot_is_its_own_failing_health_row(tmp_path):
    e = _engine(tmp_path)
    col = MilestoneCollector(e, _fake(), ess_enabled=True)

    async def timeout():
        col._ess_error = "TimeoutError"
        return None
    col._ess_state = timeout
    asyncio.run(col.run_once())
    asyncio.run(col.run_once())
    h = _health(e)
    assert h["consecutive_failures"] == 2 and h["last_error"] == "TimeoutError"
    ov = read_snapshot(e, "milestone.overview")["payload"]
    assert ov["ess_snapshots_1h"] == 2 and ov["ess_snapshot_failures_1h"] == 2
    assert "ess" in ov["degraded"]


def test_good_snapshot_clears_the_row_but_the_hour_remembers(tmp_path):
    e = _engine(tmp_path)
    col = MilestoneCollector(e, _fake(), ess_enabled=True)
    results = [None, ({"CAM1": ("up", "ok")}, {})]

    async def flaky():
        return results.pop(0)
    col._ess_state = flaky
    asyncio.run(col.run_once())
    asyncio.run(col.run_once())
    h = _health(e)
    assert h["consecutive_failures"] == 0 and h["last_success"] is not None
    assert h["records_written"] == 1
    ov = read_snapshot(e, "milestone.overview")["payload"]
    assert (ov["ess_snapshots_1h"], ov["ess_snapshot_failures_1h"]) == (2, 1)


def test_no_snapshot_row_when_ess_is_off(tmp_path):
    e = _engine(tmp_path)
    asyncio.run(MilestoneCollector(e, _fake(), ess_enabled=False).run_once())
    assert _health(e) is None


# ----------------------------------------------------------- §2 retirement ---

def _cycle(e, cams, after=86400.0, now=None):
    col = MilestoneCollector(e, _fake(cams), ess_enabled=False,
                             retire_missing_after_s=after)
    asyncio.run(col.run_once())
    return col


def test_missing_camera_is_marked_removed_not_blind(tmp_path):
    e = _engine(tmp_path)
    _add_cams(e, "GONE")
    _cycle(e, ("CAM1",))
    d = _dev(e, "GONE")
    assert d["status"] == "removed" and d["milestone_missing_since"] is not None
    assert d["enabled"] == 1 and d["retired_at"] is None
    assert _dev(e, "CAM1")["milestone_missing_since"] is None


def test_missing_longer_than_the_window_is_retired_with_a_reason(tmp_path):
    e = _engine(tmp_path)
    _add_cams(e, "GONE")
    long_ago = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=2)
    with e.begin() as c:
        c.execute(text("UPDATE devices SET milestone_missing_since = :t "
                       "WHERE milestone_hardware_id = 'GONE'"), {"t": long_ago})
    _cycle(e, ("CAM1",))
    d = _dev(e, "GONE")
    assert d["enabled"] == 0 and d["retired_at"] is not None
    assert "not in Milestone's camera list since" in d["retired_reason"]


def test_retirement_off_only_marks(tmp_path):
    e = _engine(tmp_path)
    _add_cams(e, "GONE")
    with e.begin() as c:
        c.execute(text("UPDATE devices SET milestone_missing_since = '2020-01-01 00:00:00' "
                       "WHERE milestone_hardware_id = 'GONE'"))
    _cycle(e, ("CAM1",), after=0)
    d = _dev(e, "GONE")
    assert d["enabled"] == 1 and d["status"] == "removed"


def test_a_retired_camera_that_returns_is_re_enabled(tmp_path):
    e = _engine(tmp_path)
    _add_cams(e, "BACK")
    with e.begin() as c:
        c.execute(text("UPDATE devices SET enabled = 0, retired_at = '2026-12-01 00:00:00', "
                       "retired_reason = 'x', milestone_missing_since = '2026-11-30 00:00:00' "
                       "WHERE milestone_hardware_id = 'BACK'"))
    _cycle(e, ("CAM1", "BACK"))
    d = _dev(e, "BACK")
    assert d["enabled"] == 1 and d["retired_at"] is None and d["retired_reason"] is None
    assert d["milestone_missing_since"] is None


def test_an_operator_disable_is_never_touched(tmp_path):
    e = _engine(tmp_path)
    _add_cams(e, "OFF")
    with e.begin() as c:
        c.execute(text("UPDATE devices SET enabled = 0 WHERE milestone_hardware_id = 'OFF'"))
    _cycle(e, ("CAM1", "OFF"))
    _cycle(e, ("CAM1",))
    d = _dev(e, "OFF")
    assert d["enabled"] == 0 and d["retired_at"] is None and d["milestone_missing_since"] is None


def test_a_suspiciously_short_list_marks_nothing(tmp_path):
    e = _engine(tmp_path)
    _add_cams(e, *[f"C{i}" for i in range(30)])
    _cycle(e, ("CAM1",))                       # 30 of 31 missing, over the 25 floor
    assert all(_dev(e, f"C{i}")["milestone_missing_since"] is None for i in range(30))
    ov = read_snapshot(e, "milestone.overview")["payload"]
    assert "retire_guard" in ov["degraded"]


def test_047_migration_has_a_rollback_note():
    sql = {m.version: m for m in discover_migrations()}["047"].path.read_text()
    assert "milestone_missing_since" in sql and "retired_at" in sql
    assert "rollback:" in sql and "DROP COLUMN" in sql
