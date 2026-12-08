"""Spec 28 — Milestone Alarm Manager alarms and recorder version drift."""

import asyncio
import json
from datetime import datetime

import httpx
import pytest
from sqlalchemy import text

from netmon import db
from netmon.api.surveillance import milestone_alarms, servers, summary, version_behind
from netmon.collectors.milestone import (MilestoneCollector, _alarm_time, alarm_overview,
                                         build_alarms)
from netmon.collectors.milestone_client import MilestoneClient, MilestoneError
from netmon.migrate import discover_migrations
from tests.test_milestone import FakeMs, _engine

NOW = datetime(2026, 12, 8, 17, 0, 0)

# Shape captured from the live 2026 R2 gateway on 2026-12-08 (ids sanitized).
GUN = {
    "id": "9020f7a9-0000-0000-0000-000000000001", "localId": 2957,
    "source": "userDefinedEvents/fb1c9b12-0000-0000-0000-000000000000",
    "sourceName": "Gun Detection - Left Side",
    "time": "2026-12-04T18:29:16.123Z", "lastUpdatedTime": "2026-12-04T18:29:16.21Z",
    "assignedTo": None, "name": "Gun Detection - Left Side", "message": "External Event",
    "category": None,
    "priority": {"id": "p1", "level": 1, "name": "High"},
    "state": {"id": "s1", "level": 1, "name": "New"},
    "legacyType": "System Alarm", "cameraId": "CAM1",
}


def _alarm(i, **over):
    a = dict(GUN, id=f"alarm-{i}", localId=i)
    a.update(over)
    return a


# ------------------------------------------------------------------ parse ---

def test_alarm_time_handles_milestone_fractions():
    assert _alarm_time("2026-12-04T18:29:16.123Z") == datetime(2026, 12, 4, 18, 29, 16, 123000)
    assert _alarm_time("2026-12-04T18:29:16.21Z") == datetime(2026, 12, 4, 18, 29, 16, 210000)
    assert _alarm_time("2026-12-04T18:29:16.1234567Z") == datetime(2026, 12, 4, 18, 29, 16, 123456)
    assert _alarm_time("2026-12-04T18:29:16Z") == datetime(2026, 12, 4, 18, 29, 16)
    assert _alarm_time(None) is None and _alarm_time("garbage") is None


def test_build_alarms_links_registered_cameras_only():
    reg = {"CAM1": {"id": 7}}
    rows = build_alarms([GUN, _alarm(2, cameraId="UNKNOWN"), _alarm(3, cameraId=None),
                         {"name": "no id"}], reg, NOW)
    assert [r["device_id"] for r in rows] == [7, None, None]   # the id-less row is dropped
    r = rows[0]
    assert (r["priority_level"], r["priority_name"], r["state_name"]) == (1, "High", "New")
    assert r["assigned_to"] is None and r["local_id"] == 2957
    assert r["alarm_time"] == datetime(2026, 12, 4, 18, 29, 16, 123000)
    assert rows[1]["camera_id"] == "UNKNOWN"     # kept for the operator, not guessed


def test_alarm_overview_counts():
    rows = build_alarms([GUN, _alarm(2, priority={"level": 2, "name": "Medium"},
                                     assignedTo={"displayName": "Desk"})], {}, NOW)
    ov = alarm_overview(rows, False, NOW)
    assert (ov["alarms_open"], ov["alarms_open_high"], ov["alarms_unassigned"]) == (2, 1, 1)
    assert ov["alarms_oldest_open"].startswith("2026-12-04T18:29:16")
    assert alarm_overview([], True, NOW)["alarms_oldest_open"] is None


# ----------------------------------------------------------------- client ---

def _client_with(pages):
    """A MilestoneClient whose HTTP goes to a MockTransport serving `pages`."""
    seen = []

    def handler(req):
        if req.url.path.endswith("/connect/token"):
            return httpx.Response(200, json={"access_token": "t"})
        seen.append(dict(req.url.params))
        page = int(req.url.params["page"])
        return httpx.Response(200, json={"array": pages[page] if page < len(pages) else []})

    c = MilestoneClient(host="gw.invalid", user="u", password="p")

    async def mk():
        return httpx.AsyncClient(base_url="https://gw.invalid",
                                 transport=httpx.MockTransport(handler))
    c._mkclient = mk
    return c, seen


def test_open_alarms_drops_closed_and_stops_on_a_short_page():
    closed = _alarm(9, state={"level": 11, "name": "Closed"})
    c, seen = _client_with([[GUN, closed, _alarm(2)]])
    alarms, truncated = asyncio.run(c.open_alarms(page_size=3))
    assert [a["id"] for a in alarms] == [GUN["id"], "alarm-2"]
    assert truncated is False
    # A full page means "maybe more": a second, empty page ends it.
    assert len(seen) == 2 and seen[0]["orderBy"] == "desc:'time'"


def test_open_alarms_reports_when_the_page_cap_runs_out():
    c, seen = _client_with([[_alarm(1), _alarm(2)], [_alarm(3), _alarm(4)], [_alarm(5)]])
    alarms, truncated = asyncio.run(c.open_alarms(page_size=2, max_pages=2))
    assert len(alarms) == 4 and truncated is True and len(seen) == 2


# -------------------------------------------------------------- collector ---

def _cycle(engine, fake, **kw):
    fake.servers = fake.servers or [{"id": "RS1", "running": True}]
    fake.cameras_data = fake.cameras_data or [{"id": "CAM1", "recordingEnabled": True}]
    asyncio.run(MilestoneCollector(engine, fake, ess_enabled=False, **kw).run_once())


