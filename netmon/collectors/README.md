# Collectors

Each collector federates one source platform into NetMon, **read-only** (GET
only; CLAUDE.md §4.1). All share the `base.Collector` contract:

- `run_once() -> int` — one cycle; Pydantic-validated payloads; writes via
  `netmon.state.write_state` (upsert + change→`state_events`).
- `run_guarded()` — heartbeat + error boundary into `collector_health`
  (`netmon.health`). A failure is loud and leaves prior state intact.
- In-process (supervised task, registered in the app lifespan when the source is
  enabled) **and** standalone: `python -m netmon.collectors.<name> --once|--loop`.

What collectors store: **state** (`device_state`/`state_events`), never metric
time-series (§2). Firmware/model/port/PoE/client/CPU detail is live-read by the
UI (Phase 4), not persisted.

---

## XIQ (`xiq.py`, `xiq_client.py`) — ExtremeCloud IQ

Ported from `reference/lib/XIQFleetClient.php`.

- **Endpoint:** `GET /devices?views=BASIC` (paged, `limit=100`,
  `total_pages` drain). Bearer token (`[xiq] api_token`).
- **Writes:** `device_state` dimension `source_status` per matched device —
  `up` (connected, ok) / `down` (not connected, crit) / `unknown` (XIQ isn't
  managing it, see below) / `blind` (source unreachable, warn). Backfills empty
  `devices.mgmt_ip` from XIQ `ip_address`.
- **`device_admin_state` gates up/down** (`source_state`): XIQ reports
  `connected: false` for every device it is not actively managing
  (`UNMANAGED` / `NEW` / `BOOTSTRAP`), so only `MANAGED` devices get a real
  `up`/`down` — the rest map to `unknown`, never crit. Reading `connected`
  alone flagged 13 switches down district-wide while 11 of them were answering
  SNMP (2026-07-27). A missing `device_admin_state` is treated as managed.
- **AP-detail cycles (10.2):** the `detail`/`radios`/`clients`/`ssids` cycles
  persist `ap_details`/`ap_radios`/`wireless_clients`/`ssids`. **NetMon's registry
  `device_type` is authoritative** — only devices typed `ap` flow through the
  AP-detail path. Switches federated from XIQ get up/down `source_status`
  only; their port/PoE/FDB detail comes from the SNMP inventory sweep, never
  the AP endpoints, even when XIQ reports a switch's `device_function` as an
  AP. Correct a mis-classified device from the web Registry (device edit) —
  the type override is insert-only in the seed/import upsert, so it survives
  re-imports. (XIQ's switch-specific wired-client grid is a **POST** — a
  non-GET source call, owner-gated per CLAUDE.md §2/§4.1 — not implemented.)
- **Radios are NOT on the device payload.** `XiqDevice` has no `radios`
  property in the published schema and 0 of 1,364 live `views=FULL` rows carried
  one, so `ap_radios` sat at **0 rows** while the collector logged clean
  successes and the AP Detail radio table rendered blank (fixed 2026-07-28 —
  `docs/xiq-ap-radios.md`). They come from **`GET /devices/radio-information`**
  (`XiqRadioEntity` → `XiqRadio`), whose field names differ from what the old
  code assumed: **`channel_number`** (not `channel`) and **`channel_width` as
  the enum `MHZ_20|MHZ_40|MHZ_80|MHZ_160|MHZ_320`** (not `"20MHz"` — the width
  parser is anchored accordingly, or every real radio parses to NULL). `band`
  still comes from `frequency`, a genuine string enum (`2.4GHz`/`5GHz`/`6GHz`),
  never from the radio index: 783 of 783 APs here run wifi0 *and* wifi1 at 5 GHz.
- **`ap_radios.clients` is deliberately NULL.** `XiqRadio.clients` is an array
  of `XiqWirelessClient`, and those objects hold no client identity —
  `network_policy_name`/`ssid`/`ssid_status`/`ssid_security_type`. It is the
  radio's SSID list, not its clients: across 1,574 live radios its ssid set was
  identical to `wlans[]`'s on 1,574/1,574, no radio ever repeated an ssid, and
  the per-AP total took only two values (3 or 6) while XIQ's own
  `active_clients` for those APs ran 1..30+. `len()` would write the same "3"
  onto every radio in the fleet, so the column stays empty and the page renders
  "—" (§4.5). A real per-radio count is derivable from `/clients/active`'s
  `interface_name` (`wifi0.1`) — a follow-up, not a guess.
- **Client band is an INTEGER enum.** `/clients/active` returns `radio_type`
  as an int, not a band string: **1 = 2.4G, 2 = 5G, 3 = WIRED, 4 = 6G,
  5 = THREAD** (verbatim from the tenant's own `GET /openapi`, ExtremeCloud IQ
  API 25.11.1-3; corroborated against live `channel`/`mac_protocol` — see
  `docs/xiq-radio-type-enum.md`). Mapping it through the *AP radio* band map
  (`XiqRadio.frequency`, a string enum: `2.4GHz`/`5GHz`/`6GHz`) left
  `wireless_clients.band` NULL for **every** client until 2026-07-28.
  `/clients/active` also returns **wired switch clients** (≈85% of rows on this
  fleet), which is why `wired` is a real band label here.
