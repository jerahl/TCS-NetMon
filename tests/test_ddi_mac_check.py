"""Spec 29 — nightly DHCP MAC check for APs and cameras."""

import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import httpx

from netmon import db
from netmon.api.ddi import mac_check, mac_checks
from netmon.collectors.ddi_mac_check import (DdiMacCheckCollector, ScopeIndex, evaluate,
                                             lease_current, sweep_due)
from netmon.collectors.micetro_client import MicetroClient, MicetroError
from netmon.migrate import discover_migrations
from tests.conftest import create_core_tables, write_config

NOW = datetime(2026, 12, 9, 2, 5, 0)

# Shapes captured from the live Micetro on 2026-12-09 (names and MACs sanitized).
CAM_SCOPE = {"ref": "dhcpScopes/134", "name": "CAM-VLAN", "range": "10.108.18.0/24"}
AP_SCOPE = {"ref": "dhcpScopes/206", "name": "AP-VLAN", "range": "172.16.110.0/24"}

CAM_MAC = "00:07:5F:B1:4E:28"
AP_MAC = "BC:F3:10:16:36:00"


def _res(mac, ip, name="cam-rule"):
    return {"ref": "dhcpReservations/1", "name": name, "clientIdentifier": mac,
            "reservationMethod": "HardwareAddress", "addresses": [ip], "type": "DHCP"}


def _lease(mac, ip, lease="NEVER EXPIRES", name="host"):
    return {"name": name, "mac": mac, "address": ip, "lease": lease, "state": "D"}


def _index(leases=(), reservations=(), scopes=(CAM_SCOPE, AP_SCOPE), failed=()):
    idx = ScopeIndex()
    for s in scopes:
        idx.add_scope(s)
    idx.add_leases(list(leases), NOW)
    idx.add_reservations(list(reservations))
    idx.failed = set(failed)
    return idx


def _cam(ip="10.108.18.100", mac="00:07:5f:b1:4e:28"):
    return {"device_id": 1, "kind": "camera", "ip": ip, "mac": mac}


def _ap(ip="172.16.110.22", mac="bcf310163600"):
    return {"device_id": 2, "kind": "ap", "ip": ip, "mac": mac}


def _codes(res):
    return [f["code"] for f in res["findings"]]


# --------------------------------------------------------------- evaluate ---

def test_reserved_camera_matches():
    idx = _index(leases=[_lease(CAM_MAC, "10.108.18.100")],
                 reservations=[_res(CAM_MAC, "10.108.18.100")])
    res = evaluate(_cam(), idx)
    assert res["verdict"] == "ok" and res["findings"] == [] and res["scope_name"] == "CAM-VLAN"


def test_ap_with_a_matching_lease_is_ok_without_a_reservation():
    # XIQ reports the MAC bare; Micetro with colons and upper case.
    idx = _index(leases=[_lease(AP_MAC, "172.16.110.22", "12/14/2026 7:06:40 PM")])
    assert evaluate(_ap(), idx)["verdict"] == "ok"


def test_ip_leased_to_another_mac():
    idx = _index(leases=[_lease("BC:F3:10:00:00:01", "172.16.110.22", name="MLK-A205")])
    res = evaluate(_ap(), idx)
    assert res["verdict"] == "mismatch" and _codes(res) == ["ip_other_mac"]
    assert "bc:f3:10:00:00:01" in res["findings"][0]["detail"]
    assert "MLK-A205" in res["findings"][0]["detail"]


def test_a_lease_elsewhere_is_named_in_the_detail():
    idx = _index(leases=[_lease(AP_MAC, "172.16.110.99", "12/14/2026 7:06:40 PM")])
    res = evaluate(_ap(), idx)
    assert _codes(res) == ["not_in_dhcp"]
    assert res["findings"][0]["detail"].endswith("this MAC has a lease on 172.16.110.99")


def test_ip_not_in_dhcp():
    res = evaluate(_ap(), _index())
    assert _codes(res) == ["not_in_dhcp"]


