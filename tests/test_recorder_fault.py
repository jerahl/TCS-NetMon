"""Spec 31 — a camera error its device has outlived is a recorder fault."""

import asyncio
import json

from sqlalchemy import text

from netmon import db
from netmon.api.surveillance import servers, summary
from netmon.collectors.ess_live import EssLive
from netmon.api.surveillance import camera_detail
from netmon.collectors.milestone import (ESS_WANTED, RECORDER_FAULT, MilestoneCollector,
                                         camera_verdict, ess_hardware_wanted)
from netmon.migrate import discover_migrations
from netmon.reachability import RECORDER_FAULT as TIER, classify
from tests.conftest import create_core_tables
from tests.test_milestone import FakeMs, _engine

ERR_T = "2026-12-08T20:46:18.246155Z"
HW_T = "2026-12-08T20:46:18.2617771Z"          # 16 ms later, as captured live


# ------------------------------------------------------------------- rule ---

def test_device_started_after_the_camera_error_is_a_recorder_fault():
    assert camera_verdict("CommunicationError", ERR_T,
                          "CommunicationStartedHardware", HW_T) == RECORDER_FAULT
    assert camera_verdict("CommunicationStopped", ERR_T,
                          "CommunicationStartedHw", HW_T) == RECORDER_FAULT


def test_a_camera_error_on_its_own_stays_down():
    assert camera_verdict("CommunicationError", ERR_T, None, None) == ("down", "crit")
    # Device started *before* the camera failed: the camera failure is newer.
    assert camera_verdict("CommunicationError", HW_T,
                          "CommunicationStartedHardware", ERR_T) == ("down", "crit")
    # Device itself in error: a real outage.
    assert camera_verdict("CommunicationError", ERR_T,
                          "CommunicationErrorHardware", HW_T) == ("down", "crit")
    # Unparseable time: keep the camera's own verdict.
    assert camera_verdict("CommunicationError", "garbage",
                          "CommunicationStartedHardware", HW_T) == ("down", "crit")


def test_started_and_non_comm_states_are_untouched():
    assert camera_verdict("CommunicationStarted", ERR_T,
                          "CommunicationErrorHardware", HW_T) == ("up", "ok")
    assert camera_verdict("MotionStart", ERR_T, None, None) is None


def test_both_hardware_families_are_subscribed():
    assert ess_hardware_wanted("CommunicationStartedHardware")
    assert ess_hardware_wanted("CommunicationErrorHw")
    assert not ess_hardware_wanted("MotionStart")


def test_recorder_fault_is_its_own_tier_whatever_ping_says():
    assert classify("recorder_fault", "up") == TIER
    assert classify("recorder_fault", "down") == TIER
    assert classify("down", "up") == "down_source_only"


# ---------------------------------------------------------- cycle snapshot ---

NAMES = {"t-cam-err": "CommunicationError", "t-cam-ok": "CommunicationStarted",
         "t-hw-ok": "CommunicationStartedHardware"}


def _seed_hw(e):
    with e.begin() as c:
        c.execute(text("INSERT INTO devices (name, site, device_type, enabled, milestone_hardware_id) "
                       "VALUES ('CAM-2','BHS','camera',1,'CAM2')"))
        for cam, hw in (("CAM1", "HW1"), ("CAM2", "HW2")):
            c.execute(text("INSERT INTO cameras (device_id, hardware_id) SELECT id, :hw FROM devices "
                           "WHERE milestone_hardware_id = :cam"), {"hw": hw, "cam": cam})


def _fake_ess(states):
    class FakeEss:
        def __init__(self, client, **kw):
            FakeEss.kw = kw
            self.initial_state = {"states": states}

        def connect(self):
            class Conn:
                async def __aenter__(s):
                    return s

                async def __aexit__(s, *a):
                    return False

                async def close(s):
                    return None
            return Conn()

        async def handshake(self, conn):
            return None
    return FakeEss


def test_cycle_marks_the_outlived_camera_and_leaves_the_real_one_down(tmp_path):
    e = _engine(tmp_path)
    _seed_hw(e)
    col = MilestoneCollector(e, FakeMs(), ess_enabled=True)

    async def names():
        return NAMES
    col._event_type_names = names
    states = [
        {"source": "cameras/CAM1", "type": "t-cam-err", "time": ERR_T},
        {"source": "hardware/HW1", "type": "t-hw-ok", "time": HW_T},
        {"source": "cameras/CAM2", "type": "t-cam-err", "time": HW_T},
        {"source": "hardware/HW2", "type": "t-hw-ok", "time": ERR_T},
    ]
    import netmon.collectors.milestone as mod
    original, mod.MilestoneEss = mod.MilestoneEss, _fake_ess(states)
    try:
        cams, _ = asyncio.run(col._ess_state())
        kw = mod.MilestoneEss.kw
    finally:
        mod.MilestoneEss = original
    assert cams == {"CAM1": RECORDER_FAULT, "CAM2": ("down", "crit")}
    assert "hardware" in kw["resource_types"]