- **Unmapped enum values are loud, not NULL (§4.5).** Any `radio_type` /
  `frequency` / `channel_width` value the maps don't cover logs a WARNING
  (rate-limited to one per distinct value per 5 min) and is counted into
  `snapshot_cache` key
  `xiq.unmapped_enums` — `ok=1, total=0` on a clean cycle, `ok=0` plus
  `{value: count}` when something is unmapped. The clients cycle also logs its
  per-band histogram, so an all-`unknown` cycle is obvious. Query it with:
  `SELECT ok, payload FROM snapshot_cache WHERE \`key\` = 'xiq.unmapped_enums';`
- **Interval:** `[xiq] status_interval_s` (default 180s).
- **Rate limits:** 7,500 req/hr per VIQ, **shared across all integrations**
  (Zabbix, SolarWinds, NetMon). `RateLimit-Remaining`/`-Reset` tracked; a low-
  quota warning logs under 500 remaining. The `radios` cycle adds
  `ceil(APs / 50)` calls per run — `deviceIds` is a required parameter and
  `limit` caps at 50, so there is no cheaper fleet-wide form: **16 calls per
  cycle for 783 APs, ≈192/h at the 300 s default**, taking the collector from
  ≈1.3–1.6k to ≈1.5–1.8k calls/h (~24% of quota). `radios_interval_s` /
  `radios_enabled` throttle or disable it.
- **Failure modes:**
  - 401 / transport / 5xx → **blind**: every XIQ device's `source_status` set
    to `blind`, error recorded, raised loud. Never stale-as-fresh.
  - 429 → throttled, **not** blind: prior state left intact, health error
    recorded, back off.
  - A device in the registry but absent from a successful fleet fetch → prior
    state left untouched (not fabricated).
  - A failed `radios` fetch raises before `replace_rows`, so the previous
    `ap_radios` rows stay visible-and-stale (badged by `updated_at`) instead of
    being wiped.
- **Config:** `[xiq] enabled`, `api_token` (secret), `base_url`,
  `status_interval_s`, `detail_enabled`/`detail_interval_s`,
  `radios_enabled`/`radios_interval_s`, `clients_enabled`/`clients_interval_s`,
  `ssids_enabled`/`ssids_interval_s`.

A misconfigured enabled source (e.g. empty token) is logged and skipped at
startup — it does not crash the app.

---

## PacketFence (`packetfence.py`, `pf_client.py`) — NAC

Ported from `reference/lib/PFClient.php`.

- **Auth:** `POST /api/v1/login` → token, sent **raw** in `Authorization`
  (no `Bearer`); one auto-refresh on 401. `/search` returns **404 on empty** →
  treated as empty, not an error.
- **What it does (Phase 10.3):** persists one `pf_nodes` row per MAC — identity
  (`/nodes/search`, cursor-paged) + role *name* (`/node_categories`, resolves
  the numeric `category_id`) + current switch/port/ssid/802.1X (open
  `/locationlogs/search`), merged and replace-on-refreshed via
  `db.replace_rows`. All three fetches are required — partial data must never
  overwrite good rows (§4.5). Page-level singletons go to `snapshot_cache`
  keys (`pf.rejects`, `pf.cluster`, `pf.services`, `pf.queues`, `pf.sources`,
  `pf.profiles`, `pf.violations`), each **fail-soft**: a failing endpoint
  flips only its key to `ok=0` and never blocks the node cycle. Served by
  `/api/nac[/nodes|/sessions|/quarantine|/policies|/cluster]` (DB-only; the
  Phase-5 in-memory snapshot is gone). `pf_nodes.mac` is the FDB⋈PF and
  wireless-client identity join key.
- **Interval:** `[packetfence] interval_s` (default 300s — PF is slow; cache
  hard, never in a request path).
- **Failure modes:** node fetch failure fails loud into `collector_health` and
  leaves `pf_nodes` visibly stale (never blanked); a snapshot-endpoint failure
  is isolated to its key (`ok=0`). Never stale-as-fresh.
- **Config:** `[packetfence] enabled, url, user, pass, verify_ssl, interval_s, node_limit`.
- **Snapshot endpoint paths** (`SNAPSHOT_FETCHES` in `packetfence.py`) follow
  PF's documented v1 REST surface — confirm against production PF 12.3; a
  wrong path shows `ok=0` on the NAC Policies/Cluster tabs (the honest signal).

## Milestone (`milestone.py`, `milestone_client.py`, `ws.py`) — surveillance

Ported from `reference/zabbix/milestone/*`.

