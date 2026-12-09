import React from "react";
import { getJSON, qs } from "../api.js";
import { Card, Loading, ErrorMsg, Dot, SourceBadge, sevColor, PageHeader } from "../primitives.jsx";
import { CameraDetailPage } from "./camera_detail.jsx";
import { CamThumb } from "./camera_snapshot.jsx";
import { CameraOpsTab } from "./camera_ops.jsx";
import { RunTrail, DECISION_COLOR } from "./automation.jsx";
import { ageOf } from "../format.js";
import { DhcpMismatchList, useDhcpMismatches } from "../dhcp_check.jsx";

// Cameras — the camera fleet as its own page, navigated by Milestone's own
// group tree (spec 20 S3, owner-directed 2026-09-07).
//
// This was a tab on #/surveillance. It is a page because it is where camera
// work actually happens, and because a 2,662-camera fleet needs a persistent
// navigator beside the detail rather than a table you leave and come back to.
// The layout deliberately mirrors #/wireless: same two-column shell, same
// collapse memory, same rule that a collapsed group still confesses its
// problems (CLAUDE.md §4.5).
//
// The tree axis is XProtect's cameraGroups — 26 groups named by school code —
// not `devices.site`. Those two agree closely on this estate but they are
// different facts: the group is how the surveillance team files a camera, the
// site is how the network resolver placed it. The owner asked for the Milestone
// tree, so the group is the spine and the site name rides along as a subtitle.

const REFRESH_MS = 30000;
const NAV_COLLAPSE_KEY = "netmon.cameras.collapsedGroups";

// Tier → dot severity. Blind is a warning, not a failure: it is the source
// saying it cannot tell (spec 19 §13).
const TIER_SEV = {
  up: "ok",
  down_confirmed: "crit",
  down_source_only: "crit",
  down_network_only: "warn",
  recorder_fault: "warn",
};
// The filter vocabulary the removed Cameras tab carried as chips. Kept whole,
// as a select rather than a chip row, because the navigator rail is 380px and
// seven chips wrap into an unreadable block (spec 19 §14).
export const STATUS_FILTERS = [
  ["", "All cameras"],
  ["problems", "Anything not simply up"],
  ["down_confirmed", "Down — both probes agree"],
  ["down_source_only", "Milestone down — network reaches it"],
  ["down_network_only", "No ICMP"],
  ["recorder_fault", "Recorder fault — camera fine, recorder failing it"],
  ["blind", "Blind — no Milestone verdict"],
  ["stale", "Milestone status stale"],
  ["up", "Up"],
  ["no_view", "Not in any Smart Client view"],
  ["dhcp", "DHCP doesn't match (Micetro)"],
];

// Sort orders for the navigator and the wall. "Not in a view first" puts the
// cameras nobody is watching (migration 043) at the top of every group, then
// falls back to name order, so the rest of the list reads as it always has.
export const SORTS = [
  ["name", "Sort: name"],
  ["no_view", "Sort: not in a view first"],
];

// True only when the view walk has *seen* the camera and found it in no view.
// `null` is "NetMon does not know yet" and must never count as unwatched.
export const notInView = (cam) => cam.view_count === 0;

// One line naming the views a camera is in: the first two paths, then "+N".
// Empty when the walk has not run (view_names null) or found none — the
// "no view" tag covers that case.
export function viewLine(cam) {
  const v = cam.view_names;
  if (!v || !v.length) return "";
  return v.slice(0, 2).join(", ") + (v.length > 2 ? ` +${v.length - 2} more` : "");
}

export function camCompare(sort) {
  const byName = (a, b) => String(a.name).localeCompare(String(b.name));
  if (sort !== "no_view") return byName;
  return (a, b) => (notInView(b) - notInView(a)) || byName(a, b);
}

