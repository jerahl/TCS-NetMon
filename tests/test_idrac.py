"""iDRAC collector (spec 27): parse, verdict, matching, persistence, blind."""

import asyncio
import copy
import json

import pytest
from sqlalchemy import text

from netmon import db
from netmon.api.surveillance import hardware, servers
from netmon.collectors.idrac import IdracCollector, match_recorder, parse, parse_hosts, parse_map
from netmon.collectors.idrac_client import IdracError
from netmon.migrate import discover_migrations
from tests.conftest import FIXTURES, create_core_tables

# Sanitized capture of a BCD-built 14G recorder (iDRAC 7.00.00.185, 2026-11-30):
# 11x 12 TB RAID6 + RAID1 boot SSDs + NVMe, two old Critical SEL entries.
RAW = json.loads((FIXTURES / "idrac_r740_raw.json").read_text())


def raw():
    return copy.deepcopy(RAW)


def _drives(r):
    return [d for b in r["storage"] for d in b["drives"]]


# ------------------------------------------------------------------ parse ---

def test_parse_healthy_fixture():
    rec = parse(raw())
    assert rec["verdict"] == "ok" and rec["severity"] == "ok"
    assert rec["reported_hostname"] == "TST-BCD-DVR.example.internal"
    assert rec["service_tag"] == "TSTTAG1"
    assert rec["idrac_firmware"] == "7.00.00.185"
    assert rec["drives_total"] == 14 and rec["drives_bad"] == 0
    assert rec["storage_health"] == "OK"
    assert rec["inlet_temp_c"] is not None and rec["power_watts"]
    raid = {v["raid"] for v in rec["detail"]["volumes"]}
    assert {"RAID6", "RAID1"} <= raid
    assert rec["detail"]["problems"] == []


def test_oem_blank_model_falls_back_to_dell_descriptors():
    # BCD-branded iDRACs report Model " " — never show a blank model.
    assert parse(raw())["model"].startswith("OEM 14G")


def test_sel_is_shown_but_never_drives_the_verdict():
    rec = parse(raw())
    assert any(e["severity"] == "Critical" for e in rec["detail"]["sel"])
    assert rec["verdict"] == "ok"


def test_predicted_drive_failure_is_degraded():
    r = raw()
    _drives(r)[3]["FailurePredicted"] = True
    rec = parse(r)
    assert rec["verdict"] == "degraded" and rec["severity"] == "warn"
    assert rec["drives_predicted"] == 1 and rec["drives_bad"] == 0


def test_failed_drive_and_volume_are_critical():
    r = raw()
    _drives(r)[0]["Status"] = {"Health": "Critical", "State": "Enabled"}
    r["storage"][0]["volumes"][0]["Status"] = {"Health": "Warning"}
    rec = parse(r)
    assert rec["verdict"] == "critical" and rec["severity"] == "crit"
    assert rec["drives_bad"] == 1 and rec["volumes_bad"] == 1
    assert rec["storage_health"] == "Critical"
    assert any(p.startswith("Drive ") for p in rec["detail"]["problems"])


def test_psu_warning_is_degraded():
    r = raw()
    r["power"]["PowerSupplies"][1]["Status"] = {"Health": "Warning"}
    rec = parse(r)
    assert rec["verdict"] == "degraded" and rec["psus_bad"] == 1


def test_powered_off_is_critical():
    r = raw()
    r["system"]["PowerState"] = "Off"
    assert parse(r)["verdict"] == "critical"


def test_missing_sections_do_not_fabricate_health():
    rec = parse({"system": {"HostName": "x", "PowerState": "On"}})
    assert rec["verdict"] == "ok"           # nothing reported bad…
    assert rec["storage_health"] is None    # …and storage is unknown, not "OK"
    assert rec["drives_total"] == 0


# --------------------------------------------------------------- matching ---

REG = [
    {"id": 1, "name": "NHS-BCD-DVR.tcs.example", "hostname": "nhs-bcd-dvr.tcs.example"},
    {"id": 2, "name": "BHS-BCDDVR-MS.tcs.example", "hostname": "bhs-bcddvr-ms.tcs.example"},
    {"id": 3, "name": "DUP-DVR.a.example", "hostname": None},
    {"id": 4, "name": "DUP-DVR.b.example", "hostname": None},
]


def test_match_full_short_and_ambiguous():
    assert match_recorder("NHS-BCD-DVR.tcs.example", REG) == 1      # case-insensitive full
    assert match_recorder("bhs-bcddvr-ms", REG) == 2                 # short name
    assert match_recorder("DUP-DVR", REG) is None                    # ambiguous → no guess
    assert match_recorder("", REG) is None
    assert match_recorder("nothing-here", REG) is None


