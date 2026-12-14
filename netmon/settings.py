"""Settings engine — web-editable configuration overlay (docs/spec/12).

``netmon.conf`` stays the bootstrap source of truth; admins override individual
keys from the web and the overrides live in ``app_settings``. Effective value:

    DB override  →  conf file  →  code default

The REGISTRY below — not the database — defines what is editable. Bootstrap and
recovery keys ([db], web bind, secure_cookies, break-glass account, dev bypass,
[security], executable paths) are deliberately absent: a web edit must never
brick boot, lock the owner out, or repoint a subprocess binary (spec 12 S2).

Secrets (kind="secret") are write-only: sealed at rest via netmon.secretbox,
decrypted only into the in-memory Config handed to collectors, and never
returned by any API.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from typing import Any

from sqlalchemy.engine import Engine

from netmon import db, secretbox
from netmon.config import Config, SourceToggle, _as_bool

log = logging.getLogger("netmon.settings")

# Sections whose defs overlay typed config dataclass attributes (def.attr);
# everything else in the registry is a raw source-section string setting.
TYPED_SECTIONS = ("web", "auth", "poller", "snmp_inventory", "engine", "history")

SECTION_LABELS = {
    "web": "Web sessions",
    "auth": "Single sign-on (SAML)",
    "poller": "Native poller",
    "snmp_inventory": "SNMP inventory sweeps",
    "engine": "Alert engine & email",
    "history": "History ring buffer",
    "xiq": "ExtremeCloud IQ",
    "packetfence": "PacketFence",
    "milestone": "Milestone XProtect",
    "milestone_agent": "Milestone agent (MIMON)",
    "threecx": "3CX",
    "rconfig": "rConfig",
    "idrac": "Dell iDRAC (recorders)",
}


@dataclass(frozen=True)
class SettingDef:
    key: str                 # "poller.ping_interval_s" — section.name
    kind: str                # str | int | bool | secret
    default: Any
    label: str
    description: str = ""
    attr: str | None = None  # dataclass attribute for TYPED_SECTIONS
    map_role: tuple[str, str] | None = None  # ("role_values"|"group_values", role)
    restart: bool = False    # False => a settings "Apply" picks it up; True => service restart
    min: int | None = None
    max: int | None = None

    @property
    def section(self) -> str:
        return self.key.split(".", 1)[0]

    @property
    def name(self) -> str:
        return self.key.split(".", 1)[1]


def _d(key, kind, default, label, description="", *, attr=None, map_role=None,
       restart=False, min=None, max=None) -> SettingDef:
    return SettingDef(key=key, kind=kind, default=default, label=label,
                      description=description, attr=attr, map_role=map_role,
                      restart=restart, min=min, max=max)


REGISTRY: list[SettingDef] = [
    # --- web ---
    _d("web.session_ttl", "int", 43200, "Session lifetime (s)",
       "Opaque session cookie lifetime.", attr="session_ttl", restart=True, min=300),

    # --- auth / SAML (break-glass + dev bypass stay file-only) ---
    _d("auth.saml_idp_entity_id", "str", "", "IdP entity ID", attr="idp_entity_id"),
    _d("auth.saml_idp_sso_url", "str", "", "IdP SSO URL", attr="idp_sso_url"),
    _d("auth.saml_idp_x509cert", "str", "", "IdP signing certificate",
       "Base64, no PEM headers.", attr="idp_x509cert"),
    _d("auth.saml_sp_entity_id", "str", "", "SP entity ID", attr="sp_entity_id"),
    _d("auth.saml_sp_acs_url", "str", "", "SP ACS URL", attr="sp_acs_url"),
    _d("auth.saml_sp_slo_url", "str", "", "SP SLO URL", attr="sp_slo_url"),
    _d("auth.saml_sp_cert", "str", "", "SP certificate", attr="sp_cert"),
    _d("auth.saml_sp_key", "secret", "", "SP private key",
       "Write-only. Used to sign AuthnRequests.", attr="sp_key"),
    _d("auth.saml_role_attr", "str", "role", "Role attribute name", attr="role_attr"),
    _d("auth.saml_group_attr", "str", "group_ids", "Group attribute name", attr="group_attr"),
    _d("auth.saml_role_admin", "str", "", "Claim values → admin",
       "Comma-separated role-claim values granting admin.", map_role=("role_values", "admin")),
    _d("auth.saml_role_operator", "str", "", "Claim values → operator",
       map_role=("role_values", "operator")),
    _d("auth.saml_role_viewer", "str", "", "Claim values → viewer",
       map_role=("role_values", "viewer")),
    _d("auth.saml_group_admin", "str", "", "Group ids → admin",
       "Comma-separated group_ids granting admin.", map_role=("group_values", "admin")),
    _d("auth.saml_group_operator", "str", "", "Group ids → operator",
       map_role=("group_values", "operator")),
    _d("auth.saml_group_viewer", "str", "", "Group ids → viewer",
       map_role=("group_values", "viewer")),

    # --- poller (fping/snmpget executable paths stay file-only) ---
    _d("poller.enabled", "bool", False, "Enable native poller", attr="enabled"),
    _d("poller.ping_interval_s", "int", 60, "Ping sweep interval (s)",
       attr="ping_interval_s", min=10),
    _d("poller.snmp_interval_s", "int", 300, "SNMP-alive interval (s)",
       attr="snmp_interval_s", min=30),
    _d("poller.fail_threshold", "int", 3, "Failures to declare DOWN",
       attr="fail_threshold", min=1),
    _d("poller.ok_threshold", "int", 2, "Successes to declare UP",
       attr="ok_threshold", min=1),
    _d("poller.fping_timeout_ms", "int", 500, "fping timeout (ms)",
       attr="fping_timeout_ms", min=50),
    _d("poller.fping_retries", "int", 1, "fping retries", attr="fping_retries", min=0),
    _d("poller.snmp_version", "str", "2c", "SNMP version", attr="snmp_version"),
    _d("poller.snmp_community", "secret", "", "SNMP RO community",
       "Write-only.", attr="snmp_community"),
    _d("poller.snmp_timeout_s", "int", 2, "snmpget timeout (s)", attr="snmp_timeout_s", min=1),
    _d("poller.snmp_retries", "int", 1, "snmpget retries", attr="snmp_retries", min=0),
    _d("poller.snmp_concurrency", "int", 20, "SNMP concurrency", attr="snmp_concurrency", min=1),

    # --- snmp_inventory ---
    _d("snmp_inventory.enabled", "bool", False, "Enable inventory sweeps", attr="enabled"),
    _d("snmp_inventory.concurrency", "int", 8, "Switches in flight", attr="concurrency", min=1),
    _d("snmp_inventory.run_timeout_s", "int", 900, "Run budget (s)",
       "Hard cap for one full run (all due sweeps, whole fleet). A run that "
       "merely outlives the fastest interval delays the next tick; it is only "
       "cancelled past this budget.", attr="run_timeout_s", min=60),
    _d("snmp_inventory.sweep_ports", "bool", True, "Sweep: ports/PoE", attr="sweep_ports"),
    _d("snmp_inventory.ports_interval_s", "int", 120, "Ports interval (s)",
       attr="ports_interval_s", min=30),
    _d("snmp_inventory.sweep_poe", "bool", True, "Sweep: PoE", attr="sweep_poe"),
    _d("snmp_inventory.poe_interval_s", "int", 300, "PoE interval (s)",
       attr="poe_interval_s", min=30),
    _d("snmp_inventory.sweep_fdb", "bool", True, "Sweep: FDB", attr="sweep_fdb"),
    _d("snmp_inventory.fdb_interval_s", "int", 900, "FDB interval (s)",
       attr="fdb_interval_s", min=60),
    _d("snmp_inventory.sweep_edp", "bool", True, "Sweep: EDP neighbors", attr="sweep_edp"),
    _d("snmp_inventory.edp_interval_s", "int", 1800, "EDP interval (s)",
       attr="edp_interval_s", min=60),
    _d("snmp_inventory.sweep_vlans", "bool", True, "Sweep: VLANs", attr="sweep_vlans"),
    _d("snmp_inventory.vlans_interval_s", "int", 3600, "VLANs interval (s)",
       attr="vlans_interval_s", min=60),
    _d("snmp_inventory.sweep_stack", "bool", True, "Sweep: stack/env", attr="sweep_stack"),
    _d("snmp_inventory.stack_interval_s", "int", 300, "Stack interval (s)",
       attr="stack_interval_s", min=30),
    _d("snmp_inventory.sweep_entity", "bool", True, "Sweep: entity inventory",
       attr="sweep_entity"),
    _d("snmp_inventory.entity_interval_s", "int", 3600, "Entity interval (s)",
       attr="entity_interval_s", min=300),

    # --- engine ---
    _d("engine.enabled", "bool", False, "Enable alert engine", attr="enabled"),
    _d("engine.interval_s", "int", 30, "Evaluation interval (s)", attr="interval_s", min=5),
    _d("engine.shadow", "bool", True, "Shadow mode",
       "ON: would-be notifications are logged, no email is sent. Turning this "
       "OFF starts real email — the Phase 8 cutover decision.", attr="shadow"),
    _d("engine.smtp_host", "str", "", "SMTP relay host", attr="smtp_host"),
    _d("engine.smtp_port", "int", 25, "SMTP port", attr="smtp_port", min=1, max=65535),
    _d("engine.smtp_from", "str", "", "From address", attr="smtp_from"),
    _d("engine.default_target", "str", "", "Default notification target", attr="default_target"),

    # --- history (bounded ≤24 h ring buffer; spec 10.6) ---
    _d("history.enabled", "bool", False, "Enable history sampler",
       "Snapshots aggregate + per-switch series into the 24 h ring buffer for "
       "the sparklines. Read-only over NetMon's own DB.", attr="enabled", restart=True),
    _d("history.interval_s", "int", 300, "Sample interval (s)", attr="interval_s",
       restart=True, min=30),
    _d("history.retention_hours", "int", 24, "Retention (hours, ≤24)",
       "Hard-capped at 24 — the charter's only metric-series exception.",
       attr="retention_hours", restart=True, min=1, max=24),

    # --- sources (raw section settings; collectors parse them) ---
    _d("xiq.enabled", "bool", False, "Enable XIQ collector"),
    _d("xiq.api_token", "secret", "", "API token", "Write-only bearer token."),
    _d("xiq.base_url", "str", "https://api.extremecloudiq.com", "Base URL"),
    _d("xiq.status_interval_s", "int", 180, "Status interval (s)", min=30),
    _d("xiq.detail_enabled", "bool", True, "Cycle: AP detail (views=FULL)"),
    _d("xiq.detail_interval_s", "int", 300, "Detail interval (s)", min=60),
    _d("xiq.clients_enabled", "bool", True, "Cycle: wireless clients",
       "Stores usernames/MACs (PII — spec 10 Q8). Disable to stop persisting."),
    _d("xiq.clients_interval_s", "int", 600, "Clients interval (s)", min=60),
    _d("xiq.ssids_enabled", "bool", True, "Cycle: SSIDs"),
    _d("xiq.ssids_interval_s", "int", 1800, "SSIDs interval (s)", min=300),

    _d("packetfence.enabled", "bool", False, "Enable PacketFence collector"),
    _d("packetfence.url", "str", "", "Base URL"),
    _d("packetfence.user", "str", "", "API user"),
    _d("packetfence.pass", "secret", "", "API password", "Write-only."),
    _d("packetfence.verify_ssl", "bool", True, "Verify TLS certificate"),
    _d("packetfence.interval_s", "int", 300, "Poll interval (s)", min=30),

    _d("milestone.enabled", "bool", False, "Enable Milestone collector"),
    _d("milestone.host", "str", "", "API Gateway host"),
    _d("milestone.user", "str", "", "API user"),
    _d("milestone.pass", "secret", "", "API password", "Write-only."),
    _d("milestone.scheme", "str", "https", "Scheme"),
    _d("milestone.client_id", "str", "GrantValidatorClient", "OAuth client id"),
    _d("milestone.verify_ssl", "bool", True, "Verify TLS certificate"),
    _d("milestone.interval_s", "int", 120, "Poll interval (s)", min=30),
    _d("milestone.ess_enabled", "bool", True, "Events/State snapshot in the cycle",
       "The once-per-cycle getState that gives every camera its source_status. "
       "Turn it off only when the live subscription below is carrying that "
       "state — with both off, camera status has no source and rows go stale."),
    _d("milestone.ess_live", "bool", False, "Live Events/State subscription",
       "Holds one subscription open and applies camera state as events arrive, "
       "instead of once per cycle. Registers a supervised task at startup, so "
       "this one needs a service restart rather than Apply.", restart=True),
    _d("milestone.ess_open_timeout", "int", 30, "ESS handshake timeout (s)",
       "How long the Events/State WebSocket upgrade may take before the connect "
       "is abandoned. The websockets default of 10s is not always enough on this "
       "gateway — raise it when 'timed out during opening handshake' is in the "
       "log and the Config API is answering normally. Costs latency on a dead "
       "socket, never a fabricated value.", min=5, max=120),
    _d("milestone.ess_command_timeout", "int", 45, "ESS command timeout (s)",
       "How long each Events/State command (startSession, addSubscription, "
       "getState) may take to answer. The Event Server normally answers in ~3s "
       "but has been measured at 20.9s, so the old fixed 20s counted slow "
       "answers as failed snapshots. Costs latency on a hung server, never a "
       "fabricated value.", min=10, max=180),
    _d("milestone.ess_narrow", "bool", True, "Narrow the Events/State subscription",
       "Subscribe only to the event types NetMon reads (camera and recorder "
       "Communication, recorder CPU, retention and service state) instead of "
       "every event. The wildcard makes the Event Server push ~190 events/s of "
       "motion and recording churn to NetMon. Turn off only to compare against "
       "the old behaviour. The per-cycle snapshot picks it up on Apply; the "
       "live subscription only after a service restart.", restart=True),
    _d("milestone.ess_stale_after_s", "int", 1800, "Camera status goes stale after (s)",
       "A camera's ESS up/down verdict that has not been re-confirmed for this "
       "long is shown as 'stale' instead — not up, not down — and stops driving "
       "alerts and automation. 0 disables.", min=0),

    _d("milestone.register_new", "bool", True, "Register new Milestone cameras",
       "Add cameras and recorders Milestone lists but NetMon has never seen, "
       "placed at their recorder's site (spec 34).", restart=True),
    _d("milestone.register_max", "int", 200, "New devices per cycle (max)", min=0,
       restart=True),
    _d("milestone.state_source", "str", "ess", "Camera/recorder status source",
       "'ess': the Events & State snapshot and live stream, with the Milestone "
       "agent comparing in shadow. 'agent': the Milestone agent only; no ESS, "
       "no fallback (spec 36).", restart=True),
    _d("milestone.alarms_enabled", "bool", True, "Read open Milestone alarms",
       "Each cycle, GET the Alarm Manager's alarms that are not Closed (spec 28). "
       "Read-only: acknowledging and closing stay in the Smart Client. Off keeps "
       "the last list, aging."),
    _d("milestone.alarms_max_pages", "int", 10, "Alarm pages per cycle",
       "500 alarms per page, newest first. Hitting the cap is reported, not hidden.",
       min=1, max=100),

    _d("threecx.enabled", "bool", False, "Enable 3CX collector"),
    _d("threecx.url", "str", "", "Base URL"),
    _d("threecx.client_id", "str", "", "OAuth client id"),
    _d("threecx.client_secret", "secret", "", "OAuth client secret", "Write-only."),
    _d("threecx.verify_ssl", "bool", True, "Verify TLS certificate"),
    _d("threecx.interval_s", "int", 120, "Poll interval (s)", min=30),

    _d("rconfig.enabled", "bool", False, "Enable rConfig collector"),
    _d("rconfig.url", "str", "", "Base URL"),
    _d("rconfig.api_token", "secret", "", "API token", "Write-only."),
    _d("rconfig.verify_ssl", "bool", True, "Verify TLS certificate"),
    _d("rconfig.interval_s", "int", 600, "Poll interval (s)", min=60),
    _d("rconfig.stale_after_s", "int", 604800, "Backup stale after (s)", min=3600),

    # Recorder hardware (spec 27). Restart: the host list and client are built
    # once at startup, like every other collector.
    # --- milestone_agent (spec 33): side by side with [milestone], default off ---
    _d("milestone_agent.enabled", "bool", False, "Enable Milestone agent ingestion",
       "Pulls the NetMonMilestoneAgent API. Camera state stays with [milestone]; "
       "the agent adds only recorder footage retention and storage headroom "
       "(spec 35).", restart=True),
    _d("milestone_agent.base_url", "str", "", "Agent URL",
       "e.g. https://mimon.example:8471", restart=True),
    _d("milestone_agent.token", "secret", "", "Agent bearer token",
       "Write-only. Printed once by the agent's installer.", restart=True),
    _d("milestone_agent.verify_ssl", "bool", True, "Verify TLS certificate",
       "Ignored when a CA file is set (that always verifies).", restart=True),
    _d("milestone_agent.ca_file", "str", "", "CA certificate file (PEM)",
       "Path on the NetMon host to the internal CA root that signed the agent's "
       "certificate. Hostname checking stays on.", restart=True),
    _d("milestone_agent.records_interval_s", "int", 5, "Records pull interval (s)",
       "How quickly a camera status change reaches NetMon once the agent has it "
       "(about a second after Milestone). One request is ~50 ms.",
       min=5, restart=True),
    _d("milestone_agent.stale_after_s", "int", 900, "Status stale after (s)",
       "With the agent as the status source: readings it has not re-confirmed "
       "in this long show as stale, never down.", min=300, restart=True),
    _d("milestone_agent.recorder_fault_hold_s", "int", 300, "Recorder fault hold (s)",
       "A camera must report a recording error this long before it shows as "
       "recorder fault; until then it keeps its last status. 0 shows every one.",
       min=0, max=3600, restart=True),
    _d("milestone_agent.state_interval_s", "int", 300, "State pull interval (s)",
       min=60, restart=True),
    _d("milestone_agent.page_limit", "int", 1000, "Records per request", min=100, max=1000,
       restart=True),
    _d("milestone_agent.max_pages", "int", 20, "Pages per records cycle", min=1, restart=True),
    _d("milestone_agent.timeout_s", "int", 30, "Request timeout (s)", min=5, restart=True),
    _d("milestone_agent.raw_retention_days", "int", 14, "Raw record retention (days)",
       "Owner-approved window for the side-by-side; 14 is the maximum.",
       min=1, max=14, restart=True),
    # Recorder footage retention alert (spec 35). Days and percentages.
    _d("milestone_agent.retention_target_days", "int", 30, "Footage target (days)",
       "Days every recorder should hold. A recorder configured for fewer days is "
       "measured against its own setting.", min=1, max=365, restart=True),
    _d("milestone_agent.retention_warn_allowance_days", "int", 1,
       "Warning below target minus (days)",
       "Milestone deletes in cycles, so a 30-day recorder normally holds ~29.3.",
       min=0, max=30, restart=True),
    _d("milestone_agent.retention_crit_allowance_days", "int", 3,
       "Critical below target minus (days)", min=0, max=30, restart=True),
    _d("milestone_agent.retention_camera_allowance_days", "int", 2,
       "List cameras below target minus (days)",
       "Per-camera list on the retention view; never an alert.", min=0, max=30,
       restart=True),
    _d("milestone_agent.retention_max_used_pct", "int", 95,
       "Headroom: size limit used (%)", min=50, max=100, restart=True),
    _d("milestone_agent.retention_disk_free_pct", "int", 5,
       "Headroom: disk free below (%)", min=0, max=50, restart=True),
    _d("milestone_agent.retention_projection_days", "int", 33,
       "Headroom: projected days below", min=1, max=365, restart=True),

    _d("idrac.enabled", "bool", False, "Enable iDRAC collector (recorders only)", restart=True),
    _d("idrac.hosts", "str", "", "iDRAC addresses",
       "Comma or space separated. Each is matched to its recording server by the "
       "hostname the iDRAC reports.", restart=True),
    _d("idrac.map", "str", "", "Pin iDRAC to recorder",
       "host=recorder pairs, comma separated, for an iDRAC that reports a blank "
       "or wrong hostname. Overrides the hostname match.", restart=True),
    _d("idrac.user", "str", "", "Read-only iDRAC user", restart=True),
    _d("idrac.pass", "secret", "", "iDRAC password", "Write-only.", restart=True),
    _d("idrac.verify_ssl", "bool", False, "Verify TLS certificate",
       "iDRACs ship self-signed certificates.", restart=True),
    _d("idrac.interval_s", "int", 600, "Poll interval (s)", min=120, restart=True),
    _d("idrac.concurrency", "int", 4, "iDRACs polled at once", min=1, restart=True),
]

BY_KEY: dict[str, SettingDef] = {d.key: d for d in REGISTRY}


class SettingValueError(ValueError):
    """A value that fails a SettingDef's kind/bounds validation."""


