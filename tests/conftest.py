"""Shared test helpers.

Tests run against SQLite (no MariaDB / AD server needed in the sandbox). The
MariaDB migration SQL is asserted textually elsewhere; here we create the small
schema surface the API tests query using SQLite-compatible DDL.
"""

from __future__ import annotations

from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"

# SQLite-compatible subset of the `devices` table (columns the API reads).
DEVICES_DDL_SQLITE = """
CREATE TABLE devices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    site TEXT,
    device_type TEXT NOT NULL DEFAULT 'other',
    mgmt_ip TEXT,
    snmp_capable INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    xiq_device_id TEXT,
    pf_node_mac TEXT,
    milestone_hardware_id TEXT,
    rconfig_device_id TEXT,
    threecx_ref TEXT,
    milestone_missing_since TIMESTAMP,
    retired_at TIMESTAMP,
    retired_reason TEXT
)
"""


DEVICE_STATE_DDL_SQLITE = """
CREATE TABLE device_state (
    device_id INTEGER NOT NULL,
    dimension TEXT NOT NULL,
    value TEXT,
    severity TEXT NOT NULL DEFAULT 'unknown',
    source TEXT NOT NULL,
    updated_at TIMESTAMP,
    PRIMARY KEY (device_id, dimension)
)
"""

STATE_EVENTS_DDL_SQLITE = """
CREATE TABLE state_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id INTEGER NOT NULL,
    dimension TEXT NOT NULL,
    old_value TEXT,
    new_value TEXT,
    severity TEXT NOT NULL DEFAULT 'unknown',
    source TEXT NOT NULL,
    occurred_at TIMESTAMP
)
"""

COLLECTOR_HEALTH_DDL_SQLITE = """
CREATE TABLE collector_health (
    name TEXT PRIMARY KEY,
    last_start TIMESTAMP,
    last_success TIMESTAMP,
    last_error TEXT,
    duration_ms INTEGER,
    records_written INTEGER,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    updated_at TIMESTAMP
)
"""


ALERT_RULES_DDL_SQLITE = """
CREATE TABLE alert_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    dimension TEXT NOT NULL,
    device_types TEXT,
    `condition` TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'warn',
    min_duration_s INTEGER NOT NULL DEFAULT 0,
    target TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    managed_by TEXT NOT NULL DEFAULT 'engine'
)
"""

ALERTS_DDL_SQLITE = """
CREATE TABLE alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id INTEGER NOT NULL,
    rule_id INTEGER NOT NULL,
    opened_at TIMESTAMP,
    last_seen_at TIMESTAMP,
    closed_at TIMESTAMP,
    acked_by TEXT,
    acked_at TIMESTAMP,
    assigned_to TEXT
)
"""

SNAPSHOT_CACHE_DDL_SQLITE = """
CREATE TABLE snapshot_cache (
    `key` TEXT PRIMARY KEY,
    payload TEXT,
    source TEXT NOT NULL,
    ok INTEGER NOT NULL DEFAULT 1,
    updated_at TIMESTAMP
)
"""

CONFIG_BACKUPS_DDL_SQLITE = """
CREATE TABLE config_backups (
    device_id INTEGER NOT NULL,
    taken_at TIMESTAMP NOT NULL,
    size_bytes INTEGER,
    hash TEXT,
    note TEXT,
    updated_at TIMESTAMP,
    PRIMARY KEY (device_id, taken_at)
)
"""

NOTIFICATIONS_DDL_SQLITE = """
CREATE TABLE notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    alert_id INTEGER NOT NULL,
    channel TEXT NOT NULL DEFAULT 'email',
    target TEXT,
    sent_at TIMESTAMP,
    shadow INTEGER NOT NULL DEFAULT 1,
    payload_summary TEXT
)
"""

MAINTENANCE_DDL_SQLITE = """
CREATE TABLE maintenance_windows (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope_type TEXT NOT NULL,
    scope_value TEXT NOT NULL,
    starts_at TIMESTAMP NOT NULL,
    ends_at TIMESTAMP NOT NULL,
    created_by TEXT NOT NULL,
    created_at TIMESTAMP
)
"""


