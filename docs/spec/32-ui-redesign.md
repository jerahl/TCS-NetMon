# Spec 32 — UI redesign: problem-centred operations workflow

**Status:** Phases 1–2 built on `claude/ui-redesign` (2026-12-10). Phases 3–6 planned.
**Scope:** frontend only. No migration, no new API route, no new dependency.

## 1. Why

The Wireless APs and Switches pages already feel like network administration
workspaces: a device navigator, telemetry panels and diagnostic tabs. Problems
reads like raw database output instead. On the day of review it showed 143 open
alerts, and a single failed device often appeared three times, once each for
`device_source_down`, `device_down` and `unreachable_confirmed`.

The redesign keeps the dark NOC look and the information density. What changes
is the workflow: NetMon is organised around **problems and investigations**,
and the source integrations (XIQ, PF, SNMP, Milestone, …) are the evidence.

Wireless APs and Switches are the reference pattern and are **not restyled**,
except where they pick up a shared token or component without any visible
change in behaviour.

## 2. Standard layout

Every page that covers a fleet (devices, endpoints, tickets) uses the same
three panes:

| Pane | Job |
|---|---|
| Global navigation (sidebar) | Pick an operational area |
| Context navigator | Find and select a device, site or record |
| Detail workspace | Investigate without losing your place |

## 3. Design tokens (Phase 1)

Changes to `:root` in `styles.css`. This is a deliberate departure from the
verbatim ZCD port, and the old values stay in comments next to the new ones.

| Token | Old | New | Role |
|---|---|---|---|
| `--bg` | `#0d1117` | `#0e131c` | Page background |
| `--bg-1` | `#131822` | `#171f2b` | Panels |
| `--line-2` | `#2c3650` | `#303b4a` | Borders (strong) |
| `--sel` | — | `#25354b` | Selection |
| `--ok` | `#34d399` | `#34d399` | Healthy |
| `--warn` | `#f5b300` | `#fbbf24` | Warning |
| `--err` | `#f25f5c` | `#f87171` | Critical |
| `--info` | `#5fa8d3` | `#60a5fa` | Information |

`SEV_COLOR` in `primitives.jsx` is aligned to the same values so that inline
severity colours match the stylesheet.

Rules:
- Red only ever means critical health. It is never used for an ordinary
  action button. `.btn.primary` therefore changes from `--zbx` red to the
  `--accent` blue on every page. `.btn-danger` stays red, because it marks
  destructive operator actions such as a PoE cycle.
- Sans-serif for navigation and prose. Monospace only for MAC, IP, port,
  identifiers and telemetry.

**Icons.** The sidebar's generic squares become line icons. These are inline
SVG path data in `frontend/src/icons.jsx`, in the Lucide style (24-unit grid,
2 px stroke), written by hand rather than installed. A `lucide-react` package
would be a new frontend dependency, and CLAUDE.md §3 needs owner sign-off for
that. If the owner later approves the package, swapping it in only touches
`icons.jsx`. An unknown icon name falls back to the old square.

## 4. Navigation (Phase 1)

```
OPERATIONS        Overview · Problems (count) · Sites · Events · Changes
INFRASTRUCTURE    Wireless APs · Wireless Analytics · Switches · Surveillance · Cameras · VoIP
ACCESS & SERVICE  NAC · Helpdesk · Tickets · Issues
SYSTEM            NetMon Status · Servers↗ · FortiGate↗ · Automation* · Registry* · Settings*
                  (* admin only, unchanged gating)
```

- Problems moves from under Helpdesk to second in Operations, and shows the
  open-alert count.
- "Global" is relabelled **Overview**, "Site Map" **Sites**, and "XIQ · Status"
  **Wireless Analytics**. Routes don't change, so every existing link and
  bookmark still works.
- The long list of per-source pills at the bottom of the sidebar becomes one
  compact **Integration health** widget. It says either "All N healthy" or
  "K need attention" and names the failing sources. It links to NetMon Status,
  which already shows the full detail. A source with `unknown` status counts as
  needing attention, never as healthy (§4.5).

## 5. Problems (Phase 2)

### 5.1 Correlation (browser-side, no schema change)

Open alerts are grouped into **problems** keyed by `(device_id, failure class)`.
No alert row is changed or hidden: each member is still listed in the
problem's Alerts tab, and still in the Raw alerts view.

| Class | Member rules | Problem title |
|---|---|---|
| `connectivity` | `unreachable_confirmed`, `device_down`, `network_unreachable`, `device_source_down`, `source_unreachable` | See below |
| `hardware` | `recorder_hardware_critical`, `recorder_hardware_degraded` | Recorder hardware fault |
| *(any other rule)* | that rule alone | Friendly rule label |

