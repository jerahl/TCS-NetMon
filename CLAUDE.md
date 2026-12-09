# TCS NetMon — Claude Code Project Brief

**Version:** 2.0 (standalone-scope revision, July 2026 — see `docs/spec/11-standalone-scope.md`; supersedes v1.0 / plan v0.2)
**Audience:** Claude Code sessions building this project. Read this file fully before writing any code.
**Owner context:** Solo network/systems administrator; development happens in short sessions (6–10 hrs/week total). Every session must leave the repo in a working, committed, documented state.

---

## 1. What this project is

**NetMon is the standalone version of ZabbixCustomDashboard** (`jerahl/ZabbixCustomDashboard`, mirrored in `reference/`): the same operational dashboards the district runs today as a Zabbix frontend module — Global, Switches, Wireless/XIQ, AP Detail, PacketFence, Surveillance, VoIP, Events/Problems, Search, Site Map, NetMon Status — served from NetMon's own database, fed by its own read-only collectors and SNMP sweeps, with its own alerting. **No Zabbix at runtime.**

The data strategy is unchanged from v1.0 where a source platform already has the answer — federate it rather than re-poll ~2,600 devices:

| Domain | Authoritative source | Collector pulls |
|---|---|---|
| Switching & wireless | ExtremeCloud IQ (REST, bearer token) | Device up/down, detail/radio/client cycles, firmware |
| NAC / endpoints | PacketFence (REST `/api/v1/…`) | Node inventory, connection state, auth events, quarantine |
| Config management | rConfig (API) | Backup freshness, backup metadata |
| Voice | 3CX (v20 REST) | Trunk registration, extensions, system status |
| Surveillance | Milestone XProtect (Config API + Events/State WebSocket) | Camera/recording state, RS health, storage, alarms |
| DNS / DHCP / IPAM | Micetro (BlueCat / Men&Mice, REST `/mmws/api/v2`) | **On-demand** (D12, spec 21 §7b): `/api/ddi/resolve?ip=\|mac=` at search time, plus an unscheduled `--once` for DHCP scope utilization. **One scheduled exception** (owner, 2026-12-09, spec 29): a nightly AP/camera DHCP MAC check, ~523 GETs, `[micetro] mac_check_enabled` default off |

Three things the sources can *not* provide are NetMon's own collection:

1. **The native poller** — ground truth against registered management IPs: ICMP up/down (`fping` sweep, 60s) and SNMP-responding (`snmpget` sysUpTime, 5 min). Tiebreaker when a source disagrees with reality; canary when a source platform is unreachable.
2. **SNMP inventory sweeps** *(✅ D6 approved 2026-07-15, built as Phase 10.1; spec 10 §4, spec 11 §5)* — read-only `snmpbulkwalk` subprocess sweeps of the switch fleet (ports/PoE, FDB, LLDP, VLANs, stack/env). The ZCD switch experience (port faceplates, FDB⋈PF identity pane) came from Zabbix's direct SNMP polling, which no federated source replaces — this is **core scope**, not an enhancement.
3. **Direct camera health** *(✅ D10 approved 2026-07-28, build in post-parity 11.x; spec 13)* — read-only SNMP (`snmpget`/`snmpbulkwalk`, same net-snmp path as D6, no new dependency) against the cameras Milestone already registers, for host health Milestone can't federate: CPU, **kernel-uptime reboot detection**, filesystem fill, wired-interface up/down + bandwidth, per-imager encoder bitrate, and VCA motion. Bosch profile first (owner's Zabbix template in `reference/zabbix/milestone/`), vendor-extensible; `[camera_snmp]` default-off, alerts shadow-first. Beyond ZCD parity — an enhancement, not v1 parity scope.

NetMon also owns **alerting** (rules → dedupe → maintenance windows → SMTP email) because Zabbix's alerting is being retired for these domains.

## 2. Scope boundaries — hard rules

**In scope (v1):** unified device registry; current-state store + state-transition event log; the **snapshot/inventory cache layer** (spec 10 — row-shaped inventory tables + `snapshot_cache`, replace-on-refresh, collectors are the only writers, pages never poll a source at render time); the full ZCD page-parity set (spec 11 §4); alert engine with email notifications; site map; collector self-health monitoring.

