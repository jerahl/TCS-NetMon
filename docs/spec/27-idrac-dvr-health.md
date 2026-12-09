# Spec 27 — iDRAC hardware health for the DVRs (recording servers)

**Status:** built 2026-11-30 on `claude/idrac-dvr-health`. Default-off (`[idrac] enabled = false`); alert rules seeded disabled.
**Decision:** owner, 2026-11-30 — a **narrow carve-out** from CLAUDE.md §2 ("Server monitoring … iDRAC … Zabbix keeps this"). The carve-out covers the Dell iDRAC9 of the **Milestone recording servers only**. Nutanix, Linux/Windows agents, BIND and every other server stay in Zabbix.

## 1. Why

The Recording Servers tab has said since spec 20 that "Numeric CPU, memory, disk and RAID need WinRM access to the recorders". Milestone's Events/State verdicts tell us the VMS service is unhappy; they do not tell us that the RAID6 array under 108 TB of evidence has a failed drive. The recorders are BCD-built Dell PowerEdge 14G servers with iDRAC9. The iDRAC answers that question directly, read-only, without touching Windows.

Validated against NHS-BCD-DVR (iDRAC 10.132.0.7) on 2026-11-30 on **both** iDRAC 4.40.40.00 and 7.00.00.185: same payload shape, no code change needed across the upgrade.

## 2. Source and calls

DMTF Redfish on the iDRAC (`https://<idrac>/redfish/v1/…`), HTTP Basic auth with a **read-only iDRAC account**, GET only. Dell reference: <https://developer.dell.com/apis/2978/versions/5.xx/openapi.yaml>.

| Call | Used for |
|---|---|
| `GET /redfish/v1/Systems/System.Embedded.1` | HostName (the join key), service tag (`SKU`), model, BIOS, power state, system `HealthRollup`, CPU/memory summary health |
| `GET /redfish/v1/Managers/iDRAC.Embedded.1` | iDRAC firmware version |
| `GET /redfish/v1/Systems/System.Embedded.1/Storage?$expand=*($levels=1)` | Controllers (falls back to per-member GETs if `$expand` is refused) |
| `GET <drive @odata.id>` per drive | Health, state, `FailurePredicted`, `PredictedMediaLifeLeftPercent` |
| `GET <controller>/Volumes?$expand=*($levels=1)` | Virtual disks: RAID type, capacity, health |
| `GET /redfish/v1/Chassis/System.Embedded.1/Power` | PSU health, consumed watts |
| `GET /redfish/v1/Chassis/System.Embedded.1/Thermal` | Fan/temperature health, inlet temperature |
| `GET /redfish/v1/Managers/iDRAC.Embedded.1/LogServices/Sel/Entries` | Last 10 non-OK SEL entries (descriptive only) |

About 25 GETs per recorder (dominated by one per drive), 22 recorders, every 10 min by default. Concurrency is capped (`concurrency = 4`) so a slow iDRAC cannot stall the cycle.

**SNMP is deliberately not used in v1.** The standalone test also walked IDRAC-MIB (global/storage status, physical/virtual disk tables) and it agreed with Redfish. It adds a second credential for no new fact. It can be added later as a cross-check if Redfish proves flaky.

## 3. Matching an iDRAC to a recorder

Config lists iDRAC addresses only (`[idrac] hosts`). The iDRAC reports the OS hostname in `Systems/…/HostName` (for example `NHS-BCD-DVR.tcs.tusc.k12.al.us`). The collector matches it, case-insensitively, against `recording_servers.hostname` and then `devices.name`. If the full name doesn't match, it falls back to the short name (first label). A short name of exactly 15 characters is also tried as a prefix, because the iDRAC can report the Windows NetBIOS-truncated name (`ARC-DVR-MILESTO` for `ARC-DVR-MILESTONE`); this, like the short-name step, must be unambiguous. An iDRAC that reports no hostname at all (seen on NMS) is pinned with `[idrac] map = <iDRAC address>=<recorder name>`, which replaces the reported name for that address and goes through the same matching. An iDRAC whose hostname matches no recorder is **not** guessed. It is listed under `unmatched` in the `idrac.overview` snapshot so the operator can see it.