def _overview(engine):
    row = db.fetch_one(engine, "SELECT payload FROM snapshot_cache WHERE `key`='milestone.overview'")
    return json.loads(row["payload"]) if isinstance(row["payload"], str) else row["payload"]


def test_cycle_stores_open_alarms_and_counts(tmp_path):
    e = _engine(tmp_path)
    fake = FakeMs()
    fake.alarms_data = [GUN, _alarm(2, cameraId=None)]
    _cycle(e, fake)
    rows = db.fetch_all(e, "SELECT id, device_id FROM milestone_alarms ORDER BY id")
    cam = db.fetch_one(e, "SELECT id FROM devices WHERE milestone_hardware_id = 'CAM1'")["id"]
    assert {r["id"]: r["device_id"] for r in rows} == {GUN["id"]: cam, "alarm-2": None}
    ov = _overview(e)
    assert ov["alarms_open"] == 2 and ov["alarms_open_high"] == 2 and ov["degraded"] == []


def test_failed_alarm_read_keeps_the_last_list_and_says_so(tmp_path):
    e = _engine(tmp_path)
    fake = FakeMs()
    fake.alarms_data = [GUN]
    coll = MilestoneCollector(e, fake, ess_enabled=False)
    fake.servers = [{"id": "RS1", "running": True}]
    fake.cameras_data = [{"id": "CAM1", "recordingEnabled": True}]
    asyncio.run(coll.run_once())
    fake.alarms_fail = MilestoneError("Milestone HTTP 503 on /api/rest/v1/alarms")
    asyncio.run(coll.run_once())
    assert db.fetch_one(e, "SELECT COUNT(*) AS n FROM milestone_alarms")["n"] == 1
    ov = _overview(e)
    assert "alarms" in ov["degraded"]
    assert ov["alarms_open"] == 1          # last good counts carried, not dropped


def test_an_empty_successful_read_clears_the_list(tmp_path):
    e = _engine(tmp_path)
    fake = FakeMs()
    fake.alarms_data = [GUN]
    coll = MilestoneCollector(e, fake, ess_enabled=False)
    fake.servers = [{"id": "RS1", "running": True}]
    fake.cameras_data = [{"id": "CAM1", "recordingEnabled": True}]
    asyncio.run(coll.run_once())
    fake.alarms_data = []
    asyncio.run(coll.run_once())
    assert db.fetch_one(e, "SELECT COUNT(*) AS n FROM milestone_alarms")["n"] == 0
    assert _overview(e)["alarms_open"] == 0


def test_alarms_can_be_disabled(tmp_path):
    e = _engine(tmp_path)
    fake = FakeMs()
    fake.alarms_fail = AssertionError("must not be called when disabled")
    _cycle(e, fake, alarms_enabled=False)
    assert "alarms_open" not in _overview(e)


# -------------------------------------------------------------------- api ---

def test_api_lists_alarms_most_urgent_first(tmp_path):
    e = _engine(tmp_path)
    fake = FakeMs()
    fake.alarms_data = [_alarm(1, priority={"level": 3, "name": "Low"}), GUN]
    _cycle(e, fake)
    out = milestone_alarms(engine=e, _user=None)
    assert [r["priority_name"] for r in out["rows"]] == ["High", "Low"]
    assert out["rows"][0]["camera_name"] == "CAM-Hall"
    assert out["read_at"] and out["degraded"] is False and out["truncated"] is False
    s = summary(engine=e, _user=None)
    assert (s["milestone_alarms_open"], s["milestone_alarms_high"]) == (2, 1)


def test_summary_alarm_counts_are_unknown_before_the_first_read(tmp_path):
    s = summary(engine=_engine(tmp_path), _user=None)
    assert s["milestone_alarms_open"] is None and s["milestone_alarms_high"] is None


# --------------------------------------------------------- version drift ---

@pytest.mark.parametrize("rec,mgmt,behind", [
    ("26.2.20486.1", "26.2.0.1", False),     # same release, different build format
    ("25.2.16119.1", "26.2.0.1", True),      # the recorder the upgrade missed
    ("26.1.1.1", "26.2.0.1", True),
    (None, "26.2.0.1", False),               # unknown is never drift
    ("26.2.20486.1", None, False),
    ("", "", False),
])
def test_version_behind_compares_major_minor_only(rec, mgmt, behind):
    assert version_behind(rec, mgmt) is behind


def test_servers_and_summary_flag_the_behind_recorder(tmp_path):
    e = _engine(tmp_path)
    fake = FakeMs()
    fake.site_data = {"displayName": "CO-MILESTONE", "version": "26.2.0.1"}
    fake.servers = [{"id": "RS1", "running": True, "version": "25.2.16119.1"}]
    _cycle(e, fake)
    rows = servers(engine=e, _user=None)
    assert [r["version_behind"] for r in rows] == [True]
    assert summary(engine=e, _user=None)["servers_version_behind"] == 1
    with e.begin() as c:
        c.execute(text("UPDATE recording_servers SET version = '26.2.20486.1'"))
    assert summary(engine=e, _user=None)["servers_version_behind"] == 0


# -------------------------------------------------------------- migration ---

def test_045_creates_the_table_with_a_rollback_note():
    sql = {m.version: m for m in discover_migrations()}["045"].path.read_text()
    assert "CREATE TABLE IF NOT EXISTS milestone_alarms" in sql
    assert "rollback:" in sql and "DROP TABLE IF EXISTS milestone_alarms" in sql
