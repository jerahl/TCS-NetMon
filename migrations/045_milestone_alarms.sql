-- 045_milestone_alarms.sql — open alarms from Milestone's Alarm Manager
-- (docs/spec/28-milestone-alarms-and-versions.md).
-- Target: MariaDB 10.x, InnoDB, utf8mb4.
--
--   * milestone_alarms  one row per alarm Milestone reports as not Closed.
--                       Replace-on-refresh after a SUCCESSFUL fetch only;
--                       updated_at on every row; no history (Milestone keeps it).
--
-- rollback:
--   DROP TABLE IF EXISTS milestone_alarms;
--   DELETE FROM schema_migrations WHERE version = '045';
--   Safe at any time: everything here is re-read from Milestone next cycle.

CREATE TABLE IF NOT EXISTS milestone_alarms (
    id              VARCHAR(64)  NOT NULL,          -- Milestone alarm GUID
    local_id        BIGINT       NULL,              -- the number the Smart Client shows
    name            VARCHAR(255) NULL,
    message         VARCHAR(512) NULL,
    source_name     VARCHAR(255) NULL,
    camera_id       VARCHAR(64)  NULL,              -- Milestone camera GUID
    device_id       BIGINT       NULL,              -- registry camera, NULL if not a registered camera
    state_level     INT          NULL,              -- 1 New, 4 In progress, 9 On hold (11 Closed is never stored)
    state_name      VARCHAR(64)  NULL,
    priority_level  INT          NULL,              -- 1 High, 2 Medium, 3 Low — lower is more urgent
    priority_name   VARCHAR(64)  NULL,
    category_name   VARCHAR(128) NULL,
    assigned_to     VARCHAR(255) NULL,
    alarm_time      DATETIME     NULL,              -- UTC
    last_updated    DATETIME     NULL,              -- UTC
    updated_at      TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    KEY ix_milestone_alarms_device (device_id),
    KEY ix_milestone_alarms_priority (priority_level, alarm_time)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