def test_ip_outside_every_scope_is_not_in_dhcp():
    res = evaluate(_cam(ip="192.0.2.9"), _index())
    assert _codes(res) == ["not_in_dhcp"] and res["scope_name"] is None


def test_camera_with_only_a_lease_has_no_reservation():
    idx = _index(leases=[_lease(CAM_MAC, "10.108.18.100", "12/14/2026 7:06:40 PM")])
    assert _codes(evaluate(_cam(), idx)) == ["no_reservation"]


def test_camera_reserved_on_another_ip():
    idx = _index(leases=[_lease(CAM_MAC, "10.108.18.100", "12/14/2026 7:06:40 PM")],
                 reservations=[_res(CAM_MAC, "10.108.18.55")])
    res = evaluate(_cam(), idx)
    # reserved_elsewhere already explains the missing reservation here.
    assert _codes(res) == ["reserved_elsewhere"]
    assert "10.108.18.55" in res["findings"][0]["detail"]


def test_conflict_and_reserved_elsewhere_together():
    idx = _index(reservations=[_res("00:07:5F:00:00:01", "10.108.18.100"),
                               _res(CAM_MAC, "10.108.18.55")])
    assert _codes(evaluate(_cam(), idx)) == ["ip_other_mac", "reserved_elsewhere"]


def test_expired_lease_is_ignored():
    idx = _index(leases=[_lease("BC:F3:10:00:00:01", "172.16.110.22", "12/01/2026 1:00:00 AM")])
    assert _codes(evaluate(_ap(), idx)) == ["not_in_dhcp"]


def test_lease_current_rules():
    assert lease_current("NEVER EXPIRES", NOW)
    assert lease_current("whatever", NOW)              # unparseable is not a vacancy
    assert lease_current("12/14/2026 7:06:40 PM", NOW)
    assert not lease_current("12/08/2026 7:06:40 PM", NOW)


def test_unread_scope_is_unknown_never_a_mismatch():
    res = evaluate(_cam(), _index(failed={"dhcpScopes/134"}))
    assert res["verdict"] == "unknown" and _codes(res) == ["scope_unread"]


def test_missing_netmon_data_is_unknown():
    assert evaluate(_cam(ip=None), _index())["verdict"] == "unknown"
    assert evaluate(_cam(mac=""), _index())["verdict"] == "unknown"


# --------------------------------------------------------------- schedule ---

def test_sweep_due():
    assert sweep_due(None, NOW, 2, NOW)                                   # never swept
    assert sweep_due(NOW - timedelta(hours=24), NOW, 2, NOW)              # nightly hour
    assert not sweep_due(NOW - timedelta(hours=24), NOW.replace(hour=3), 2, NOW)
    assert not sweep_due(NOW - timedelta(minutes=30), NOW, 2, NOW)        # restart in the hour


# -------------------------------------------------------------- collector ---

class FakeMicetro:
    def __init__(self):
        self.scopes = [CAM_SCOPE, AP_SCOPE]
        self.leases = {"dhcpScopes/134": [_lease(CAM_MAC, "10.108.18.100")],
                       "dhcpScopes/206": [_lease(AP_MAC, "172.16.110.22",
                                                 "12/14/2026 7:06:40 PM")]}
        self.reservations = {"dhcpScopes/134": [_res(CAM_MAC, "10.108.18.100")]}
        self.fail_scopes = None
        self.fail_scope = set()
        self.calls = 0

    async def dhcp_scopes(self, limit_total=None):
        self.calls += 1
        if self.fail_scopes:
            raise self.fail_scopes
        return self.scopes

    async def scope_leases(self, ref):
        self.calls += 1
        if ref in self.fail_scope:
            raise MicetroError(f"micetro HTTP 500 on /{ref}/leases")
        return self.leases.get(ref, [])

    async def scope_reservations(self, ref):
        self.calls += 1
        return self.reservations.get(ref, [])


