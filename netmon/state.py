"""Shared device_state writer with transition logging, plus the shared
read-side semantics of "is this device up?".

Used by collectors (the poller keeps its own hysteresis-aware path). Upserts the
current value into ``device_state`` (refreshing ``updated_at`` for liveness) and,
when the settled value changes, appends one row to the append-only
``state_events``. A previously-absent state is treated as coming from
``unknown`` so the first observation is itself a recorded transition.

``device_reachable``/``device_down`` live here because more than one API needs
to answer the same question the same way (the site roll-up and the switch
navigator). Duplicating the rules invited them to drift — the
snmp-is-positive-evidence-only subtlety in particular.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Engine

from netmon import db

# Flag columns every caller must select for the helpers below. Keeping the
# projection next to the predicates stops a caller from omitting a dimension
# and silently getting a wrong verdict (the 2026-07-27 false-down bug: the
# flags SQL didn't select `snmp` at all, so the tiebreaker could never fire).
REACHABILITY_FLAGS_SQL = """\
       MAX(CASE WHEN s.dimension = 'ping' AND s.value = 'up' THEN 1 ELSE 0 END) AS ping_up,
       MAX(CASE WHEN s.dimension = 'ping' AND s.value = 'down' THEN 1 ELSE 0 END) AS ping_down,
       MAX(CASE WHEN s.dimension = 'source_status' AND s.value = 'up' THEN 1 ELSE 0 END) AS source_up,
       MAX(CASE WHEN s.dimension = 'source_status' AND s.value = 'down' THEN 1 ELSE 0 END) AS source_down,
       MAX(CASE WHEN s.dimension = 'snmp' AND s.value = 'up' THEN 1 ELSE 0 END) AS snmp_up,
       MAX(CASE WHEN s.device_id IS NULL THEN 0 ELSE 1 END) AS has_state,
       (SELECT COUNT(DISTINCT cx.hardware_id)
             + COUNT(DISTINCT CASE WHEN cx.hardware_id IS NULL THEN x.id END)
          FROM devices x LEFT JOIN cameras cx ON cx.device_id = x.id
         WHERE x.enabled = 1 AND x.mgmt_ip = d.mgmt_ip
           AND d.mgmt_ip IS NOT NULL AND d.mgmt_ip <> '') AS ip_claimants"""


def native_trustworthy(d: dict[str, Any]) -> bool:
    """False when more than one **physical device** claims this ``mgmt_ip``.

    A probe is keyed by address, so when two devices share one the verdict
    cannot say which answered — a decommissioned switch reads ``up`` because
    its replacement responds. The poller refuses to *write* such a verdict, but
    rows written before that guard existed are still in the table, and they are
    exactly the ones that must not be believed: on 2026-07-28 they closed
    alerts for hardware named ``oak-DEAD`` and ``DEAD_AP``.

    **Camera rows of one physical device are not rivals.** Milestone models a
    camera as a channel of a hardware record, and 61 devices here carry more
    than one — an AXIS M3007 panoramic carries eleven. Those eleven share one
    network interface and are up or down together, so counting them as eleven
    claimants refused a verdict that is not in doubt. Claimants are therefore
    counted per physical device (``cameras.hardware_id`` where present, else the
    device row), which leaves the original protection exactly as it was: two
    *different* devices on one address still disagree, and 10.132.18.209 —
    where a Bosch 5000i and 5100i are both registered — is still refused.

    Absent the ``ip_claimants`` column a caller is treated as trustworthy, so
    projections that predate it keep their behaviour.
    """
    return int(d.get("ip_claimants") or 1) <= 1


def device_reachable(d: dict[str, Any]) -> bool:
    """True if the device has a definitive reading in a reachability dimension.

    ``snmp_up`` counts — answering SNMP proves the device is alive. A bare
    ``snmp`` down does not: not answering proves nothing. Native readings on a
    contested address don't count at all (see ``native_trustworthy``), so a
    device whose *only* evidence is a shared-IP probe is honestly ``unknown``.
    """
    native = native_trustworthy(d)
    return bool((native and (d.get("ping_up") or d.get("ping_down") or d.get("snmp_up")))
                or d.get("source_up") or d.get("source_down"))


def device_down(d: dict[str, Any]) -> bool:
    """True if the device is down: native ``ping`` says so, or its source says
    so and no native probe contradicts it.

    The native poller is the tiebreaker (spec 00 / CLAUDE.md §1) — a device
    answering ICMP **or SNMP** is up even when its source reports it
    disconnected. ``ping = down`` stays authoritative over ``snmp = up``: that
    contradiction is one to surface, not to resolve here.

    On a contested address the native reading is discarded entirely, in both
    directions: it can neither mark a device down nor vouch for one. The source
    is then the only evidence, which is the honest fallback.
    """
    if not native_trustworthy(d):
        return bool(d.get("source_down"))
    native_up = d.get("ping_up") or d.get("snmp_up")
    return bool(d.get("ping_down") or (d.get("source_down") and not native_up))


def write_states(
    engine: Engine,
    rows: list[tuple[int, str, str, str, str]],
    event_times: dict[tuple[int, str], datetime] | None = None,
) -> int:
    """Batched :func:`write_state` — same semantics, three statements.

    ``rows`` is ``(device_id, dimension, value, severity, source)``.
    Returns how many values actually changed.

    ``event_times`` optionally gives, per ``(device_id, dimension)``, when the
    source says the change happened (e.g. Milestone's own status time); it is
    used for that row's ``state_events.occurred_at``. ``updated_at`` is always
    now — it is when NetMon last heard, which staleness reads.

    Why this exists: ``write_state`` does a SELECT plus an upsert, each in its
    own transaction, which is fine for a switch sweep and ruinous for a camera
    fleet. The Milestone cycle writes `recording` for 2,662 cameras plus
    `source_status` for as many again and 22 recorders — over 5,000 calls, so
    more than 10,000 round trips, which measured **68 seconds** of a 120-second
    supervisor boundary and timed out 61 of 517 cycles. The HTTP it was blamed
    on totals 21 s.

    The semantics are deliberately identical, including the parts that are easy
    to lose in a batch: a previously-absent state still counts as coming from
    ``unknown`` so a first observation is a recorded transition, and
    ``updated_at`` is refreshed for every row whether or not the value moved,
    because liveness is what the staleness badges read.
    """
    if not rows:
        return 0
    now = datetime.now(timezone.utc)
    # Deduplicate on (device_id, dimension), last write winning, so a caller
    # that writes the same pair twice in one pass cannot produce two conflicting
    # UPDATEs in one executemany.
    latest: dict[tuple[int, str], tuple[int, str, str, str, str]] = {}
    for r in rows:
        latest[(int(r[0]), r[1])] = r

    with engine.begin() as conn:
        keys = list(latest)
        current: dict[tuple[int, str], str] = {}
        # Chunked so the IN-list cannot outgrow the placeholder limit on a
        # fleet-sized write.
        ids = sorted({k[0] for k in keys})
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            ph = ", ".join(f":d{j}" for j in range(len(chunk)))
            for row in conn.execute(
                    text(f"SELECT device_id, dimension, value FROM device_state "
                         f"WHERE device_id IN ({ph})"),
                    {f"d{j}": v for j, v in enumerate(chunk)}):
                current[(int(row[0]), row[1])] = row[2]

        updates, inserts, events = [], [], []
        for key, (dev, dim, value, severity, source) in latest.items():
            payload = {"d": dev, "dim": dim, "value": value,
                       "severity": severity, "source": source, "at": now}
            (updates if key in current else inserts).append(payload)
            old = current.get(key, "unknown")
            if old != value:
                at = (event_times or {}).get(key)
                events.append({**payload, "old": old, "at": at or now})

        if updates:
            conn.execute(text(
                "UPDATE device_state SET value = :value, severity = :severity, "
                "source = :source, updated_at = :at "
                "WHERE device_id = :d AND dimension = :dim"), updates)
        if inserts:
            conn.execute(text(
                "INSERT INTO device_state (device_id, dimension, value, severity, "
                "source, updated_at) VALUES (:d, :dim, :value, :severity, :source, :at)"),
                inserts)
        if events:
            conn.execute(text(
                "INSERT INTO state_events (device_id, dimension, old_value, new_value, "
                "severity, source, occurred_at) "
                "VALUES (:d, :dim, :old, :value, :severity, :source, :at)"), events)
    return len(events)


#: A verdict its source has stopped confirming. Not up, not down: the honest
#: answer is "we last knew X at updated_at" (§4.5). `classify` and every alert
#: rule treat it as absence of a verdict, exactly like `blind`.
STALE = "stale"


def _as_utc(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def mark_stale(engine: Engine, dimension: str, source: str, cutoff: datetime,
               device_ids: set[int] | None = None,
               values: tuple[str, ...] = ("up", "down")) -> list[int]:
    """Flip ``up``/``down`` rows ``source`` last confirmed before ``cutoff`` to ``stale``.

    Unlike :func:`write_states`, ``updated_at`` is **kept**: it is the moment the
    source last vouched for the value, which is exactly what a stale badge has
    to say ("Milestone last confirmed this 51 days ago"). The transition is still
    recorded in ``state_events`` so history shows when the verdict lapsed.

    Without this a reading frozen when its feed died went on rendering as live:
    on 2026-11-19 the Milestone ESS had not answered since 2026-09-29, and 95
    cameras still showed Milestone-down — and drove alerts and automation runs —
    on readings up to two months old.

    ``device_ids`` narrows the sweep (e.g. to cameras); ``values`` are the
    verdicts that can lapse. Returns the device ids flipped.
    """
    ph = ", ".join(f":v{i}" for i in range(len(values)))
    rows = db.fetch_all(
        engine,
        "SELECT device_id, value, updated_at FROM device_state "
        f"WHERE dimension = :dim AND source = :src AND value IN ({ph})",
        {"dim": dimension, "src": source, **{f"v{i}": v for i, v in enumerate(values)}})
    now = datetime.now(timezone.utc)
    lapsed = []
    for r in rows:
        dev = int(r["device_id"])
        if device_ids is not None and dev not in device_ids:
            continue
        at = _as_utc(r["updated_at"])
        if at is None or at < cutoff:
            lapsed.append({"d": dev, "dim": dimension, "old": r["value"], "value": STALE,
                           "severity": "unknown", "source": source, "at": now})
    if not lapsed:
        return []
    with engine.begin() as conn:
        # `value = :old` guards the race with a writer that refreshed the row
        # between the SELECT above and this UPDATE.
        #
        # `updated_at = updated_at` is load-bearing: on MariaDB the column is
        # `ON UPDATE CURRENT_TIMESTAMP`, so leaving it out restamps the row with
        # the server's *local* time — which erased the "last confirmed
        # 2026-09-18" the stale badge exists to show, and read back as a reading
        # six hours old. Naming the column with its own value suppresses the
        # auto-update. SQLite has no such clause, which is why no test caught it.
        conn.execute(text(
            "UPDATE device_state SET value = :value, severity = :severity, "
            "updated_at = updated_at "
            "WHERE device_id = :d AND dimension = :dim AND source = :source AND value = :old"),
            lapsed)
        conn.execute(text(
            "INSERT INTO state_events (device_id, dimension, old_value, new_value, "
            "severity, source, occurred_at) "
            "VALUES (:d, :dim, :old, :value, :severity, :source, :at)"), lapsed)
    return [x["d"] for x in lapsed]


def write_state(
    engine: Engine,
    device_id: int,
    dimension: str,
    value: str,
    severity: str,
    source: str,
) -> bool:
    """Write current state; log an event iff the value changed. Returns changed."""
    now = datetime.now(timezone.utc)
    current = db.fetch_one(
        engine,
        "SELECT value FROM device_state WHERE device_id = :d AND dimension = :dim",
        {"d": device_id, "dim": dimension},
    )
    old = current["value"] if current else "unknown"

    db.upsert(
        engine,
        "device_state",
        {"device_id": device_id, "dimension": dimension},
        {"value": value, "severity": severity, "source": source, "updated_at": now},
    )

    if old != value:
        db.execute(
            engine,
            "INSERT INTO state_events "
            "(device_id, dimension, old_value, new_value, severity, source, occurred_at) "
            "VALUES (:d, :dim, :old, :new, :sev, :src, :at)",
            {"d": device_id, "dim": dimension, "old": old, "new": value,
             "sev": severity, "src": source, "at": now},
        )
        return True
    return False