def canonicalize(d: SettingDef, value: Any) -> str:
    """Validate ``value`` against ``d`` and return its canonical string form.

    :raises SettingValueError: with a human-readable reason.
    """
    if value is None:
        raise SettingValueError("value is required (use DELETE to clear an override)")
    if d.kind == "bool":
        if isinstance(value, bool):
            return "true" if value else "false"
        s = str(value).strip().lower()
        if s in ("1", "true", "yes", "on"):
            return "true"
        if s in ("0", "false", "no", "off"):
            return "false"
        raise SettingValueError(f"{d.key} expects true/false")
    if d.kind == "int":
        try:
            n = int(str(value).strip())
        except ValueError:
            raise SettingValueError(f"{d.key} expects an integer") from None
        if d.min is not None and n < d.min:
            raise SettingValueError(f"{d.key} must be >= {d.min}")
        if d.max is not None and n > d.max:
            raise SettingValueError(f"{d.key} must be <= {d.max}")
        return str(n)
    # str / secret
    s = str(value).strip()
    if d.kind == "secret" and not s:
        raise SettingValueError("secret value must be non-empty (use DELETE to clear)")
    return s


def parse(d: SettingDef, raw: str) -> Any:
    """Canonical string → native value (bool/int/str). Secrets stay str."""
    if d.kind == "bool":
        return _as_bool(raw)
    if d.kind == "int":
        return int(raw)
    return raw