- **Auth:** OAuth2 password grant `POST /IDP/connect/token` (falls back to `/API/IDP/connect/token` on 404, the path on a standalone API Gateway)
  (`client_id=GrantValidatorClient`) → bearer token.
- **Config API poll** (`/api/rest/v1/recordingServers`, `/cameras`): writes,
  for devices matched by `milestone_hardware_id`, `source_status` for recording
  servers (running → up/down) and the `recording` dimension for cameras. Blind
  on unreachable. Interval `[milestone] interval_s` (default 120s).
- **Alarm Manager** (spec 28, inside the cycle, after the inventory):
  `GET /api/rest/v1/alarms?page=N&size=500&orderBy=desc:'time'`, newest first,
  Closed (state level 11) dropped in NetMon — the API silently ignores filter
  parameters it does not know, so none is sent. Stops at a short page or at
  `alarms_max_pages` (default 10); running out sets `alarms_truncated`.
  Replace-on-refresh into `milestone_alarms` (migration 045), each alarm's
  `cameraId` resolved to a registry camera or left NULL. Counts go into the
  overview snapshot (`alarms_open`, `alarms_open_high`, `alarms_unassigned`,
  `alarms_oldest_open`, `alarms_at`).
  - *Failure mode:* soft. A failed read adds `alarms` to `degraded`, keeps the
    previous rows (aging by `updated_at`) and the previous counts; an empty
    successful read clears the table.
  - *Read-only:* the API also offers `PATCH /alarms/{id}` and `POST /alarms`;
    NetMon calls neither. Acknowledge/assign/close stay in the Smart Client.
  - *Switch:* `alarms_enabled` (default true), web-editable.
  - *Recorder version drift* (spec 28 §2) is not collected here — the API
    compares each recorder's stored `version` with `/sites` at read time.
- **Events/State snapshot** (inside the cycle): `startSession → addSubscription
  → getState` over the ESS WebSocket, ~16,500 states out of one ~4 MB reply.
  Gives per-camera `source_status` (the Config API has no such field) and the
  four recording-server state columns. Runs every `interval_s`.
  - *Failure mode:* soft. A failed connect or handshake returns `None`, adds
    `ess` to the overview's `degraded` list and leaves every camera's prior
    status untouched — the Surveillance page then says so in a banner rather
    than showing stale figures as current.
  - *Switch:* `ess_enabled` (default true), web-editable. Off is only safe once
    `ess_live` is carrying camera `source_status`; with both off nothing writes
    that dimension and every camera row ages without a source.
  - *What the Event Server sees:* one connection per cycle, ~3s end to end
    (measured against `milestone-event` 10.10.3.168 on 2026-09-18: connection
    created → subscription added → `getState` → closed, 09:57:32.181 to
    09:57:35.040). The session is then held 30s before `session discarded
    (timeout)` — the empirical answer to the resume-window question ZCD PR #43
    left open, and comfortably inside our 120s cadence.
  - *Narrowed subscription (2026-12-02, `ess_narrow`, default on):* the
    subscription used to be a wildcard over every event type, so the Event
    Server began pushing the ~190 events/s firehose the moment it was added and
    we closed ~3s later having wanted only the `getState` reply. Its log
    recorded `Cannot send data on connection N … ObjectDisposedException` after
    each of our 720 cycles a day. It now carries one filter per resource type
    listing only the event-type GUIDs whose names the cycle reads (camera
    `ESS_COMMUNICATION`; recorder `ESS_RS_COLUMNS` prefixes), resolved from
    `/eventTypes`. Measured live against co-milestone, same minute:

    | | wildcard | narrowed |
    |---|---|---|
    | `getState` states | 9,227 (2.4 MB) | 2,619 (0.7 MB) |
    | of which the cycle reads | 2,619 | 2,619 (identical) |
    | events pushed in 30 s | 5,710 (~190/s) | 0 |

    Still the same three verbs. If the names stop resolving (a Milestone
    upgrade renames them) the handshake raises instead of subscribing to
    nothing or falling back to everything. `ess` then shows as degraded.
    `ess_narrow = false` restores the wildcard.
  - *Handshake ceiling:* `ess_open_timeout` (default 30s), because the
    `websockets` default of 10s is not always enough here. Week to 2026-09-17:
    1,230 `timed out during opening handshake` failures, 6% of cycles rising to
    73%, with a ~25h near-total outage on 09-15/16 — while the Config API on the
    same gateway answered every cycle, so the fault is the ESS upgrade rather
    than reachability or auth. Restarting the service did not reliably clear it.
  - *Command ceiling:* `ess_command_timeout` (default 45s) bounds each
    command's answer. It was a fixed 20s; the Event Server usually answers
    getState in ~3s but has taken 20.9s (2026-12-10), so slow answers were
    being counted as failed snapshots.
  - *No state published:* a camera Milestone lists but a successful snapshot
    carries no Communication state for reads `unknown` (source
    `milestone-ess`), replacing whatever it held. 113 cameras the Event Server
    publishes nothing for otherwise kept the `blind` from the 2026-12-08
    upgrade outage, or a lapsed `stale`, indefinitely.
    The setting is the knob to reach for when that warning is in the log; the
    structural fix is `ess_live`, which makes one handshake instead of 720 a day.
    Registered in the settings overlay, so it is editable from `#/settings` and
    takes effect on Apply — no restart, no edit to `netmon.conf`.
  - *Stale verdicts:* `ess_stale_after_s` (default 1800s, 0 disables). A failed
    ESS read leaves camera status as-is rather than guessing — but from
    2026-09-29 the ESS upgrade hung outright (any request to `/api/ws/*`, even
    unauthenticated, until timeout) and 2,512 cameras kept their last verdict for
    seven weeks; 95 read Milestone-down the whole time and drove alerts and
    automation. Every cycle now flips a camera's `milestone-ess` up/down row not
    re-confirmed within the window to `stale` (`state.mark_stale`), keeping
    `updated_at` as the time Milestone last vouched for it. `stale` is absence of
    a verdict to the reachability tier, the alert rules and the automation
    trigger; the Cameras page bannering it is the loud part. The next good
    snapshot overwrites it. Recorders are not swept: without the ESS their status
    falls back to the Config API `running` flag, so it never freezes. The sweep
    runs only while `ess_enabled` (the per-cycle snapshot) is on — `ess_live`
    alone writes changes, so a steady camera would never be re-confirmed. Even
    with the ESS healthy it matters: a camera missing from the snapshot (no
    Communication state published) otherwise keeps its last verdict forever —
    on 2026-11-19, four cameras still read down from September.
