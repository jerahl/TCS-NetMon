// Problem correlation (spec 32 §5.1) — pure JS, no React, so render-check can
// assert on it directly.
//
// Open alerts are grouped into problems keyed by (device, failure class). This
// is presentation only: no alert row is merged, hidden or modified, and every
// member stays individually actionable and visible in the raw view.
//
// Grouping is deliberately narrow. Wider grouping (same site, same upstream
// switch) needs trustworthy topology and is spec 32 Phase 3 — lumping every
// alert at a school together would hide independent failures.

import { SEV_RANK } from "./severity.js";

// Connectivity rules and which probe each one speaks for (migration 024's
// tiers): "both" = network and source agree, "net" = ICMP only, "src" = the
// source platform only.
export const CONNECTIVITY = {
  unreachable_confirmed: "both",
  device_down: "net",
  network_unreachable: "net",
  device_source_down: "src",
  source_unreachable: "src",
};

const RULE_LABEL = {
  camera_not_recording: "Camera not recording",
  config_backup_stale: "Config backup stale",
  trunk_unregistered: "SIP trunk unregistered",
  source_blind: "Source platform blind",
  automation_escalation: "Automation escalation",
  switch_port_restore: "Switch port awaiting restore",
  recorder_hardware_critical: "Recorder hardware critical",
  recorder_hardware_degraded: "Recorder hardware degraded",
  unreachable_confirmed: "Unreachable (confirmed by both probes)",
  device_down: "No ICMP response",
  network_unreachable: "Network unreachable",
  device_source_down: "Source reports device down",
  source_unreachable: "Source cannot reach device",
};

export function ruleLabel(rule) {
  if (!rule) return "Unknown rule";
  if (RULE_LABEL[rule]) return RULE_LABEL[rule];
  const s = String(rule).replace(/_/g, " ");
  return s.charAt(0).toUpperCase() + s.slice(1);
}

export function failureClass(rule) {
  if (CONNECTIVITY[rule]) return "connectivity";
  if (rule && rule.startsWith("recorder_hardware_")) return "hardware";
  return "rule:" + (rule || "unknown");
}

const TYPE_LABEL = {
  ap: "Wireless AP", switch: "Switch", camera: "Camera",
  recording_server: "Recording server", trunk: "SIP trunk", pbx: "PBX", other: "Device",
};
export function typeLabel(t) { return TYPE_LABEL[t] || (t ? String(t) : "Device"); }