The match is remembered in `server_hardware.idrac_host`. So when an iDRAC stops answering, the collector still knows which recorder to mark `blind`.

## 4. Data model — migration 044

* **`server_hardware`**: one row per matched recorder (`device_id` PK → `devices`). Holds descriptive facts (service tag, model, BIOS, iDRAC firmware, power state, per-subsystem health, drive/volume counts, inlet temperature, watts). `detail` holds JSON (drives, volumes, PSUs, bad fans/temps, recent SEL) for the drill-down. Replace-on-refresh, `updated_at` on every row, no history.
* **`hardware`** is a new dimension in `device_state`, `state_events` and `alert_rules` (all three ENUMs, as migration 024 did for `reachability`). The fourth place is `netmon.models.schemas.Dimension`.
* Two alert rules, seeded **`enabled = 0`**: `recorder_hardware_critical` (crit) and `recorder_hardware_degraded` (warn), both scoped to `recording_server`.

## 5. The `hardware` verdict

Worst of: system `HealthRollup`, CPU, memory, every storage controller, every drive (plus `FailurePredicted` → at least warn), every volume, every PSU, fan and temperature. Redfish `OK` → `ok`/ok, `Warning` → `degraded`/warn, `Critical` → `critical`/crit. A powered-off server is `critical`. Missing health on a component is ignored, not treated as OK or bad. An AHCI controller with no health of its own is normal.

**The SEL does not feed the verdict.** On the test recorder the two newest Critical SEL entries were from 2025-09 and 2021. The SEL is a log, not a state, so it is shown and never alerted on. This is the same reasoning as the ESS "Service Available Critical" in spec 20.

**Blind:** if an iDRAC errors or times out, its last matched recorder gets `hardware = blind`/warn, and the previous `server_hardware` row stays visible with its old `updated_at` (§4.5). If every iDRAC fails, the cycle raises so `collector_health` shows the failure.

## 6. UI

The Recording Servers tab gains a **Hardware** column (verdict dot + `n/m drives`, RAID summary in the tooltip). It also gains a **Hardware (iDRAC)** card listing each recorder's service tag, model, firmware, power, inlet temperature, problem components and recent SEL. Rows show their age. A recorder with no iDRAC configured shows "—", never green.

## 7. Config

```ini
[idrac]
enabled = false
hosts = 10.132.0.7          ; comma/space/newline separated iDRAC addresses
user = REPLACE_WITH_READONLY_IDRAC_USER
pass = REPLACE_WITH_PASSWORD
verify_ssl = false          ; iDRACs ship self-signed certs
map =                       ; optional host=recorder pins, comma separated
interval_s = 600
timeout_s = 20              ; per request
concurrency = 4
```

## 8. Rollback

`[idrac] enabled = false` stops polling and nothing else changes. To remove it fully, run the rollback block in `migrations/044_idrac_hardware.sql`.

## 9. Checklist

- [x] Spec + CLAUDE.md carve-out
- [x] Migration 044 (table, dimension ENUMs, disabled rules)
- [x] `idrac_client.py` + `idrac.py` collector, `--once|--loop`
- [x] Config section, supervisor registration
- [x] `/api/surveillance/servers` hardware columns + `/api/surveillance/hardware`
- [x] Recording Servers tab column + Hardware card
- [x] Fixture-based parse tests (sanitized from the 2026-11-30 capture)
- [ ] Owner: create a read-only iDRAC user on each recorder, add `[idrac]` to `/etc/netmon/netmon.conf`, apply migration 044, enable
- [ ] Owner: after a clean shadow week, enable the two rules

## Next session

- Fill `hosts` with the other 21 recorders' iDRAC addresses once known.
- Consider an IDRAC-MIB SNMP cross-check only if Redfish proves unreliable.
