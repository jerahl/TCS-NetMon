# Spec 29 — DHCP MAC check for APs and cameras

**Status:** built 2026-12-09 on `claude/ddi-mac-check`. Read-only (GET only), no new dependency. `[micetro] mac_check_enabled` (default **false**) turns it on.
**Owner decisions (2026-12-09):** run it as a **nightly sweep** (an exception to spec 21 §7b / D12, scoped to this check only); note **all four** mismatch kinds in §3.

## 1. What it answers

For every wireless AP and every camera: does Micetro's DHCP agree with the MAC NetMon knows for the device at its IP? NetMon's MAC comes from the source that owns the device (XIQ `ap_details.mgmt_mac`, Milestone `cameras.mac`). Micetro is the district's DHCP. If they disagree, the device page says so.

## 2. Source and cost

Probed live on 2026-12-09:

| Call | Returns | Cost |
|---|---|---|
| `GET /dhcpScopes` | 261 scopes, each with `range` (CIDR) | 1 request |
| `GET /dhcpScopes/{ref}/leases` | `dhcpLeases[]`: `mac`, `address`, `name`, `lease` (expiry or `NEVER EXPIRES`) | 1 per scope, ~0.05 s |
| `GET /dhcpScopes/{ref}/dhcpReservations` | `dhcpReservations[]`: `clientIdentifier` (MAC), `addresses[]`, `name` | 1 per scope, ~0.01 s |

That is **~523 GETs per sweep, under a minute**, and no per-device requests at all. The obvious design (one `GET /ipamRecords/<ip>` per device) would be ~3,300. A global `GET /dhcpReservations` does not exist on this build (HTTP 400, code 5001).

On this estate cameras hold a DHCP **reservation** by MAC (a lease that never expires); APs hold ordinary dynamic **leases**.

### Why scheduled, when spec 21 §7b says on-demand

§7b dropped the schedule because the address mirror cost ~2,000 requests to pre-answer questions nobody had asked. This check is different: it is a fleet-wide comparison nobody can usefully ask for one device at a time, and it costs a quarter of that, once a night. The owner approved it on 2026-12-09. Nothing else about §7b changes: `/api/ddi/resolve` stays on-demand and the address mirror stays unscheduled.

## 3. The comparison

Per device, with its IP and MAC (MACs compared as bare lowercase hex):

| Code | Meaning | Applies to |
|---|---|---|
| `ip_other_mac` | A current lease or a reservation for the device's IP names a **different MAC**. A real conflict: an IP collision, or a stale NetMon record. | APs, cameras |
| `not_in_dhcp` | No current lease and no reservation for the device's IP. Static address, or outside every managed scope. | APs, cameras |
| `no_reservation` | The camera's IP has no reservation for its MAC (it may hold a plain lease). Cameras are expected to be reserved. | cameras |
| `reserved_elsewhere` | The device's MAC is reserved for a **different IP** than the one it is using. | APs, cameras |

Rules:

* A device can carry several codes. `no_reservation` is not reported when `not_in_dhcp` or `reserved_elsewhere` already says it.
* When the device's MAC holds a current lease on a different IP, `not_in_dhcp` and `ip_other_mac` name it in their detail ("this MAC has a lease on …"). On 2026-12-09 that applied to 16 of the 46 conflicts, which usually means the device moved or NetMon's IP is stale.
* A lease whose expiry has passed is ignored; `NEVER EXPIRES` and unparseable expiries count as current.
* **Verdict** per device: `mismatch` if any code applies, `ok` if none, `unknown` if the answer could not be known (below).

### Unknown is not a mismatch

* If the device's IP falls in a scope whose leases or reservations failed to read, its verdict is `unknown` with the scope named. It is never reported as `not_in_dhcp`.
* `reserved_elsewhere` needs every scope read. If any scope failed, it is only reported where a reservation elsewhere was actually seen; its absence is never claimed.
* A device with no IP or no MAC in NetMon is `unknown` ("NetMon has no IP/MAC for this device").

## 4. Schedule

The task ticks hourly. A sweep runs when no sweep has ever completed, or when the local hour equals `mac_check_hour` and the last sweep is more than 12 hours old. Restarts do not cause extra sweeps. A skipped tick writes nothing.

If `GET /dhcpScopes` fails, the sweep fails into `collector_health` (collector `ddi_mac_check`) and the previous results stay, visibly aged by `checked_at`. Per-scope failures do not fail the sweep; they make the affected devices `unknown` (§3).

## 5. Storage

Migration 046, `ddi_mac_checks`: one row per AP/camera, replace-on-refresh after a successful sweep, `checked_at` and `updated_at` on every row, no history. Columns: `device_id` (PK), `kind` (`ap`/`camera`), `ip`, `mac`, `verdict`, `findings` (JSON list of `{code, detail}`), `scope_name`, `checked_at`, `updated_at`.

## 6. Where it surfaces

* `GET /api/ddi/mac-check/{device_id}` returns the stored row (or `{checked: false}`), with `stale: true` when `checked_at` is over 36 hours old. A DB read; no Micetro call.
* AP detail and camera detail pages: when the verdict is `mismatch`, a warning note lists each finding in plain words. `unknown` shows a muted note with the reason. `ok` shows nothing. A stale result says how old it is.

* `GET /api/ddi/mac-checks?kind=ap|camera` returns every mismatched device of that kind with its findings, a count per finding, totals per verdict, and the newest `checked_at` with `stale`. A DB read; no Micetro call. Devices that could not be checked are counted, not listed.
* **Fleet lists (added 2026-12-09):** the Cameras page gains a "DHCP doesn't match (Micetro)" status filter, and the Wireless page a "DHCP doesn't match" toggle beside "Problems only". Each narrows the navigator to the mismatched devices and shows a read-only list: device (linked), each finding in words, and the IP and MAC NetMon holds, with buttons to narrow by finding. The list is fetched once per visit, not on the page's 30 s refresh, because it changes nightly.

Not in this spec: alert rules, and checking switches or other device types.

## 7. Config

```ini
[micetro]
mac_check_enabled = false
mac_check_hour = 2
mac_check_concurrency = 4
```

`mac_check_enabled` needs `[micetro] enabled = true` and takes effect on restart.

## 8. Rollback

`mac_check_enabled = false` and restart stops the sweep; rows stay, aging. Full removal: the rollback block in `migrations/046_ddi_mac_checks.sql`.
