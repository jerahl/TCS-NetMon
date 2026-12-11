import React from "react";
import { getJSON, postJSON } from "../api.js";
import { Card, Dot, Loading, ErrorMsg, SevText, Icon, Tabs, SourceBadge } from "../primitives.jsx";
import { SEV_RANK, sevLabel } from "../severity.js";
import { hd, LinkedTickets, RecordStatus, fmtDate } from "../helpdesk.jsx";
import {
  correlate, fmtDuration, parseTs, ruleLabel, typeLabel,
  SAVED_FILTERS, deviceWorkspaceHref,
} from "../problems_model.js";

// Problems (spec 32 §5) — a correlated work queue over the engine's open
// alerts. Alerts are grouped per (device, failure class) by problems_model.js;
// the raw per-alert table is kept as a second view. The three NetMon-native
// actions (spec 10 §2: Ack, Assign, Suppress-1h) fan out to every member
// alert through the existing routes. Operator role is enforced server-side; a
// viewer sees the 403 surfaced in the banner.

const REFRESH_MS = 30000;

// Sortable columns. Each key extracts the comparable value from an alert row;
// severity sorts by its rank (crit → ok), the rest lexically. Location and
// device type are the operator asks — group a fault to its site / its kind.
const SORTS = {
  severity: (a) => SEV_RANK[a.severity] ?? -1,
  site: (a) => (a.site || "").toLowerCase(),
  device_type: (a) => (a.device_type || "").toLowerCase(),
  device_name: (a) => (a.device_name || String(a.device_id) || "").toLowerCase(),
  rule_name: (a) => (a.rule_name || "").toLowerCase(),
  opened_at: (a) => a.opened_at || "",
};

function sortRows(rows, key, dir) {
  const get = SORTS[key];
  if (!get) return rows;
  const mul = dir === "asc" ? 1 : -1;
  // Stable tie-break: newest-opened first, so equal locations/types keep a
  // sensible, deterministic order.
  return [...rows].sort((a, b) => {
    const va = get(a), vb = get(b);
    if (va < vb) return -1 * mul;
    if (va > vb) return 1 * mul;
    return (b.opened_at || "").localeCompare(a.opened_at || "");
  });
}

// Filter dropdown, matching the Events console (evt-filter styling). Options
// are derived from the loaded open set, so the choices are always self-
// consistent with what's on screen and need no extra round-trip.
function Select({ label, value, onChange, options }) {
  return (
    <label className="evt-filter">
      <span>{label}</span>
      <select value={value} onChange={(e) => onChange(e.target.value)}>
        <option value="">All</option>
        {options.map((o) => (
          <option key={o} value={o}>{o}</option>
        ))}
      </select>
    </label>
  );
}

function SortHeader({ label, col, sort, setSort }) {
  const active = sort.key === col;
  const arrow = active ? (sort.dir === "asc" ? " ▲" : " ▼") : "";
  const toggle = () =>
    setSort(active ? { key: col, dir: sort.dir === "asc" ? "desc" : "asc" }
                   : { key: col, dir: col === "severity" || col === "opened_at" ? "desc" : "asc" });
  return (
    <th className="sortable" aria-sort={active ? (sort.dir === "asc" ? "ascending" : "descending") : "none"}
        onClick={toggle} title={`Sort by ${label.toLowerCase()}`}>
      {label}{arrow}
    </th>
  );
}