// Does a camera match one filter value? `problems` is the union of every tier
// that is not plainly up, plus blind — the question an operator actually asks.
export function matchesStatus(cam, status, dhcpIds = null) {
  if (!status) return true;
  // Spec 29: the nightly DHCP check's mismatches. Unknown until the list loads.
  if (status === "dhcp") return !!dhcpIds && dhcpIds.has(cam.device_id);
  if (status === "no_view") return notInView(cam);
  const blind = cam.source_status === "blind";
  if (status === "blind") return blind;
  if (status === "stale") return isStale(cam);
  if (status === "problems") return blind || (cam.reachability && cam.reachability !== "up");
  // "Up" means every probe says so — a stale Milestone verdict plus a ping is
  // only half of that.
  if (status === "up") return !blind && !isStale(cam) && cam.reachability === "up";
  return cam.reachability === status;
}

const TIER_LABEL = {
  up: "Up — platform and network both reach it",
  down_confirmed: "Down — Milestone and ICMP agree it is unreachable",
  down_source_only: "Milestone down — the network reaches it, Milestone cannot",
  down_network_only: "No ICMP — never answers ping; most camera models never do",
  recorder_fault: "Recorder fault — the camera talks to Milestone; its recording server failed it",
};

// Milestone's verdict for this camera has not been re-confirmed within the
// collector's window (milestone.ess_stale_after_s): neither up nor down.
export const isStale = (cam) => cam.source_status === "stale";

function camSev(cam) {
  if (cam.source_status === "blind") return "warn";
  // Ping alone says up: not enough to paint it green. A ping-down tier still
  // shows, because that half of the evidence is current.
  if (isStale(cam) && cam.reachability === "up") return "unknown";
  return TIER_SEV[cam.reachability] || "unknown";
}

function camTitle(cam) {
  if (cam.source_status === "blind") return "Blind — Milestone has no verdict for this camera";
  if (isStale(cam)) {
    const age = ageOf(cam.source_updated_at);
    return `Stale — Milestone last confirmed this camera's status ${age ? `${age} ago` : "long ago"}`
      + (cam.reachability === "up" ? "; it answers ping"
         : cam.reachability === "down_network_only" ? "; it does not answer ping" : "");
  }
  return TIER_LABEL[cam.reachability] || "Unknown — no probe has an opinion";
}

function loadCollapsed() {
  try {
    const raw = localStorage.getItem(NAV_COLLAPSE_KEY);
    return raw ? new Set(JSON.parse(raw)) : null;
  } catch {
    return null;  // private mode / corrupt value — fall back to defaults
  }
}

function saveCollapsed(set) {
  try {
    localStorage.setItem(NAV_COLLAPSE_KEY, JSON.stringify([...set]));
  } catch {
    /* non-fatal: collapse state is a convenience, not data */
  }
}

