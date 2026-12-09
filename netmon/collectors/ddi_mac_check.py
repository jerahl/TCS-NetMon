"""Nightly DHCP MAC check for APs and cameras (docs/spec/29-ddi-mac-check.md).

Reads every DHCP scope's leases and reservations from Micetro (~523 GETs, under
a minute) and compares them with the MAC NetMon holds for each AP (XIQ) and
camera (Milestone) at its IP. Results go to ``ddi_mac_checks``; the AP and
camera detail pages read that table. GET only, like the rest of the Micetro
client.

The comparison is the pure function ``evaluate`` so it can be tested without a
source. "Could not tell" is always ``unknown``, never a mismatch (spec 29 §3).
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy.engine import Engine

from netmon import db
from netmon.collectors.base import Collector, run_standalone
from netmon.collectors.micetro import _truthy
from netmon.collectors.micetro_client import MicetroClient, MicetroError
from netmon.macmatch import mac_norm

log = logging.getLogger("netmon.collectors.ddi_mac_check")

#: A sweep is due at ``hour`` only if the last one is older than this, so a
#: restart inside the hour does not sweep twice.
MIN_GAP = timedelta(hours=12)

#: Lease expiry format as Micetro returns it, e.g. ``12/14/2026 7:06:40 PM``.
_LEASE_FMT = "%m/%d/%Y %I:%M:%S %p"

DEVICES_SQL = """
SELECT d.id AS device_id, 'ap' AS kind, COALESCE(a.ip, d.mgmt_ip) AS ip, a.mgmt_mac AS mac
FROM devices d JOIN ap_details a ON a.device_id = d.id
UNION ALL
SELECT d.id AS device_id, 'camera' AS kind, COALESCE(c.ip, d.mgmt_ip) AS ip, c.mac AS mac
FROM devices d JOIN cameras c ON c.device_id = d.id
"""


# ------------------------------------------------------------------- pure ---

def colon_mac(bare: str | None) -> str | None:
    """``aabbccddeeff`` → ``aa:bb:cc:dd:ee:ff``; anything else unchanged."""
    if bare and len(bare) == 12:
        return ":".join(bare[i:i + 2] for i in range(0, 12, 2))
    return bare


def _full_mac(raw: Any) -> str | None:
    """Bare lowercase hex for a complete MAC, else None."""
    m = mac_norm(str(raw or ""))
    return m if m and len(m) == 12 else None


def lease_current(expiry: Any, now: datetime) -> bool:
    """True unless the lease has a parseable expiry in the past.

    ``NEVER EXPIRES`` (reservations) and anything unparseable count as current:
    the check must not invent a vacancy from a format it does not understand.
    """
    try:
        return datetime.strptime(str(expiry or "").strip(), _LEASE_FMT) >= now
    except ValueError:
        return True


class ScopeIndex:
    """Lease and reservation facts gathered from every scope that was read."""

    def __init__(self) -> None:
        self.nets: list[tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, dict]] = []
        self.failed: set[str] = set()                    # scope refs that failed to read
        self.by_ip: dict[str, list[dict]] = {}           # ip -> [{mac, kind, name}]
        self.reserved_at: dict[str, set[str]] = {}       # mac -> {ip}
        self.leased_at: dict[str, set[str]] = {}         # mac -> {ip}, current leases

    def add_scope(self, scope: dict) -> None:
        try:
            net = ipaddress.ip_network(str(scope.get("range") or ""), strict=False)
        except ValueError:
            return
        self.nets.append((net, scope))

    def scope_of(self, ip: str) -> dict | None:
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return None
        hits = [(net, s) for net, s in self.nets if addr in net]
        # Most specific first, should scopes ever overlap.
        return max(hits, key=lambda h: h[0].prefixlen)[1] if hits else None

    def add_leases(self, leases: list[dict], now: datetime) -> None:
        for lease in leases:
            ip, mac = str(lease.get("address") or "").strip(), _full_mac(lease.get("mac"))
            if ip and mac and lease_current(lease.get("lease"), now):
                self.by_ip.setdefault(ip, []).append(
                    {"mac": mac, "kind": "lease", "name": lease.get("name")})
                self.leased_at.setdefault(mac, set()).add(ip)

    def add_reservations(self, reservations: list[dict]) -> None:
        for res in reservations:
            mac = _full_mac(res.get("clientIdentifier"))
            if not mac:
                continue
            for ip in res.get("addresses") or []:
                ip = str(ip).strip()
                if ip:
                    self.by_ip.setdefault(ip, []).append(
                        {"mac": mac, "kind": "reservation", "name": res.get("name")})
                    self.reserved_at.setdefault(mac, set()).add(ip)


def evaluate(dev: dict, idx: ScopeIndex) -> dict:
    """One device's verdict and findings (spec 29 §3)."""
    ip = str(dev.get("ip") or "").strip()
    mac = _full_mac(dev.get("mac"))
    out = {"verdict": "unknown", "findings": [], "scope_name": None}
    if not ip or not mac:
        missing = "IP" if not ip else "MAC"
        out["findings"] = [{"code": "no_netmon_data",
                            "detail": f"NetMon has no {missing} for this device"}]
        return out

    scope = idx.scope_of(ip)
    if scope is not None:
        out["scope_name"] = scope.get("name") or scope.get("range")
        if scope.get("ref") in idx.failed:
            out["findings"] = [{"code": "scope_unread",
                                "detail": f"Micetro scope {out['scope_name']} could not be read"}]
            return out

    findings: list[dict] = []
    here = idx.by_ip.get(ip, [])
    others = sorted({h["mac"] for h in here if h["mac"] != mac})
    reserved_here = any(h["mac"] == mac and h["kind"] == "reservation" for h in here)
    elsewhere = sorted(idx.reserved_at.get(mac, set()) - {ip})

    if not here:
        findings.append({"code": "not_in_dhcp",
                         "detail": f"DHCP has no lease or reservation for {ip}"})
    elif others:
        names = ", ".join(sorted({h["name"] for h in here if h["mac"] != mac and h["name"]}))
        findings.append({"code": "ip_other_mac",
                         "detail": f"DHCP has {ip} assigned to "
                                   + ", ".join(colon_mac(o) for o in others)
                                   + (f" ({names})" if names else "")})
    # Where this MAC actually is, when it is not at NetMon's IP: usually the
    # device moved or NetMon's IP is stale. Context for the two findings that
    # say "not here", not a finding of its own.
    lease_ips = sorted(idx.leased_at.get(mac, set()) - {ip})
    if lease_ips:
        for f in findings:
            if f["code"] in ("not_in_dhcp", "ip_other_mac"):
                f["detail"] += "; this MAC has a lease on " + ", ".join(lease_ips)
    if elsewhere:
        findings.append({"code": "reserved_elsewhere",
                         "detail": "This MAC is reserved for " + ", ".join(elsewhere)})
    if (dev.get("kind") == "camera" and not reserved_here
            and not any(f["code"] in ("not_in_dhcp", "reserved_elsewhere") for f in findings)):
        findings.append({"code": "no_reservation",
                         "detail": f"No DHCP reservation for this MAC at {ip}"})

    out["findings"] = findings
    out["verdict"] = "mismatch" if findings else "ok"
    return out


