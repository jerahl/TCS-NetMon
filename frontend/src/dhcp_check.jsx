import React from "react";
import { getJSON } from "./api.js";
import { Card, sevColor } from "./primitives.jsx";
import { ageOf } from "./format.js";

// Spec 29: the nightly DHCP MAC check, shown on the AP and camera pages.
// The data is a DB read (/api/ddi/mac-check/:id) from a sweep that runs once a
// night, so it is fetched once per page and never polled. A matching check
// draws nothing; only a mismatch, an unknown, or an aged result says anything.

const LABEL = {
  ip_other_mac: "IP assigned to another MAC",
  not_in_dhcp: "IP not in DHCP",
  no_reservation: "No DHCP reservation",
  reserved_elsewhere: "MAC reserved on another IP",
  scope_unread: "Could not check",
  no_netmon_data: "Could not check",
};

export function useDhcpCheck(id) {
  const [check, setCheck] = React.useState(null);
  React.useEffect(() => {
    let live = true;
    setCheck(null);
    if (!id) return undefined;
    getJSON(`/api/ddi/mac-check/${id}`)
      .then((c) => live && setCheck(c))
      .catch(() => { /* the note stays hidden; the check is advisory */ });
    return () => { live = false; };
  }, [id]);
  return check;
}

export function DhcpCheckNote({ check }) {
  if (!check || !check.checked) return null;
  const mismatch = check.verdict === "mismatch";
  const unknown = check.verdict === "unknown";
  if (!mismatch && !unknown && !check.stale) return null;

  const age = ageOf(check.checked_at);
  const kicker = `Micetro · checked ${age ? `${age} ago` : "at an unknown time"}`
    + (check.scope_name ? ` · scope ${check.scope_name}` : "");
  const tone = mismatch ? "warn" : "unknown";

  return (
    <Card title={mismatch ? "DHCP doesn't match" : unknown ? "DHCP check incomplete" : "DHCP check"}
          kicker={kicker}>
      <div style={{ borderLeft: `3px solid ${sevColor(tone)}`, paddingLeft: 10 }}>
        {check.stale && (
          <div className="dim" style={{ fontSize: 11, marginBottom: 6 }}>
            This result is stale: the nightly check has not run for {age || "a while"}.
          </div>
        )}
        {(check.findings || []).map((f) => (
          <div key={f.code} style={{ marginBottom: 4 }}>
            <span style={{ color: sevColor(tone), fontWeight: 600 }}>
              {LABEL[f.code] || f.code}
            </span>
            <span className="dim"> — {f.detail}</span>
          </div>
        ))}
        {!mismatch && !unknown && (
          <div className="dim">The last check matched.</div>
        )}
        <div className="dim mono" style={{ fontSize: 11, marginTop: 6 }}>
          NetMon has {check.mac || "no MAC"} at {check.ip || "no IP"}
        </div>
      </div>
    </Card>
  );
}

// The fleet view of the same check (spec 29 §6): every AP or camera whose last
// check found a mismatch, filterable by finding. Read-only — fixing DHCP is
// done in Micetro. `hrefFor(row)` links each device to its page.
export function useDhcpMismatches(kind) {
  const [data, setData] = React.useState(null);
  React.useEffect(() => {
    let live = true;
    getJSON(`/api/ddi/mac-checks?kind=${kind}`)
      .then((d) => live && setData(d))
      .catch((e) => live && setData({ error: e }));
    return () => { live = false; };
  }, [kind]);
  return data;
}

const CODE_ORDER = ["ip_other_mac", "reserved_elsewhere", "not_in_dhcp", "no_reservation"];

export function DhcpMismatchList({ data, noun = "devices", hrefFor, rows: only = null }) {
  const [code, setCode] = React.useState("");
  if (!data) return <Card title="DHCP doesn't match"><div className="dim">Loading…</div></Card>;
  if (data.error) {
    return <Card title="DHCP doesn't match">
      <div className="msg error">The DHCP check results could not be read.</div></Card>;
  }
  if (!data.checked_at) {
    return <Card title="DHCP doesn't match">
      <div className="dim">The nightly DHCP check has not run yet.</div></Card>;
  }
  // `only` narrows to the devices the page's own filters still show.
  const base = only ? data.rows.filter((r) => only.has(r.device_id)) : data.rows;
  const rows = code ? base.filter((r) => r.findings.some((f) => f.code === code)) : base;
  const t = data.totals || {};
  const checked = (t.ok || 0) + (t.mismatch || 0) + (t.unknown || 0);
  const age = ageOf(data.checked_at);
  const codes = CODE_ORDER.filter((c) => data.counts?.[c])
    .concat(Object.keys(data.counts || {}).filter((c) => !CODE_ORDER.includes(c)));

  return (
    <Card title="DHCP doesn't match"
          kicker={`${(t.mismatch || 0).toLocaleString()} of ${checked.toLocaleString()} ${noun}`
                  + ` · Micetro · checked ${age ? `${age} ago` : "?"}`} tight>
      {data.stale && (
        <div className="msg error" style={{ margin: 10 }}>
          This list is stale: the nightly DHCP check has not completed for {age || "a while"}.
          Check NetMon Status for <span className="mono">ddi_mac_check</span>.
        </div>
      )}
      {t.unknown > 0 && (
        <div className="dim" style={{ fontSize: 11, padding: "6px 10px" }}>
          {t.unknown} more could not be checked and are not listed.
        </div>
      )}
      <div style={{ display: "flex", gap: 6, flexWrap: "wrap", padding: "8px 10px" }}>
        <button type="button" className={"btn btn-sm" + (code ? "" : " primary")}
                onClick={() => setCode("")}>All ({base.length})</button>
        {codes.map((c) => {
          const n = base.filter((r) => r.findings.some((f) => f.code === c)).length;
          return (
            <button key={c} type="button" className={"btn btn-sm" + (code === c ? " primary" : "")}
                    onClick={() => setCode(code === c ? "" : c)}>
              {LABEL[c] || c} ({n})
            </button>
          );
        })}
      </div>
      {rows.length === 0 ? (
        <div className="msg" style={{ padding: 14 }}>
          {base.length === 0 ? `Every checked ${noun.replace(/s$/, "")} matches DHCP.`
                             : "None match this filter."}
        </div>
      ) : (
        <table className="grid">
          <thead><tr><th>Device</th><th>Finding</th><th>NetMon has</th></tr></thead>
          <tbody>
            {rows.map((r) => (
              <tr key={r.device_id}>
                <td>
                  <a href={hrefFor(r)}>{r.name}</a>
                  {r.site && <div className="dim" style={{ fontSize: 11 }}>{r.site}</div>}
                </td>
                <td style={{ fontSize: 12 }}>
                  {r.findings.map((f) => (
                    <div key={f.code}>
                      <span style={{ color: sevColor("warn"), fontWeight: 600 }}>
                        {LABEL[f.code] || f.code}</span>
                      <span className="dim"> — {f.detail}</span>
                    </div>
                  ))}
                </td>
                <td className="mono dim" style={{ fontSize: 11, whiteSpace: "nowrap" }}>
                  {r.ip || "—"}<br />{r.mac || "—"}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </Card>
  );
}
