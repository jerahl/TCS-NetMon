-- 049_milestone_agent.sql — side-by-side ingestion of the NetMonMilestoneAgent
-- API on MIMON (docs/spec/33-milestone-agent.md).
-- Target: MariaDB 10.x, InnoDB, utf8mb4.
--
-- Nothing here feeds device_state, state_events, cameras or alerts. These
-- tables exist so the agent's view can be compared with the current Milestone
-- collector until the owner retires the camera poller.
--
--   * milestone_agent_cursor     one row: the agent epoch and the highest seq
--                                COMMITTED here (the value acked on the next
--                                pull), plus the last gap the agent reported.
--   * milestone_agent_records    raw outbox records, keyed (epoch, seq) so a
--                                re-fetch is idempotent. BOUNDED: pruned to
--                                [milestone_agent] raw_retention_days (max 14),
--                                the window the owner approved 2026-12-11 for
--                                the side-by-side (CLAUDE.md §2 exception).
--   * agent_camera_state, agent_hardware_state, agent_recorder_state,
--     agent_storage_state, agent_cleanup_candidates
--                                replace-on-refresh copies of GET /v1/state.
--   * milestone_agent_compare    replace-on-refresh, one row per camera:
--                                the current collector's verdict vs the agent's.
--
-- rollback:
--   DROP TABLE IF EXISTS milestone_agent_compare;
--   DROP TABLE IF EXISTS agent_cleanup_candidates;
--   DROP TABLE IF EXISTS agent_storage_state;
--   DROP TABLE IF EXISTS agent_recorder_state;
--   DROP TABLE IF EXISTS agent_hardware_state;
--   DROP TABLE IF EXISTS agent_camera_state;
--   DROP TABLE IF EXISTS milestone_agent_records;
--   DROP TABLE IF EXISTS milestone_agent_cursor;
--   DELETE FROM snapshot_cache WHERE `key` LIKE 'milestone_agent.%';
--   DELETE FROM collector_health WHERE name LIKE 'milestone_agent_%';
--   DELETE FROM schema_migrations WHERE version = '049';
--   Safe at any time with [milestone_agent] enabled = false. Records already
--   acked are gone from the agent, so dropping milestone_agent_records loses
--   them for good; the state tables are re-read on the next state pull.