SESSIONS_DDL_SQLITE = """
CREATE TABLE sessions (
    token_hash TEXT PRIMARY KEY,
    username TEXT NOT NULL,
    role TEXT NOT NULL,
    groups_json TEXT NOT NULL,
    created_at TIMESTAMP,
    expires_at TIMESTAMP NOT NULL
)
"""


SITES_DDL_SQLITE = """
CREATE TABLE sites (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    group_key TEXT,
    display_name TEXT,
    tier TEXT NOT NULL DEFAULT 'other',
    label_pos TEXT,
    lat REAL NOT NULL,
    lon REAL NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1
)
"""

FIBER_LINKS_DDL_SQLITE = """
CREATE TABLE fiber_links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    site_a_id INTEGER NOT NULL,
    site_b_id INTEGER NOT NULL,
    capacity_gbps REAL NOT NULL DEFAULT 1.0,
    path TEXT,
    link_kind TEXT NOT NULL DEFAULT 'owned',
    provider TEXT,
    a_device_id INTEGER,
    a_ifindex INTEGER,
    b_device_id INTEGER,
    b_ifindex INTEGER,
    enabled INTEGER NOT NULL DEFAULT 1
    -- pair is intentionally NOT unique: a site pair may have several links
    -- (redundant fiber). Migration 018 drops the old uq_fiber_links_pair.
)
"""

FIBER_LINK_STATE_DDL_SQLITE = """
CREATE TABLE fiber_link_state (
    link_id INTEGER PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'unknown',
    utilization_pct REAL,
    source TEXT NOT NULL,
    updated_at TIMESTAMP
)
"""


SWITCH_PORTS_DDL_SQLITE = """
CREATE TABLE switch_ports (
    device_id INTEGER NOT NULL,
    ifindex INTEGER NOT NULL,
    name TEXT,
    member INTEGER,
    oper_state TEXT NOT NULL DEFAULT 'unknown',
    admin_up INTEGER,
    speed_mbps INTEGER,
    duplex TEXT,
    poe_admin INTEGER,
    poe_delivering INTEGER,
    poe_class TEXT,
    poe_watts REAL,
    in_kbps INTEGER,
    out_kbps INTEGER,
    util_pct REAL,
    err_in_delta INTEGER,
    err_out_delta INTEGER,
    disc_in_delta INTEGER,
    disc_out_delta INTEGER,
    is_sfp INTEGER,
    last_change TIMESTAMP,
    prev_counters TEXT,
    updated_at TIMESTAMP,
    PRIMARY KEY (device_id, ifindex)
)
"""

FDB_ENTRIES_DDL_SQLITE = """
CREATE TABLE fdb_entries (
    device_id INTEGER NOT NULL,
    mac TEXT NOT NULL,
    vlan_id INTEGER,
    ifindex INTEGER,
    first_seen TIMESTAMP,
    updated_at TIMESTAMP,
    PRIMARY KEY (device_id, mac)
)
"""

NEIGHBORS_DDL_SQLITE = """
CREATE TABLE neighbors (
    device_id INTEGER NOT NULL,
    local_ifindex INTEGER NOT NULL,
    remote_sysname TEXT,
    remote_port TEXT,
    remote_sysdesc TEXT,
    remote_chassis TEXT,
    protocol TEXT,
    age_s INTEGER,
    updated_at TIMESTAMP,
    PRIMARY KEY (device_id, local_ifindex)
)
"""

SWITCH_VLANS_DDL_SQLITE = """
CREATE TABLE switch_vlans (
    device_id INTEGER NOT NULL,
    vlan_id INTEGER NOT NULL,
    name TEXT,
    admin_up INTEGER,
    untagged_count INTEGER,
    tagged_count INTEGER,
    port_map TEXT,
    updated_at TIMESTAMP,
    PRIMARY KEY (device_id, vlan_id)
)
"""

