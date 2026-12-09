"""iDRAC collector — recorder hardware health (spec 27; dimension `hardware`).

Polls the iDRAC9 of each Milestone recording server over Redfish (GET only),
matches it to the recorder by the OS hostname the iDRAC reports (or the
``[idrac] map`` pin for that address), and writes:

  * ``server_hardware``  descriptive facts + ``detail`` JSON (replace-on-refresh)
  * ``device_state``     dimension ``hardware`` = ok | degraded | critical | blind
  * ``snapshot_cache``   ``idrac.overview`` (configured / matched / unmatched / failed)

Scope is the DVRs only (owner carve-out, 2026-11-30). The SEL is shown, never
fed into the verdict: it is a log, and old Critical entries are normal.

    python -m netmon.collectors.idrac --once|--loop
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.engine import Engine

from netmon import db
from netmon.collectors.base import Collector, run_standalone
from netmon.collectors.idrac_client import SEL_KEEP, IdracClient, IdracError
from netmon.config import Config
from netmon.snapshots import write_snapshot
from netmon.state import write_state

log = logging.getLogger("netmon.collectors.idrac")

SOURCE = "idrac"
DIMENSION = "hardware"
SNAPSHOT_KEY = "idrac.overview"

# Redfish Status.Health → rank. Anything else (None, "") is "no opinion".
_RANK = {"OK": 0, "Warning": 1, "Critical": 2}
_VERDICT = {0: ("ok", "ok"), 1: ("degraded", "warn"), 2: ("critical", "crit")}


def _truthy(v: Any) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def parse_hosts(raw: str) -> list[str]:
    """Comma / whitespace / newline separated list, de-duplicated, order kept."""
    return list(dict.fromkeys(h for h in re.split(r"[\s,;]+", raw or "") if h))


def _health(obj: dict | None) -> str | None:
    st = (obj or {}).get("Status") or {}
    return st.get("HealthRollup") or st.get("Health") or None


def _model(system: dict) -> str | None:
    """BCD/OEM-branded iDRACs blank Model; fall back to the Dell OEM descriptors."""
    m = (system.get("Model") or "").strip()
    if m:
        return m
    d = ((system.get("Oem") or {}).get("Dell") or {}).get("DellSystem") or {}
    parts = [d.get("SystemGeneration"),
             f"{d['ChassisSystemHeightUnit']}U" if d.get("ChassisSystemHeightUnit") else None,
             f"SystemID {d['SystemID']}" if d.get("SystemID") else None]
    parts = [p for p in parts if p]
    return ("OEM " + " ".join(parts)) if parts else None


def parse(raw: dict[str, Any]) -> dict[str, Any]:
    """Pure: Redfish documents (from IdracClient.fetch) → one hardware record."""
    system = raw.get("system") or {}
    manager = raw.get("manager") or {}
    problems: list[str] = []
    worst = 0

    def consider(label: str, health: str | None, floor: int = 0) -> None:
        nonlocal worst
        rank = max(_RANK.get(health or "", 0), floor)
        if rank:
            problems.append(f"{label}: {health or 'predicted failure'}")
        worst = max(worst, rank)

    sys_health = _health(system)
    consider("System", sys_health)
    consider("CPU", _health(system.get("ProcessorSummary")))
    consider("Memory", _health(system.get("MemorySummary")))
    power_state = system.get("PowerState")
    if power_state and power_state != "On":
        problems.append(f"Power state: {power_state}")
        worst = 2

    drives, volumes, ctl_ranks = [], [], []
    for block in raw.get("storage") or []:
        ctl = block.get("controller") or {}
        h = _health(ctl)
        if h:
            ctl_ranks.append(_RANK.get(h, 0))
        consider(f"Controller {ctl.get('Id')}", h)
        for d in block.get("drives") or []:
            predicted = bool(d.get("FailurePredicted"))
            rec = {
                "name": d.get("Name") or d.get("Id"),
                "model": (d.get("Model") or "").strip() or None,
                "serial": (d.get("SerialNumber") or "").strip() or None,
                "capacity_gb": round((d.get("CapacityBytes") or 0) / 1e9) or None,
                "media": d.get("MediaType"),
                "health": _health(d),
                "state": (d.get("Status") or {}).get("State"),
                "predicted_failure": predicted,
                "life_left_pct": d.get("PredictedMediaLifeLeftPercent"),
            }
            drives.append(rec)
            consider(f"Drive {rec['name']}", rec["health"], floor=1 if predicted else 0)
        for v in block.get("volumes") or []:
            rec = {
                "name": v.get("Name") or v.get("Id"),
                "raid": v.get("RAIDType") or v.get("VolumeType"),
                "capacity_tb": round((v.get("CapacityBytes") or 0) / 1e12, 2),
                "health": _health(v),
            }
            volumes.append(rec)
            consider(f"Volume {rec['name']}", rec["health"])

    power = raw.get("power") or {}
    psus = [{"name": p.get("Name"), "health": _health(p), "watts_out": p.get("PowerOutputWatts")}
            for p in power.get("PowerSupplies") or []]
    for p in psus:
        consider(p["name"] or "PSU", p["health"])
    watts = ((power.get("PowerControl") or [{}])[0] or {}).get("PowerConsumedWatts")

    thermal = raw.get("thermal") or {}
    fans_bad = temps_bad = 0
    for f in thermal.get("Fans") or []:
        if _RANK.get(_health(f) or "", 0):
            fans_bad += 1
        consider(f.get("Name") or "Fan", _health(f))
    inlet = None
    for t in thermal.get("Temperatures") or []:
        if inlet is None and "inlet" in (t.get("Name") or "").lower():
            inlet = t.get("ReadingCelsius")
        if _RANK.get(_health(t) or "", 0):
            temps_bad += 1
        consider(t.get("Name") or "Temperature", _health(t))

    sel = [{"time": e.get("Created"), "severity": e.get("Severity"), "message": e.get("Message")}
           for e in (raw.get("sel") or {}).get("Members") or []
           if e.get("Severity") not in (None, "OK")][:SEL_KEEP]

    verdict, severity = _VERDICT[worst]
    storage_rank = max([*ctl_ranks,
                        *(_RANK.get(d["health"] or "", 0) for d in drives),
                        *(_RANK.get(v["health"] or "", 0) for v in volumes)], default=None)
    storage_health = None if storage_rank is None else ("OK", "Warning", "Critical")[storage_rank]
    return {
        "reported_hostname": (system.get("HostName") or "").strip() or None,
        "service_tag": (system.get("SKU") or "").strip() or None,
        "model": _model(system),
        "bios_version": system.get("BiosVersion"),
        "idrac_firmware": manager.get("FirmwareVersion"),
        "power_state": power_state,
        "verdict": verdict,
        "severity": severity,
        "system_health": sys_health,
        "storage_health": storage_health,
        "drives_total": len(drives),
        "drives_bad": sum(1 for d in drives if _RANK.get(d["health"] or "", 0)),
        "drives_predicted": sum(1 for d in drives if d["predicted_failure"]),
        "volumes_bad": sum(1 for v in volumes if _RANK.get(v["health"] or "", 0)),
        "psus_bad": sum(1 for p in psus if _RANK.get(p["health"] or "", 0)),
        "fans_bad": fans_bad,
        "temps_bad": temps_bad,
        "inlet_temp_c": inlet,
        "power_watts": watts,
        "detail": {"drives": drives, "volumes": volumes, "psus": psus,
                   "problems": problems, "sel": sel},
    }


def _norm(name: str | None) -> str:
    return (name or "").strip().lower().rstrip(".")


# Windows caps the NetBIOS computer name at 15 characters, and the iDRAC can
# report that truncated name (ARC-DVR-MILESTO for ARC-DVR-MILESTONE).
NETBIOS_MAX = 15


def parse_map(raw: str) -> dict[str, str]:
    """``[idrac] map``: ``host = recorder`` pairs, comma / newline separated.
    Pins an iDRAC to a recorder when the hostname it reports is blank or wrong."""
    out: dict[str, str] = {}
    for part in re.split(r"[,\n]+", raw or ""):
        if "=" in part:
            host, name = (x.strip() for x in part.split("=", 1))
            if host and name:
                out[host] = name
    return out


def match_recorder(reported: str | None, registry: list[dict]) -> int | None:
    """Full-name match on recording_servers.hostname / devices.name, then the
    short name, then a 15-character NetBIOS-truncated short name as a prefix.
    Ambiguous names match nothing — never guess."""
    full = _norm(reported)
    if not full:
        return None
    for r in registry:
        if full in (_norm(r.get("hostname")), _norm(r.get("name"))):
            return int(r["id"])
    short = full.split(".")[0]
    shorts = [(int(r["id"]), _norm(n).split(".")[0])
              for r in registry for n in (r.get("hostname"), r.get("name")) if n]
    hits = {i for i, n in shorts if n == short}
    if not hits and len(short) == NETBIOS_MAX:
        hits = {i for i, n in shorts if len(n) > NETBIOS_MAX and n.startswith(short)}
    return hits.pop() if len(hits) == 1 else None


_ROW_COLS = ("reported_hostname", "service_tag", "model", "bios_version", "idrac_firmware",
             "power_state", "verdict", "system_health", "storage_health", "drives_total",
             "drives_bad", "drives_predicted", "volumes_bad", "psus_bad", "fans_bad",
             "temps_bad", "inlet_temp_c", "power_watts")


class IdracCollector(Collector):
    name = "idrac"

    def __init__(self, engine: Engine, client: IdracClient, hosts: list[str],
                 interval_s: float = 600.0, concurrency: int = 4,
                 pins: dict[str, str] | None = None) -> None:
        super().__init__(engine)
        self.client = client
        self.hosts = hosts
        self.pins = pins or {}
        self.interval_s = interval_s
        self.timeout_s = max(120.0, interval_s * 0.8)
        self.concurrency = max(1, concurrency)

    @classmethod
    def from_config(cls, engine: Engine, cfg: Config) -> "IdracCollector":
        t = cfg.sources.get("idrac")
        s = t.settings if t else {}
        hosts = parse_hosts(s.get("hosts", ""))
        if not hosts:
            raise IdracError("[idrac] hosts is empty — list the recorders' iDRAC addresses")
        client = IdracClient(user=(s.get("user") or "").strip(), password=s.get("pass") or "",
                             verify_ssl=_truthy(s.get("verify_ssl", "false")),
                             timeout=float(s.get("timeout_s") or 20))
        return cls(engine, client, hosts, interval_s=float(s.get("interval_s") or 600),
                   concurrency=int(s.get("concurrency") or 4),
                   pins=parse_map(s.get("map", "")))

    def _registry(self) -> list[dict]:
        return db.fetch_all(
            self.engine,
            "SELECT d.id, d.name, rs.hostname FROM devices d "
            "LEFT JOIN recording_servers rs ON rs.device_id = d.id "
            "WHERE d.device_type = 'recording_server' AND d.enabled = 1")

    async def _poll(self, host: str, sem: asyncio.Semaphore) -> tuple[str, dict | None, str | None]:
        async with sem:
            try:
                return host, await self.client.fetch(host), None
            except Exception as exc:  # one dead iDRAC must not sink the cycle
                log.warning("idrac %s failed: %r", host, exc)
                return host, None, str(exc)[:300]

    async def run_once(self) -> int:
        registry = self._registry()
        known = {r["idrac_host"]: int(r["device_id"]) for r in db.fetch_all(
            self.engine, "SELECT device_id, idrac_host FROM server_hardware")}
        sem = asyncio.Semaphore(self.concurrency)
        results = await asyncio.gather(*(self._poll(h, sem) for h in self.hosts))

        now = datetime.now(timezone.utc)
        written = 0
        failed, unmatched, matched = [], [], []
        for host, raw, err in results:
            if raw is None:
                failed.append({"host": host, "error": err})
                if host in known:  # last-known recorder goes blind; its row stays, aging
                    write_state(self.engine, known[host], DIMENSION, "blind", "warn", SOURCE)
                continue
            rec = parse(raw)
            pin = self.pins.get(host)
            device_id = match_recorder(pin or rec["reported_hostname"], registry)
            if device_id is None:
                miss = {"host": host, "reported_hostname": rec["reported_hostname"],
                        "service_tag": rec["service_tag"]}
                if pin:
                    miss["pinned_to"] = pin  # the [idrac] map entry names no recorder
                unmatched.append(miss)
                continue
            # A re-addressed iDRAC or a swapped recorder: one row per host, one per device.
            db.execute(self.engine,
                       "DELETE FROM server_hardware WHERE (idrac_host = :h AND device_id <> :d) "
                       "OR (device_id = :d AND idrac_host <> :h)", {"h": host, "d": device_id})
            values = {c: rec[c] for c in _ROW_COLS}
            values.update(idrac_host=host, detail=json.dumps(rec["detail"]), updated_at=now)
            db.upsert(self.engine, "server_hardware", {"device_id": device_id}, values)
            write_state(self.engine, device_id, DIMENSION, rec["verdict"], rec["severity"], SOURCE)
            matched.append({"host": host, "device_id": device_id, "verdict": rec["verdict"]})
            written += 1

        # An iDRAC removed from config stops being reported, rather than aging forever.
        for host, device_id in known.items():
            if host not in self.hosts:
                db.execute(self.engine, "DELETE FROM server_hardware WHERE idrac_host = :h", {"h": host})
                db.execute(self.engine, "DELETE FROM device_state WHERE device_id = :d "
                                        "AND dimension = :dim", {"d": device_id, "dim": DIMENSION})

        write_snapshot(self.engine, SNAPSHOT_KEY,
                       {"configured": len(self.hosts), "matched": matched,
                        "unmatched": unmatched, "failed": failed},
                       SOURCE, ok=len(failed) < len(self.hosts))
        if self.hosts and len(failed) == len(self.hosts):
            raise IdracError(f"all {len(failed)} iDRAC(s) failed; first: {failed[0]['error']}")
        return written


def main(argv: list[str] | None = None) -> int:
    try:
        return run_standalone(lambda engine, cfg: IdracCollector.from_config(engine, cfg), argv)
    except IdracError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