def load_overrides(engine: Engine) -> dict[str, str | None]:
    """Raw ``app_settings`` rows keyed by setting key."""
    rows = db.fetch_all(engine, "SELECT `key`, value FROM app_settings")
    return {r["key"]: r["value"] for r in rows}


def resolve_overrides(
    overrides: dict[str, str | None], settings_key: str
) -> tuple[dict[str, Any], dict[str, str]]:
    """Parse/unseal raw override rows → (native values, per-key errors).

    Fail-soft (spec 12 S8): a row that no longer parses or decrypts is reported
    in the error map and skipped — the file value stays in effect.
    """
    values: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for key, raw in overrides.items():
        d = BY_KEY.get(key)
        if d is None:
            errors[key] = "unknown setting (stale override row)"
            continue
        if raw is None:
            errors[key] = "override row has no value"
            continue
        try:
            if d.kind == "secret":
                values[key] = secretbox.open_token(settings_key, raw)
            else:
                values[key] = parse(d, canonicalize(d, raw))
        except (secretbox.SecretBoxError, SettingValueError) as exc:
            errors[key] = str(exc)
    return values, errors


def apply_overrides(base: Config, values: dict[str, Any]) -> Config:
    """Overlay resolved override values onto a file-loaded Config."""
    typed: dict[str, dict[str, Any]] = {s: {} for s in TYPED_SECTIONS}
    role_maps: dict[str, dict[str, set[str]]] = {}
    source_sets: dict[str, dict[str, str]] = {}

    for key, val in values.items():
        d = BY_KEY[key]
        if d.map_role is not None:
            map_attr, role = d.map_role
            m = role_maps.setdefault(map_attr, dict(getattr(base.auth, map_attr)))
            members = {v.strip() for v in str(val).split(",") if v.strip()}
            if members:
                m[role] = members
            else:
                m.pop(role, None)  # empty override clears the mapping
        elif d.attr is not None:
            typed[d.section][d.attr] = val
        else:
            # Source sections carry raw strings; collectors parse them.
            source_sets.setdefault(d.section, {})[d.name] = (
                canonicalize(d, val) if not isinstance(val, str) else val
            )

    cfg = base
    if typed["web"]:
        cfg = replace(cfg, web=replace(cfg.web, **typed["web"]))
    auth_fields = dict(typed["auth"])
    auth_fields.update(role_maps)
    if auth_fields:
        cfg = replace(cfg, auth=replace(cfg.auth, **auth_fields))
    if typed["poller"]:
        cfg = replace(cfg, poller=replace(cfg.poller, **typed["poller"]))
    if typed["snmp_inventory"]:
        cfg = replace(cfg, snmp_inventory=replace(cfg.snmp_inventory, **typed["snmp_inventory"]))
    if typed["engine"]:
        cfg = replace(cfg, engine=replace(cfg.engine, **typed["engine"]))
    if typed["history"]:
        cfg = replace(cfg, history=replace(cfg.history, **typed["history"]))

    if source_sets:
        sources = dict(cfg.sources)
        for name, updates in source_sets.items():
            current = sources.get(name) or SourceToggle(enabled=False)
            settings = dict(current.settings)
            settings.update(updates)
            sources[name] = SourceToggle(
                enabled=_as_bool(settings.get("enabled", "false")), settings=settings
            )
        cfg = replace(cfg, sources=sources)
    return cfg