STACK_MEMBERS_DDL_SQLITE = """
CREATE TABLE stack_members (
    device_id INTEGER NOT NULL,
    slot INTEGER NOT NULL,
    role TEXT,
    status TEXT,
    model TEXT,
    serial TEXT,
    fw_version TEXT,
    uptime_s INTEGER,
    cpu_pct REAL,
    mem_pct REAL,
    temp_c REAL,
    fans TEXT,
    psus TEXT,
    warn_msg TEXT,
    poe_status TEXT,
    poe_budget_w INTEGER,
    poe_alloc_w INTEGER,
    poe_avail_w INTEGER,
    poe_capacity_w INTEGER,
    poe_measured_w INTEGER,
    updated_at TIMESTAMP,
    PRIMARY KEY (device_id, slot)
)
"""


APP_SETTINGS_DDL_SQLITE = """
CREATE TABLE app_settings (
    `key` TEXT PRIMARY KEY,
    value TEXT,
    is_secret INTEGER NOT NULL DEFAULT 0,
    updated_by TEXT NOT NULL,
    updated_at TIMESTAMP
)
"""

SETTINGS_AUDIT_DDL_SQLITE = """
CREATE TABLE settings_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    `key` TEXT NOT NULL,
    action TEXT NOT NULL,
    old_value TEXT,
    new_value TEXT,
    changed_by TEXT NOT NULL,
    changed_at TIMESTAMP
)
"""


AP_DETAILS_DDL_SQLITE = """
CREATE TABLE ap_details (
    device_id INTEGER PRIMARY KEY,
    model TEXT,
    serial TEXT,
    mgmt_mac TEXT,
    fw_version TEXT,
    ip TEXT,
    network_policy TEXT,
    uptime_s INTEGER,
    clients_total INTEGER,
    cpu_pct REAL,
    mem_pct REAL,
    updated_at TIMESTAMP
)
"""

AP_RADIOS_DDL_SQLITE = """
CREATE TABLE ap_radios (
    device_id INTEGER NOT NULL,
    radio TEXT NOT NULL,
    band TEXT,
    channel INTEGER,
    width_mhz INTEGER,
    tx_power_dbm INTEGER,
    util_pct REAL,
    noise_dbm INTEGER,
    clients INTEGER,
    updated_at TIMESTAMP,
    PRIMARY KEY (device_id, radio)
)
"""

WIRELESS_CLIENTS_DDL_SQLITE = """
CREATE TABLE wireless_clients (
    mac TEXT PRIMARY KEY,
    device_id INTEGER,
    radio TEXT,
    ssid TEXT,
    band TEXT,
    rssi_dbm INTEGER,
    snr_db INTEGER,
    os TEXT,
    hostname TEXT,
    username TEXT,
    ip TEXT,
    connected_since TIMESTAMP,
    updated_at TIMESTAMP
)
"""

DDI_ADDRESSES_DDL_SQLITE = """
CREATE TABLE ddi_addresses (
    ip TEXT PRIMARY KEY,
    mac TEXT,
    mac_origin TEXT,
    dns_name TEXT,
    dns_extra INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT 'unknown',
    discovery_type TEXT,
    last_seen TIMESTAMP,
    lease_state TEXT,
    lease_expires TIMESTAMP,
    reservation TEXT,
    device_name TEXT,
    interface_name TEXT,
    range_cidr TEXT,
    addr_ref TEXT,
    updated_at TIMESTAMP
)
"""

DDI_SCOPES_DDL_SQLITE = """
CREATE TABLE ddi_scopes (
    scope_ref TEXT PRIMARY KEY,
    name TEXT,
    range_cidr TEXT,
    from_addr TEXT,
    to_addr TEXT,
    server TEXT,
    superscope TEXT,
    enabled INTEGER,
    available INTEGER,
    utilization_pct REAL,
    severity TEXT NOT NULL DEFAULT 'unknown',
    updated_at TIMESTAMP
)
"""