// One group node and its cameras. Exported for the render check.
export function GroupNode({ group, rows, activeId, collapsed, onToggle, depth = 0 }) {
  const n = (v) => Number(v) || 0;
  // Counted from the group's own roll-up, not from `rows` — `rows` is the
  // filtered view, and a search must not make a school look healthy.
  const bad = n(group.down_confirmed) + n(group.down_source_only);
  const soft = n(group.down_network_only) + n(group.blind);
  const worst = bad ? "crit" : soft ? "warn" : n(group.total) ? "ok" : "unknown";
  const holdsActive = rows.some((c) => String(c.device_id) === String(activeId));
  // Milestone counts children NetMon may not have imported. A gap is a real
  // finding — cameras in the VMS that the registry has never seen.
  const missing = n(group.milestone_camera_count) - n(group.total);

  return (
    <div className="host-nav-section" style={depth ? { marginLeft: depth * 10 } : undefined}>
      <div className={"host-nav-site" + (collapsed ? " collapsed" : "")}
           role="button" tabIndex={0}
           aria-expanded={!collapsed}
           onClick={() => onToggle(group.id)}
           onKeyDown={(e) => {
             if (e.key === "Enter" || e.key === " ") { e.preventDefault(); onToggle(group.id); }
           }}
           title={`${group.name}${group.site_display_name ? ` — ${group.site_display_name}` : ""}` +
                  ` · ${n(group.total)} camera(s)` +
                  `${bad ? ` · ${bad} needing attention` : ""}` +
                  `${soft ? ` · ${soft} no ICMP or blind` : ""}` +
                  `${missing > 0 ? ` · ${missing} in Milestone not imported` : ""}`}>
        <span className="caret" aria-hidden="true">▾</span>
        <span className="site-name">
          {group.name}
          {group.site_display_name && (
            <span className="dim" style={{ fontWeight: 400, marginLeft: 6, fontSize: 10 }}>
              {group.site_display_name}
            </span>
          )}
        </span>
        {bad > 0 && <span className="site-prob">{bad}</span>}
        <span className="h-count"><Dot severity={worst} /> {rows.length}</span>
      </div>
      <div className={"host-nav-children" + (collapsed ? " hidden" : "")}>
        {rows.map((cam) => (
          <a key={cam.device_id}
             className={"host-nav-host" + (String(cam.device_id) === String(activeId) ? " active" : "")}
             href={`#/cameras/${cam.device_id}`}
             title={`${cam.name}${cam.ip ? ` · ${cam.ip}` : ""}${cam.model ? ` · ${cam.model}` : ""}`}>
            <span title={camTitle(cam)}><Dot severity={camSev(cam)} /></span>
            <span className="h-id">
              {cam.name}
              {viewLine(cam) && (
                <span className="h-views" title={cam.view_names.join("\n")}>
                  {viewLine(cam)}
                </span>
              )}
            </span>
            {isStale(cam) && (
              <span className="h-count" title={camTitle(cam)}>stale</span>
            )}
            {notInView(cam) && (
              <span className="h-count" style={{ color: sevColor("warn") }}
                    title="In no shared Smart Client view — nobody is watching this camera">
                no view
              </span>
            )}
            {cam.recording_state === "up" && (
              <span className="h-count" title="recording now">●</span>
            )}
          </a>
        ))}
        {rows.length === 0 && (
          <div className="host-nav-hint">
            {n(group.total) === 0
              ? (missing > 0
                  ? `${missing} camera(s) in Milestone, none imported`
                  : "no cameras in this group")
              : "none match the filter"}
          </div>
        )}
      </div>
      {collapsed && holdsActive && (
        <div className="host-nav-hint">contains the selected camera</div>
      )}
    </div>
  );
}