- **Live Events/State subscription** (`ess_live.py`, spec 20 S7) — **default
  off**, `[milestone] ess_live = true` to enable. Holds the same subscription
  open and applies camera `source_status` as events arrive, instead of once a
  cycle.
  - *Stream shape (measured live 2026-09-08):* frames are `{"events":[…]}` with
    no top-level command; each event carries the same six keys a `getState`
    state does, so one parser serves both. ~61 frames/s, ~200 events/s.
  - *What is written:* only `Communication*` events, which move
    `source_status`. Motion and recording churn — 9,354 MotionStart and 2,406
    RecordingStarted in one 120 s sample — is counted and **dropped**: writing
    it would bury `state_events` under an estate behaving normally. With
    `ess_narrow` on (the default) the Event Server no longer sends it at all;
    the drop path remains for the wildcard.
  - *Batching:* deltas are coalesced per camera and written once per
    `ess_live_flush_s` (default 5 s), never per event. A failed flush keeps its
    deltas for the next one, and a newer verdict always wins over a retried one.
  - *Reconnect / liveness:* `ws.py`'s backoff and watchdog `ess_live_watchdog_s`
    (default 180 s). Narrowed to camera Communication, the stream is quiet for
    minutes at a time, so silence no longer means dead: when the watchdog fires
    it sends `getState` on the open session (`on_idle`). An answer proves the
    Event Server session is alive, not just the gateway's TCP socket, and is
    applied as a repair. No answer means reconnect. Every reconnect re-applies
    the full `getState` snapshot, so anything missed while down is repaired
    immediately.
  - *Two writers, on purpose:* the 120 s snapshot keeps running. Both derive the
    same dimension from the same interface, `write_states` logs a transition
    only when a value actually moves, and the newer observation wins — so the
    cycle acts as a repair for anything the stream missed. Recording-server
    state columns stay the cycle's alone (it owns that row with a
    replace-on-refresh upsert).
  - *Observability:* `collector_health` row `milestone_ess_live` plus a live
    panel on NetMon Status (socket state, reconnects, frames, events, applied,
    busiest event types). Snapshot states are counted apart from stream events,
    because a connect stages ~2,500 `CommunicationStarted` states and mixing
    them makes the stream look like it carries camera changes it does not.
- **Device identity backfill** (`/api/rest/v1/hardware/{id}/hardwareDriverSettings`):
  MAC, serial, firmware and vendor per hardware record → `cameras.mac/serial/
  firmware/vendor` (migration 025). **This is the only place Milestone exposes a
  camera MAC** — neither `/cameras` nor `/hardware` carries one, which is why
  `cameras.mac` was NULL estate-wide for months even though the Management
  Client shows a MAC for every camera.
  - *Rate limit shape:* no collection form. Asking for `/hardwareDriverSettings`
    without a parent answers HTTP 400 telling you to prefix it, so this is one
    request per hardware record at ~300 ms — ~12 min for 2,489 if swept whole.
    Each cycle therefore fetches at most `identity_batch` of the records still
    missing a MAC; at the defaults the estate fills in ~30 min and then costs
    nothing, since the values are static.
  - *Failure mode:* soft and per-record. A hardware that errors leaves its
    cameras NULL and adds `identity` to the overview's `degraded` list, so a
    stalled backfill is distinguishable from a finished one.
  - *Gotcha:* an unrecognised query param on this API returns `{"array": []}`
    rather than an error — `/hardware?fields=all` reports zero hardware. Treat
    an unexpectedly empty array as a malformed request, not an empty fleet.