# --------------------------------------------------------------- ess-live ---

LIVE_NAMES = {"t-cam-err": "CommunicationError", "t-cam-ok": "CommunicationStarted",
              "t-hw-ok": "CommunicationStartedHardware", "t-hw-err": "CommunicationErrorHardware"}


class FakeClient:
    base_url = "https://vms.example.invalid"
    verify_ssl = True

    async def bearer_token(self):
        return "T"

    async def event_types(self):
        return [{"id": k, "name": v} for k, v in LIVE_NAMES.items()]


def _live(tmp_path):
    url = f"sqlite:///{tmp_path / 'live.db'}"
    e = db.make_engine(url)
    create_core_tables(e)
    with e.begin() as c:
        c.execute(text("INSERT INTO devices (id, name, site, device_type, enabled, milestone_hardware_id) "
                       "VALUES (1, 'cam-41', 'WFS', 'camera', 1, 'Guid-Cam')"))
        c.execute(text("INSERT INTO cameras (device_id, hardware_id) VALUES (1, 'guid-hw')"))
    live = EssLive(e, FakeClient())
    live._names = dict(LIVE_NAMES)
    live._refresh_registry(force=True)
    return live, e


def _ev(src, t, when):
    return {"source": src, "type": t, "time": when}


def _status(e):
    return db.fetch_one(e, "SELECT value FROM device_state WHERE device_id = 1 "
                           "AND dimension = 'source_status'")["value"]


def test_live_device_recovery_after_the_camera_error_becomes_recorder_fault(tmp_path):
    live, e = _live(tmp_path)
    asyncio.run(live.handle_frame(json.dumps({"events": [_ev("cameras/Guid-Cam", "t-cam-err", ERR_T)]})))
    live._flush()
    assert _status(e) == "down"
    asyncio.run(live.handle_frame(json.dumps({"events": [_ev("hardware/guid-hw", "t-hw-ok", HW_T)]})))
    live._flush()
    assert _status(e) == "recorder_fault"
    # The camera recovering clears it.
    asyncio.run(live.handle_frame(json.dumps({"events": [
        _ev("cameras/Guid-Cam", "t-cam-ok", "2026-12-09T10:00:00Z")]})))
    live._flush()
    assert _status(e) == "up"


def test_live_snapshot_in_either_order(tmp_path):
    live, e = _live(tmp_path)
    for st in (_ev("hardware/guid-hw", "t-hw-ok", HW_T), _ev("cameras/Guid-Cam", "t-cam-err", ERR_T)):
        live._stage(st, live=False)
    live._flush()
    assert _status(e) == "recorder_fault"


def test_live_device_failure_keeps_the_camera_down(tmp_path):
    live, e = _live(tmp_path)
    live._stage(_ev("cameras/Guid-Cam", "t-cam-err", ERR_T), live=False)
    live._stage(_ev("hardware/guid-hw", "t-hw-err", HW_T), live=False)
    live._flush()
    assert _status(e) == "down"


# -------------------------------------------------------------------- api ---

def test_servers_and_summary_count_recorder_faults(tmp_path):
    e = _engine(tmp_path)
    fake = FakeMs()
    fake.servers = [{"id": "RS1", "running": True}]
    fake.cameras_data = [{"id": "CAM1", "recordingEnabled": True,
                          "relations": {"parent": {"type": "recordingServers", "id": "RS1"}}}]
    asyncio.run(MilestoneCollector(e, fake, ess_enabled=False).run_once())
    with e.begin() as c:
        c.execute(text("UPDATE cameras SET recording_server_device_id = "
                       "(SELECT id FROM devices WHERE milestone_hardware_id = 'RS1')"))
        c.execute(text("INSERT INTO device_state (device_id, dimension, value, severity, source, updated_at) "
                       "SELECT id, 'source_status', 'recorder_fault', 'warn', 'milestone-ess', CURRENT_TIMESTAMP "
                       "FROM devices WHERE milestone_hardware_id = 'CAM1'"))
    rows = servers(engine=e, _user=None)
    assert [r["cameras_recorder_fault"] for r in rows] == [1]
    assert summary(engine=e, _user=None)["servers_recorder_fault"] == 1


# ---------------------------------------------------------- §6 overflow ---

OV_NAMES = {"t-cam-ok": "CommunicationStarted", "t-ov-begin": "FeedOverflowBegin",
            "t-ov-stop": "FeedOverflowStopped"}


