"""Milestone agent ingestion (spec 33): paging/ack, idempotency, gap, epoch,
state replace, compare, TLS context, token hygiene, migration text.

The agent is faked with httpx.MockTransport implementing the agreed ack
semantics: only an explicit ``after=N`` without ``peek`` acks (deletes) <= N.
Sanitized: example GUIDs, documentation addresses, a dummy token.
"""

import asyncio
import json
from datetime import datetime, timedelta

import httpx
import pytest
from sqlalchemy import text

from netmon import db
from netmon.collectors import milestone_agent as ma
from netmon.collectors.milestone_agent_client import (AgentAuthError, AgentClient, AgentError,
                                                      AgentStarting, tls_verify)
from netmon.migrate import discover_migrations
from tests.conftest import create_core_tables

TOKEN = "0" * 64
EPOCH = "11111111-1111-1111-1111-111111111111"
CAM_A = "aaaaaaaa-0000-0000-0000-000000000001"
CAM_B = "aaaaaaaa-0000-0000-0000-000000000002"
CAM_C = "aaaaaaaa-0000-0000-0000-000000000003"   # agent only
CAM_D = "aaaaaaaa-0000-0000-0000-000000000004"   # netmon only
HW_A = "bbbbbbbb-0000-0000-0000-000000000001"
REC = "cccccccc-0000-0000-0000-000000000001"
STO = "dddddddd-0000-0000-0000-000000000001"


class FakeAgent:
    def __init__(self, n_records=0, epoch=EPOCH):
        self.epoch = epoch
        self.outbox = [self._rec(i) for i in range(1, n_records + 1)]
        self.acked = 0
        self.gap = None
        self.calls = []
        self.state_status = 200
        self.cameras = [
            {"id": CAM_A.upper(), "recorder_id": REC, "hardware_id": HW_A, "state": "ok",
             "enabled": True, "status": {"recording": False}, "address": "192.0.2.10"},
            {"id": CAM_B, "recorder_id": REC, "state": "no_connection", "enabled": True,
             "status": {"error_no_connection": True}},
            {"id": CAM_C, "recorder_id": REC, "state": "not_reported", "enabled": True},
        ]

    def _rec(self, seq, kind="snapshot", data=None):
        return {"seq": seq, "ts": "2026-12-11T12:00:00.1234567Z", "kind": kind,
                "data": data or {"outcome": "ok"}}

    def add(self, kind="snapshot", data=None):
        seq = (self.outbox[-1]["seq"] if self.outbox else self.acked) + 1
        self.outbox.append(self._rec(seq, kind, data))
        return seq

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            return httpx.Response(401, json={"error": "unauthorized", "detail": "missing or wrong bearer token"})
        path, q = request.url.path, request.url.params
        if path == "/v1/health":
            return httpx.Response(200, json={"status": "ok", "outbox": {"epoch": self.epoch,
                                                                        "acked_seq": self.acked}})
        if path == "/v1/state":
            if self.state_status != 200:
                return httpx.Response(self.state_status, json={"error": "starting", "detail": "loading"})
            return httpx.Response(200, json={
                "generated_at": "2026-12-11T12:00:00Z", "epoch": self.epoch,
                "outbox_last_seq": self.outbox[-1]["seq"] if self.outbox else self.acked,
                "cameras": self.cameras,
                "hardware": [{"id": HW_A, "recorder_id": REC, "state": "ok", "model": "M"}],
                "recorders": [{"id": REC, "recorder_id": REC, "name": "rec1",
                               "status": {"version": "26.2", "connection_state": "Connected"}}],
                "storages": [{"id": STO, "recorder_id": REC, "name": "Local",
                              "status": {"used_bytes": 10, "free_bytes": 5, "limited_by": "disk"}}],
                "cleanup_candidates": [{"kind": "duplicate_ip", "address": "192.0.2.10"}],
            })
        if path == "/v1/records":
            peek = q.get("peek") == "true"
            after = int(q["after"]) if "after" in q else self.acked
            if "after" in q and not peek and after > self.acked:
                self.acked = after
                self.outbox = [r for r in self.outbox if r["seq"] > after]
            limit = int(q.get("limit", 1000))
            page = [r for r in self.outbox if r["seq"] > after][:limit]
            more = len([r for r in self.outbox if r["seq"] > after]) > limit
            body = {"after": after, "next": page[-1]["seq"] if page else after,
                    "more": more, "count": len(page), "gap": self.gap, "epoch": self.epoch,
                    "acked": self.acked, "peek": peek, "records": page}
            self.gap = None
            return httpx.Response(200, json=body)
        return httpx.Response(404, json={"error": "not_found", "detail": path})