- **Smart Client views** (`/api/rest/v1/viewGroups`, then per group
  `/viewGroups/{id}/viewGroups` and `/viewGroups/{id}/views`; migration 043,
  spec 20 S3a) → `camera_views`, `camera_view_members`. Answers "is anyone
  watching this camera?" for the Cameras page's *not in a view* filter/sort.
  - *Shape:* `includeChildren` is ignored on `viewGroups`, so the tree is walked
    level by level — ~409 GETs, ~6 s on this estate (55 top-level groups, 149
    subgroups, depth 3, 395 views). Each view row carries `viewItem[]` inline;
    the camera GUID is `cameraid="…"` inside `viewItemDefinitionXml`.
    `/views/{id}/viewItems` answers HTTP 400 — do not use it.
  - *Visibility:* only shared (role) view groups and the service account's own
    Private group are returned. Other users' private views are invisible, so
    "in no view" means "in no shared view".
  - *Rate:* its own clock, `views_interval_s` (default 900 s) — views change
    when someone edits a layout, not every cycle.
  - *Failure mode:* any failed GET aborts the walk; an empty walk is treated as
    a failure too. Either adds `views` to the overview's `degraded` list, keeps
    the previous rows, and retries next cycle. Until the first good walk the
    API returns `view_count: null` (unknown), never 0.
- **Config:** `[milestone] enabled, host, user, pass, scheme, client_id,
  verify_ssl, interval_s, identity_batch, identity_concurrency, ess_live,
  ess_live_flush_s, ess_live_watchdog_s, ess_open_timeout,
  ess_command_timeout, ess_enabled,
  ess_stale_after_s, views_enabled, views_interval_s`.
  `ess_enabled`, `ess_live`, `ess_open_timeout`, `ess_command_timeout` and
  `ess_stale_after_s` are in
  the settings overlay;
  `ess_live` registers a supervised task at startup, so it is flagged "needs
  service restart" rather than picked up by Apply.

Both collectors are standalone-runnable
(`python -m netmon.collectors.packetfence|milestone --once|--loop`).

### Snapshot health and retired cameras (spec 30)

* **`milestone_ess_snapshot`** is its own `collector_health` row: the per-cycle Events & State `getState` snapshot, success or failure with its reason. The cycle still survives a failed snapshot; this row is what makes the failure show on NetMon Status. The overview carries `ess_snapshots_1h` / `ess_snapshot_failures_1h`.
* **Cameras Milestone no longer lists** are marked `source_status = removed` and, after `retire_missing_after_s` (default 24 h), disabled with `retired_at` / `retired_reason`. They are re-enabled if Milestone lists them again; an operator's own disable is never touched. If more than max(25, 10%) vanish at once, nothing is marked and `retire_guard` is added to `degraded`.

### Recorder fault (spec 31)

The Events & State subscription also reads device ("hardware") Communication states. A camera whose `CommunicationError`/`Stopped` is older than its device's `CommunicationStartedHardware`/`Hw` is `source_status = recorder_fault`: the device talks, and the recorder failed it (Management Client: "writing to database failed"). It's its own reachability tier, matches no alert rule, and is flagged on the recorder in the Servers tab. `camera_verdict()` is shared by the cycle and `ess_live`.

The cycle's snapshot also reads camera `FeedOverflowBegin`/`FeedOverflowStopped` into `camera_feed_overflow` (migration 048, replaced only after a good snapshot), shown per recorder on the Servers tab. `ess_live` does not subscribe to overflow.

### New cameras register themselves (spec 34)

`[milestone] register_new` (default on): a camera or recorder in Milestone's lists whose GUID matches no `devices` row in any state is inserted at the start of the cycle, so it is monitored from the cycle that found it. It is placed at the site its recorder's cameras share (>= 95% of >= 5), else the recorder's own site, else `Unassigned`. At most `register_max` (200) a cycle. Disabled, retired and missing rows are never re-created (spec 30 owns those). `milestone.overview.registration` reports the last cycle.

## Camera operations (`netmon/cameras/`) — the one write to hardware

Not a collector: `[camera_ops]`, spec 20 S8 / gate D11, **default off with
dry-run on**. Listed here because it shares the vendor-profile idiom and because
its *read* half is a source read like any other.