def _engine(tmp_path):
    e = db.make_engine(f"sqlite:///{tmp_path / 'chk.db'}")
    create_core_tables(e)
    with e.begin() as c:
        from sqlalchemy import text
        c.execute(text("INSERT INTO devices (id, name, device_type, mgmt_ip) VALUES "
                       "(1, 'cam-1', 'camera', '10.108.18.100'), (2, 'ap-1', 'ap', '172.16.110.22'), "
                       "(3, 'cam-2', 'camera', '10.108.18.101')"))
        c.execute(text("INSERT INTO cameras (device_id, ip, mac) VALUES "
                       "(1, '10.108.18.100', '00:07:5f:b1:4e:28'), "
                       "(3, '10.108.18.101', '00:07:5f:00:00:09')"))
        c.execute(text("INSERT INTO ap_details (device_id, ip, mgmt_mac) VALUES "
                       "(2, '172.16.110.22', 'bcf310163600')"))
    return e


def _collector(e, fake, now=NOW):
    return DdiMacCheckCollector(e, fake, hour=2,
                                clock=lambda: (now, now))


def _rows(e):
    return {r["device_id"]: r for r in db.fetch_all(e, "SELECT * FROM ddi_mac_checks")}


def test_sweep_stores_a_verdict_per_ap_and_camera(tmp_path):
    e = _engine(tmp_path)
    fake = FakeMicetro()
    assert asyncio.run(_collector(e, fake).run_once()) == 3
    rows = _rows(e)
    assert {k: r["verdict"] for k, r in rows.items()} == {1: "ok", 2: "ok", 3: "mismatch"}
    assert json.loads(rows[3]["findings"])[0]["code"] == "not_in_dhcp"
    assert rows[2]["mac"] == "bc:f3:10:16:36:00" and rows[2]["kind"] == "ap"
    # 1 scope list + 2 calls per scope; nothing per device.
    assert fake.calls == 5


def test_a_second_tick_inside_the_hour_does_not_sweep(tmp_path):
    e = _engine(tmp_path)
    fake = FakeMicetro()
    asyncio.run(_collector(e, fake).run_once())
    calls = fake.calls
    assert asyncio.run(_collector(e, fake, NOW + timedelta(minutes=40)).run_once()) == 0
    assert fake.calls == calls


def test_failed_scope_list_keeps_the_last_results(tmp_path):
    e = _engine(tmp_path)
    fake = FakeMicetro()
    asyncio.run(_collector(e, fake).run_once())
    fake.fail_scopes = MicetroError("micetro transport error on /dhcpScopes")
    later = NOW + timedelta(days=1)
    coll = _collector(e, fake, later)
    try:
        asyncio.run(coll.run_once())
        raise AssertionError("a failed scope list must fail the sweep")
    except MicetroError:
        pass
    assert len(_rows(e)) == 3
    assert all(str(r["checked_at"]).startswith("2026-12-09") for r in _rows(e).values())


def test_one_unread_scope_makes_only_its_devices_unknown(tmp_path):
    e = _engine(tmp_path)
    fake = FakeMicetro()
    fake.fail_scope = {"dhcpScopes/134"}
    asyncio.run(_collector(e, fake).run_once())
    rows = _rows(e)
    assert rows[1]["verdict"] == "unknown" and rows[3]["verdict"] == "unknown"
    assert rows[2]["verdict"] == "ok"


# ----------------------------------------------------------------- client ---

def test_client_reads_scope_leases_and_reservations_by_get():
    seen = []

    def handler(req):
        seen.append((req.method, req.url.path))
        if req.url.path.endswith("/leases"):
            return httpx.Response(200, json={"result": {
                "dhcpLeases": [_lease(CAM_MAC, "10.108.18.100")], "totalResults": 1}})
        return httpx.Response(200, json={"result": {
            "dhcpReservations": [_res(CAM_MAC, "10.108.18.100")], "totalResults": 1}})

    c = MicetroClient(url="https://ddi.invalid", username="u", password="p")
    c._new_client = lambda: httpx.AsyncClient(base_url="https://ddi.invalid/mmws/api/v2",
                                              transport=httpx.MockTransport(handler))
    leases = asyncio.run(c.scope_leases("dhcpScopes/134"))
    res = asyncio.run(c.scope_reservations("dhcpScopes/134"))
    assert leases[0]["mac"] == CAM_MAC and res[0]["clientIdentifier"] == CAM_MAC
    assert seen == [("GET", "/mmws/api/v2/dhcpScopes/134/leases"),
                    ("GET", "/mmws/api/v2/dhcpScopes/134/dhcpReservations")]