The title of a connectivity problem comes from which probes agree. These are
the same tiers as migration 024:

| Evidence present | Title |
|---|---|
| `unreachable_confirmed`, or both a network rule (`device_down`/`network_unreachable`) and a source rule (`device_source_down`/`source_unreachable`) | **Device unreachable** |
| Source rule(s) only | **Management source unavailable** |
| Network rule(s) only | **No network response** |

A problem's severity is the worst of its members. Its start time is the
earliest `opened_at`. It counts as acknowledged only when **every** member is
acked, and its owner is the shared `assigned_to` (or "Mixed").

Why this isn't wider: grouping by site or by upstream device needs reliable
topology. That is Phase 3 (§7). Collapsing every alert at a school into one row
would hide independent failures, and that is worse than showing duplicates.

### 5.2 Layout

- KPI strip: active problems, critical, warning, unacknowledged, and raw alert
  count.
- Toolbar: search, site and type selects, **saved filters** (All · Mine ·
  Critical · New < 1 h · Long-running > 24 h · Unassigned · Unacknowledged),
  a group-by-site toggle and a **Problems / Raw alerts** view toggle.
- Left: the problem queue. Each row has a severity bar, the device, the
  title, the site, the alert count and a human-readable duration ("3h 12m").
  Rows can be bulk-selected. With grouping on, sites collapse and expand the way
  the AP navigator does.
- Right: a persistent detail panel with three tabs. **Overview** has the
  diagnosis, related alert count, impact, a "same site" count (a hint, not a
  correlation), root-cause status (always
  "Unverified" until Phase 3), recommended checks and linked help desk
  tickets. **Alerts** lists the members. **Timeline** shows recent
  `state_events` for the device.
- Actions: Acknowledge, Assign to me, Assign…, Suppress 1h. Each one fans out
  to every member alert through the existing `/api/alerts/{id}/…` routes, and
  the bulk bar does the same across the selected problems. Server-side role
  enforcement is unchanged.
- A device link opens the right workspace: a switch opens Switches, an AP opens
  AP Detail, a camera opens Camera Detail, and anything else opens the Registry
  search.
- `#/problems/{alertId}` still works. It selects the problem that contains that
  alert. A closed alert falls back to the existing drawer, which still shows
  its linked tickets.
- The 30 s refresh keeps the current selection, filters and scroll position.

### 5.3 Lifecycle (display only, for now)

The states shown are derived from existing columns: **New** (not acked,
unassigned), **Assigned**, **Acknowledged**. The full lifecycle (investigating,
monitoring, suppressed, resolved) needs a `problems` table and is Phase 3.

## 6. Out of scope for Phases 1–2

- Wireless APs and Switches visual changes.
- Any backend change.
- Topology-based root-cause correlation.

## 7. Later phases

| Phase | Scope |
|---|---|
| 3 | Server-side problems: `problems` table (migration), lifecycle states, dependency-aware grouping using `lldp_neighbors`/FDB uplinks ("IDF switch down → 20 APs/cameras behind it"), and a "possible upstream outage" banner |
| 4 | Global → NOC overview: priority queue above graphs, compact subsystem health, a site health map that filters the whole page, offline/degraded/unknown/stale shown as distinct states, a wallboard mode, and severity that explains itself (e.g. "Switching: Critical — because …") |
| 5 | Cameras/Surveillance (Health · Camera wall · Recording infrastructure), NAC endpoint investigation, VoIP PBX/trunk dashboard |
| 6 | Events/Changes timelines (relative + local times, before/after values, raw payloads), Helpdesk, NetMon Status as the full integration-health workspace, Settings categories |

## 8. Checklist

- [x] Phase 1: tokens, `icons.jsx`, nav regroup, integration-health widget, breadcrumb groups
- [x] Phase 1: `.btn.primary` red → accent blue
- [x] Phase 2: `problems_model.js` correlation + saved filters + durations
- [x] Phase 2: queue / detail workspace, site grouping, bulk ack/assign, raw view, deep links
- [x] Phase 2: render-check fixtures (workspace render + model assertions)
- [ ] Visual review on a real browser (none on the build VM; owner to check on a test deploy)

## 9. Next session

- Owner review of Phases 1–2 on a test deploy.
- Decide: approve `lucide-react` or keep the hand-drawn set.
- Phase 3 design: which topology source is trusted enough for upstream
  correlation (LLDP coverage across the fleet).