// A problem's detail drawer (spec 25 §7): what the alert is, and which help
// desk tickets NetMon links to it. Reachable as #/problems/{id}, including for
// a problem that has since closed (it is no longer in the open list, so its
// summary comes from the links endpoint, which resolves any alert id).
function ProblemDrawer({ id, row, onClose }) {
  const [rec, setRec] = React.useState(null);
  React.useEffect(() => {
    let live = true;
    hd("GET", `/api/helpdesk/links?record_type=problem&record_id=${id}`)
      .then((r) => live && setRec(r.record || false)).catch(() => live && setRec(false));
    return () => { live = false; };
  }, [id]);
  return (
    <div className="evt-drawer open" role="dialog" aria-label={`Problem ${id}`}>
      <div className="drawer-h">
        <h3>Problem #{id}</h3>
        <div className="h-spacer" />
        <button type="button" className="btn sm ghost" onClick={onClose} aria-label="Close">✕</button>
      </div>
      <div className="drawer-b">
        {rec === false && !row ? <div className="msg">Problem #{id} does not exist.</div> : (
          <div className="drawer-section">
            <div className="drawer-trigger">{row ? `${row.rule_name} — ${row.device_name || row.device_id}` : rec?.title || "…"}</div>
            <div className="hd-rec-meta">
              {row ? <><Dot severity={row.severity} /> <SevText severity={row.severity} /></> : rec && <RecordStatus status={rec.status} />}
              {(row?.site || rec?.site) && <span>{row?.site || rec?.site}</span>}
              <span>opened {fmtDate(row?.opened_at || rec?.created)}</span>
              {row?.acked_by && <span>acked by {row.acked_by}</span>}
              {row?.assigned_to && <span>owner {row.assigned_to}</span>}
            </div>
          </div>
        )}
        {(row || rec) && <LinkedTickets recordType="problem" recordId={Number(id)} compact />}
      </div>
    </div>
  );
}


// ─── Problems workspace ──────────────────────────────────────────────────

const STATE_TONE = { New: "warn", Assigned: "info", Acknowledged: "ok" };

function Kpi({ label, value, tone, title }) {
  return (
    <div className={"prb-kpi" + (tone ? " " + tone : "")} title={title || undefined}>
      <span className="prb-kpi-v">{value}</span>
      <span className="prb-kpi-l">{label}</span>
    </div>
  );
}

function QueueRow({ p, selected, checked, onSelect, onCheck }) {
  return (
    <div className={"prb-row sev-" + p.severity + (selected ? " selected" : "")}
         role="option" aria-selected={selected} tabIndex={0}
         onClick={() => onSelect(p.key)}
         onKeyDown={(e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); onSelect(p.key); } }}>
      <input type="checkbox" className="prb-check" checked={checked}
             aria-label={`Select ${p.device_name}`}
             onClick={(e) => e.stopPropagation()} onChange={(e) => onCheck(p.key, e.target.checked)} />
      <div className="prb-row-main">
        <div className="prb-row-top">
          <span className="prb-dev mono">{p.device_name}</span>
          <span className="prb-dur mono" title={p.opened_at ? `opened ${p.opened_at} UTC` : ""}>{fmtDuration(p.ageS)}</span>
        </div>
        <div className="prb-row-title">
          {p.title}
          {p.persistent && <span className="prb-tag">Persistent</span>}
        </div>
        <div className="prb-row-meta">
          <span>{p.site || "No site"}</span>
          <span>·</span>
          <span>{p.alerts.length} alert{p.alerts.length === 1 ? "" : "s"}</span>
          <span className="h-spacer" />
          <span className={"prb-state " + STATE_TONE[p.state]}>{p.state}</span>
        </div>
      </div>
    </div>
  );
}

function SiteGroup({ site, items, open, onToggle, children }) {
  const worst = items.reduce((w, p) => ((SEV_RANK[p.severity] ?? -1) > (SEV_RANK[w] ?? -1) ? p.severity : w), "unknown");
  return (
    <div className="prb-site">
      <button type="button" className="prb-site-h" onClick={onToggle} aria-expanded={open}>
        <span className={"prb-caret" + (open ? " open" : "")}><Icon name="chevron" size={12} /></span>
        <Dot severity={worst} />
        <span className="prb-site-name">{site}</span>
        <span className="prb-site-n mono">{items.length}</span>
      </button>
      {open && children}
    </div>
  );
}

