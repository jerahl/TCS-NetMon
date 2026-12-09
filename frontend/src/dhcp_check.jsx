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