export function CamerasPage({ id, query = {} }) {
  const [groups, setGroups] = React.useState(null);
  const [cams, setCams] = React.useState(null);
  const [error, setError] = React.useState(null);
  const [collapsed, setCollapsed] = React.useState(() => loadCollapsed() || new Set());
  const [seeded, setSeeded] = React.useState(false);
  const [status, setStatus] = React.useState(query.status || "");
  const [sort, setSort] = React.useState(query.sort === "no_view" ? "no_view" : "name");
  const [q, setQ] = React.useState(query.q || "");
  // Only to decide whether the bulk-operations pane may render at all; the API
  // enforces the same floor, so this is about not showing an admin surface to
  // someone who would only be refused.
  const [role, setRole] = React.useState(null);
  // Nightly data (spec 29), so read once per visit, not on the refresh cycle.
  const dhcp = useDhcpMismatches("camera");

  React.useEffect(() => {
    let live = true;
    getJSON("/auth/me").then((me) => live && setRole(me?.role || "viewer"))
      .catch(() => live && setRole("viewer"));
    return () => { live = false; };
  }, []);

  React.useEffect(() => {
    let live = true;
    const load = () => {
      getJSON("/api/surveillance/camera-groups")
        .then((r) => { if (live) { setGroups(r); setError(null); } })
        .catch((e) => { if (live) setError(e); });
      // The whole fleet in one read, as ZCD's navigator did: grouping and
      // filtering happen here, so switching groups costs nothing. 2,662 rows
      // of eight columns is ~0.4 MB and is already what the old tab fetched.
      getJSON("/api/surveillance/cameras" + qs({}))
        .then((r) => { if (live) setCams(r); })
        .catch(() => { if (live) setCams([]); });
    };
    load();
    const t = setInterval(load, REFRESH_MS);
    return () => { live = false; clearInterval(t); };
  }, []);

  // Automation results only feed the problems view, so they are fetched only
  // while it is open — and refreshed on the same cycle as the fleet.
  // null = loading, {error} = failed, else device_id → latest run.
  const [automation, setAutomation] = React.useState(null);
  React.useEffect(() => {
    if (status !== "problems") return undefined;
    let live = true;
    const load = () => getJSON("/api/surveillance/cameras/automation")
      .then((r) => { if (live) setAutomation(Object.fromEntries(r.map((x) => [x.device_id, x]))); })
      .catch((e) => { if (live) setAutomation({ error: e }); });
    load();
    const t = setInterval(load, REFRESH_MS);
    return () => { live = false; clearInterval(t); };
  }, [status]);

  const activeId = id || null;

  // First visit with no saved preference: collapse everything except the group
  // holding the selected camera, so 26 groups open navigable rather than as one
  // 2,662-row scroll.
  React.useEffect(() => {
    if (seeded || !groups || !cams || loadCollapsed()) return;
    const active = cams.find((c) => String(c.device_id) === String(activeId));
    const activeGroups = new Set((active?.group_ids || []));
    const all = new Set(groups.map((g) => g.id).filter((gid) => !activeGroups.has(gid)));
    setCollapsed(all);
    setSeeded(true);
  }, [groups, cams, activeId, seeded]);

  const toggle = React.useCallback((gid) => {
    setCollapsed((prev) => {
      const next = new Set(prev);
      next.has(gid) ? next.delete(gid) : next.add(gid);
      saveCollapsed(next);
      return next;
    });
  }, []);

  const setAllCollapsed = React.useCallback((ids, value) => {
    const next = value ? new Set(ids) : new Set();
    saveCollapsed(next);
    setCollapsed(next);
  }, []);

  if (error) return <ErrorMsg error={error} />;
  if (!groups || !cams) return <Loading what="camera fleet" />;

  return (
    <CamerasView groups={groups} cams={cams} activeId={activeId} query={query}
                 collapsed={collapsed} onToggle={toggle} onAllCollapsed={setAllCollapsed}
                 status={status} onStatus={setStatus}
                 sort={sort} onSort={setSort} automation={automation}
                 q={q} onQ={setQ} role={role} dhcp={dhcp} />
  );
}