def _engine(tmp_path):
    e = db.make_engine(f"sqlite:///{tmp_path / 'agent.db'}")
    create_core_tables(e)
    with e.begin() as c:
        c.execute(text(
            "INSERT INTO devices (id, name, device_type, milestone_hardware_id) VALUES "
            f"(1, 'cam-a', 'camera', '{CAM_A}'), (2, 'cam-b', 'camera', '{CAM_B}'), "
            f"(4, 'cam-d', 'camera', '{CAM_D}'), (9, 'rec1', 'recording_server', '{REC}')"))
        c.execute(text(
            "INSERT INTO device_state (device_id, dimension, value, severity, source) VALUES "
            "(1, 'source_status', 'up', 'ok', 'milestone'), (1, 'ping', 'up', 'ok', 'poller'), "
            "(2, 'source_status', 'up', 'ok', 'milestone'), "
            "(4, 'source_status', 'down', 'crit', 'milestone')"))
    return e


def _core(e, agent, **kw):
    client = AgentClient("https://agent.example:8471", TOKEN,
                         transport=httpx.MockTransport(agent.handler))
    return ma.AgentCore(e, client, **kw)


def _count(e):
    return db.fetch_one(e, "SELECT COUNT(*) AS n FROM milestone_agent_records")["n"]


# ---------------------------------------------------------------- records ---

def test_pages_until_more_is_false_and_acks_only_what_was_committed(tmp_path):
    e, agent = _engine(tmp_path), FakeAgent(n_records=25)
    core = _core(e, agent, page_limit=10)
    assert asyncio.run(core.pull_records()) == 25
    assert _count(e) == 25
    assert core.cursor()["last_seq"] == 25
    assert core.cursor()["epoch"] == EPOCH
    # The first request carried after=0; each later one acked the page before.
    afters = [int(r.url.params["after"]) for r in agent.calls if r.url.path == "/v1/records"]
    assert afters == [0, 10, 20]
    assert agent.acked == 20          # 21..25 are acked by the NEXT cycle's request
    agent.add()
    assert asyncio.run(core.pull_records()) == 1
    assert agent.acked == 25 and core.cursor()["last_seq"] == 26


def test_crash_before_commit_refetches_and_inserts_are_idempotent(tmp_path):
    e, agent = _engine(tmp_path), FakeAgent(n_records=5)
    core = _core(e, agent)
    asyncio.run(core.pull_records())
    # Simulate a lost commit: the cursor goes back, the rows are still there.
    db.execute(e, "UPDATE milestone_agent_cursor SET last_seq = 2 WHERE id = 1")
    agent.outbox = [agent._rec(i) for i in range(3, 6)]
    agent.acked = 2
    assert asyncio.run(core.pull_records()) == 0      # nothing new stored
    assert _count(e) == 5 and core.cursor()["last_seq"] == 5


def test_peek_never_acks_and_never_moves_the_cursor(tmp_path):
    e, agent = _engine(tmp_path), FakeAgent(n_records=3)
    core = _core(e, agent, peek=True)
    assert asyncio.run(core.pull_records()) == 3
    assert agent.acked == 0 and _count(e) == 0 and core.cursor()["last_seq"] == 0
    assert all(r.url.params.get("peek") == "true" for r in agent.calls
               if r.url.path == "/v1/records")