// Human duration: "45s" → "<1m", "12m", "3h 12m", "2d 4h".
export function fmtDuration(secs) {
  if (secs === null || secs === undefined || Number.isNaN(secs)) return "—";
  const s = Math.max(0, Math.floor(secs));
  if (s < 60) return "<1m";
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m`;
  const h = Math.floor(m / 60);
  if (h < 24) return `${h}h ${m % 60}m`;
  const d = Math.floor(h / 24);
  return `${d}d ${h % 24}h`;
}

// The API serialises naive UTC datetimes; treat a zone-less stamp as UTC
// (same rule as format.js ageSeconds).
export function parseTs(iso) {
  if (!iso) return null;
  const s = String(iso);
  const t = Date.parse(/Z$|[+-]\d\d:?\d\d$/.test(s) ? s : s.replace(" ", "T") + "Z");
  return Number.isNaN(t) ? null : t;
}

const NEW_SECS = 3600;          // "New" saved filter: opened < 1 h ago
export const LONG_SECS = 86400; // "Long-running": open > 24 h

// Title, diagnosis and checks for one problem, from its member rules.
function describe(cls, rules, deviceType) {
  const poe = deviceType === "ap" || deviceType === "camera";
  if (cls === "connectivity") {
    const tiers = new Set(rules.map((r) => CONNECTIVITY[r]));
    const confirmed = tiers.has("both") || (tiers.has("net") && tiers.has("src"));
    if (confirmed) {
      return {
        title: "Device unreachable",
        diagnosis: "The network (ICMP) and the source platform both report this device down. " +
          "This is the highest-confidence outage tier: the device, its power or its uplink.",
        checks: [
          "Confirm the device still does not answer ping.",
          poe ? "Inspect the upstream switch port and PoE draw." : "Inspect the upstream link and neighbour.",
          "Check other problems at this site for a shared upstream cause.",
          "Review recent changes and events for this device and site.",
        ],
      };
    }
    if (tiers.has("src")) {
      return {
        title: "Management source unavailable",
        diagnosis: "The source platform cannot reach this device, and the network has not confirmed an outage. " +
          "Usually a platform-side fault (service, credential, recording server), so rebooting the device is the wrong first move.",
        checks: [
          "Check whether the device answers ping.",
          "Check the source platform's health on NetMon Status.",
          deviceType === "camera" ? "Check the camera's recording server." : "Check the device's registration on its platform.",
          "Review recent changes to credentials or platform configuration.",
        ],
      };
    }
    return {
      title: "No network response",
      diagnosis: "ICMP is silent, but the source platform has not confirmed an outage. " +
        "On cameras this is often a model that does not answer ICMP rather than a real fault.",
      checks: [
        "Compare against the source platform's status for this device.",
        "Verify ICMP is permitted to the device's management address.",
        poe ? "Inspect the upstream switch port and PoE." : "Inspect the upstream link.",
      ],
    };
  }
  if (cls === "hardware") {
    return {
      title: "Recorder hardware fault",
      diagnosis: "The recording server's iDRAC reports a hardware fault.",
      checks: [
        "Open the recorder on Surveillance and review its hardware detail.",
        "Check whether its cameras are still recording.",
      ],
    };
  }
  const rule = rules[0];
  return {
    title: ruleLabel(rule),
    diagnosis: `Alert rule "${rule}" is firing for this device.`,
    checks: ["Open the device workspace.", "Review recent events and changes."],
  };
}

/**
 * Group open alerts into problems. `alerts` is the /api/alerts row list.
 * Returns problems sorted worst-first, newest within a severity.
 */
export function correlate(alerts, now = Date.now()) {
  const groups = new Map();
  for (const a of alerts || []) {
    const cls = failureClass(a.rule_name);
    const key = a.device_id === null || a.device_id === undefined
      ? `alert:${a.id}` : `${a.device_id}|${cls}`;
    if (!groups.has(key)) groups.set(key, { key, cls, alerts: [] });
    groups.get(key).alerts.push(a);
  }
  const out = [];
  for (const g of groups.values()) {
    // Members worst-first, then by confidence (confirmed before single-probe).
    const conf = { both: 0, net: 1, src: 2 };
    g.alerts.sort((x, y) =>
      (SEV_RANK[y.severity] ?? -1) - (SEV_RANK[x.severity] ?? -1) ||
      (conf[CONNECTIVITY[x.rule_name]] ?? 9) - (conf[CONNECTIVITY[y.rule_name]] ?? 9) ||
      (x.opened_at || "").localeCompare(y.opened_at || ""));
    const first = g.alerts[0];
    const severity = g.alerts.reduce(
      (w, a) => ((SEV_RANK[a.severity] ?? -1) > (SEV_RANK[w] ?? -1) ? a.severity : w), first.severity);
    const opened = g.alerts.map((a) => a.opened_at).filter(Boolean).sort()[0] || null;
    const owners = [...new Set(g.alerts.map((a) => a.assigned_to || null))];
    const owner = owners.length === 1 ? owners[0] : "Mixed";
    const acked = g.alerts.every((a) => a.acked_by);
    const ackedBy = [...new Set(g.alerts.map((a) => a.acked_by).filter(Boolean))];
    const rules = g.alerts.map((a) => a.rule_name);
    const d = describe(g.cls, rules, first.device_type);
    const t = parseTs(opened);
    const ageS = t === null ? null : Math.max(0, (now - t) / 1000);
    out.push({
      key: g.key,
      cls: g.cls,
      primaryId: first.id,
      device_id: first.device_id,
      device_name: first.device_name || (first.device_id != null ? `device ${first.device_id}` : "—"),
      device_type: first.device_type,
      site: first.site || null,
      severity,
      opened_at: opened,
      ageS,
      alerts: g.alerts,
      owner,
      acked,
      ackedBy,
      state: acked ? "Acknowledged" : owner && owner !== "Mixed" ? "Assigned" : "New",
      persistent: ageS !== null && ageS > LONG_SECS,
      ...d,
    });
  }
  return out.sort((x, y) =>
    (SEV_RANK[y.severity] ?? -1) - (SEV_RANK[x.severity] ?? -1) ||
    (y.opened_at || "").localeCompare(x.opened_at || ""));
}

// Saved filters (spec 32 §5.2). `me` is the signed-in username.
export const SAVED_FILTERS = [
  { id: "all", label: "All", test: () => true },
  { id: "mine", label: "Mine", test: (p, me) => !!me && p.owner === me },
  { id: "crit", label: "Critical", test: (p) => p.severity === "crit" },
  { id: "new", label: "New < 1h", test: (p) => p.ageS !== null && p.ageS < NEW_SECS },
  { id: "long", label: "Long-running", test: (p) => p.persistent },
  { id: "unassigned", label: "Unassigned", test: (p) => !p.owner },
  { id: "unacked", label: "Unacknowledged", test: (p) => !p.acked },
];

// Where "open the device" goes, by type.
export function deviceWorkspaceHref(p) {
  const id = p?.device_id;
  if (id === null || id === undefined) return null;
  switch (p.device_type) {
    case "switch": return `#/switches/${id}`;
    case "ap": return `#/ap/${id}`;
    case "camera": return `#/camera/${id}`;
    case "recording_server": return "#/surveillance";
    default: return `#/ap/${id}`; // the generic device detail view
  }
}
