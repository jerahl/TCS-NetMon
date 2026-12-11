// Unified NetMon sidebar — ported from the reference global-nav idiom
// (collapsible, sections, live counts) but rewired to NetMon hash routes and
// stripped of the Zabbix-module coupling (no zabbix.php URLs, no CDN).

import React from "react";
import { getJSON } from "./api.js";
import { Icon } from "./primitives.jsx";

// Collapse state is owned by App (main.jsx): ZCD swaps the grid template on
// `.app`, so the class must sit on the ancestor, and persistence goes with it.

// Routes for all planned pages (hash-routed SPA). Pages not yet built link to
// their eventual route so the nav is complete now (DoD: "routes for all
// planned pages").
const NAV = {
  global: "#/",
  xiq: "#/xiq",
  wireless: "#/wireless",
  switches: "#/switches",
  surveillance: "#/surveillance",
  cameras: "#/cameras",
  voip: "#/voip",
  nac: "#/nac",
  events: "#/events",
  helpdesk: "#/helpdesk",
  tickets: "#/tickets",
  problems: "#/problems",
  issues: "#/issues",
  changes: "#/changes",
  map: "#/map",
  netmonStatus: "#/netmon-status",
  registry: "#/registry",
  automation: "#/automation",
  settings: "#/settings",
};

// Domains Zabbix keeps (spec 11 D1/D2): Servers stays Zabbix's; FortiGate is
// deferred to phase 11.x. Nav keeps the entries visible as deep-links into the
// existing ZCD pages inside Zabbix (spec 10 Q1, resolved 2026-07-15). The base
// URL comes from /api/meta ([web] zabbix_url); unset → entries render disabled.
const ZBX_LINKS = [
  { key: "servers", icon: "server", label: "Servers", action: "tcs.servers.view" },
  { key: "fortigate", icon: "shield", label: "FortiGate", action: "tcs.fortigate.view" },
];

export function Nav({ active, collapsed = false, onToggle }) {
  const [counts, setCounts] = React.useState(null);
  const [health, setHealth] = React.useState(null);
  const [meta, setMeta] = React.useState(null);
  const [role, setRole] = React.useState(null);

  React.useEffect(() => {
    // Static shell facts (version, Zabbix deep-link base) — once per load.
    getJSON("/api/meta")
      .then(setMeta)
      .catch(() => { /* deep-links render disabled without it */ });
    // Role only gates nav visibility — the API enforces it server-side.
    getJSON("/auth/me")
      .then((me) => setRole(me?.role || null))
      .catch(() => { /* stay hidden */ });
  }, []);

  React.useEffect(() => {
    let live = true;
    const tick = () => {
      getJSON("/api/status")
        .then((rows) => {
          if (!live) return;
          const c = { total: rows.length, switches: 0, aps: 0, cameras: 0 };
          for (const d of rows) {
            if (d.device_type === "switch") c.switches++;
            if (d.device_type === "ap") c.aps++;
            if (d.device_type === "camera") c.cameras++;
          }
          setCounts(c);
          // The open-issue badge rides the same 30s tick. Best-effort like
          // every other nav count: a tracker that is switched off 404s here
          // and the badge simply does not appear.
          getJSON("/api/issues?status=open&limit=1000")
            .then((rows) => {
              if (live) setCounts((prev) => ({ ...(prev || c), issues: rows.length || undefined }));
            })
            .catch(() => { /* no badge */ });
          // Open-alert count for Problems (spec 32 §4). Raw alerts, not
          // correlated problems: the nav promises "this many things are
          // firing", and the page itself shows how they group.
          getJSON("/api/alerts")
            .then((rows) => {
              if (!live) return;
              const crit = rows.filter((a) => a.severity === "crit").length;
              setCounts((prev) => ({ ...(prev || c), alerts: rows.length, alertsCrit: crit }));
            })
            .catch(() => { /* no badge */ });
          // The changes badge counts only what is applied and unverified —
          // the outstanding work, not the total ever recorded.
          getJSON("/api/changes/outstanding")
            .then((r) => {
              if (live) setCounts((prev) => ({ ...(prev || c), changes: r.count || undefined }));
            })
            .catch(() => { /* no badge */ });
        })
        .catch(() => { /* nav counts are best-effort */ });
      getJSON("/api/collector-health")
        .then((rows) => { if (live) setHealth(rows); })
        .catch(() => { /* pills are best-effort */ });
    };
    tick();
    const id = setInterval(tick, 30000);
    return () => { live = false; clearInterval(id); };
  }, []);

  const item = (key, href, icon, label, count, countTone) => (
    <a className={"nav-item" + (active === key ? " active" : "")} href={href} title={label}>
      <Icon name={icon} />
      <span className="nav-label-text">{label}</span>
      {count !== undefined && count !== null &&
        <span className={"nav-count" + (countTone ? " " + countTone : "")}>{count}</span>}
    </a>
  );

  return (
    <aside className={"sidebar" + (collapsed ? " collapsed" : "")}>
      <button
        type="button"
        className="sidebar-toggle"
        onClick={onToggle}
        aria-label={collapsed ? "Expand sidebar" : "Collapse sidebar"}
      >
        {collapsed ? "»" : "«"}
      </button>

      <div className="brand">
        <div className="brand-mark">NM</div>
        <div className="brand-text">
          <div className="brand-name">TCS NetMon</div>
          <div className="brand-sub">Network operations</div>
        </div>
      </div>

      <button
        type="button"
        className="nav-search"
        onClick={() => window.dispatchEvent(new CustomEvent("netmon:open-search"))}
        title="Search devices, endpoints, MACs (⌘K)"
      >
        <Icon name="search" />
        <span className="nav-label-text">Search</span>
        <span className="nav-kbd">⌘K</span>
      </button>

      {/* spec 32 §4: operational areas first, Problems second. Routes are
          unchanged — only labels and order — so bookmarks keep working. */}
      <div className="nav-section">
        <div className="nav-label">Operations</div>
        {item("global", NAV.global, "overview", "Overview")}
        {item("problems", NAV.problems, "alert", "Problems", counts?.alerts,
              counts?.alertsCrit ? "err" : counts?.alerts ? "warn" : null)}
        {item("map", NAV.map, "map", "Sites")}
        {item("events", NAV.events, "events", "Events")}
        {item("changes", NAV.changes, "changes", "Changes", counts?.changes)}
      </div>

      <div className="nav-section">
        <div className="nav-label">Infrastructure</div>
        {item("wireless", NAV.wireless, "wifi", "Wireless APs")}
        {item("xiq", NAV.xiq, "chart", "Wireless Analytics", counts?.aps)}
        {item("switches", NAV.switches, "ethernet", "Switches", counts?.switches)}
        {item("surveillance", NAV.surveillance, "cctv", "Surveillance")}
        {item("cameras", NAV.cameras, "camera", "Cameras", counts?.cameras)}
        {item("voip", NAV.voip, "phone", "VoIP")}
      </div>

      <div className="nav-section">
        <div className="nav-label">Access & service desk</div>
        {item("nac", NAV.nac, "shield", "NAC")}
        {item("helpdesk", NAV.helpdesk, "headset", "Helpdesk")}
        {item("tickets", NAV.tickets, "ticket", "Tickets")}
        {item("issues", NAV.issues, "issue", "Issues", counts?.issues)}
      </div>

      <div className="nav-section">
        <div className="nav-label">System</div>
        {item("netmon-status", NAV.netmonStatus, "pulse", "NetMon Status")}
        {role === "admin" && item("automation", NAV.automation, "automation", "Automation")}
        {role === "admin" && item("registry", NAV.registry, "registry", "Registry")}
        {role === "admin" && item("settings", NAV.settings, "gear", "Settings")}
        {ZBX_LINKS.map((l) =>
          meta?.zabbix_url ? (
            <a key={l.key} className="nav-item nav-item-ext"
               href={`${meta.zabbix_url}/zabbix.php?action=${l.action}`}
               target="_blank" rel="noopener noreferrer"
               title={`${l.label} — opens in Zabbix (retained domain)`}>
              <Icon name={l.icon} />
              <span className="nav-label-text">{l.label}</span>
              <span className="nav-ext-mark">↗</span>
            </a>
          ) : (
            <span key={l.key} className="nav-item nav-item-disabled"
                  title={`${l.label} is managed in Zabbix — set [web] zabbix_url to enable the deep-link`}>
              <Icon name={l.icon} />
              <span className="nav-label-text">{l.label}</span>
            </span>
          )
        )}
      </div>

      {health && health.length > 0 && <IntegrationHealth health={health} />}

      <div className="nav-foot">
        {meta ? `v${meta.version}` : "v…"} · {counts ? counts.total + " devices" : "…"}
      </div>
    </aside>
  );
}