def test_gap_is_recorded_and_queues_a_state_resync(tmp_path):
    e, agent = _engine(tmp_path), FakeAgent(n_records=2)
    core = _core(e, agent)
    asyncio.run(ma.MilestoneAgentState(e, core).run_once())
    assert not core.resync_pending()
    agent.gap = {"from": 3, "to": 900, "count": 898}
    agent.add()
    task = ma.MilestoneAgentRecords(e, core)
    asyncio.run(task.run_once())
    cur = core.cursor()
    assert (cur["gap_from"], cur["gap_to"], cur["gap_count"]) == (3, 900, 898)
    # The records task resynced inline, so the flag is clear again.
    assert not core.resync_pending()
    assert sum(1 for r in agent.calls if r.url.path == "/v1/state") == 2


def test_new_epoch_is_detected_before_any_acking_request(tmp_path):
    e, agent = _engine(tmp_path), FakeAgent(n_records=50)
    core = _core(e, agent)
    asyncio.run(core.pull_records())
    assert core.cursor()["last_seq"] == 50
    # Reinstalled: a new outbox whose seqs restart at 1.
    agent.epoch = "22222222-2222-2222-2222-222222222222"
    agent.outbox, agent.acked, agent.calls = [agent._rec(i) for i in range(1, 4)], 0, []
    assert asyncio.run(core.pull_records()) == 3
    first_records = next(r for r in agent.calls if r.url.path == "/v1/records")
    assert first_records.url.params["after"] == "0"   # never after=50 on the new outbox
    cur = core.cursor()
    assert cur["epoch"] == agent.epoch and cur["last_seq"] == 3 and cur["resync_pending"]


def test_unknown_kinds_are_stored_not_rejected(tmp_path):
    e, agent = _engine(tmp_path), FakeAgent()
    agent.add(kind="something_new", data={"x": 1})
    core = _core(e, agent)
    asyncio.run(core.pull_records())
    row = db.fetch_one(e, "SELECT kind, data, ts FROM milestone_agent_records")
    assert row["kind"] == "something_new" and json.loads(row["data"]) == {"x": 1}
    assert row["ts"] is not None


# ------------------------------------------------------------------ state ---

def test_state_replaces_tables_and_joins_devices_by_guid(tmp_path):
    e, agent = _engine(tmp_path), FakeAgent()
    core = _core(e, agent)
    asyncio.run(core.sync_state())
    cams = {r["camera_id"]: r for r in db.fetch_all(e, "SELECT * FROM agent_camera_state")}
    assert set(cams) == {CAM_A, CAM_B, CAM_C}          # upper-case GUID folded
    assert cams[CAM_A]["device_id"] == 1 and cams[CAM_C]["device_id"] is None
    assert cams[CAM_A]["recording"] == 0 and cams[CAM_A]["state"] == "ok"
    rec = db.fetch_one(e, "SELECT * FROM agent_recorder_state")
    assert rec["device_id"] == 9 and rec["version"] == "26.2"
    sto = db.fetch_one(e, "SELECT * FROM agent_storage_state")
    assert sto["limited_by"] == "disk" and sto["used_bytes"] == 10
    assert db.fetch_one(e, "SELECT COUNT(*) AS n FROM agent_cleanup_candidates")["n"] == 1
    assert db.fetch_one(e, "SELECT payload FROM snapshot_cache "
                           "WHERE `key` = 'milestone_agent.health'")["payload"]
    # Second pull with a camera gone: replace-on-refresh drops it.
    agent.cameras = agent.cameras[:2]
    asyncio.run(core.sync_state())
    assert db.fetch_one(e, "SELECT COUNT(*) AS n FROM agent_camera_state")["n"] == 2


def test_state_failure_keeps_the_last_good_rows(tmp_path):
    e, agent = _engine(tmp_path), FakeAgent()
    core = _core(e, agent)
    asyncio.run(core.sync_state())
    agent.state_status = 503
    with pytest.raises(AgentStarting):
        asyncio.run(core.sync_state())
    agent.state_status, agent.cameras = 200, []
    with pytest.raises(AgentError):                   # empty list is not "no cameras"
        asyncio.run(core.sync_state())
    assert db.fetch_one(e, "SELECT COUNT(*) AS n FROM agent_camera_state")["n"] == 3