def sweep_due(last: datetime | None, now_local: datetime, hour: int,
              now_utc: datetime) -> bool:
    """Spec 29 §4: never swept, or the nightly hour with the last sweep >12h old."""
    if last is None:
        return True
    return now_local.hour == hour and now_utc - last >= MIN_GAP


# -------------------------------------------------------------- collector ---

class DdiMacCheckCollector(Collector):
    name = "ddi_mac_check"
    interval_s = 3600.0
    timeout_s = 600.0

    def __init__(self, engine: Engine, client: Any, hour: int = 2,
                 concurrency: int = 4, clock=None) -> None:
        super().__init__(engine)
        self.client = client
        self.hour = max(0, min(23, int(hour)))
        self.concurrency = max(1, int(concurrency))
        #: Returns (now_local, now_utc_naive); injectable for tests.
        self._clock = clock or (lambda: (datetime.now(),
                                         datetime.now(timezone.utc).replace(tzinfo=None)))

    @classmethod
    def from_config(cls, engine: Engine, cfg) -> "DdiMacCheckCollector":
        src = cfg.sources.get("micetro")
        s = src.settings if src else {}
        client = MicetroClient(
            url=(s.get("url") or "").strip(),
            username=(s.get("username") or "").strip(),
            password=s.get("password") or "",
            verify_ssl=_truthy(s.get("verify_ssl", "true")),
            page_size=int(s.get("page_size") or 500),
        )
        return cls(engine, client,
                   hour=int(s.get("mac_check_hour") or 2),
                   concurrency=int(s.get("mac_check_concurrency") or 4))

    def _last_sweep(self) -> datetime | None:
        row = db.fetch_one(self.engine, "SELECT MAX(checked_at) AS t FROM ddi_mac_checks")
        t = (row or {}).get("t")
        if isinstance(t, str):
            t = datetime.fromisoformat(t)
        return t

    async def _read_scopes(self, now: datetime) -> ScopeIndex:
        idx = ScopeIndex()
        scopes = await self.client.dhcp_scopes()       # failure here fails the sweep
        for s in scopes:
            idx.add_scope(s)
        sem = asyncio.Semaphore(self.concurrency)

        async def one(scope: dict) -> None:
            ref = scope.get("ref")
            if not ref:
                return
            async with sem:
                try:
                    leases = await self.client.scope_leases(ref)
                    reservations = await self.client.scope_reservations(ref)
                except MicetroError as exc:
                    log.warning("ddi_mac_check: scope %s unread: %s", ref, exc)
                    idx.failed.add(ref)
                    return
            idx.add_leases(leases, now)
            idx.add_reservations(reservations)

        await asyncio.gather(*(one(s) for s in scopes))
        return idx

    async def sweep(self) -> int:
        now_local, now_utc = self._clock()
        session = getattr(self.client, "session", None)
        if session is not None:
            async with session():
                idx = await self._read_scopes(now_local)
        else:
            idx = await self._read_scopes(now_local)
        if idx.failed:
            # Reserved-elsewhere can only be claimed where it was seen; spec 29 §3.
            log.warning("ddi_mac_check: %d of %d scopes unread", len(idx.failed), len(idx.nets))

        rows = []
        for dev in db.fetch_all(self.engine, DEVICES_SQL):
            res = evaluate(dev, idx)
            rows.append({
                "device_id": dev["device_id"], "kind": dev["kind"],
                "ip": (dev.get("ip") or None),
                "mac": colon_mac(_full_mac(dev.get("mac"))) or dev.get("mac"),
                "verdict": res["verdict"], "findings": json.dumps(res["findings"]),
                "scope_name": res["scope_name"], "checked_at": now_utc, "updated_at": now_utc,
            })
        db.replace_rows(self.engine, "ddi_mac_checks", ["device_id"], rows)
        bad = sum(1 for r in rows if r["verdict"] == "mismatch")
        log.info("ddi_mac_check: %d devices, %d mismatch, %d unknown, %d scopes unread",
                 len(rows), bad, sum(1 for r in rows if r["verdict"] == "unknown"),
                 len(idx.failed))
        return len(rows)

    async def run_once(self) -> int:
        now_local, now_utc = self._clock()
        if not sweep_due(self._last_sweep(), now_local, self.hour, now_utc):
            return 0
        return await self.sweep()


class _ForceSweep(DdiMacCheckCollector):
    """``--once`` from the command line always sweeps, whatever the hour."""

    async def run_once(self) -> int:
        return await self.sweep()


def _build(engine: Engine, cfg) -> DdiMacCheckCollector:
    c = DdiMacCheckCollector.from_config(engine, cfg)
    forced = _ForceSweep(engine, c.client, hour=c.hour, concurrency=c.concurrency)
    return forced


if __name__ == "__main__":  # python -m netmon.collectors.ddi_mac_check --once
    raise SystemExit(run_standalone(_build))