CREATE TABLE IF NOT EXISTS milestone_agent_cursor (
    id              TINYINT      NOT NULL,
    epoch           CHAR(36)     NULL,
    last_seq        BIGINT       NOT NULL DEFAULT 0,   -- highest seq committed here
    state_seq       BIGINT       NOT NULL DEFAULT 0,   -- outbox_last_seq of the last /v1/state applied
    resync_pending  TINYINT(1)   NOT NULL DEFAULT 1,
    gap_from        BIGINT       NULL,
    gap_to          BIGINT       NULL,
    gap_count       BIGINT       NULL,
    gap_at          DATETIME     NULL,
    updated_at      TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS milestone_agent_records (
    epoch        CHAR(36)     NOT NULL,
    seq          BIGINT       NOT NULL,
    ts           DATETIME(3)  NULL,          -- agent clock, UTC
    kind         VARCHAR(48)  NOT NULL,
    data         MEDIUMTEXT   NULL,          -- JSON, as received
    received_at  DATETIME     NOT NULL,
    PRIMARY KEY (epoch, seq),
    KEY idx_mar_received (received_at),
    KEY idx_mar_kind_ts (kind, ts)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS agent_camera_state (
    camera_id          CHAR(36)     NOT NULL,   -- Milestone camera GUID, lower-case
    device_id          BIGINT       NULL,       -- devices.milestone_hardware_id match, if any
    name               VARCHAR(255) NULL,
    recorder_id        CHAR(36)     NULL,
    hardware_id        CHAR(36)     NULL,
    address            VARCHAR(255) NULL,
    enabled            TINYINT(1)   NULL,
    hardware_enabled   TINYINT(1)   NULL,
    in_item_tree       TINYINT(1)   NULL,
    state              VARCHAR(24)  NULL,       -- ok|stopped|no_connection|recording_error|not_licensed|error|unknown|not_reported|disabled
    reported           TINYINT(1)   NULL,
    recording          TINYINT(1)   NULL,       -- follows motion: never a fault on its own
    error_no_connection TINYINT(1)  NULL,
    error_writing_gop  TINYINT(1)   NULL,
    error_overflow     TINYINT(1)   NULL,
    error_not_licensed TINYINT(1)   NULL,
    es_state           VARCHAR(32)  NULL,
    status_at          DATETIME(3)  NULL,
    changed_at         DATETIME(3)  NULL,
    used_bytes         BIGINT       NULL,
    status             TEXT         NULL,       -- JSON
    retention          TEXT         NULL,       -- JSON
    streams            TEXT         NULL,       -- JSON
    state_seq          BIGINT       NULL,       -- outbox seq this row reflects
    updated_at         DATETIME     NOT NULL,
    PRIMARY KEY (camera_id),
    KEY idx_acs_device (device_id),
    KEY idx_acs_state (state)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS agent_hardware_state (
    hardware_id   CHAR(36)     NOT NULL,
    name          VARCHAR(255) NULL,
    recorder_id   CHAR(36)     NULL,
    address       VARCHAR(255) NULL,
    enabled       TINYINT(1)   NULL,
    in_item_tree  TINYINT(1)   NULL,
    model         VARCHAR(255) NULL,
    driver        VARCHAR(255) NULL,
    state         VARCHAR(24)  NULL,
    status        TEXT         NULL,       -- JSON
    state_seq     BIGINT       NULL,
    updated_at    DATETIME     NOT NULL,
    PRIMARY KEY (hardware_id),
    KEY idx_ahs_state (state)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS agent_recorder_state (
    recorder_id   CHAR(36)     NOT NULL,
    device_id     BIGINT       NULL,
    name          VARCHAR(255) NULL,
    version       VARCHAR(64)  NULL,
    connection_state VARCHAR(64) NULL,
    status        TEXT         NULL,       -- JSON
    config        TEXT         NULL,       -- JSON
    retention     TEXT         NULL,       -- JSON
    updated_at    DATETIME     NOT NULL,
    PRIMARY KEY (recorder_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS agent_storage_state (
    storage_id       CHAR(36)     NOT NULL,
    recorder_id      CHAR(36)     NULL,
    name             VARCHAR(255) NULL,
    tier             VARCHAR(32)  NULL,
    used_bytes       BIGINT       NULL,
    free_bytes       BIGINT       NULL,
    max_bytes        BIGINT       NULL,
    disk_free_bytes  BIGINT       NULL,
    retain_days      DOUBLE       NULL,
    used_pct_of_max  DOUBLE       NULL,
    limited_by       VARCHAR(16)  NULL,       -- disk|max_size
    status           TEXT         NULL,       -- JSON
    config           TEXT         NULL,       -- JSON
    updated_at       DATETIME     NOT NULL,
    PRIMARY KEY (storage_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS agent_cleanup_candidates (
    candidate_key  CHAR(40)     NOT NULL,     -- sha1 of the candidate JSON
    kind           VARCHAR(64)  NULL,
    data           TEXT         NULL,         -- JSON
    updated_at     DATETIME     NOT NULL,
    PRIMARY KEY (candidate_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS milestone_agent_compare (
    camera_id        CHAR(36)     NOT NULL,
    device_id        BIGINT       NULL,
    netmon_status    VARCHAR(24)  NULL,       -- device_state.source_status
    netmon_severity  VARCHAR(8)   NULL,
    ping             VARCHAR(24)  NULL,       -- device_state.ping
    agent_state      VARCHAR(24)  NULL,
    verdict          VARCHAR(16)  NOT NULL,   -- agree|disagree|only_netmon|only_agent|not_comparable
    reason           VARCHAR(255) NULL,
    updated_at       DATETIME     NOT NULL,
    PRIMARY KEY (camera_id),
    KEY idx_mac_verdict (verdict)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