# -------------------------------------------------------------------- api ---

def test_api_returns_the_stored_check_and_flags_staleness(tmp_path):
    e = _engine(tmp_path)
    real_now = datetime.utcnow()
    asyncio.run(_collector(e, FakeMicetro(), real_now).run_once())
    out = mac_check(3, engine=e, _user=None)
    assert out["checked"] and out["verdict"] == "mismatch" and out["stale"] is False
    assert out["findings"][0]["code"] == "not_in_dhcp"
    with e.begin() as c:
        from sqlalchemy import text
        c.execute(text("UPDATE ddi_mac_checks SET checked_at = :t"),
                  {"t": real_now - timedelta(hours=40)})
    assert mac_check(3, engine=e, _user=None)["stale"] is True
    assert mac_check(99, engine=e, _user=None) == {"device_id": 99, "checked": False}


def test_fleet_list_returns_only_mismatches_of_one_kind(tmp_path):
    e = _engine(tmp_path)
    asyncio.run(_collector(e, FakeMicetro(), datetime.utcnow()).run_once())
    cams = mac_checks(kind="camera", engine=e, _user=None)
    assert [r["name"] for r in cams["rows"]] == ["cam-2"]
    assert cams["rows"][0]["findings"][0]["code"] == "not_in_dhcp"
    assert cams["counts"] == {"not_in_dhcp": 1}
    assert cams["totals"] == {"ok": 1, "mismatch": 1, "unknown": 0}
    assert cams["stale"] is False and cams["checked_at"]
    aps = mac_checks(kind="ap", engine=e, _user=None)
    assert aps["rows"] == [] and aps["totals"]["ok"] == 1


def test_fleet_list_before_any_sweep_is_stale_and_empty(tmp_path):
    out = mac_checks(kind="ap", engine=_engine(tmp_path), _user=None)
    assert out["rows"] == [] and out["checked_at"] is None and out["stale"] is True


# -------------------------------------------------------------- app wiring ---

def _registered(tmp_path, micetro_section):
    from netmon.app import register_tasks
    from netmon.config import load_config
    cfg = load_config(write_config(tmp_path, extra_sections=micetro_section))
    names = []
    sup = SimpleNamespace(register=lambda name, *a, **k: names.append(name))
    app = SimpleNamespace(state=SimpleNamespace(supervisor=sup))
    register_tasks(app, cfg, db.make_engine(f"sqlite:///{tmp_path / 'x.db'}"))
    return names


MICETRO = "[micetro]\nenabled = true\nurl = https://ddi.invalid\nusername = u\npassword = p\n"


def test_task_registered_only_when_enabled(tmp_path):
    assert "ddi_mac_check" not in _registered(tmp_path, MICETRO)
    assert "ddi_mac_check" in _registered(tmp_path, MICETRO + "mac_check_enabled = true\n")
    assert "ddi_mac_check" not in _registered(
        tmp_path, MICETRO.replace("enabled = true", "enabled = false")
        + "mac_check_enabled = true\n")


# -------------------------------------------------------------- migration ---

def test_046_creates_the_table_with_a_rollback_note():
    sql = {m.version: m for m in discover_migrations()}["046"].path.read_text()
    assert "CREATE TABLE IF NOT EXISTS ddi_mac_checks" in sql
    assert "rollback:" in sql and "DROP TABLE IF EXISTS ddi_mac_checks" in sql
