"""Spec 36: Milestone camera/recorder status from the agent — shadow and switch."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from netmon import db
from netmon.collectors import milestone_agent as ma
from netmon.collectors import milestone_agent_status as st
from netmon.collectors.milestone import MilestoneCollector, MilestoneError
from netmon.settings import REGISTRY
from tests.test_milestone import FakeMs, _engine as _ms_engine, _state as _ms_state
from tests.test_milestone_agent import (CAM_A, CAM_B, REC, FakeAgent, _core, _engine)


def _src(e, dev):
    return db.fetch_one(e, "SELECT value, severity, source, updated_at FROM device_state "
                           "WHERE device_id = :d AND dimension = 'source_status'", {"d": dev})


def _events(e, dev):
    return db.fetch_all(e, "SELECT old_value, new_value, source, occurred_at FROM state_events "
                           "WHERE device_id = :d AND dimension = 'source_status' ORDER BY id",
                        {"d": dev})


# ------------------------------------------------------------------ mapping ---

@pytest.mark.parametrize("state,expected", [
    ("ok", ("up", "ok")),
    ("recording_error", ("recorder_fault", "warn")),
    ("no_connection", ("down", "crit")),
    ("stopped", ("down", "crit")),
    ("error", ("down", "crit")),
    ("not_licensed", ("down", "crit")),
    ("not_reported", ("unknown", "unknown")),
    ("unknown", ("unknown", "unknown")),
    ("something_new", ("unknown", "unknown")),
    ("disabled", None),
    (None, None),
])
def test_camera_verdict(state, expected):
    assert st.camera_verdict(state) == expected


def test_recorder_verdict_and_source_parsing():
    assert st.recorder_verdict("Connected") == ("up", "ok")
    assert st.recorder_verdict("Disconnected") == ("down", "crit")
    assert st.recorder_verdict(None) is None and st.recorder_verdict("") is None
    assert st.state_source({"state_source": " Agent "}) == "agent"
    assert st.state_source({}) == "ess"
    assert st.state_source({"state_source": "both"}) == "ess"


# ------------------------------------------------------------------- shadow ---

def test_shadow_writes_no_status_and_logs_a_held_disagreement(tmp_path, caplog):
    e, agent = _engine(tmp_path), FakeAgent()
    core = _core(e, agent)                               # default: ess → shadow
    caplog.set_level(logging.INFO, "netmon.collectors.milestone_agent_status")
    asyncio.run(core.sync_state())
    assert _src(e, 1)["source"] == "milestone"           # untouched
    assert _src(e, 9) is None or _src(e, 9)["source"] != "milestone_agent"
    snap = json.loads(db.fetch_one(e, "SELECT payload FROM snapshot_cache "
                                      "WHERE `key` = 'milestone_agent.shadow'")["payload"])
    # cam-b: NetMon up, agent no_connection → down. Pending until it holds.
    assert snap["open"]["2"]["agent"] == "down" and snap["pending"] >= 1
    assert snap["disagree"] == 0 and "disagree device 2" not in caplog.text

    asyncio.run(core.sync_state())
    snap = json.loads(db.fetch_one(e, "SELECT payload FROM snapshot_cache "
                                      "WHERE `key` = 'milestone_agent.shadow'")["payload"])
    assert snap["open"]["2"]["seen"] == 2 and snap["pairs"]["up->down"] == 1
    assert "disagree device 2 (cam-b) netmon=up agent=down" in caplog.text

    # NetMon catches up: the disagreement resolves and is kept for review.
    with e.begin() as c:
        c.execute(text("UPDATE device_state SET value = 'down' WHERE device_id = 2 "
                       "AND dimension = 'source_status'"))
    asyncio.run(core.sync_state())
    snap = json.loads(db.fetch_one(e, "SELECT payload FROM snapshot_cache "
                                      "WHERE `key` = 'milestone_agent.shadow'")["payload"])
    assert "2" not in snap["open"]
    assert [r["device_id"] for r in snap["resolved"]] == [2]
    assert "resolved device 2" in caplog.text


# -------------------------------------------------------------- agent mode ---

def test_agent_mode_writes_camera_and_recorder_status(tmp_path):
    e, agent = _engine(tmp_path), FakeAgent()
    agent.cameras[1]["changed_at"] = "2026-12-14T08:00:00Z"
    core = _core(e, agent, state_source="agent")
    asyncio.run(core.sync_state())
    assert (_src(e, 1)["value"], _src(e, 1)["source"]) == ("up", "milestone_agent")
    assert (_src(e, 2)["value"], _src(e, 2)["severity"]) == ("down", "crit")
    assert (_src(e, 9)["value"], _src(e, 9)["source"]) == ("up", "milestone_agent")
    # cam-d has no agent row: left exactly as it was.
    assert _src(e, 4)["source"] == "milestone"
    assert db.fetch_one(e, "SELECT payload FROM snapshot_cache "
                           "WHERE `key` = 'milestone_agent.shadow'") is None


def test_device_change_moves_status_at_milestone_time(tmp_path):
    e, agent = _engine(tmp_path), FakeAgent()
    core = _core(e, agent, state_source="agent")
    asyncio.run(core.sync_state())
    agent.add("device_change", {"device_kind": "camera", "device_id": CAM_A,
                                "from": {"state": "ok"}, "to": {"state": "recording_error"},
                                "device_time": "2026-12-14T09:15:00.5Z"})
    asyncio.run(core.pull_records())
    assert (_src(e, 1)["value"], _src(e, 1)["severity"]) == ("recorder_fault", "warn")
    last = _events(e, 1)[-1]
    assert last["new_value"] == "recorder_fault"
    assert str(last["occurred_at"]).startswith("2026-12-14 09:15:00")


def test_device_change_without_device_time_uses_the_record_time(tmp_path):
    e, agent = _engine(tmp_path), FakeAgent()
    core = _core(e, agent, state_source="agent")
    asyncio.run(core.sync_state())
    agent.add("device_change", {"device_kind": "camera", "device_id": CAM_B,
                                "to": {"state": "ok"}})
    asyncio.run(core.pull_records())
    assert _src(e, 2)["value"] == "up"
    assert str(_events(e, 2)[-1]["occurred_at"]).startswith("2026-12-11 12:00:00")


def test_device_change_in_shadow_writes_no_status(tmp_path):
    e, agent = _engine(tmp_path), FakeAgent()
    core = _core(e, agent)
    asyncio.run(core.sync_state())
    agent.add("device_change", {"device_kind": "camera", "device_id": CAM_A,
                                "to": {"state": "no_connection"}})
    asyncio.run(core.pull_records())
    assert (_src(e, 1)["value"], _src(e, 1)["source"]) == ("up", "milestone")


def test_quiet_agent_goes_stale_never_down_and_ess_rows_untouched(tmp_path):
    e, agent = _engine(tmp_path), FakeAgent()
    core = _core(e, agent, state_source="agent", stale_after_s=900)
    asyncio.run(core.sync_state())
    agent.add("device_change", {"device_kind": "camera", "device_id": CAM_A,
                                "to": {"state": "recording_error"}})
    asyncio.run(core.pull_records())
    old = datetime.now(timezone.utc) - timedelta(minutes=16)
    with e.begin() as c:
        c.execute(text("UPDATE device_state SET updated_at = :t "
                       "WHERE source = 'milestone_agent'"), {"t": old})
        c.execute(text("INSERT INTO device_state (device_id, dimension, value, severity, "
                       "source, updated_at) VALUES (77, 'source_status', 'up', 'ok', "
                       "'milestone-ess', :t)"), {"t": old})
    agent.state_status = 503                              # agent unreachable
    task = ma.MilestoneAgentState(e, core)
    asyncio.run(task.run_guarded())
    assert _src(e, 1)["value"] == "stale"                 # was recorder_fault
    assert _src(e, 2)["value"] == "stale"                 # was down — not kept down
    assert _src(e, 9)["value"] == "stale"
    assert _src(e, 77)["value"] == "up"                   # another source's row
    # Fresh rows are left alone.
    agent.state_status = 200
    asyncio.run(core.sync_state())
    assert core.sweep_stale() == 0 and _src(e, 1)["value"] == "up"


def test_shadow_mode_never_sweeps(tmp_path):
    e, agent = _engine(tmp_path), FakeAgent()
    core = _core(e, agent)
    assert core.sweep_stale() == 0


def test_agent_mode_writes_overflow_without_inventing_a_time(tmp_path):
    e, agent = _engine(tmp_path), FakeAgent()
    agent.cameras[0]["status"] = {"recording": True, "error_overflow": True}
    agent.cameras[1]["status"] = {"error_no_connection": True, "error_overflow": False}
    core = _core(e, agent, state_source="agent")
    asyncio.run(core.sync_state())
    rows = {r["device_id"]: r for r in db.fetch_all(e, "SELECT * FROM camera_feed_overflow")}
    assert rows[1]["in_overflow"] == 1 and rows[2]["in_overflow"] == 0
    assert rows[1]["state_at"] is None


def test_write_states_event_times_set_occurred_at_only(tmp_path):
    from netmon.state import write_states
    e = _engine(tmp_path)
    t = datetime(2026, 12, 14, 7, 0, tzinfo=timezone.utc)
    write_states(e, [(1, "source_status", "down", "crit", "milestone_agent")],
                 event_times={(1, "source_status"): t})
    assert str(_events(e, 1)[-1]["occurred_at"]).startswith("2026-12-14 07:00:00")
    assert not str(_src(e, 1)["updated_at"]).startswith("2026-12-14 07:00:00")


# ---------------------------------------------------- Milestone collector ---

def test_collector_in_agent_mode_reads_no_ess_and_writes_no_status(tmp_path):
    engine = _ms_engine(tmp_path)
    fake = FakeMs()
    fake.servers = [{"id": "RS1", "running": False}]
    fake.cameras_data = [{"id": "CAM1"}]
    ms = MilestoneCollector(engine, fake, views_enabled=False, agent_state=True)
    assert ms.ess_enabled is False
    asyncio.run(ms.run_once())
    src = _ms_state(engine, "source_status")
    assert "RS1" not in src and "CAM1" not in src        # the agent's job now
    assert _ms_state(engine, "recording")["CAM1"]["value"] == "unknown"
    assert db.fetch_one(engine, "SELECT 1 AS x FROM collector_health "
                                "WHERE name = 'milestone_ess_snapshot'") is None


def test_collector_in_agent_mode_never_blinds(tmp_path):
    engine = _ms_engine(tmp_path)
    fake = FakeMs()
    fake.servers = [{"id": "RS1"}]
    fake.cameras_data = [{"id": "CAM1"}]
    ms = MilestoneCollector(engine, fake, views_enabled=False, agent_state=True)
    asyncio.run(ms.run_once())
    with engine.begin() as c:
        c.execute(text("INSERT INTO device_state (device_id, dimension, value, severity, source) "
                       "SELECT id, 'source_status', 'up', 'ok', 'milestone_agent' FROM devices"))
    fake.fail = MilestoneError("gateway down")
    fake.site_fail = MilestoneError("gateway down")
    for _ in range(ms.blind_after_failures + 1):
        asyncio.run(ms.run_guarded())
    assert {r["value"] for r in _ms_state(engine, "source_status").values()} == {"up"}


def test_from_config_reads_state_source():
    from netmon.config import SourceToggle

    class Cfg:
        sources = {"milestone": SourceToggle(enabled=True, settings={
            "host": "ms.example", "user": "u", "pass": "p", "state_source": "agent"})}
    ms = MilestoneCollector.from_config(None, Cfg)
    assert ms.agent_state and not ms.ess_enabled
    Cfg.sources["milestone"].settings["state_source"] = "ess"
    assert not MilestoneCollector.from_config(None, Cfg).agent_state


def test_build_passes_state_source_and_five_second_records():
    from netmon.config import SourceToggle

    class Cfg:
        sources = {"milestone_agent": SourceToggle(enabled=True, settings={
            "base_url": "https://agent.example:8471", "token": "0" * 64}),
                   "milestone": SourceToggle(enabled=True, settings={"state_source": "agent"})}
    records, state = ma.build(None, Cfg)
    assert records.core.state_source == "agent" and records.interval_s == 5.0
    assert records.core.stale_after_s == 900.0


def test_settings_registry():
    keys = {d.key: d for d in REGISTRY}
    assert keys["milestone.state_source"].default == "ess"
    assert keys["milestone_agent.records_interval_s"].default == 5
    assert keys["milestone_agent.stale_after_s"].default == 900


def test_agent_compare_endpoint_carries_the_shadow(tmp_path):
    from netmon.api.surveillance import agent_compare
    e, agent = _engine(tmp_path), FakeAgent()
    asyncio.run(_core(e, agent).sync_state())
    out = agent_compare(engine=e, _user=None)
    assert out["shadow"]["compared"] >= 3 and out["shadow_at"]


# ------------------------------------------------- recorder fault hold ---

def test_held_rule():
    now = datetime(2026, 12, 14, 17, 0, tzinfo=timezone.utc)
    rf, down = ("recorder_fault", "warn"), ("down", "crit")
    assert st.held(rf, now - timedelta(seconds=60), 300, now)
    assert not st.held(rf, now - timedelta(seconds=301), 300, now)
    assert not st.held(rf, None, 300, now)               # untimed: shown, not hidden
    assert not st.held(rf, now, 0, now)                  # hold off
    assert not st.held(down, now, 300, now)              # only recorder faults wait


def test_short_recording_error_spell_never_shows(tmp_path):
    """The 2026-12-14 pattern: overflow for ~15 s, then ok — no flap shown."""
    e, agent = _engine(tmp_path), FakeAgent()
    core = _core(e, agent, state_source="agent")
    asyncio.run(core.sync_state())
    now = datetime.now(timezone.utc)
    agent.add("device_change", {"device_kind": "camera", "device_id": CAM_A,
                                "to": {"state": "recording_error"},
                                "device_time": now.isoformat()})
    asyncio.run(ma.MilestoneAgentRecords(e, core).run_once())
    assert _src(e, 1)["value"] == "up"
    agent.add("device_change", {"device_kind": "camera", "device_id": CAM_A,
                                "to": {"state": "ok"},
                                "device_time": (now + timedelta(seconds=15)).isoformat()})
    asyncio.run(ma.MilestoneAgentRecords(e, core).run_once())
    assert _src(e, 1)["value"] == "up"
    assert [r["new_value"] for r in _events(e, 1)] == []  # nothing logged at all


def test_held_fault_shows_once_the_hold_runs_out_timed_from_its_start(tmp_path):
    e, agent = _engine(tmp_path), FakeAgent()
    core = _core(e, agent, state_source="agent")
    asyncio.run(core.sync_state())
    began = datetime.now(timezone.utc) - timedelta(seconds=200)
    agent.add("device_change", {"device_kind": "camera", "device_id": CAM_A,
                                "to": {"state": "recording_error"},
                                "device_time": began.isoformat()})
    asyncio.run(ma.MilestoneAgentRecords(e, core).run_once())
    assert _src(e, 1)["value"] == "up"
    # Full state sync inside the hold also keeps it back.
    agent.cameras[0]["state"] = "recording_error"
    agent.cameras[0]["changed_at"] = began.isoformat()
    asyncio.run(core.sync_state())
    assert _src(e, 1)["value"] == "up"
    # 101 s later the hold has run out: the next records cycle promotes it.
    with e.begin() as c:
        c.execute(text("UPDATE agent_camera_state SET changed_at = :t WHERE camera_id = :c"),
                  {"t": (began - timedelta(seconds=101)).replace(tzinfo=None), "c": CAM_A})
    asyncio.run(ma.MilestoneAgentRecords(e, core).run_once())
    assert (_src(e, 1)["value"], _src(e, 1)["severity"]) == ("recorder_fault", "warn")
    ev = _events(e, 1)[-1]
    assert ev["new_value"] == "recorder_fault"
    assert str(ev["occurred_at"]).startswith(
        (began - timedelta(seconds=101)).strftime("%Y-%m-%d %H:%M"))
    # Recovery is immediate.
    agent.add("device_change", {"device_kind": "camera", "device_id": CAM_A,
                                "to": {"state": "ok"}})
    asyncio.run(ma.MilestoneAgentRecords(e, core).run_once())
    assert _src(e, 1)["value"] == "up"


def test_down_is_never_held(tmp_path):
    e, agent = _engine(tmp_path), FakeAgent()
    core = _core(e, agent, state_source="agent")
    asyncio.run(core.sync_state())
    agent.add("device_change", {"device_kind": "camera", "device_id": CAM_A,
                                "to": {"state": "no_connection"},
                                "device_time": datetime.now(timezone.utc).isoformat()})
    asyncio.run(ma.MilestoneAgentRecords(e, core).run_once())
    assert _src(e, 1)["value"] == "down"


def test_hold_setting():
    from netmon.config import SourceToggle

    class Cfg:
        sources = {"milestone_agent": SourceToggle(enabled=True, settings={
            "base_url": "https://agent.example:8471", "token": "0" * 64,
            "recorder_fault_hold_s": "0"}),
                   "milestone": SourceToggle(enabled=True, settings={"state_source": "agent"})}
    assert ma.build(None, Cfg)[0].core.recorder_fault_hold_s == 0.0
    del Cfg.sources["milestone_agent"].settings["recorder_fault_hold_s"]
    assert ma.build(None, Cfg)[0].core.recorder_fault_hold_s == 300.0
    assert {d.key: d for d in REGISTRY}["milestone_agent.recorder_fault_hold_s"].default == 300