- **Reading a Bosch camera's firmware:** RCP+ over the same credentialed HTTPS
  the snapshot proxy uses —
  `GET /rcp.xml?command=0x0cd4&type=P_STRING&direction=READ`
  (`CONF_SOFTWARE_VERSION_FORMATTED`, RCP+ reference 9.80 §2.612). Returns
  `<major>.<minor>.<build>`.
  - *Gotcha:* the value is **not** in `<payload>` — that echoes the request and
    is always empty. It is in `<result><str>`.
  - *Why the formatted command:* the compact form (`783`) that 888 cameras
    report through Milestone can confirm a release but never a build, so it can
    only ever verify as `indeterminate`. Asking the camera directly is what
    makes a firmware roll provable.
- **Verification order:** vendor read, then Milestone's stored value. Which one
  answered is recorded per item in `camera_batch_items.verified_by`, because a
  Milestone-sourced confirmation is at most one identity-backfill cycle old and
  is weaker evidence.
- **Writing** (firmware upload) is a multipart POST to `/upload.htm` with the
  file in a part named **`net.bin`** — both read off the camera's own service
  page, not inferred; `net.bin` appears in no documentation and is not an RCP+
  command.
  - *Authenticate first, always.* Digest costs a challenge round trip, and httpx
    pays it by sending the request unauthenticated once. With a 91 MiB image
    that means shipping the whole file to be told "authenticate first", and the
    camera drops the connection — two live attempts died at 0.8s before this was
    understood. A cheap GET primes the challenge on the same auth object.
  - *Proven on hardware 2026-09-08:* alb-cam-44 went 7.83.0027 → 7.93.0024,
    verified by its own RCP+ read, 1m55s end to end.
  - Still gated: `[camera_ops]` flags plus `proving_device_id`, which restricts
    pre-flight to one nominated camera.
- **Config:** `[camera_ops] enabled, dry_run, config_change, firmware_update,
  user/pass or use_snapshot_credentials, proving_device_id, firmware_dir,
  canary_count, ring_size, max_concurrent, max_batch, abort_pct,
  reboot_timeout_s, connect_timeout_s, timeout_s, verify_ssl`.

## 3CX (`threecx.py`, `threecx_client.py`) — voice

Ported from `reference/lib/ThreeCXClient.php`. **v20 REST, not ODBC** (Phase 0
decision).

- **Auth:** OAuth2 client-credentials → `POST /connect/token` → bearer (cached,
  refreshed on 401).
- **Endpoint:** `GET /xapi/v1/Trunks` (OData). Writes `device_state` dimension
  `trunk` (registered → up/down) for devices matched by `threecx_ref`. Blind on
  unreachable. Interval `[threecx] interval_s` (default 120s).
- **Config:** `[threecx] enabled, url, client_id, client_secret, verify_ssl,
  interval_s`.

## rConfig (`rconfig.py`, `rconfig_client.py`) — config-backup freshness

Ported from `reference/lib/RConfigClient.php`.

- **Auth:** `apitoken: <token>` header (not Bearer); **HTTPS only**.
- **Endpoint:** `GET /api/v2/devices` (paged). Writes `device_state` dimension
  `config_backup` — `fresh` (≤ `stale_after_s`, default 7d) / `stale` / `unknown`
  (timestamp unreadable — never fresh-when-unsure) — for devices matched by
  `rconfig_device_id`. Blind on unreachable. Interval `[rconfig] interval_s`
  (default 600s).
- **Config:** `[rconfig] enabled, url, api_token, verify_ssl, interval_s,
  stale_after_s`.

Both are standalone-runnable (`python -m netmon.collectors.threecx|rconfig`).

## Milestone agent (`milestone_agent.py`, `milestone_agent_client.py`) — side by side (spec 33)

Pulls the NetMonMilestoneAgent API on the Milestone management host. **Side by
side with the Milestone collector** for cameras: writes its own tables, never
camera state. The one exception is spec 35's two recorder dimensions, below.
Default off (`[milestone_agent] enabled`).

- **Auth / TLS:** bearer token (a sealed `secret` setting), GET only, gzip. The
  agent allow-lists NetMon's address. `ca_file` (PEM of the internal CA root)
  builds an SSL context with hostname checking on; a bad path fails at start.
- **Endpoints:** `/v1/records?after=&limit=` every 20 s (up to 20 pages a
  cycle); `/v1/state` and `/v1/health` every 300 s and inline after a gap or new
  epoch. ~0.5 MB gzipped per state read.
- **Ack:** an explicit `after` deletes `<= after` on the agent, so `after` is
  always the cursor committed in the same transaction as the records. Re-fetch
  after a crash is harmless (`(epoch, seq)` key). Before the first acking
  request the epoch is checked via `/v1/health`.
- **Failure modes:** 401/403 → `AgentAuthError` (token or allow-list); 503 on
  state → `AgentStarting`; any error → `collector_health` row
  (`milestone_agent_records` / `milestone_agent_state`), previous rows stay with
  their age. A gap or new epoch is logged and resyncs from state.
- **Retention:** raw records 14 days maximum (owner-approved for the
  side-by-side), pruned on every state cycle.
- **Debug:** `python -m netmon.collectors.milestone_agent --once` peeks (acks
  nothing); `--ack` does a real pull.