def test_cycle_subscription_asks_for_overflow_but_live_does_not():
    assert ESS_WANTED["cameras"]("FeedOverflowBegin")
    assert ESS_WANTED["cameras"]("CommunicationError")
    from netmon.collectors.ess_live import ess_camera_wanted
    assert not ess_camera_wanted("FeedOverflowBegin")


def _overflow_cycle(e, states):
    fake = FakeMs()
    fake.servers = [{"id": "RS1", "running": True}]
    fake.cameras_data = [{"id": "CAM1", "recordingEnabled": True},
                         {"id": "CAM2", "recordingEnabled": True}]
    col = MilestoneCollector(e, fake, ess_enabled=True)

    async def names():
        return OV_NAMES
    col._event_type_names = names
    import netmon.collectors.milestone as mod
    original, mod.MilestoneEss = mod.MilestoneEss, _fake_ess(states)
    try:
        asyncio.run(col.run_once())
    finally:
        mod.MilestoneEss = original
    return col


def test_overflow_states_are_stored_per_camera(tmp_path):
    e = _engine(tmp_path)
    _seed_hw(e)
    _overflow_cycle(e, [
        {"source": "cameras/CAM1", "type": "t-cam-ok", "time": ERR_T},
        {"source": "cameras/CAM1", "type": "t-ov-begin", "time": "2026-12-09T21:00:00Z"},
        {"source": "cameras/CAM2", "type": "t-ov-stop", "time": "2026-12-09T20:00:00Z"},
    ])
    rows = {r["h"]: r for r in db.fetch_all(
        e, "SELECT d.milestone_hardware_id h, f.in_overflow, f.state_at FROM camera_feed_overflow f "
           "JOIN devices d ON d.id = f.device_id")}
    assert rows["CAM1"]["in_overflow"] == 1 and rows["CAM2"]["in_overflow"] == 0
    assert str(rows["CAM1"]["state_at"]).startswith("2026-12-09 21:00")
    cam = db.fetch_one(e, "SELECT id FROM devices WHERE milestone_hardware_id='CAM1'")["id"]
    assert camera_detail(cam, engine=e, _user=None)["feed_overflow"]["in_overflow"] == 1


def test_a_failed_snapshot_leaves_the_overflow_rows(tmp_path):
    e = _engine(tmp_path)
    _seed_hw(e)
    col = _overflow_cycle(e, [{"source": "cameras/CAM1", "type": "t-ov-begin",
                               "time": "2026-12-09T21:00:00Z"}])

    async def no_ess():
        return None
    col._ess_state = no_ess
    col._ess_overflow = None
    asyncio.run(col.run_once())
    assert db.fetch_one(e, "SELECT COUNT(*) n FROM camera_feed_overflow")["n"] == 1


def test_servers_count_overflowing_and_recent(tmp_path):
    from datetime import datetime, timedelta
    e = _engine(tmp_path)
    fake = FakeMs()
    fake.servers = [{"id": "RS1", "running": True}]
    fake.cameras_data = [{"id": "CAM1", "recordingEnabled": True}]
    asyncio.run(MilestoneCollector(e, fake, ess_enabled=False).run_once())
    now = datetime.utcnow()
    with e.begin() as c:
        c.execute(text("UPDATE cameras SET recording_server_device_id = "
                       "(SELECT id FROM devices WHERE milestone_hardware_id = 'RS1')"))
        c.execute(text("INSERT INTO devices (name, site, device_type, enabled, milestone_hardware_id) "
                       "VALUES ('CAM-x','BHS','camera',1,'CAMX'), ('CAM-y','BHS','camera',1,'CAMY')"))
        c.execute(text("INSERT INTO cameras (device_id, recording_server_device_id) SELECT d.id, "
                       "(SELECT id FROM devices WHERE milestone_hardware_id='RS1') FROM devices d "
                       "WHERE d.milestone_hardware_id IN ('CAMX','CAMY')"))
        for hw, flag, at in (("CAM1", 1, now), ("CAMX", 0, now - timedelta(hours=2)),
                             ("CAMY", 0, now - timedelta(days=3))):
            c.execute(text("INSERT INTO camera_feed_overflow (device_id, in_overflow, state_at, updated_at) "
                           "SELECT id, :f, :t, :t FROM devices WHERE milestone_hardware_id = :h"),
                      {"f": flag, "t": at, "h": hw})
    row = servers(engine=e, _user=None)[0]
    assert (row["cameras_overflowing"], row["cameras_overflowed_24h"]) == (1, 2)
    assert summary(engine=e, _user=None)["servers_overflowing"] == 1


def test_048_migration_has_a_rollback_note():
    sql = {m.version: m for m in discover_migrations()}["048"].path.read_text()
    assert "CREATE TABLE IF NOT EXISTS camera_feed_overflow" in sql
    assert "rollback:" in sql and "DROP TABLE IF EXISTS camera_feed_overflow" in sql