// The render half, split from the fetching half so the render check can drive
// it with fixed data — a component that only renders after a fetch is never
// exercised at build time, which is how "usedKnown is not defined" shipped.
export function CamerasView({ groups, cams, activeId, collapsed, onToggle, onAllCollapsed,
                              status = "", onStatus, sort = "name", onSort = () => {},
                              q, onQ, query = {}, role = null, automation = null,
                              dhcp = null }) {
  const n = (v) => Number(v) || 0;
  const needle = (q || "").trim().toLowerCase();
  const isProblem = (c) => c.source_status === "blind"
    || (c.reachability && c.reachability !== "up");

  const dhcpIds = dhcp?.rows ? new Set(dhcp.rows.map((r) => r.device_id)) : null;
  const shown = cams.filter((c) =>
    matchesStatus(c, status, dhcpIds)
    && (!needle || `${c.name} ${c.site || ""} ${c.model || ""} ${c.ip || ""} ${c.mac || ""}`
        .toLowerCase().includes(needle)));
  const compare = camCompare(sort);
  shown.sort(compare);
  // View data exists once any camera has a known count; until the first walk
  // lands, the view filter and sort are offered but say why they are empty.
  const viewsKnown = cams.some((c) => c.view_count !== null && c.view_count !== undefined);
  const staleCams = cams.filter(isStale);
  // The newest confirmation among the stale rows: how long since Milestone's
  // event feed said anything about any of them.
  const staleSince = staleCams.reduce((t, c) =>
    (c.source_updated_at && (!t || c.source_updated_at > t) ? c.source_updated_at : t), null);
  const unwatched = cams.filter(notInView).length;

  // Bucket by group membership. A camera in two groups appears under both —
  // that is what Smart Client does, and hiding the second membership would
  // misrepresent where the camera is filed.
  const byGroup = new Map(groups.map((g) => [g.id, []]));
  const ungrouped = [];
  for (const c of shown) {
    const ids = (c.group_ids || []).filter((gid) => byGroup.has(gid));
    if (ids.length === 0) ungrouped.push(c);
    else for (const gid of ids) byGroup.get(gid).push(c);
  }
  for (const rows of byGroup.values()) rows.sort(compare);

  // Groups with something wrong float to the top — an outage is never a scroll
  // away. Within each band, Milestone's own path order.
  const ordered = [...groups].sort((a, b) => {
    const badA = n(a.down_confirmed) + n(a.down_source_only) ? 0 : 1;
    const badB = n(b.down_confirmed) + n(b.down_source_only) ? 0 : 1;
    return badA - badB
      || String(a.path || a.name).localeCompare(String(b.path || b.name));
  });

  const allIds = groups.map((g) => g.id);
  const allCollapsed = allIds.length > 0 && allIds.every((gid) => collapsed.has(gid));
  const problems = cams.filter(isProblem).length;
  const bad = groups.reduce((t, g) => t + n(g.down_confirmed) + n(g.down_source_only), 0);
  const stale = groups.length > 0 ? groups[0].updated_at : null;

  return (
    <div className="page">
      <PageHeader
        title="Cameras"
        pills={[
          { label: "cameras", value: cams.length.toLocaleString() },
          { label: "groups", value: String(groups.length) },
          bad ? { label: "needing attention", value: String(bad), severity: "crit" }
              : { label: "reachable", value: "all", severity: "ok" },
        ]}
        range="Live"
      />
      <div className="subtitle">
        Milestone camera groups · <SourceBadge source="milestone" />{" "}
        tree from XProtect, status from <SourceBadge source="milestone-ess" /> and{" "}
        <SourceBadge source="poller" />
        {" · "}<a href="#/surveillance">surveillance overview →</a>
      </div>

      {staleCams.length > 0 && (
        <div className="set-banner" role="status">
          <b>Milestone camera status is stale for {staleCams.length.toLocaleString()} camera(s).</b>{" "}
          Milestone's event feed (ESS) last confirmed them{" "}
          {ageOf(staleSince) ? `${ageOf(staleSince)} ago` : "at an unknown time"}, so they show
          as <i>stale</i> rather than up or down until it answers again — check NetMon Status
          for the Milestone collector.{" "}
          {status !== "stale" && (
            <button type="button" className="linkish" onClick={() => onStatus("stale")}>
              show them</button>
          )}
        </div>
      )}

      <div className="switch-layout">
        <div className="card host-nav cam-nav-card">
          <div className="host-nav-tools">
            <span>{shown.length.toLocaleString()} of {cams.length.toLocaleString()} cameras ·{" "}
              {groups.length} groups</span>
            <button type="button" className="linkish"
                    onClick={() => onAllCollapsed(allIds, !allCollapsed)}>
              {allCollapsed ? "Expand all" : "Collapse all"}
            </button>
            {role === "admin" && (
              <a className="linkish" style={{ marginLeft: 8 }}
                 href={"#/cameras?tab=ops" + (q ? `&q=${encodeURIComponent(q)}` : "")
                       + (status ? `&status=${encodeURIComponent(status)}` : "")}
                 title="bulk firmware operations — admin only, dry-run by default">
                Bulk ops
              </a>
            )}
          </div>
          <div className="host-nav-tools">
            <select className="cfb-select" style={{ width: "100%" }} value={status}
                    onChange={(e) => onStatus(e.target.value)}
                    title="filter by what the probes say about each camera">
              {STATUS_FILTERS.map(([v, label]) => (
                <option key={v || "all"} value={v}>
                  {label}{v === "problems" ? ` (${problems})` : ""}
                  {v === "stale" ? ` (${staleCams.length})` : ""}
                  {v === "no_view" ? (viewsKnown ? ` (${unwatched})` : " (not collected yet)") : ""}
                  {v === "dhcp" && dhcpIds ? ` (${dhcpIds.size})` : ""}
                </option>
              ))}
            </select>
          </div>
          <div className="host-nav-tools">
            <select className="cfb-select" style={{ width: "100%" }} value={sort}
                    onChange={(e) => onSort(e.target.value)}
                    title={"order cameras within each group" + (viewsKnown ? ""
                      : " — Smart Client view data has not been collected yet")}>
              {SORTS.map(([v, label]) => (
                <option key={v} value={v}>
                  {label}{v === "no_view" && viewsKnown ? ` (${unwatched})` : ""}
                </option>
              ))}
            </select>
          </div>
          <div className="host-nav-tools">
            <input type="text" placeholder="filter cameras…" value={q}
                   onChange={(e) => onQ(e.target.value)} style={{ width: "100%" }} />
          </div>
          <div className="cam-nav-list">
          {groups.length === 0 ? (
            <div className="host-nav-hint">
              No camera groups cached. The Milestone collector walks
              /cameraGroups; if this stays empty check NetMon Status for a
              degraded groups walk.
            </div>
          ) : (
            <React.Fragment>
              {ordered.map((g) => (
                <GroupNode key={g.id} group={g} rows={byGroup.get(g.id) || []}
                           activeId={activeId} collapsed={collapsed.has(g.id)}
                           onToggle={onToggle} />
              ))}
              {ungrouped.length > 0 && (
                <GroupNode
                  group={{ id: "__ungrouped", name: "Not in any group",
                           total: ungrouped.length, milestone_camera_count: ungrouped.length }}
                  rows={ungrouped} activeId={activeId}
                  collapsed={collapsed.has("__ungrouped")} onToggle={onToggle} />
              )}
            </React.Fragment>
          )}
          </div>
        </div>

        <div className="sw-main">
          {query.tab === "ops" && role === "admin" ? (
            // Bulk operations, admin only (spec 20 S8 / D11). Reached by URL
            // rather than by a tab strip: this is not somewhere to land while
            // browsing a wall of stills, and a viewer who types the URL gets
            // the wall, not a page of buttons the API would refuse anyway.
            <CameraOpsTab
              deviceIds={shown.slice(0, 50).map((c) => c.device_id)}
              deviceNames={Object.fromEntries(shown.map((c) => [c.device_id, c.name]))} />
          ) : activeId ? (
            <CameraDetailPage id={activeId} embedded query={query} />
          ) : (
            <React.Fragment>
            {status === "problems" && <AutomationResults rows={shown} runs={automation} />}
            {status === "dhcp" && (
              <DhcpMismatchList data={dhcp} noun="cameras"
                                rows={new Set(shown.map((c) => c.device_id))}
                                hrefFor={(r) => `#/cameras/${r.device_id}`} />
            )}
            <ThumbnailWall rows={shown} total={cams.length} problems={problems}
                           onProblems={() => onStatus("problems")}
                           resetKey={`${status}|${q || ""}`} />
            </React.Fragment>
          )}
        </div>
      </div>
    </div>
  );
}