// spec 32 §4: one compact widget instead of a pill per source. Anything not
// "ok" — including "unknown" — needs attention; a source nobody has heard from
// is not healthy (CLAUDE.md §4.5). Full detail lives on NetMon Status.
function IntegrationHealth({ health }) {
  const bad = health.filter((h) => h.status !== "ok");
  const worst = bad.some((h) => h.status === "error") ? "error" : bad.length ? "unknown" : "ok";
  return (
    <a className={"nav-health nav-health-" + worst} href={NAV.netmonStatus}
       title={health.map(pillTitle).join("\n")}>
      <div className="nav-health-h">
        <span className="src-pill-dot" style={{ background: HEALTH_COLOR[worst] }} />
        <span className="nav-label-text">
          <span className="nav-health-k">Integration health</span>
          <span className="nav-health-v">
            {bad.length ? `${bad.length} of ${health.length} need attention` : `All ${health.length} healthy`}
          </span>
        </span>
      </div>
      {bad.length > 0 && (
        <ul className="nav-health-list nav-label-text">
          {bad.slice(0, 4).map((h) => (
            <li key={h.name}>
              <span className="src-pill-dot" style={{ background: HEALTH_COLOR[h.status] || HEALTH_COLOR.unknown }} />
              <span className="nav-health-name">{h.name}</span>
              <span className="nav-health-st">{h.status === "error" ? "Error" : "Unknown"}</span>
            </li>
          ))}
          {bad.length > 4 && <li className="dim">+{bad.length - 4} more</li>}
        </ul>
      )}
    </a>
  );
}

const HEALTH_COLOR = { ok: "#34d399", error: "#f87171", unknown: "#8a8f98" };

function pillTitle(h) {
  const parts = [`${h.name}: ${h.status}`];
  if (h.last_success) parts.push(`last ok ${h.last_success}`);
  if (h.consecutive_failures) parts.push(`${h.consecutive_failures} consecutive failure(s)`);
  if (h.last_error) parts.push(`error: ${h.last_error}`);
  return parts.join(" · ");
}
