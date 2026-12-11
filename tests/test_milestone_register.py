"""Spec 34 — registering cameras Milestone added after the last seed."""

import asyncio

from sqlalchemy import text

from netmon import db
from netmon.collectors.milestone import MilestoneCollector
from netmon.snapshots import read_snapshot
from tests.test_milestone import FakeMs, _engine


def _fake(cams, hw_rs=None):
    """Cameras parented to hardware, hardware parented to recorder RS1."""
    f = FakeMs()
    f.servers = [{"id": "RS1", "hostName": "nvr-1.tcs", "running": True}]
    f.cameras_data = [{"id": c, "name": name, "recordingEnabled": True,
                       "relations": {"parent": {"type": "hardware", "id": f"HW-{c}"}}}
                      for c, name in cams]
    f.hardware_data = [{"id": f"HW-{c}", "address": f"http://192.0.2.{i + 10}/",
                        "relations": {"parent": {"type": "recordingServers", "id": hw_rs or "RS1"}}}
                       for i, (c, _) in enumerate(cams)]
    return f


def _dev(e, guid):
    return db.fetch_one(e, "SELECT * FROM devices WHERE milestone_hardware_id = :g", {"g": guid})


def _seed_recorder_site(e, n=5, site="BHS"):
    """n sited cameras already on RS1, so the recorder's site is evidence."""
    rows = [(f"OLD{i}", f"old-{i}") for i in range(n)]
    with e.begin() as c:
        for g, name in rows:
            c.execute(text("INSERT INTO devices (name, site, device_type, enabled, "
                           "milestone_hardware_id) VALUES (:n, :s, 'camera', 1, :g)"),
                      {"n": name, "s": site, "g": g})
    return rows


def test_new_camera_is_registered_sited_addressed_and_stated(tmp_path):
    e = _engine(tmp_path)
    old = _seed_recorder_site(e)
    col = MilestoneCollector(e, _fake([("CAM1", "CAM-Hall"), *old, ("NEW1", "Gym East")]),
                             ess_enabled=False, register_new=True)
    asyncio.run(col.run_once())
    d = _dev(e, "NEW1")
    assert d is not None and d["device_type"] == "camera" and d["enabled"] == 1
    assert d["name"] == "Gym East" and d["site"] == "BHS"
    assert d["mgmt_ip"] == "192.0.2.16"                       # same-cycle address sync
    assert db.fetch_one(e, "SELECT 1 FROM cameras WHERE device_id = :i", {"i": d["id"]})
    assert db.fetch_one(e, "SELECT value FROM device_state WHERE device_id = :i "
                           "AND dimension = 'recording'", {"i": d["id"]})
    ov = read_snapshot(e, "milestone.overview")["payload"]
    assert ov["registration"] == {"pending": 1, "registered": 1, "capped": False}
    # Idempotent: a second cycle adds nothing.
    asyncio.run(col.run_once())
    assert db.fetch_one(e, "SELECT COUNT(*) AS n FROM devices WHERE "
                           "milestone_hardware_id = 'NEW1'")["n"] == 1


def test_off_by_default_in_the_constructor(tmp_path):
    e = _engine(tmp_path)
    asyncio.run(MilestoneCollector(e, _fake([("NEW1", "Gym")]), ess_enabled=False).run_once())
    assert _dev(e, "NEW1") is None


def test_retired_or_disabled_guids_are_never_recreated(tmp_path):
    e = _engine(tmp_path)
    with e.begin() as c:
        c.execute(text("INSERT INTO devices (name, site, device_type, enabled, "
                       "milestone_hardware_id, retired_at) VALUES "
                       "('gone', 'BHS', 'camera', 0, 'OLDCAM', '2026-12-01 00:00:00'), "
                       "('off', 'BHS', 'camera', 0, 'OFFCAM', NULL)"))
    col = MilestoneCollector(e, _fake([("oldcam", "gone"), ("OFFCAM", "off")]),
                             ess_enabled=False, register_new=True, retire_missing_after_s=0)
    asyncio.run(col.run_once())
    assert db.fetch_one(e, "SELECT COUNT(*) AS n FROM devices WHERE device_type = 'camera' "
                           "AND milestone_hardware_id IN ('OLDCAM', 'OFFCAM', 'oldcam')")["n"] == 2
    assert db.fetch_one(e, "SELECT enabled FROM devices WHERE name = 'off'")["enabled"] == 0


def test_name_collision_gets_the_guid_block(tmp_path):
    e = _engine(tmp_path)
    col = MilestoneCollector(e, _fake([("abcdef12-0000", "CAM-Hall")]),
                             ess_enabled=False, register_new=True)
    asyncio.run(col.run_once())
    assert _dev(e, "abcdef12-0000")["name"] == "CAM-Hall [abcdef12]"


def test_impure_or_thin_recorder_falls_back_and_never_guesses(tmp_path):
    e = _engine(tmp_path)
    # Only 2 sited cameras on RS1: too thin. RS1's own device site (BHS) is used.
    old = _seed_recorder_site(e, n=2, site="Elsewhere")
    col = MilestoneCollector(e, _fake([*old, ("NEW1", "Gym")]),
                             ess_enabled=False, register_new=True)
    asyncio.run(col.run_once())
    assert _dev(e, "NEW1")["site"] == "BHS"


def test_unknown_recorder_link_stays_unsited_until_known(tmp_path):
    e = _engine(tmp_path)
    f = _fake([("NEW1", "Gym")])
    f.hardware_data = []                                  # hardware endpoint empty
    col = MilestoneCollector(e, f, ess_enabled=False, register_new=True)
    asyncio.run(col.run_once())
    assert _dev(e, "NEW1")["site"] is None
    col.client = _fake([("NEW1", "Gym")])
    asyncio.run(col.run_once())
    assert _dev(e, "NEW1")["site"] == "BHS"               # recorder's own site


def test_register_max_caps_a_suspicious_batch(tmp_path):
    e = _engine(tmp_path)
    cams = [(f"N{i}", f"new-{i}") for i in range(5)]
    col = MilestoneCollector(e, _fake(cams), ess_enabled=False, register_new=True,
                             register_max=2)
    asyncio.run(col.run_once())
    assert db.fetch_one(e, "SELECT COUNT(*) AS n FROM devices WHERE name LIKE 'new-%'")["n"] == 2
    ov = read_snapshot(e, "milestone.overview")["payload"]
    assert ov["registration"]["capped"] is True and ov["registration"]["pending"] == 5


def test_new_recorder_is_registered_unassigned(tmp_path):
    e = _engine(tmp_path)
    f = _fake([])
    f.servers.append({"id": "RS9", "hostName": "nvr-9.tcs", "running": True})
    asyncio.run(MilestoneCollector(e, f, ess_enabled=False, register_new=True).run_once())
    d = _dev(e, "RS9")
    assert d["device_type"] == "recording_server" and d["site"] == "Unassigned"
    assert d["mgmt_ip"] == "nvr-9.tcs"


def test_from_config_defaults_on():
    from netmon.config import SourceToggle

    class Cfg:
        sources = {"milestone": SourceToggle(enabled=True, settings={"host": "h", "user": "u",
                                                                     "pass": "p"})}
    col = MilestoneCollector.from_config(None, Cfg)
    assert col.register_new is True and col.register_max == 200