def test_device_change_newer_than_state_moves_the_row_older_does_not(tmp_path):
    e, agent = _engine(tmp_path), FakeAgent(n_records=4)
    core = _core(e, agent)
    asyncio.run(core.sync_state())                     # state reflects seq <= 4
    asyncio.run(core.pull_records())
    agent.outbox = []
    agent.acked = 4
    db.execute(e, "UPDATE milestone_agent_cursor SET last_seq = 4 WHERE id = 1")
    agent.add("device_change", {"device_kind": "camera", "device_id": CAM_A,
                                "device_time": "2026-12-11T12:05:00Z",
                                "from": {"state": "ok"}, "to": {"state": "no_connection"}})
    asyncio.run(core.pull_records())
    assert db.fetch_one(e, "SELECT state FROM agent_camera_state WHERE camera_id = :c",
                        {"c": CAM_A})["state"] == "no_connection"


def test_compare_verdicts(tmp_path):
    e, agent = _engine(tmp_path), FakeAgent()
    core = _core(e, agent)
    asyncio.run(core.sync_state())
    rows = {r["camera_id"]: r for r in db.fetch_all(e, "SELECT * FROM milestone_agent_compare")}
    assert rows[CAM_A]["verdict"] == "agree" and rows[CAM_A]["ping"] == "up"
    assert rows[CAM_B]["verdict"] == "disagree"
    assert rows[CAM_B]["reason"] == "netmon up, agent no_connection"
    assert rows[CAM_C]["verdict"] == "only_agent"
    assert rows[CAM_D]["verdict"] == "only_netmon"
    summary = json.loads(db.fetch_one(e, "SELECT payload FROM snapshot_cache "
                                         "WHERE `key` = 'milestone_agent.compare'")["payload"])
    assert summary["verdicts"] == {"agree": 1, "disagree": 1, "only_agent": 1, "only_netmon": 1}


@pytest.mark.parametrize("netmon,agent,expected", [
    ("up", "ok", "agree"),
    ("recorder_fault", "recording_error", "agree"),
    ("down", "stopped", "agree"),              # stopped IS a fault (agent, 2026-12-11)
    ("up", "not_reported", "not_comparable"),  # its own state, not down
    ("up", "disabled", "not_comparable"),
    ("up", "unknown", "not_comparable"),
    ("stale", "ok", "not_comparable"),
    ("down", "ok", "disagree"),
])
def test_compare_verdict_table(netmon, agent, expected):
    assert ma.compare_verdict(netmon, agent, True, True)[0] == expected


def test_prune_keeps_at_most_fourteen_days(tmp_path):
    e, agent = _engine(tmp_path), FakeAgent()
    core = _core(e, agent, retention_days=90)          # capped to the approved 14
    assert core.retention_days == 14
    now = datetime(2026, 12, 11, 12, 0, 0)
    db.execute(e, "INSERT INTO milestone_agent_records (epoch, seq, kind, received_at) VALUES "
                  "(:e, 1, 'x', :old), (:e, 2, 'x', :new)",
               {"e": EPOCH, "old": now - timedelta(days=15), "new": now - timedelta(days=13)})
    assert core.prune(now) == 1 and _count(e) == 1


# ----------------------------------------------------------- client / TLS ---

def test_auth_errors_are_typed_and_never_carry_the_token():
    def handler(request):
        return httpx.Response(401, json={"error": "unauthorized", "detail": "missing or wrong bearer token"})
    client = AgentClient("https://agent.example:8471", TOKEN, transport=httpx.MockTransport(handler))
    with pytest.raises(AgentAuthError) as exc:
        asyncio.run(client.health())
    assert TOKEN not in str(exc.value) and "unauthorized" in str(exc.value)


def test_client_refuses_missing_token_and_bad_url():
    with pytest.raises(AgentError):
        AgentClient("https://agent.example:8471", "")
    with pytest.raises(AgentError):
        AgentClient("agent.example:8471", TOKEN)