def test_match_netbios_truncated_short_name():
    reg = REG + [{"id": 5, "name": "ARC-DVR-MILESTONE.tcs.example", "hostname": "arc-dvr-milestone.tcs.example"}]
    assert match_recorder("ARC-DVR-MILESTO.tcs.example", reg) == 5   # 15-char NetBIOS cut
    assert match_recorder("ARC-DVR-MILES", reg) is None              # not 15 chars → no prefix match
    reg.append({"id": 6, "name": "ARC-DVR-MILESTONE2.x.example", "hostname": None})
    assert match_recorder("ARC-DVR-MILESTO", reg) is None             # ambiguous prefix → no guess


def test_parse_map():
    assert parse_map("10.0.0.9 = NHS-BCD-DVR, 10.0.0.8=bhs-bcddvr-ms\njunk") == {
        "10.0.0.9": "NHS-BCD-DVR", "10.0.0.8": "bhs-bcddvr-ms"}
    assert parse_map("") == {}


def test_parse_hosts():
    assert parse_hosts("10.0.0.1, 10.0.0.2\n10.0.0.1  idrac-x") == ["10.0.0.1", "10.0.0.2", "idrac-x"]
    assert parse_hosts("") == []


# -------------------------------------------------------------- collector ---

class FakeClient:
    def __init__(self, by_host):
        self.by_host = by_host

    async def fetch(self, host):
        v = self.by_host.get(host)
        if isinstance(v, Exception):
            raise v
        return copy.deepcopy(v)


def _engine(tmp_path):
    e = db.make_engine(f"sqlite:///{tmp_path / 'idrac.db'}")
    create_core_tables(e)
    with e.begin() as c:
        c.execute(text("INSERT INTO devices (id, name, site, device_type) VALUES "
                       "(10, 'TST-BCD-DVR.example.internal', 'Test High', 'recording_server'), "
                       "(11, 'OTHER-DVR.example.internal', 'Other', 'recording_server')"))
        c.execute(text("INSERT INTO recording_servers (device_id, hostname) VALUES "
                       "(10, 'tst-bcd-dvr.example.internal'), (11, 'other-dvr.example.internal')"))
    return e


def _state(e, device_id):
    return db.fetch_one(e, "SELECT value, severity FROM device_state "
                           "WHERE device_id = :d AND dimension = 'hardware'", {"d": device_id})


def test_collector_writes_row_state_and_overview(tmp_path):
    e = _engine(tmp_path)
    stranger = raw()
    stranger["system"]["HostName"] = "not-a-recorder.example"
    coll = IdracCollector(e, FakeClient({"10.0.0.7": raw(), "10.0.0.9": stranger}),
                          ["10.0.0.7", "10.0.0.9"])
    assert asyncio.run(coll.run_once()) == 1
    row = db.fetch_one(e, "SELECT * FROM server_hardware WHERE device_id = 10")
    assert row["idrac_host"] == "10.0.0.7" and row["verdict"] == "ok"
    assert json.loads(row["detail"])["drives"]
    assert _state(e, 10) == {"value": "ok", "severity": "ok"}
    assert _state(e, 11) is None   # no iDRAC → no hardware state, never green
    snap = db.fetch_one(e, "SELECT payload FROM snapshot_cache WHERE `key` = 'idrac.overview'")
    ov = json.loads(snap["payload"])
    assert ov["unmatched"][0]["reported_hostname"] == "not-a-recorder.example"


def test_map_pins_idrac_with_blank_hostname(tmp_path):
    e = _engine(tmp_path)
    blank = raw()
    blank["system"]["HostName"] = ""
    c = IdracCollector(e, FakeClient({"10.0.0.7": blank, "10.0.0.8": copy.deepcopy(blank)}),
                       ["10.0.0.7", "10.0.0.8"],
                       pins={"10.0.0.7": "OTHER-DVR", "10.0.0.8": "NO-SUCH-DVR"})
    assert asyncio.run(c.run_once()) == 1
    assert _state(e, 11) is not None
    snap = json.loads(db.fetch_one(e, "SELECT payload FROM snapshot_cache "
                                      "WHERE `key` = 'idrac.overview'")["payload"])
    assert [m["device_id"] for m in snap["matched"]] == [11]
    assert snap["unmatched"][0]["pinned_to"] == "NO-SUCH-DVR"