PF_NODES_DDL_SQLITE = """
CREATE TABLE pf_nodes (
    mac TEXT PRIMARY KEY,
    computername TEXT,
    ip TEXT,
    vendor TEXT,
    os TEXT,
    device_type TEXT,
    owner TEXT,
    role TEXT,
    reg_status TEXT,
    vlan TEXT,
    last_switch TEXT,
    last_switch_ip TEXT,
    last_port TEXT,
    last_ssid TEXT,
    conn_method TEXT,
    conn_sub TEXT,
    dot1x_user TEXT,
    dhcp_fp TEXT,
    last_seen TIMESTAMP,
    online INTEGER NOT NULL DEFAULT 0,
    updated_at TIMESTAMP
)
"""

SSIDS_DDL_SQLITE = """
CREATE TABLE ssids (
    name TEXT PRIMARY KEY,
    auth TEXT,
    enabled INTEGER,
    network_policy TEXT,
    updated_at TIMESTAMP
)
"""


RECORDING_SERVERS_DDL_SQLITE = """
CREATE TABLE recording_servers (
    device_id INTEGER PRIMARY KEY,
    hostname TEXT,
    role TEXT,
    version TEXT,
    comm_state TEXT,
    cpu_state TEXT,
    retention_state TEXT,
    service_state TEXT,
    states_at TIMESTAMP,
    chans_total INTEGER,
    chans_recording INTEGER,
    storage_used_gb REAL,
    storage_total_gb REAL,
    retention_days INTEGER,
    updated_at TIMESTAMP
)
"""

CAMERAS_DDL_SQLITE = """
CREATE TABLE cameras (
    device_id INTEGER PRIMARY KEY,
    hardware_id TEXT,
    channel INTEGER,
    model TEXT,
    firmware TEXT,
    platform TEXT,
    serial TEXT,
    vendor TEXT,
    identity_at TIMESTAMP,
    resolution TEXT,
    fps_target INTEGER,
    codec TEXT,
    bitrate_mode TEXT,
    recording_mode TEXT,
    state_msg TEXT,
    ip TEXT,
    http_port INTEGER,
    https_enabled INTEGER,
    https_port INTEGER,
    mac TEXT,
    recording_server_device_id INTEGER,
    enabled INTEGER,
    updated_at TIMESTAMP
)
"""

# Per-line VCA configuration read from the camera (migration 039).
CAMERA_VCA_DDL_SQLITE = """
CREATE TABLE camera_vca (
    device_id INTEGER NOT NULL,
    line INTEGER NOT NULL,
    viproc_id INTEGER,
    mode INTEGER,
    mode_label TEXT,
    profile_name TEXT,
    engine TEXT,
    running INTEGER,
    error TEXT,
    checked_at TIMESTAMP,
    updated_at TIMESTAMP,
    PRIMARY KEY (device_id, line)
)
"""

# Milestone camera groups + membership (migration 026).
CAMERA_GROUPS_DDL_SQLITE = """
CREATE TABLE camera_groups (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT,
    parent_id TEXT,
    path TEXT,
    camera_count INTEGER NOT NULL DEFAULT 0,
    updated_at TIMESTAMP
)
"""

CAMERA_GROUP_MEMBERS_DDL_SQLITE = """
CREATE TABLE camera_group_members (
    group_id TEXT NOT NULL,
    device_id INTEGER NOT NULL,
    updated_at TIMESTAMP,
    PRIMARY KEY (group_id, device_id)
)
"""

# Milestone Smart Client views + membership (migration 043).
CAMERA_VIEWS_DDL_SQLITE = """
CREATE TABLE camera_views (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    top_group TEXT,
    path TEXT,
    camera_count INTEGER NOT NULL DEFAULT 0,
    updated_at TIMESTAMP
)
"""

CAMERA_VIEW_MEMBERS_DDL_SQLITE = """
CREATE TABLE camera_view_members (
    view_id TEXT NOT NULL,
    device_id INTEGER NOT NULL,
    updated_at TIMESTAMP,
    PRIMARY KEY (view_id, device_id)
)
"""


TRUNKS_DDL_SQLITE = """
CREATE TABLE trunks (
    device_id INTEGER PRIMARY KEY,
    name TEXT,
    provider_host TEXT,
    did TEXT,
    reg_status TEXT,
    ch_total INTEGER,
    ch_in_use INTEGER,
    updated_at TIMESTAMP
)
"""