**Explicitly OUT of scope (do not build, even if it seems easy):**
- Server monitoring (Nutanix, iDRAC, Linux/Windows agents, BIND) — Zabbix keeps this. The ZCD Servers page is **retired**, not ported (spec 11 D2); nav deep-links to Zabbix. **One carve-out (owner, 2026-11-30, spec 27):** read-only Redfish hardware health from the iDRAC9 of the *Milestone recording servers only* (`collectors/idrac.py`, `server_hardware`, dimension `hardware`, `[idrac]` default-off). It does not widen to other servers.
- The ZCD Zabbix Status page (replaced by a **NetMon Status** page over `collector_health` + supervisor stats) and the Cortex XDR mock page (dropped — spec 11 D8).
- FortiGate — **deferred** to post-parity phase 11.x (spec 11 D1); nav deep-links to Zabbix meanwhile.
- Long-term metric time-series / graphs — source platforms retain their own history. NetMon's history is the `state_events` transition log, plus (D3 **approved 2026-07-15, built as Phase 10.6**) one **bounded 24h ring-buffer** table (`state_samples`, auto-pruned) to power the ZCD-parity charts. Nothing beyond that window, ever.
- Write paths to any source platform. **Every integration is read-only.** Exception path: spec 11 D4 (✅ **approved 2026-07-28; BUILT 2026-07-29** at the owner's direction, ahead of the planned 11.x slot) ports ZCD's four operator write actions (PoE cycle, AP reboot, PF reevaluate/restart-port) as a post-cutover phase — role-gated, audit-logged, per-action config flags, default off. **D4 shipped 2026-07-29** (`netmon/actions.py`, `netmon/api/actions.py`, migration 020). The owner directed building it before cutover and enabling it on merge, so read-only-first no longer holds absolutely: four calls — PF `reevaluate_access`/`restart_switchport`, XIQ `/devices/:reboot`, rConfig snippet deploy — are live. Everything else stays read-only, and any new non-GET still needs its own sign-off. The four are funnelled through one audited chokepoint with a closed action registry and per-action `[actions]` flags, so each remains disableable without a deploy. **D11** (✅ approved in principle 2026-09-07, spec 20 S8 / spec 11 §6): bulk camera *configuration change* and bulk *firmware update* — direct HTTP writes to camera hardware, admin-only, same audit chokepoint, `[camera_ops]` default-off with dry-run default, canary→ring batches verified by read-back. Not yet built; three design questions are open in spec 20 before code. **Spec 26** (✅ owner sign-off 2026-11-16, built on `claude/switch-ops`): NetMon's own SNMPv3 SETs to switches — PoE cycle (extremePethPortResetPower, fallback pethPsePortAdminEnable) and port bounce (ifAdminStatus) — through the same audit chokepoint, `[switch_ops]` default-off with dry-run default, a `switch_port_restores` ledger + poller restore sweep so no port is left down, plus a bounded read-only live port view (the one deliberate exception to zero-source-calls-at-render). If any other task appears to require a write to a source, stop and flag it.
- Notification channels beyond SMTP (no Teams/webhooks/SMS in v1).
- Multi-tenant / multi-district features.

## 3. Stack and dependency policy

- **Python 3.11+** (3.12 preferred; the deploy VM runs Debian 12 / Python 3.11), single package `netmon`, FastAPI app served by uvicorn behind nginx.
- **MariaDB** via **SQLAlchemy Core** (no ORM/declarative models — explicit, SQL-shaped queries). Schema via plain numbered migration scripts in `migrations/` applied by a small runner; no Alembic.
- **Allowed third-party dependencies:** `fastapi`, `uvicorn`, `sqlalchemy`, `httpx`, `pymysql` (MariaDB DBAPI driver — owner-approved 2026-07-11), `websockets` (Milestone Events/State live path — owner-approved 2026-07-28), `python3-saml` (ClassLink SSO — owner-approved 2026-07-13; links `xmlsec1`/`libxml2` system libs, installed at deploy time). Pinned in a lockfile. **Do not add any other dependency without stopping and asking.** Prefer stdlib. ICMP/SNMP are subprocess calls to `fping` / `snmpget` / `snmpbulkwalk` (D6, approved) — do not introduce a Python SNMP library.
  - `websockets` is **approved (2026-07-28, spec 11 D5)** and must be pinned in the lockfile. `collectors/ws.py` + `tests/test_ws.py` were built against a fake transport. The live socket is **read-only in effect, not silent**: the Milestone ESS protocol is request/response keyed by `commandId`, so establishing the stream *requires* sending frames. Exactly three verbs are permitted — `startSession`, `addSubscription`, `getState` (per `reference/zabbix/milestone/milestone_ess_state.py`). Anything that mutates VMS state or controls a device (PTZ, recording start/stop, config change) stays forbidden under §4.1 and would need its own sign-off.
  - `ldap3` is retired (SAML claims carry roles; no directory bind).
- **Frontend:** React components ported from `jerahl/ZabbixCustomDashboard` — including the spec-10 "Zabbix Extreme" design port — built with **esbuild** to static files served by FastAPI. `leaflet` 1.9.4 (site map — owner-approved 2026-07-14) is bundled locally like React. No Babel-standalone, no unpkg/CDN loads, no framework migration.
- **Auth:** Single sign-on. NetMon is a **SAML 2.0 Service Provider**; **ClassLink** is the IdP. Assertion `role`/`group_ids` claims map to roles (`viewer` < `operator` < `admin`); NetMon issues its own server-side session cookie and never handles a password. Break-glass local account (PBKDF2, stdlib) and a dev bypass (refused when `secure_cookies=true`) remain.

## 4. Engineering conventions (non-negotiable)

These reflect the owner's standing practices. Follow them even when unstated in a task:

1. **Read-only-first.** Collectors never mutate source systems. HTTP methods other than GET (and the Milestone WebSocket subscribe) require explicit owner approval. (The D4 write-action carve-out, once signed off, is the only exception — role-gated, audit-logged, default off.)
2. **Dry-run before live.** Anything that sends email or changes state visible to humans needs a dry-run/shadow flag that is the default until the owner flips it. The alert engine ships in shadow mode.
3. **Per-step reversibility.** Each collector, sweep, the poller, and the engine are independently enable/disable-able via config. Migrations get a documented rollback note.
4. **Spec-first.** Each phase starts by writing/updating the relevant `docs/` spec before code. If implementation diverges from spec, update the spec in the same commit.
5. **Fail loud, never stale.** A collector that errors must record the failure in `collector_health` and leave prior state visibly stale (with timestamps), never silently overwrite or fabricate. Every API list response carries row `updated_at` so the UI badges staleness honestly; a blind source must never render as healthy.
6. **Secrets** live in `/etc/netmon/netmon.conf` (root-readable, outside the repo). The repo carries `netmon.conf.example` only. Never write a real credential, token, hostname-with-secret, or key into the repo, logs, or test fixtures.
7. **Docs during, not after.** Every collector gets its own README (endpoints used, poll intervals, rate limits, failure modes). Runbooks in `docs/runbooks/` are updated in the same PR as the behavior they describe.
8. **Tests:** pytest; every collector/sweep gets fixture-based parse tests (sanitized sample payloads in `tests/fixtures/`); the alert engine gets rule-evaluation unit tests before it ever runs against live state.

## 5. Repository layout

```
netmon/
├── pyproject.toml
├── netmon.conf.example
├── topology.example.json       # site-map topology template (spec 09)
├── migrations/                 # 001_init.sql … each with -- rollback: note
├── netmon/
│   ├── app.py                  # FastAPI factory, lifespan task supervisor, /ui mount
│   ├── config.py               # INI config load/validate (fails loud)
│   ├── db.py                   # SQLAlchemy Core engine, portable upsert helpers
│   ├── state.py / health.py    # write_state (state+events), collector_health writers
│   ├── seed.py / migrate.py / topology.py   # one-shot CLIs (netmon-seed/-migrate/-topology)
│   ├── supervisor.py           # asyncio task supervisor (interval+timeout+boundary)
│   ├── auth/                   # SAML SP (ClassLink), local break-glass, sessions
│   ├── api/                    # routers: devices, status, sites/links/events, nac, alerts, auth, health
│   ├── models/                 # Pydantic schemas (API contract + collector validation)
│   ├── poller/                 # fping sweep, snmp-alive, hysteresis; (D6) snmp_inventory sweeps
│   ├── collectors/             # base contract + xiq/packetfence/milestone/threecx/rconfig (+ws)
│   ├── engine/                 # rule evaluation, dedupe, maintenance, notify (SMTP, shadow)
│   └── web/                    # committed esbuild output (static), served by FastAPI
├── frontend/                   # React/JSX source + esbuild config (npm run build)
├── reference/                  # the ZCD add-on being replaced (authoritative API gotchas)
├── scripts/                    # one-shot exports (xiq/pf/zabbix), shadow_report, deploy.sh
├── docs/
│   ├── spec/                   # per-phase specs; 11-standalone-scope.md is the plan of record
│   ├── design/                 # design handoff bundles
│   └── runbooks/
└── tests/
```

**Execution model:** collectors, sweeps, poller, and engine run as supervised asyncio tasks started by the FastAPI lifespan (each wrapped in timeout + exception boundary + reschedule). Every one of them must ALSO run standalone: `python -m netmon.collectors.xiq --once|--loop`. The contract lives in `collectors/base.py`.

## 6. Data model (extend only via numbered migration)

**Core (001, built):**
- **`devices`** — unified registry. `id`, `name`, `site`, `device_type` (switch|ap|camera|recording_server|trunk|pbx|other), `mgmt_ip`, `snmp_capable`, `enabled`, plus nullable per-source keys: `xiq_device_id`, `pf_node_mac`, `milestone_hardware_id`, `rconfig_device_id`, `threecx_ref`.
- **`device_state`** — current state only. (`device_id`,`dimension`) PK; dimension ∈ ping|snmp|source_status|config_backup|recording|trunk; `value`, `severity` (ok|warn|crit|unknown), `source`, `updated_at`.
- **`state_events`** — append-only transition log. Never UPDATE or DELETE rows here.
- **`alert_rules`**, **`alerts`** (one open row per device+rule), **`notifications`**, **`maintenance_windows`**, **`collector_health`**.

**Site map (004, built):** `sites` (name = `devices.site` join key, lat/lon, tier), `fiber_links`, `fiber_link_state` (current state only).

**Snapshot/inventory cache (spec 10 §3, planned):** `switch_ports`, `fdb_entries`, `lldp_neighbors`, `switch_vlans`, `stack_members`; `ap_details`, `ap_radios`, `wireless_clients`, `ssids`; `pf_nodes`; `cameras`, `recording_servers`, `trunks`, `extensions`; `config_backups`; generic `snapshot_cache` (key→JSON payload). Replace-on-refresh, `updated_at` on every row, no history. Counters store previous raw values in-row so rates are computed at write time — current rate is state, not history.

**DDI (spec 21, migration `031`) — the one source with no scheduled collector.** Lookups are user-initiated (`/api/ddi/resolve`), which is the rConfig-diff / camera-proxy pattern, not a render-loop call. Tables: `ddi_addresses` (IP PK; MAC, DNS name, lease/reservation, `mac_origin`) + `ddi_scopes` (DHCP scope utilization → stored severity). Replace-on-refresh, no history. `ddi_addresses.mac` is intentionally **non-unique** — one MAC holds several addresses — so joins to it must pick one row deliberately (see `netmon/api/switches.py::_DDI_ONE_IP`).

**Change tracking (spec 24 §10, migration `037`, built 2026-10-01).** `changes` (what/why/expected/actual, status, verdict, risk, rollback) + `change_devices` (`role` ∈ target|baseline — the standing "change one AP, hold a neighbour" method). `expected` is written before and refused after apply; a change log whose prediction can be revised once the answer is known records nothing. `issue_id` is `ON DELETE SET NULL`: the record of a reconfiguration outlives the problem that prompted it.

**Issue tracker (spec 24, migration `036`, built 2026-09-30) — the one domain a *person* writes.** `issues` (status/severity/category/site/reporter/assignee), `issue_devices` (many-to-many to `devices`), `issue_comments` (thread; status changes are entries in it), `issue_attachments` (index; bytes live under `[issues] attachment_dir`, never in the DB). Unlike everything else in §6 no collector writes here, which is why `issues.status` can be mutable without touching the append-only `state_events` invariant. Uploads are raw-body PUTs — no multipart dependency, same call `camera_ops.upload_firmware` made — and the served content type is decided by sniffing the bytes, never taken from the client. `[issues] allow_viewer_reports` (default true) is the one place in the API where `viewer` may write, scoped to filing a report and adding to it; triage stays at `operator`.

**Helpdesk links (spec 25, migration `038`, built 2026-10-08).** Frontline Help Desk tickets are read on demand through `netmon/helpdesk.py` (server-side adapter; credentials from `HD_API_KEY`/`HD_API_PASSPHRASE` in `/etc/netmon/netmon.env`, never netmon.conf; token in memory only). NetMon owns only `helpdesk_links` (ticket ↔ problem/issue/change), `helpdesk_link_events` (audit) and `helpdesk_ticket_cache` (thin summary of *linked* tickets — not a ticket database). Reads only: several Frontline read routes are POSTs and the owner's brief approves exactly those (spec 25 §5); no mutation route is wrapped. Ticket and NetMon statuses are never synchronised.

**Recorder hardware (spec 27, migration `044`, built 2026-11-30).** `server_hardware` (one row per recording server matched to its iDRAC by reported HostName; descriptive facts + `detail` JSON) and the `hardware` dimension (fifth ENUM member after `reachability` — device_state, state_events, alert_rules, `schemas.Dimension`). The SEL is shown, never alerted on.

**Bounded history (D3 approved; built Phase 10.6):** one `state_samples` ring-buffer table (migration `019`; `(series, ts) → value`), hard 24h retention, auto-pruned by the `netmon.history` sampler — nothing else stores series.

**Design invariants:** `device_state` answers "what is true now"; `state_events` answers "what changed when"; inventory tables are descriptive facts; dashboards read only NetMon's DB — **zero source-platform calls at page render**. A source being unreachable is itself a state (`source_status = blind`), and blind must never render as healthy.

## 7. Milestones and phases

**Delivered:** Phases 0–4, 6, 9 (foundation, poller, XIQ status collector, first UI port, alert engine in shadow, site map); Phases 5/7 collectors at state-level (PF snapshot, Milestone Config-API poll, 3CX trunks, rConfig freshness); **Phase 10.0 complete** (2026-07-16, incl. the spec-11 amendments: NetMon Status page, seed `--sites-from-db`, nav disposition, DB-backed sessions); **Phase 10.1 feature-complete** (SNMP sweeps incl. PoE+entity, switch API, 8-tab Switches page — 2026-07-15/16); **Phase 10.2 built** (wireless tables, XIQ detail/clients/SSID cycles, wireless API, XIQ + AP Detail pages — 2026-07-16, live-fleet payload validation pending); **Phases 10.3 (Identity/PF), 10.4 (Surveillance+VoIP), and 10.5 (Global + Search + staleness polish) built** (2026-07-16/17 — `/api/summary`, `/api/search` + ⌘K palette, rebuilt Global page; live-source payload validation pending). All page-parity phases 10.0–10.5 are now built; **Phase 10.6 (24h `state_samples` history ring buffer + sampler + `/api/history` + sparklines) built 2026-07-17** (D3, approved 2026-07-15). Remaining before cutover: live-source payload validation (10.2/10.3/10.4) and the gated extras (D5 WebSocket alarms, D7 JPEG proxy). Phase 8 (cutover) remains owner-gated at the end.

**Forward plan (spec 11 §7 — work phase-by-phase; do not start a phase until the prior phase's DoD is met and committed):**

| Phase | Deliverable | Gate |
|---|---|---|
| **10.0 Foundations** | `/api/status` dimension fix; `/api/events` filters + `/api/collector-health`; `snapshot_cache` + `alerts.assigned_to` migration; design shell/nav/primitives port; Events + Problems consoles; **NetMon Status page**; seed `--sites-from-db`; nav disposition (Servers/ZbxStatus/XDR/FortiGate) | — |
| **10.1 Switching** | `snmp_inventory` sweeps + 004-tables; switch API; 8-tab Switches page incl. FDB⋈PF port-detail pane | ✅ D6 |
| **10.2 Wireless** | XIQ detail/clients/SSID cycles (rate budget verified); wireless API; XIQ page + AP Detail | — |
| **10.3 Identity** | `pf_nodes` persistence (in-memory snapshot deleted); NAC API rework; five PF pages | — |
| **10.4 Surveillance + VoIP** | camera/RS/storage persistence + `milestone.overview`; ESS WebSocket wiring; camera JPEG proxy; trunks/extensions + SystemStatus | ✅ D5 |
| **10.5 Global + Search** | `/api/summary`, `/api/sites` cards, `/api/search` + ⌘K palette; Global page; staleness badging pass | — |
| **10.6 History buffer** | `state_samples` (24h ring, pruned) + sampler + `/api/history` + chart slots | ✅ D3 (built 2026-07-17) |
| **11.x Change tracking** | What was changed, why, expected vs actual, with target/baseline device roles (spec 24 §10, migration 037) | built 2026-10-01 |
| **11.x Issue tracker** | Human-authored problem records: issues + threads + file/screenshot attachments, linked to devices and sites (spec 24, migration 036) | built 2026-09-30 |
| **11.x Post-parity** | FortiGate collector + page (D1); operator write actions with audit log (✅ D4); direct camera SNMP monitoring (✅ D10 — spec 13); Micetro DDI federation (D12 — spec 21); EAPS/SFP-DOM extras | ✅ D4/D10 (2026-07-28), D12 (2026-09-09) — post-cutover, default-off |
| **8 — Parallel run & cutover** *(owner-gated)* | ≥4 weeks shadow comparison; owner flips `shadow=false`; Zabbix network/wireless/voice/camera hosts disabled (configs exported as rollback); Zabbix remains for servers | owner |

**Cutover criterion:** an operator can do everything they did in ZabbixCustomDashboard *for the in-scope domains* without opening Zabbix — same pages, same drill-downs, honest staleness — and the shadow-alert diff has run clean for the agreed window.

## 8. Session protocol for Claude Code

- Start each session by reading `docs/spec/` for the current phase (spec 11 is the plan of record) and `git log --oneline -15`.
- Work in small commits with imperative messages; never leave main broken.
- If a task requires: a new dependency, a non-GET call to a source, sending real email, schema change outside a migration, or anything touching credentials — **stop and ask the owner**.
- End each session by updating the phase spec's checklist and noting open threads in `docs/spec/NN-…md` under "Next session".

## 9. Open questions (tracked; do not guess answers)

**✅ All gates D1–D10 are signed off — none remain blocking.** D3 (24h ring buffer, 2026-07-15 → built 10.6) and D6 (`snmpbulkwalk` sweeps, 2026-07-15 → built 10.1); **D4, D5, D7, D10 decided 2026-07-28**: D5 approve-and-wire (`websockets` pinned, read-only subscribe); D7 approved *after* a prerequisite — all 2,659 cameras have no `mgmt_ip`, and the proxy must resolve only registered camera addresses (never a caller-supplied URL); D4 and D10 approved for **11.x post-cutover**, both default-off. D10 additionally needs a load assessment (~2,659 SNMP targets, ~17× the switch fleet) and must use `state.native_trustworthy`.

**Carried over:** XIQ rate limits at production device counts (validate the ≈1.3–1.6k calls/h budget); 3CX v20 surface for extensions/active calls/queues (fixtures first); rConfig config-diff pane (on-click read-through vs. link-out — spec 10 Q5); `wireless_clients` scale/PII acceptance (~9–12k rows with usernames/MACs — spec 10 Q8); SMTP relay; SP cert rotation.

**Runtime-resilience goal (unchanged):** "offline-tolerant" means NetMon keeps working when the *network or a source is down* — degrade gracefully, mark sources `blind`, never fabricate or serve stale-as-fresh. It does **not** mean a zero-internet install; deploy-time package pulls are fine. (Distinct from the §3 frontend rule that the *app bundle* ships no CDN loads.)