def test_dead_idrac_goes_blind_and_keeps_last_facts(tmp_path):
    e = _engine(tmp_path)
    fake = FakeClient({"10.0.0.7": raw(), "10.0.0.8": raw()})
    fake.by_host["10.0.0.8"]["system"]["HostName"] = "other-dvr.example.internal"
    coll = IdracCollector(e, fake, ["10.0.0.7", "10.0.0.8"])
    asyncio.run(coll.run_guarded())
    fake.by_host["10.0.0.7"] = IdracError("timeout")
    asyncio.run(coll.run_guarded())
    assert _state(e, 10) == {"value": "blind", "severity": "warn"}
    assert db.fetch_one(e, "SELECT verdict FROM server_hardware WHERE device_id = 10")["verdict"] == "ok"
    assert _state(e, 11)["value"] == "ok"
    h = db.fetch_one(e, "SELECT * FROM collector_health WHERE name = 'idrac'")
    assert h["consecutive_failures"] == 0   # one of two failing is not a collector failure


def test_all_idracs_failing_is_a_collector_failure(tmp_path):
    e = _engine(tmp_path)
    coll = IdracCollector(e, FakeClient({"10.0.0.7": IdracError("401")}), ["10.0.0.7"])
    asyncio.run(coll.run_guarded())
    h = db.fetch_one(e, "SELECT * FROM collector_health WHERE name = 'idrac'")
    assert h["consecutive_failures"] == 1 and "401" in h["last_error"]


def test_degraded_transition_is_logged(tmp_path):
    e = _engine(tmp_path)
    fake = FakeClient({"10.0.0.7": raw()})
    coll = IdracCollector(e, fake, ["10.0.0.7"])
    asyncio.run(coll.run_once())
    _drives(fake.by_host["10.0.0.7"])[2]["FailurePredicted"] = True
    asyncio.run(coll.run_once())
    ev = db.fetch_all(e, "SELECT old_value, new_value FROM state_events "
                         "WHERE device_id = 10 AND dimension = 'hardware' ORDER BY id")
    assert [(x["old_value"], x["new_value"]) for x in ev] == [("unknown", "ok"), ("ok", "degraded")]


def test_host_removed_from_config_is_pruned(tmp_path):
    e = _engine(tmp_path)
    asyncio.run(IdracCollector(e, FakeClient({"10.0.0.7": raw()}), ["10.0.0.7"]).run_once())
    asyncio.run(IdracCollector(e, FakeClient({"10.0.0.99": IdracError("x")}),
                               ["10.0.0.99"]).run_guarded())
    assert db.fetch_one(e, "SELECT 1 FROM server_hardware WHERE idrac_host = '10.0.0.7'") is None
    assert _state(e, 10) is None


def test_reassigned_idrac_address_moves_the_row(tmp_path):
    e = _engine(tmp_path)
    asyncio.run(IdracCollector(e, FakeClient({"10.0.0.7": raw()}), ["10.0.0.7"]).run_once())
    asyncio.run(IdracCollector(e, FakeClient({"10.0.0.70": raw()}), ["10.0.0.70"]).run_once())
    rows = db.fetch_all(e, "SELECT idrac_host FROM server_hardware WHERE device_id = 10")
    assert [r["idrac_host"] for r in rows] == ["10.0.0.70"]


# -------------------------------------------------------------------- API ---

def test_api_servers_and_hardware(tmp_path):
    e = _engine(tmp_path)
    asyncio.run(IdracCollector(e, FakeClient({"10.0.0.7": raw()}), ["10.0.0.7"]).run_once())
    by_id = {r["device_id"]: r for r in servers(engine=e, _user=None)}
    assert by_id[10]["hw_state"] == "ok" and by_id[10]["hw_drives_total"] == 14
    assert by_id[11]["hw_state"] is None
    hw = hardware(engine=e, _user=None)
    assert hw["rows"][0]["detail"]["volumes"] and hw["overview"]["configured"] == 1


# -------------------------------------------------------------- migration ---

def test_044_extends_all_three_dimension_enums_and_seeds_rules_off():
    sql = {m.version: m for m in discover_migrations()}["044"].path.read_text()
    for table in ("device_state", "alert_rules", "state_events"):
        assert f"ALTER TABLE {table}\n  MODIFY dimension" in sql
    assert sql.count("'reachability','hardware') NOT NULL") == 3
    assert "CREATE TABLE IF NOT EXISTS server_hardware" in sql
    # Both rules ship disabled: the last column of each VALUES row is enabled.
    assert sql.count("'crit', 300, 0)") == 1 and sql.count("'warn', 900, 0)") == 1
    assert "rollback:" in sql


def test_from_config_requires_hosts_and_credentials():
    class Cfg:
        sources = {}
    from netmon.config import SourceToggle
    Cfg.sources = {"idrac": SourceToggle(enabled=True, settings={"hosts": "", "user": "u", "pass": "p"})}
    with pytest.raises(IdracError):
        IdracCollector.from_config(None, Cfg)
    Cfg.sources = {"idrac": SourceToggle(enabled=True, settings={"hosts": "10.0.0.7"})}
    with pytest.raises(IdracError):
        IdracCollector.from_config(None, Cfg)
