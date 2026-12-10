-- 048_camera_feed_overflow.sql — Milestone feed overflow per camera
-- (docs/spec/31-recorder-fault.md §6).
-- Target: MariaDB 10.x, InnoDB, utf8mb4.
--
--   * camera_feed_overflow  one row per camera that carries an Events & State
--                           FeedOverflowBegin/Stopped state: whether its
--                           recorder is overflowing on it now, and since when
--                           (or when the last overflow ended).
--                           Replace-on-refresh after a SUCCESSFUL snapshot only.
--
-- rollback:
--   DROP TABLE IF EXISTS camera_feed_overflow;
--   DELETE FROM schema_migrations WHERE version = '048';
--   Safe at any time: everything here is re-read from Milestone next cycle.

CREATE TABLE IF NOT EXISTS camera_feed_overflow (
    device_id    INT        NOT NULL,
    in_overflow  TINYINT(1) NOT NULL,             -- 1 = FeedOverflowBegin is current
    state_at     DATETIME   NULL,                 -- UTC time of that state
    updated_at   TIMESTAMP  NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (device_id),
    KEY idx_feed_overflow_state (in_overflow, state_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