### Status from the agent (`milestone_agent_status.py`, spec 36)

`[milestone] state_source` controls who writes camera and recorder `source_status`:

- **`ess` (default):** the Milestone collector's ESS snapshot and live stream. The agent runs in **shadow**: it logs differences that hold for two state syncs (`agent shadow: disagree …` / `resolved …`) and keeps them in the `milestone_agent.shadow` snapshot.
- **`agent`:** the agent only, with no ESS and no fallback.
  - Full verdicts on each `/v1/state` sync; single cameras from `device_change` records (pulled every 5 s), timed by Milestone's `device_time`.
  - Readings not re-confirmed within `stale_after_s` (900) go `stale`, never down.
  - `recording_error` must last `recorder_fault_hold_s` (300) before it shows as `recorder_fault`, because the feed-overflow flag flaps every few seconds on busy recorders. Recovery is never held.
  - The Config API reader keeps inventory and writes no status.

### Recorder footage retention (`milestone_retention.py`, spec 35)

At the end of each state cycle, each recording server gets two dimensions,
`retention` and `storage_headroom`, plus the `milestone_agent.retention`
snapshot (`GET /api/surveillance/retention`).

- **`retention`** (daily `recorder_retention`): the target is 30 days, or the
  recorder's configured days if lower. `short` (warn) when the median days held
  is below target − 1; `critical` below target − 3. The measurement is
  `unknown` if older than 36 h.
- **`storage_headroom`** (live tier): `tight` when the size limit is ≥95% used
  (only when it binds), the disk is under 5% free, or the projection is under
  33 days. The disk being the limit is not tight on its own.
- **Cameras short on footage:** listed per recorder only, never alerted.
  "Reach" adds back the time since the last recording. Cameras added in the
  last 30 days, or with errors, are skipped.
- **Thresholds:** all are `milestone_agent.retention_*` settings.

## iDRAC (`idrac.py`, `idrac_client.py`) — recorder hardware (spec 27)

The one server-hardware collector, and deliberately narrow: the Dell iDRAC9 of
the **Milestone recording servers only** (owner carve-out, 2026-11-30). Every
other server stays in Zabbix.

- **Auth:** HTTP Basic with a **read-only** iDRAC account. GET only. iDRACs ship
  self-signed certs, so `verify_ssl` defaults false.
- **Endpoints (Redfish):** `Systems/System.Embedded.1`, `Managers/iDRAC.Embedded.1`,
  `Systems/…/Storage` (+ each drive, + `Volumes`) with `$expand=*($levels=1)` and a
  per-member fallback, `Chassis/System.Embedded.1/Power` and `/Thermal`,
  `Managers/…/LogServices/Sel/Entries`. About 25 GETs per recorder (one per drive).
- **Matching:** the iDRAC's reported `HostName` → `recording_servers.hostname` /
  `devices.name` (full, then a unique short name). No match → listed under
  `unmatched` in `snapshot_cache['idrac.overview']`, never guessed.
- **Writes:** `server_hardware` (facts + `detail` JSON) and `device_state`
  dimension `hardware` = `ok` / `degraded` / `critical`. A dead iDRAC marks its
  last-matched recorder `blind` and leaves the old row visible, aging. All iDRACs
  failing raises, so `collector_health` shows it.
- **Verdict:** worst of system rollup, CPU, memory, controllers, drives
  (`FailurePredicted` → at least degraded), volumes, PSUs, fans and temperatures.
  Power not `On` → critical. The **SEL is shown, never alerted on**.
- **Payloads:** identical on iDRAC 4.40 and 7.00 (validated 2026-11-30). BCD-built
  recorders blank `Model`, so it falls back to `Oem.Dell.DellSystem` (generation,
  height, SystemID).
- **Config:** `[idrac] enabled, hosts, user, pass, verify_ssl, interval_s (600),
  timeout_s (20), concurrency (4)`. Standalone: `python -m netmon.collectors.idrac --once`.

## Micetro (`micetro.py`, `micetro_client.py`) — DDI: DNS / DHCP / IPAM

New in spec 21 (`docs/spec/21-micetro-ddi.md`) — no ZCD ancestor; this is a
source Zabbix never federated.

**What gap it closes.** `fdb_entries` learns every MAC that forwards a frame;
`pf_nodes` only knows the endpoints PacketFence authenticated. So the
port-detail identity pane showed a card for the Chromebooks and a bare hex
string for the printers, cameras, AV gear and static servers — exactly the
population an operator opened the pane to identify. Micetro is the district's
DDI system of record and holds the missing join, IP ↔ MAC ↔ DNS name, for all
of them.

- **Auth:** HTTP **Basic** on every request; **HTTPS enforced in code** (the
  credential rides every call). Base path `/mmws/api/v2`.