EXTENSIONS_DDL_SQLITE = """
CREATE TABLE extensions (
    ext TEXT PRIMARY KEY,
    name TEXT,
    site TEXT,
    registered INTEGER,
    dnd INTEGER,
    updated_at TIMESTAMP
)
"""


ACTION_AUDIT_DDL_SQLITE = """
CREATE TABLE action_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    requested_at TIMESTAMP NOT NULL,
    completed_at TIMESTAMP,
    actor TEXT NOT NULL,
    actor_role TEXT NOT NULL,
    action TEXT NOT NULL,
    source TEXT NOT NULL,
    device_id INTEGER,
    target TEXT,
    params TEXT,
    outcome TEXT NOT NULL DEFAULT 'pending',
    http_status INTEGER,
    message TEXT,
    duration_ms INTEGER
)
"""


CAMERA_OPS_DDL_SQLITE = (
    """
CREATE TABLE firmware_images (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    vendor TEXT NOT NULL,
    version TEXT NOT NULL,
    platform TEXT,
    filename TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    sha256 TEXT NOT NULL UNIQUE,
    models TEXT NOT NULL,
    notes TEXT,
    uploaded_by TEXT NOT NULL,
    uploaded_at TIMESTAMP NOT NULL
)
""",
    """
CREATE TABLE camera_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    op TEXT NOT NULL,
    firmware_id INTEGER,
    setting_key TEXT,
    setting_value TEXT,
    status TEXT NOT NULL DEFAULT 'draft',
    dry_run INTEGER NOT NULL DEFAULT 1,
    canary_count INTEGER NOT NULL DEFAULT 1,
    ring_size INTEGER NOT NULL DEFAULT 10,
    max_concurrent INTEGER NOT NULL DEFAULT 3,
    abort_pct INTEGER NOT NULL DEFAULT 10,
    reboot_timeout_s INTEGER NOT NULL DEFAULT 300,
    not_before TIMESTAMP,
    created_by TEXT NOT NULL,
    created_at TIMESTAMP NOT NULL,
    started_at TIMESTAMP,
    finished_at TIMESTAMP,
    message TEXT
)
""",
    """
CREATE TABLE camera_batch_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL,
    device_id INTEGER NOT NULL,
    ring INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    before_value TEXT,
    after_value TEXT,
    verified_by TEXT,
    audit_id INTEGER,
    message TEXT,
    started_at TIMESTAMP,
    finished_at TIMESTAMP,
    UNIQUE (batch_id, device_id)
)
""",
)


STATE_SAMPLES_DDL_SQLITE = """
CREATE TABLE state_samples (
    series TEXT NOT NULL,
    ts TIMESTAMP NOT NULL,
    value REAL,
    PRIMARY KEY (series, ts)
)
"""