function Timeline({ p }) {
  const [rows, setRows] = React.useState(null);
  const [err, setErr] = React.useState(null);
  React.useEffect(() => {
    let live = true;
    setRows(null); setErr(null);
    // /api/events filters by name LIKE, so narrow to this exact device after.
    getJSON(`/api/events?q=${encodeURIComponent(p.device_name)}&limit=200`)
      .then((r) => live && setRows(r.filter((e) => e.device_id === p.device_id).slice(0, 40)))
      .catch((e) => live && setErr(e));
    return () => { live = false; };
  }, [p.device_id, p.device_name]);
  if (err) return <ErrorMsg error={err} />;
  if (!rows) return <Loading what="events" />;
  if (!rows.length) return <div className="msg">No state transitions recorded for this device.</div>;
  return (
    <ol className="prb-timeline">
      {rows.map((e) => (
        <li key={e.id} className={"sev-" + e.severity}>
          <span className="prb-tl-dot"><Dot severity={e.severity} /></span>
          <div>
            <div className="prb-tl-h">
              <span className="mono">{e.dimension}</span>
              <span className="dim mono">{e.old_value ?? "—"} → </span>
              <span className="mono">{e.new_value ?? "—"}</span>
              {e.source && <SourceBadge source={e.source} />}
            </div>
            <div className="prb-tl-t dim" title={e.occurred_at}>
              {fmtDuration((Date.now() - (parseTs(e.occurred_at) ?? Date.now())) / 1000)} ago · {fmtDate(e.occurred_at)}
            </div>
          </div>
        </li>
      ))}
    </ol>
  );
}