// What the remediation workflow last did about each problem camera: the
// newest run, its decisive step (escalated, cycled PoE, refused by a guard)
// and any action waiting for approval. Click a row for the full step trail.
export function AutomationResults({ rows, runs }) {
  const [open, setOpen] = React.useState(null);
  if (runs && runs.error) return <ErrorMsg error={runs.error} />;
  const withRun = runs ? rows.filter((c) => runs[c.device_id]).length : 0;
  const pending = runs ? rows.reduce((t, c) => t + (runs[c.device_id]?.pending_proposals || 0), 0) : 0;
  return (
    <Card title="Automation results"
          kicker={runs ? `${withRun.toLocaleString()} of ${rows.length.toLocaleString()} have a run`
                         + (pending ? ` · ${pending} awaiting approval` : "") : ""}
          link={{ href: "#/automation", label: "Automation" }} tight>
      {!runs ? <Loading what="automation results" /> : rows.length === 0 ? (
        <div className="msg" style={{ padding: 14 }}>No problem cameras match the filter.</div>
      ) : (
        <div className="cam-auto-list">
          <table className="grid">
            <thead><tr><th>Camera</th><th>State</th><th>Last run</th><th>Result</th></tr></thead>
            <tbody>
              {rows.map((c) => {
                const r = runs[c.device_id];
                const isOpen = r && open === r.run_id;
                return (
                  <React.Fragment key={c.device_id}>
                    <tr className={r ? "clickable" : undefined}
                        onClick={r ? () => setOpen(isOpen ? null : r.run_id) : undefined}
                        title={r ? "show this run's step trail" : undefined}>
                      <td><a href={`#/cameras/${c.device_id}`} onClick={(e) => e.stopPropagation()}>
                        {c.name}</a>
                        {c.site && <span className="dim" style={{ marginLeft: 6, fontSize: 11 }}>{c.site}</span>}
                      </td>
                      <td title={camTitle(c)}><Dot severity={camSev(c)} />{" "}
                        <span style={{ fontSize: 11 }}>
                          {c.source_status === "blind" ? "blind"
                            : (c.reachability || "unknown").replace(/_/g, " ") + (isStale(c) ? " · stale" : "")}
                        </span></td>
                      <td className="mono" style={{ fontSize: 11 }}
                          title={r ? `run #${r.run_id} · ${r.started_at}` : undefined}>
                        {r ? `${ageOf(r.started_at) || "—"} ago` : <span className="dim">—</span>}
                      </td>
                      <td style={{ fontSize: 12 }}>
                        {!r ? <span className="dim">no automation run</span> : (
                          <>
                            <span style={{ color: DECISION_COLOR[r.result_decision || r.status]
                                                  || "var(--fg-2)" }}>
                              {r.result || r.status}
                            </span>
                            {r.shadow ? <span className="dim" style={{ marginLeft: 6, fontSize: 10 }}>SHADOW</span> : null}
                            {r.pending_proposals > 0 && (
                              <span style={{ marginLeft: 6, fontSize: 10, color: "var(--accent)" }}>
                                {r.pending_proposals} awaiting approval</span>
                            )}
                            {(r.result_detail || r.message) && (
                              <div className="dim cam-auto-detail" title={r.result_detail || r.message}>
                                {r.result_detail || r.message}
                              </div>
                            )}
                          </>
                        )}
                      </td>
                    </tr>
                    {isOpen && (
                      <tr><td colSpan={4} style={{ paddingLeft: 20 }}>
                        <div className="dim" style={{ fontSize: 11, marginBottom: 4 }}>
                          #{r.run_id} · {r.workflow_title || r.workflow} · {r.trigger_reason}
                          {r.message ? ` — ${r.message}` : ""}
                        </div>
                        <RunTrail runId={r.run_id} />
                      </td></tr>
                    )}
                  </React.Fragment>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </Card>
  );
}


// ZCD's camera wall, in the pane the detail will occupy once a camera is
// picked: browse the stills, click through to one.
//
// 48 tiles per page, which was ZCD's hard cap and is now the page size: it is
// 48 simultaneous proxied fetches into the camera VLAN, bounded server-side by
// `[camera_snapshot] max_concurrent`, and it is about as many stills as anyone
// reads at once. The cap used to be the end of the wall — "first 48 of 1,204,
// narrow the filter to see others" — which meant the other 1,156 cameras were
// unreachable from here unless you could name them. Paging keeps the same
// bounded page and lets you walk the rest (owner-directed 2026-09-08).
const WALL_PAGE = 48;

export function ThumbnailWall({ rows, total, problems, onProblems, resetKey = "" }) {
  const [page, setPage] = React.useState(0);

  // Back to page 1 when the *filter* changes, not when the data refreshes. The
  // page reloads the fleet every 30s and hands down a fresh array each time; if
  // that reset the page, a wall left open on page 7 would jump home twice a
  // minute.
  React.useEffect(() => { setPage(0); }, [resetKey]);

  const pages = Math.max(1, Math.ceil(rows.length / WALL_PAGE));
  // Clamped rather than corrected in state: a filter that shrinks the fleet
  // while page 7 is open must render page 4's last tiles, not an empty grid,
  // and doing it here keeps the render a pure function of props + page.
  const current = Math.min(page, pages - 1);
  const start = current * WALL_PAGE;
  const shown = rows.slice(start, start + WALL_PAGE);
  const go = (n) => setPage(Math.max(0, Math.min(pages - 1, n)));

  return (
    <Card title="Camera wall" source="milestone"
          kicker={pages > 1
            ? `${(start + 1).toLocaleString()}–${(start + shown.length).toLocaleString()}`
              + ` of ${rows.length.toLocaleString()} · page ${current + 1} of ${pages}`
            : `${rows.length.toLocaleString()} camera(s)`}
          tight>
      {rows.length === 0 ? (
        <div className="msg" style={{ padding: 14 }}>
          No cameras match the current filter.
          {problems > 0 && (
            <> {problems.toLocaleString()} of {total.toLocaleString()} are not simply up —{" "}
              <button type="button" className="linkish" onClick={onProblems}>
                show only those</button>.
            </>
          )}
        </div>
      ) : (
        <React.Fragment>
          <div className="cam-grid">
            {shown.map((c) => <CamThumb key={c.device_id} cam={c} />)}
          </div>
          {pages > 1 && (
            <nav className="cam-wall-pager" aria-label="Camera wall pages">
              <button type="button" className="btn sm" disabled={current === 0}
                      onClick={() => go(current - 1)}
                      title="previous 48 cameras">‹ Prev</button>
              <span className="cwp-at" aria-live="polite">
                Page {current + 1} of {pages}
                <span className="dim">
                  {" · "}{(start + 1).toLocaleString()}–{(start + shown.length).toLocaleString()}
                  {" of "}{rows.length.toLocaleString()}
                </span>
              </span>
              <button type="button" className="btn sm" disabled={current >= pages - 1}
                      onClick={() => go(current + 1)}
                      title="next 48 cameras">Next ›</button>
              {pages > 2 && (
                <span className="cwp-jump">
                  <button type="button" className="linkish" disabled={current === 0}
                          onClick={() => go(0)}>first</button>
                  <button type="button" className="linkish" disabled={current >= pages - 1}
                          onClick={() => go(pages - 1)}>last</button>
                </span>
              )}
            </nav>
          )}
          <div className="msg" style={{ fontSize: 11, padding: "10px 14px 0" }}>
            Stills are fetched through NetMon so the camera login never reaches
            the browser. A tile that cannot show one says why rather than going
            blank — pick a camera for its full detail.
            {pages > 1 && " Each page fetches its own 48 stills when you open it."}
          </div>
        </React.Fragment>
      )}
    </Card>
  );
}