def overlay_config(base: Config, engine: Engine) -> Config:
    """File config + DB overrides → effective Config. Never raises.

    Missing ``app_settings`` table (migration 008 not applied yet) or any bad
    row logs loud and degrades to the file config — a web edit must never turn
    into a boot failure (spec 12 S2/S8).
    """
    try:
        overrides = load_overrides(engine)
    except Exception as exc:
        log.warning("settings overlay unavailable (%s); using file config only", exc)
        return base
    if not overrides:
        return base
    values, errors = resolve_overrides(overrides, base.security.settings_key)
    for key, err in errors.items():
        log.error("settings override %s is unusable and was skipped: %s", key, err)
    cfg = apply_overrides(base, values)
    log.info("settings overlay applied: %d override(s)", len(values))
    return cfg


def file_value(base: Config, d: SettingDef) -> Any:
    """The value the conf file (or code default) provides for ``d``."""
    if d.map_role is not None:
        map_attr, role = d.map_role
        return ", ".join(sorted(getattr(base.auth, map_attr).get(role, set())))
    if d.attr is not None:
        section = getattr(base, d.section)
        return getattr(section, d.attr)
    src = base.sources.get(d.section)
    raw = (src.settings.get(d.name) if src else None)
    if raw is None:
        return d.default
    try:
        return parse(d, canonicalize(d, raw))
    except SettingValueError:
        return raw  # show the file's literal; the collector will complain loudly