# Automation workflow engine (spec 22, migration 032).
AUTOMATION_DDL_SQLITE = (
    """
    CREATE TABLE workflows (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL UNIQUE,
        title TEXT,
        description TEXT,
        graph TEXT NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 0,
        shadow INTEGER NOT NULL DEFAULT 1,
        version INTEGER NOT NULL DEFAULT 1,
        created_by TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE workflow_runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        workflow_id INTEGER NOT NULL,
        workflow_version INTEGER NOT NULL DEFAULT 1,
        device_id INTEGER,
        trigger_reason TEXT,
        status TEXT NOT NULL DEFAULT 'running',
        shadow INTEGER NOT NULL DEFAULT 1,
        message TEXT,
        started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        finished_at TIMESTAMP,
        resume_at TIMESTAMP,
        resume_node TEXT
    )
    """,
    """
    CREATE TABLE workflow_run_steps (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id INTEGER NOT NULL,
        seq INTEGER NOT NULL,
        node_id TEXT NOT NULL,
        node_kind TEXT NOT NULL,
        label TEXT,
        decision TEXT NOT NULL,
        detail TEXT,
        action_audit_id INTEGER,
        at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE action_proposals (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id INTEGER,
        workflow_id INTEGER,
        device_id INTEGER,
        action TEXT NOT NULL,
        target TEXT,
        params TEXT,
        rationale TEXT,
        status TEXT NOT NULL DEFAULT 'pending',
        expires_at TIMESTAMP,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        decided_by TEXT,
        decided_at TIMESTAMP,
        action_audit_id INTEGER
    )
    """,
    """
    CREATE TABLE device_port_memory (
        device_id INTEGER PRIMARY KEY,
        switch_device_id INTEGER NOT NULL,
        ifindex INTEGER,
        port TEXT,
        poe_cycle_safe INTEGER NOT NULL DEFAULT 0,
        why TEXT,
        macs_on_port INTEGER,
        mac TEXT,
        confirmed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
)


# Issue tracker (migration 036). SQLite subset — no FKs declared, because the
# API deletes children explicitly and SQLite does not enforce them by default
# anyway; the MariaDB cascade is asserted textually in test_migrations.py.
ISSUES_DDL_SQLITE = (
    """
    CREATE TABLE issues (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL,
        body TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'open',
        severity TEXT NOT NULL DEFAULT 'warn',
        category TEXT NOT NULL DEFAULT 'other',
        site TEXT,
        reported_by TEXT NOT NULL,
        assigned_to TEXT,
        created_at TIMESTAMP NOT NULL,
        updated_at TIMESTAMP NOT NULL,
        resolved_at TIMESTAMP
    )
    """,
    """
    CREATE TABLE issue_devices (
        issue_id INTEGER NOT NULL,
        device_id INTEGER NOT NULL,
        note TEXT,
        PRIMARY KEY (issue_id, device_id)
    )
    """,
    """
    CREATE TABLE issue_comments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        issue_id INTEGER NOT NULL,
        kind TEXT NOT NULL DEFAULT 'comment',
        body TEXT NOT NULL,
        author TEXT NOT NULL,
        created_at TIMESTAMP NOT NULL,
        edited_at TIMESTAMP
    )
    """,
    """
    CREATE TABLE issue_attachments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        issue_id INTEGER NOT NULL,
        comment_id INTEGER,
        filename TEXT NOT NULL,
        content_type TEXT NOT NULL,
        size_bytes INTEGER NOT NULL,
        sha256 TEXT NOT NULL,
        rel_path TEXT NOT NULL,
        uploaded_by TEXT NOT NULL,
        uploaded_at TIMESTAMP NOT NULL
    )
    """,
)


# Change tracking (migration 037).
CHANGES_DDL_SQLITE = (
    """
    CREATE TABLE changes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        issue_id INTEGER,
        title TEXT NOT NULL,
        what TEXT NOT NULL,
        why TEXT NOT NULL,
        expected TEXT NOT NULL,
        actual TEXT,
        status TEXT NOT NULL DEFAULT 'proposed',
        verdict TEXT NOT NULL DEFAULT 'pending',
        risk TEXT NOT NULL DEFAULT 'low',
        site TEXT,
        rollback TEXT,
        proposed_by TEXT NOT NULL,
        proposed_at TIMESTAMP NOT NULL,
        applied_by TEXT,
        applied_at TIMESTAMP,
        verified_by TEXT,
        verified_at TIMESTAMP,
        reverted_at TIMESTAMP,
        updated_at TIMESTAMP NOT NULL
    )
    """,
    """
    CREATE TABLE change_devices (
        change_id INTEGER NOT NULL,
        device_id INTEGER NOT NULL,
        role TEXT NOT NULL DEFAULT 'target',
        note TEXT,
        PRIMARY KEY (change_id, device_id)
    )
    """,
)


# Helpdesk links (migration 038).
HELPDESK_DDL_SQLITE = (
    """
    CREATE TABLE helpdesk_links (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        instance TEXT NOT NULL,
        ticket_ref TEXT NOT NULL,
        record_type TEXT NOT NULL CHECK (record_type IN ('problem','issue','change')),
        record_id INTEGER NOT NULL,
        note TEXT,
        created_at TIMESTAMP NOT NULL,
        created_by TEXT NOT NULL,
        UNIQUE (instance, ticket_ref, record_type, record_id)
    )
    """,
    """
    CREATE TABLE helpdesk_link_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        instance TEXT NOT NULL,
        ticket_ref TEXT NOT NULL,
        record_type TEXT NOT NULL,
        record_id INTEGER NOT NULL,
        action TEXT NOT NULL,
        actor TEXT NOT NULL,
        note TEXT,
        occurred_at TIMESTAMP NOT NULL
    )
    """,
    """
    CREATE TABLE helpdesk_ticket_cache (
        instance TEXT NOT NULL,
        ticket_ref TEXT NOT NULL,
        subject TEXT, status TEXT, priority TEXT, site TEXT, category TEXT,
        assigned_to TEXT, created_date TEXT, updated_date TEXT, is_active INTEGER,
        state TEXT NOT NULL DEFAULT 'ok',
        fetched_at TIMESTAMP, checked_at TIMESTAMP,
        PRIMARY KEY (instance, ticket_ref)
    )
    """,
)


SWITCH_PORT_RESTORES_DDL_SQLITE = """
CREATE TABLE switch_port_restores (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id INTEGER NOT NULL,
    ifindex INTEGER NOT NULL,
    port TEXT NOT NULL,
    action TEXT NOT NULL,
    restore_oid TEXT NOT NULL,
    restore_value INTEGER NOT NULL,
    deadline TIMESTAMP NOT NULL,
    actor TEXT NOT NULL,
    audit_id INTEGER,
    created_at TIMESTAMP NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_attempt_at TIMESTAMP,
    last_error TEXT,
    UNIQUE (device_id, ifindex, action)
)
"""


SERVER_HARDWARE_DDL_SQLITE = """
CREATE TABLE server_hardware (
    device_id INTEGER PRIMARY KEY,
    idrac_host TEXT NOT NULL UNIQUE,
    reported_hostname TEXT, service_tag TEXT, model TEXT, bios_version TEXT,
    idrac_firmware TEXT, power_state TEXT, verdict TEXT, system_health TEXT,
    storage_health TEXT, drives_total INTEGER, drives_bad INTEGER,
    drives_predicted INTEGER, volumes_bad INTEGER, psus_bad INTEGER,
    fans_bad INTEGER, temps_bad INTEGER, inlet_temp_c REAL, power_watts REAL,
    detail TEXT, updated_at TIMESTAMP
)
"""


DDI_MAC_CHECKS_DDL_SQLITE = """
CREATE TABLE ddi_mac_checks (
    device_id INTEGER PRIMARY KEY, kind TEXT NOT NULL, ip TEXT, mac TEXT,
    verdict TEXT NOT NULL, findings TEXT, scope_name TEXT,
    checked_at TIMESTAMP NOT NULL, updated_at TIMESTAMP
)
"""


CAMERA_FEED_OVERFLOW_DDL_SQLITE = """
CREATE TABLE camera_feed_overflow (
    device_id INTEGER PRIMARY KEY, in_overflow INTEGER NOT NULL,
    state_at TIMESTAMP, updated_at TIMESTAMP
)
"""


MILESTONE_ALARMS_DDL_SQLITE = """
CREATE TABLE milestone_alarms (
    id TEXT PRIMARY KEY, local_id INTEGER, name TEXT, message TEXT,
    source_name TEXT, camera_id TEXT, device_id INTEGER, state_level INTEGER,
    state_name TEXT, priority_level INTEGER, priority_name TEXT,
    category_name TEXT, assigned_to TEXT, alarm_time TIMESTAMP,
    last_updated TIMESTAMP, updated_at TIMESTAMP
)
"""


def create_core_tables(engine) -> None:
    """Create the tables the poller / collectors / engine / API touch (SQLite)."""
    from sqlalchemy import text
    with engine.begin() as conn:
        for ddl in (
            DEVICES_DDL_SQLITE,
            DEVICE_STATE_DDL_SQLITE,
            STATE_EVENTS_DDL_SQLITE,
            COLLECTOR_HEALTH_DDL_SQLITE,
            ALERT_RULES_DDL_SQLITE,
            ALERTS_DDL_SQLITE,
            NOTIFICATIONS_DDL_SQLITE,
            MAINTENANCE_DDL_SQLITE,
            SNAPSHOT_CACHE_DDL_SQLITE,
            CONFIG_BACKUPS_DDL_SQLITE,
            SESSIONS_DDL_SQLITE,
            SITES_DDL_SQLITE,
            FIBER_LINKS_DDL_SQLITE,
            FIBER_LINK_STATE_DDL_SQLITE,
            SWITCH_PORTS_DDL_SQLITE,
            FDB_ENTRIES_DDL_SQLITE,
            NEIGHBORS_DDL_SQLITE,
            SWITCH_VLANS_DDL_SQLITE,
            STACK_MEMBERS_DDL_SQLITE,
            AP_DETAILS_DDL_SQLITE,
            AP_RADIOS_DDL_SQLITE,
            WIRELESS_CLIENTS_DDL_SQLITE,
            SSIDS_DDL_SQLITE,
            PF_NODES_DDL_SQLITE,
            DDI_ADDRESSES_DDL_SQLITE,
            DDI_SCOPES_DDL_SQLITE,
            DDI_MAC_CHECKS_DDL_SQLITE,
            RECORDING_SERVERS_DDL_SQLITE,
            SERVER_HARDWARE_DDL_SQLITE,
            MILESTONE_ALARMS_DDL_SQLITE,
            CAMERA_FEED_OVERFLOW_DDL_SQLITE,
            CAMERAS_DDL_SQLITE,
            CAMERA_VCA_DDL_SQLITE,
            CAMERA_GROUPS_DDL_SQLITE,
            CAMERA_GROUP_MEMBERS_DDL_SQLITE,
            CAMERA_VIEWS_DDL_SQLITE,
            CAMERA_VIEW_MEMBERS_DDL_SQLITE,
            TRUNKS_DDL_SQLITE,
            EXTENSIONS_DDL_SQLITE,
            APP_SETTINGS_DDL_SQLITE,
            SETTINGS_AUDIT_DDL_SQLITE,
            STATE_SAMPLES_DDL_SQLITE,
            ACTION_AUDIT_DDL_SQLITE,
            SWITCH_PORT_RESTORES_DDL_SQLITE,
            *CAMERA_OPS_DDL_SQLITE,
            *AUTOMATION_DDL_SQLITE,
            *ISSUES_DDL_SQLITE,
            *CHANGES_DDL_SQLITE,
            *HELPDESK_DDL_SQLITE,
        ):
            conn.execute(text(ddl))


def write_config(tmp_path: Path, *, dev_bypass: bool = True, secure_cookies: bool = False,
                 db_url: str | None = None, extra_auth: str = "",
                 extra_sections: str = "") -> Path:
    """Write a minimal valid netmon.conf and return its path."""
    url = db_url or f"sqlite:///{tmp_path / 'netmon.db'}"
    auth_lines = []
    if dev_bypass:
        auth_lines += ["dev_bypass_user = devadmin", "dev_bypass_role = admin"]
    else:
        auth_lines += [
            "saml_idp_entity_id = https://idp.example/entity",
            "saml_idp_sso_url = https://idp.example/sso",
            "saml_idp_x509cert = MIIBdummycert",
            "saml_sp_entity_id = https://netmon.example/sp",
            "saml_sp_acs_url = https://netmon.example/auth/saml/acs",
        ]
    auth_lines.append(extra_auth)
    conf = tmp_path / "netmon.conf"
    conf.write_text(
        f"[db]\nurl = {url}\nauto_migrate = false\n\n"
        f"[web]\nsecure_cookies = {'true' if secure_cookies else 'false'}\n\n"
        f"[auth]\n" + "\n".join(l for l in auth_lines if l) + "\n"
        + (f"\n{extra_sections}\n" if extra_sections else "")
    )
    return conf


@pytest.fixture
def fixtures_dir() -> Path:
    return FIXTURES