- **Read-only, structurally.** The API docs steer you to
  `POST /micetro/sessions` for a Bearer token, but Basic auth makes that
  unnecessary ("the Login command becomes unnecessary, and the session ID is
  not used" — vendor docs), so the client **has no non-GET method at all**.
  `tests/test_micetro.py::test_client_has_no_non_get_method` parses the module
  AST to keep it that way; adding a write is a reviewable diff needing owner
  sign-off (CLAUDE.md §4.1).
- **NOT SCHEDULED** (owner, 2026-09-09; spec 21 §7b). The only source with no
  supervised task. Mirroring the address space cost ~2,000 requests per sweep
  and measured out at **16 MACs** named that PacketFence could not already name
  (§7a), so lookups moved to search time. `[micetro] enabled` therefore means
  "NetMon may query Micetro at all", **not** "poll".
- **On-demand:** `GET /api/ddi/resolve?ip=` is one request (~0.2s — `addrRef`
  takes a literal IP). `?mac=` has no global equivalent: Micetro stores a MAC
  as a *client identifier*, so NetMon tries an IP it already knows for that MAC
  (PF covers ~84% of FDB MACs) and **only trusts it if Micetro confirms the
  MAC** — a re-leased address holds someone else — then falls back to fanning
  `filter=<mac>` across all 261 subnets (~5s hit, ~10s to prove absence).
  `deep=false` declines that and says why. One scan at a time process-wide;
  60s result cache; writes nothing to the DB.
- **Filtering works**, contrary to an earlier note here: `field=value` with `^`
  for prefix, and a bare value is a free-text match. The "broken" claim came
  from probing `state=Assigned` against a range holding no Assigned addresses
  and misreading the correct 0.
- **Endpoints:** `GET /ipamRecords/<ip>` (lookup), `GET /ranges` +
  `GET /ranges/{ref}/ipamRecords` (the unscheduled `--once` sweep),
  `GET /dhcpScopes`. All list calls `offset`/`limit` paged.
- **Writes:** `ddi_addresses` + `ddi_scopes` (migration 031), replace-on-refresh.
  **No `device_state`** — a DHCP scope is not a device and the dimension column
  is an ENUM, so scope utilization is *visible but silent* until that data-model
  question is answered (spec 21 §6 / Q3). Snapshot keys `micetro.addresses` and
  `micetro.dhcp` carry per-run coverage counts.
- **MAC precedence:** lease → reservation → ARP discovery, with the winner's
  origin stored in `mac_origin`. A lease means the DHCP server handed that
  address to that MAC; discovery can be a scan interval stale. DHCPv6 leases
  carry `duid`/`iaid` rather than a MAC, so v6-only addresses identify by name
  alone (spec 21 Q5).
- **Scale.** Micetro's address space is not NetMon's device count — one `/16`
  container holds 65,534 addresses against a ~3,600 device registry. Only
  `subnet = true` ranges are walked, and a record is kept only if it carries a
  MAC, a DNS name, a lease, a reservation, or a non-`Free` state. Rows therefore
  scale with *assignments*.
- **Failure modes.** `max_records` / `max_ranges` **raise** rather than
  truncate — a half-mirror that looks complete is the fabrication §4.5 forbids,
  and the first `--once` run reports the real numbers to raise them to. Any
  fetch error raises before a single row is written, so prior rows stay visibly
  stale. A pager that ignores `offset` trips `MAX_PAGES` and fails loud.
- **`--once` only, for DHCP scopes.** 261 scopes in 2 requests; fleet-wide
  capacity has no search-time equivalent (nobody searches for "which pools are
  full") and it is where the uncontested value was — 2 pools at 100%.
  `sweep_addresses` defaults **off**; it is the expensive half.
- **Config:** `[micetro] enabled, url, username, password, verify_ssl,
  deep_scan, lookup_concurrency, cache_ttl_s, sweep_addresses, sweep_scopes,
  page_size, max_records, max_ranges, scope_warn_pct, scope_crit_pct`.

### Nightly DHCP MAC check (`ddi_mac_check.py`, spec 29)

The one scheduled Micetro task, behind `[micetro] mac_check_enabled` (default off).

* **Endpoints (GET only):** `/dhcpScopes`, then per scope `/dhcpScopes/{ref}/leases` and `/dhcpScopes/{ref}/dhcpReservations`. About 523 requests, under a minute. No per-device calls. There is no global `/dhcpReservations` on this build (HTTP 400, code 5001).
* **Cadence:** ticks hourly and sweeps at `mac_check_hour` (default 02:00 local) when the last sweep is over 12 hours old, or straight away if none has run. `python -m netmon.collectors.ddi_mac_check --once` sweeps immediately.
* **Writes:** `ddi_mac_checks` (migration 046), replace-on-refresh after a successful sweep.
* **Failure modes:** a failed `/dhcpScopes` fails the sweep into `collector_health` (`ddi_mac_check`) and keeps the last results. A scope that fails to read makes only the devices in it `unknown`; it is never reported as a mismatch.