def test_ca_file_builds_a_verifying_context_and_a_bad_path_fails_loud(tmp_path):
    import ssl
    import certifi
    ctx = tls_verify(False, certifi.where())           # any valid PEM bundle
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.check_hostname and ctx.verify_mode == ssl.CERT_REQUIRED
    assert tls_verify(True) is True and tls_verify(False) is False
    with pytest.raises(AgentError):
        tls_verify(True, str(tmp_path / "missing.pem"))


def test_parse_ts_handles_seven_fraction_digits_and_z():
    assert ma.parse_ts("2026-12-11T12:00:00.1234567Z") == datetime(2026, 12, 11, 12, 0, 0, 123456)
    assert ma.parse_ts("2026-12-11T12:00:00Z") == datetime(2026, 12, 11, 12, 0, 0)
    assert ma.parse_ts("nope") is None and ma.parse_ts(None) is None


# --------------------------------------------------------------- config ---

def test_build_from_config_and_retention_cap():
    from netmon.config import SourceToggle

    class Cfg:
        sources = {"milestone_agent": SourceToggle(enabled=True, settings={
            "base_url": "https://agent.example:8471", "token": TOKEN,
            "records_interval_s": "15", "state_interval_s": "120",
            "raw_retention_days": "30"})}
    records, state = ma.build(None, Cfg)
    assert records.interval_s == 15 and state.interval_s == 120
    assert records.core is state.core and records.core.retention_days == 14
    assert records.name == "milestone_agent_records" and state.name == "milestone_agent_state"


def test_settings_registry_has_token_as_secret():
    from netmon.settings import REGISTRY
    defs = {d.key: d for d in REGISTRY if d.section == "milestone_agent"}
    assert defs["milestone_agent.token"].kind == "secret"
    assert defs["milestone_agent.enabled"].default is False
    assert defs["milestone_agent.raw_retention_days"].max == 14


# ------------------------------------------------------------- migration ---

def test_049_creates_the_tables_and_writes_nothing_else():
    sql = {m.version: m for m in discover_migrations()}["049"].path.read_text()
    for t in ("milestone_agent_cursor", "milestone_agent_records", "agent_camera_state",
              "agent_hardware_state", "agent_recorder_state", "agent_storage_state",
              "agent_cleanup_candidates", "milestone_agent_compare"):
        assert f"CREATE TABLE IF NOT EXISTS {t}" in sql
    from netmon.migrate import parse_statements
    # Only its own new tables: no ALTER, no seed rows, nothing on device_state.
    assert all(st.startswith("CREATE TABLE IF NOT EXISTS") for st in parse_statements(sql))
    assert "PRIMARY KEY (epoch, seq)" in sql and "rollback:" in sql


# -------------------------------------------------------------------- API ---

def test_agent_compare_endpoint(tmp_path):
    from fastapi import HTTPException
    from netmon.api.surveillance import agent_compare
    e, agent = _engine(tmp_path), FakeAgent()
    asyncio.run(_core(e, agent).sync_state())
    out = agent_compare(verdict="disagree", limit=500, engine=e, _user=None)
    assert [r["camera_id"] for r in out["rows"]] == [CAM_B]
    assert out["summary"]["verdicts"]["agree"] == 1 and out["health"]["status"] == "ok"
    with pytest.raises(HTTPException):
        agent_compare(verdict="bogus", limit=10, engine=e, _user=None)


def test_device_change_without_to_state_waits_for_the_next_state_poll(tmp_path):
    # Agent builds before 2026-12-11 sent only raw flags in from/to.
    e, agent = _engine(tmp_path), FakeAgent()
    core = _core(e, agent)
    asyncio.run(core.sync_state())
    agent.add("device_change", {"device_kind": "camera", "device_id": CAM_A,
                                "from": {"error_no_connection": False},
                                "to": {"error_no_connection": True}})
    asyncio.run(core.pull_records())
    assert db.fetch_one(e, "SELECT state FROM agent_camera_state WHERE camera_id = :c",
                        {"c": CAM_A})["state"] == "ok"
    assert _count(e) == 1                                # still stored raw