function Detail({ p, busy, onAck, onAssignMe, onAssign, onSuppress, me }) {
  const [tab, setTab] = React.useState("overview");
  const href = deviceWorkspaceHref(p);
  const sameSite = p.siteCount || 0;
  return (
    <div className="prb-detail">
      <div className="prb-detail-h">
        <div className="prb-chips">
          <span className={"prb-sev " + p.severity}>{sevLabel(p.severity)}</span>
          <span className="prb-chip">{typeLabel(p.device_type)}</span>
          <span className={"prb-state " + STATE_TONE[p.state]}>{p.state}</span>
        </div>
        <h2>{p.title}</h2>
        <div className="prb-detail-dev">
          {href ? <a className="mono" href={href} title="Open the device workspace">{p.device_name} <Icon name="external" size={12} /></a>
                : <span className="mono">{p.device_name}</span>}
          <span className="dim">{p.site || "No site"} · Active for {fmtDuration(p.ageS)}</span>
        </div>
        <div className="prb-actions">
          <button className="btn primary" disabled={busy || p.acked} onClick={onAck}>
            <Icon name="check" size={13} /> {p.acked ? "Acknowledged" : "Acknowledge"}
          </button>
          <button className="btn" disabled={busy || !me || p.owner === me} onClick={onAssignMe}>
            <Icon name="user" size={13} /> Assign to me
          </button>
          <button className="btn" disabled={busy} onClick={onAssign}>Assign…</button>
          <button className="btn" disabled={busy} onClick={onSuppress}
                  title="Suppress notifications for this device for 1 hour (maintenance window). The alerts stay visible.">
            <Icon name="bell_off" size={13} /> Suppress 1h
          </button>
        </div>
        <div className="prb-owner dim">
          Owner: {p.owner || "Unassigned"}
          {p.ackedBy.length > 0 && <> · Acked by {p.ackedBy.join(", ")}</>}
        </div>
      </div>

      <Tabs active={tab} onChange={setTab} tabs={[
        { id: "overview", label: "Overview" },
        { id: "alerts", label: "Alerts", badge: p.alerts.length },
        { id: "timeline", label: "Timeline" },
      ]} />

      <div className="prb-detail-b">
        {tab === "overview" && (
          <>
            <section className="prb-sec">
              <h4>Diagnosis</h4>
              <p>{p.diagnosis}</p>
            </section>
            <div className="prb-facts">
              <div><span className="lbl">Related alerts</span><span className="v">{p.alerts.length}</span></div>
              <div><span className="lbl">Impact scope</span><span className="v">1 device</span></div>
              <div title="Other open problems at the same site — a hint, not a correlation">
                <span className="lbl">Same site</span><span className="v">{sameSite ? `${sameSite} other` : "None"}</span>
              </div>
              <div title="Dependency-aware root cause is spec 32 Phase 3">
                <span className="lbl">Root cause</span><span className="v dim">Unverified</span>
              </div>
            </div>
            <section className="prb-sec">
              <h4>Recommended checks</h4>
              <ol className="prb-checks">{p.checks.map((c) => <li key={c}>{c}</li>)}</ol>
            </section>
            <section className="prb-sec">
              <h4>Linked help desk tickets</h4>
              {p.alerts.map((a) => (
                <LinkedTickets key={a.id} recordType="problem" recordId={a.id} compact />
              ))}
            </section>
          </>
        )}
        {tab === "alerts" && (
          <table className="grid prb-alerts">
            <thead><tr><th></th><th>Rule</th><th>Opened</th><th>Last seen</th><th>Ack</th><th>Owner</th><th></th></tr></thead>
            <tbody>
              {p.alerts.map((a) => (
                <tr key={a.id}>
                  <td><Dot severity={a.severity} /></td>
                  <td><div>{ruleLabel(a.rule_name)}</div><div className="mono dim prb-rule">{a.rule_name}</div></td>
                  <td className="mono dim" title={a.opened_at}>{fmtDuration((Date.now() - (parseTs(a.opened_at) ?? Date.now())) / 1000)} ago</td>
                  <td className="mono dim" title={a.last_seen_at || ""}>{a.last_seen_at ? fmtDuration((Date.now() - (parseTs(a.last_seen_at) ?? Date.now())) / 1000) + " ago" : "—"}</td>
                  <td>{a.acked_by ? `✓ ${a.acked_by}` : <span className="dim">—</span>}</td>
                  <td>{a.assigned_to || <span className="dim">—</span>}</td>
                  <td><span className="mono dim">#{a.id}</span></td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        {tab === "timeline" && <Timeline p={p} />}
      </div>
    </div>
  );
}

function RawAlerts({ rows, busy, onAck, onAssign, onSuppress }) {
  const [sort, setSort] = React.useState({ key: "severity", dir: "desc" });
  const shown = sortRows(rows, sort.key, sort.dir);
  if (!rows.length) return <div className="msg">No open alerts match these filters.</div>;
  return (
    <Card tight kicker={`${rows.length} open alert(s)`}>
      <div className="prb-raw-scroll">
        <table className="grid sticky-head">
          <thead>
            <tr>
              <th></th>
              <SortHeader label="Severity" col="severity" sort={sort} setSort={setSort} />
              <SortHeader label="Device" col="device_name" sort={sort} setSort={setSort} />
              <SortHeader label="Location" col="site" sort={sort} setSort={setSort} />
              <SortHeader label="Type" col="device_type" sort={sort} setSort={setSort} />
              <SortHeader label="Rule" col="rule_name" sort={sort} setSort={setSort} />
              <SortHeader label="Open for" col="opened_at" sort={sort} setSort={setSort} />
              <th>Owner</th><th>Ack</th><th>Actions</th>
            </tr>
          </thead>
          <tbody>
            {shown.map((a) => (
              <tr key={a.id}>
                <td><Dot severity={a.severity} /></td>
                <td><SevText severity={a.severity} /></td>
                <td className="mono">{a.device_name || a.device_id}</td>
                <td>{a.site || <span className="dim">—</span>}</td>
                <td className="dim">{a.device_type || "—"}</td>
                <td className="mono">{a.rule_name}</td>
                <td className="mono dim" title={a.opened_at}>{fmtDuration((Date.now() - (parseTs(a.opened_at) ?? Date.now())) / 1000)}</td>
                <td>{a.assigned_to || <span className="dim">—</span>}</td>
                <td>{a.acked_by ? `✓ ${a.acked_by}` : <span className="dim">—</span>}</td>
                <td className="evt-actions">
                  <a className="btn sm" href={`#/problems/${a.id}`} title="Open the problem this alert belongs to">Problem</a>
                  {!a.acked_by && <button className="btn sm" disabled={busy} onClick={() => onAck([a.id])}>Ack</button>}
                  <button className="btn sm" disabled={busy} onClick={() => onAssign([a.id])}>Assign</button>
                  <button className="btn sm" disabled={busy} onClick={() => onSuppress([a.id])}>Suppress 1h</button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </Card>
  );
}

/**
 * The workspace, given loaded rows. Split from ProblemsPage so render-check
 * can exercise it with fixture alerts and no network.
 */
export function ProblemsWorkspace({ rows, me, id, busy = false, actions, now }) {
  const problems = React.useMemo(() => correlate(rows, now ?? Date.now()), [rows, now]);
  const [view, setView] = React.useState("queue");
  const [saved, setSaved] = React.useState("all");
  const [q, setQ] = React.useState("");
  const [site, setSite] = React.useState("");
  const [dtype, setDtype] = React.useState("");
  const [bySite, setBySite] = React.useState(false);
  const [openSites, setOpenSites] = React.useState(() => new Set());
  const [selKey, setSelKey] = React.useState(null);
  const [checked, setChecked] = React.useState(() => new Set());

  // Deep link: #/problems/{alertId} selects the problem holding that alert.
  React.useEffect(() => {
    if (!id) return;
    const hit = problems.find((p) => p.alerts.some((a) => String(a.id) === String(id)));
    if (hit) setSelKey(hit.key);
  }, [id, problems.length > 0]); // eslint-disable-line react-hooks/exhaustive-deps

  const siteOpts = [...new Set(rows.map((a) => a.site).filter(Boolean))].sort();
  const typeOpts = [...new Set(rows.map((a) => a.device_type).filter(Boolean))].sort();
  const ql = q.trim().toLowerCase();
  const savedTest = SAVED_FILTERS.find((f) => f.id === saved)?.test || (() => true);
  const matchBase = (x) =>
    (!site || x.site === site) && (!dtype || x.device_type === dtype) &&
    (!ql || [x.device_name, x.site, x.title, x.rule_name].some((v) => v && String(v).toLowerCase().includes(ql)));
  const shown = problems.filter((p) => matchBase(p) && savedTest(p, me));
  const rawShown = rows.filter((a) => matchBase(a));

  // Same-site counts for the "Same site" hint.
  const perSite = {};
  for (const p of problems) if (p.site) perSite[p.site] = (perSite[p.site] || 0) + 1;

  const sel = shown.find((p) => p.key === selKey) || problems.find((p) => p.key === selKey) || shown[0] || null;
  const selWithSite = sel ? { ...sel, siteCount: sel.site ? (perSite[sel.site] || 1) - 1 : 0 } : null;

  const select = (key) => {
    setSelKey(key);
    const p = problems.find((x) => x.key === key);
    // Shareable URL without a hashchange (which would re-run routing).
    if (p && typeof history !== "undefined") history.replaceState(null, "", `#/problems/${p.primaryId}`);
  };
  const check = (key, on) => setChecked((s) => { const n = new Set(s); on ? n.add(key) : n.delete(key); return n; });
  const checkedProblems = problems.filter((p) => checked.has(p.key));
  const idsOf = (ps) => ps.flatMap((p) => p.alerts.map((a) => a.id));

  const crit = problems.filter((p) => p.severity === "crit").length;
  const warn = problems.filter((p) => p.severity === "warn").length;
  const unacked = problems.filter((p) => !p.acked).length;
  const collapsed = rows.length - problems.length;

  const queue = bySite
    ? Object.entries(shown.reduce((acc, p) => { (acc[p.site || "No site"] ||= []).push(p); return acc; }, {}))
        .sort((a, b) => b[1].length - a[1].length || a[0].localeCompare(b[0]))
    : null;
  const rowEl = (p) => (
    <QueueRow key={p.key} p={p} selected={sel?.key === p.key} checked={checked.has(p.key)}
              onSelect={select} onCheck={check} />
  );

  return (
    <div className="page prb-page">
      <div className="prb-head">
        <div>
          <h1>Problems</h1>
          <div className="subtitle">
            Correlated alerts and active device problems
            {collapsed > 0 && <> · {rows.length} alerts grouped into {problems.length} problems</>}
          </div>
        </div>
        <div className="h-spacer" />
        <div className="prb-kpis">
          <Kpi label="Active problems" value={problems.length} />
          <Kpi label="Critical" value={crit} tone={crit ? "err" : null} />
          <Kpi label="Warning" value={warn} tone={warn ? "warn" : null} />
          <Kpi label="Unacknowledged" value={unacked} tone={unacked ? "warn" : null} />
          <Kpi label="Raw alerts" value={rows.length} title="Open alert rows before correlation" />
        </div>
      </div>

      <div className="prb-toolbar">
        <div className="seg-toggle" role="tablist" aria-label="View">
          <button type="button" className={"seg-btn" + (view === "queue" ? " active" : "")} onClick={() => setView("queue")}>
            <Icon name="layers" size={13} /> Problems
          </button>
          <button type="button" className={"seg-btn" + (view === "raw" ? " active" : "")} onClick={() => setView("raw")}>
            <Icon name="list" size={13} /> Raw alerts
          </button>
        </div>
        <label className="prb-search">
          <Icon name="search" size={13} />
          <input type="search" placeholder="Filter device, site, problem…" value={q} onChange={(e) => setQ(e.target.value)} />
        </label>
        <Select label="Site" value={site} onChange={setSite} options={siteOpts} />
        <Select label="Type" value={dtype} onChange={setDtype} options={typeOpts} />
        {view === "queue" && (
          <label className="prb-toggle">
            <input type="checkbox" checked={bySite} onChange={(e) => setBySite(e.target.checked)} /> Group by site
          </label>
        )}
      </div>

      {view === "queue" && (
        <div className="prb-saved" role="tablist" aria-label="Saved filters">
          {SAVED_FILTERS.map((f) => {
            const n = problems.filter((p) => matchBase(p) && f.test(p, me)).length;
            return (
              <button key={f.id} type="button" className={"prb-saved-btn" + (saved === f.id ? " on" : "")}
                      onClick={() => setSaved(f.id)}>
                {f.label} <span className="mono">{n}</span>
              </button>
            );
          })}
        </div>
      )}

      {view === "raw" ? (
        <RawAlerts rows={rawShown} busy={busy} onAck={actions.ack} onAssign={actions.assign} onSuppress={actions.suppress} />
      ) : (
        <div className="prb-ws">
          <div className="prb-queue">
            <div className="prb-queue-h">
              <input type="checkbox" aria-label="Select all shown"
                     checked={shown.length > 0 && shown.every((p) => checked.has(p.key))}
                     onChange={(e) => setChecked(e.target.checked ? new Set(shown.map((p) => p.key)) : new Set())} />
              <span className="prb-queue-title">Problem queue</span>
              <span className="mono dim">{shown.length}</span>
              <span className="h-spacer" />
              <span className="dim">Grouped by device and failure type</span>
            </div>
            {checkedProblems.length > 0 && (
              <div className="prb-bulk">
                <span>{checkedProblems.length} selected</span>
                <span className="h-spacer" />
                <button className="btn sm" disabled={busy} onClick={() => actions.ack(idsOf(checkedProblems))}>Acknowledge</button>
                <button className="btn sm" disabled={busy || !me} onClick={() => actions.assignTo(idsOf(checkedProblems), me)}>Assign to me</button>
                <button className="btn sm" disabled={busy} onClick={() => actions.assign(idsOf(checkedProblems))}>Assign…</button>
                <button className="btn sm ghost" onClick={() => setChecked(new Set())}>Clear</button>
              </div>
            )}
            <div className="prb-queue-b" role="listbox" aria-label="Problems">
              {shown.length === 0 ? (
                <div className="msg">{problems.length ? "No problems match these filters." : "No open problems."}</div>
              ) : queue ? (
                queue.map(([s, items]) => (
                  <SiteGroup key={s} site={s} items={items}
                             open={!openSites.has(s)}
                             onToggle={() => setOpenSites((o) => { const n = new Set(o); n.has(s) ? n.delete(s) : n.add(s); return n; })}>
                    {items.map(rowEl)}
                  </SiteGroup>
                ))
              ) : shown.map(rowEl)}
            </div>
          </div>
          {selWithSite ? (
            <Detail p={selWithSite} busy={busy} me={me}
                    onAck={() => actions.ack(sel.alerts.filter((a) => !a.acked_by).map((a) => a.id))}
                    onAssignMe={() => actions.assignTo(sel.alerts.map((a) => a.id), me)}
                    onAssign={() => actions.assign(sel.alerts.map((a) => a.id))}
                    onSuppress={() => actions.suppress([sel.primaryId])} />
          ) : (
            <div className="prb-detail prb-empty"><div className="msg">Select a problem to investigate.</div></div>
          )}
        </div>
      )}
    </div>
  );
}

export function ProblemsPage({ id }) {
  const [rows, setRows] = React.useState(null);
  const [loadErr, setLoadErr] = React.useState(null);
  const [actErr, setActErr] = React.useState(null);
  const [busy, setBusy] = React.useState(false);
  const [me, setMe] = React.useState(null);

  const load = React.useCallback(() => {
    getJSON("/api/alerts").then((r) => { setRows(r); setLoadErr(null); }).catch(setLoadErr);
  }, []);

  React.useEffect(() => {
    getJSON("/auth/me").then((u) => setMe(u?.username || null)).catch(() => {});
    load();
    const t = setInterval(load, REFRESH_MS);
    return () => clearInterval(t);
  }, [load]);

  // Fan an action out over alert ids; one failure is reported, the rest stand.
  async function fan(ids, fn) {
    if (!ids.length) return;
    setBusy(true); setActErr(null);
    const res = await Promise.allSettled(ids.map(fn));
    const bad = res.filter((r) => r.status === "rejected");
    if (bad.length) setActErr(`${bad.length} of ${ids.length} action(s) failed: ${bad[0].reason?.message || bad[0].reason}`);
    setBusy(false);
    load();
  }
  const actions = {
    ack: (ids) => fan(ids, (i) => postJSON(`/api/alerts/${i}/ack`)),
    assignTo: (ids, who) => fan(ids, (i) => postJSON(`/api/alerts/${i}/assign`, { assignee: who })),
    assign: (ids) => {
      const who = window.prompt("Assign to (leave blank to clear):", "");
      if (who === null) return;
      return fan(ids, (i) => postJSON(`/api/alerts/${i}/assign`, { assignee: who }));
    },
    // Suppression is a device-scoped maintenance window, so one call per device.
    suppress: (ids) => fan(ids, (i) => postJSON(`/api/alerts/${i}/suppress`)),
  };

  if (!rows) return loadErr ? <ErrorMsg error={loadErr} /> : <Loading what="problems" />;
  const known = !id || rows.some((a) => String(a.id) === String(id));
  return (
    <>
      {loadErr && <div className="msg error prb-banner">Refresh failed — showing the last loaded data. {String(loadErr.message || loadErr)}</div>}
      {actErr && <div className="msg error prb-banner">{actErr}</div>}
      <ProblemsWorkspace rows={rows} me={me} id={id} busy={busy} actions={actions} />
      {/* A closed alert is no longer in the open set: keep the old drawer so
          its linked tickets stay reachable from #/problems/{id}. */}
      {id && !known && <ProblemDrawer id={id} row={null} onClose={() => { location.hash = "#/problems"; }} />}
    </>
  );
}
