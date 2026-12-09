-- 047_camera_retirement.sql — retire cameras Milestone no longer lists
-- (docs/spec/30-milestone-ess-health-and-retirement.md).
-- Target: MariaDB 10.x, InnoDB, utf8mb4.
--
--   * devices.milestone_missing_since  first cycle a registered camera was
--                                      absent from Milestone's camera list,
--                                      NULL while Milestone lists it.
--   * devices.retired_at / retired_reason
--                                      set when the Milestone collector
--                                      disables a camera that has been missing
--                                      longer than retire_missing_after_s.
--                                      Distinguishes a collector retirement
--                                      from an operator's own disable, so only
--                                      the former is ever re-enabled
--                                      automatically.
--
-- rollback:
--   UPDATE devices SET enabled = 1 WHERE retired_at IS NOT NULL;
--   ALTER TABLE devices DROP COLUMN milestone_missing_since,
--     DROP COLUMN retired_at, DROP COLUMN retired_reason;
--   DELETE FROM schema_migrations WHERE version = '047';

ALTER TABLE devices
    ADD COLUMN IF NOT EXISTS milestone_missing_since DATETIME     NULL,
    ADD COLUMN IF NOT EXISTS retired_at              DATETIME     NULL,
    ADD COLUMN IF NOT EXISTS retired_reason          VARCHAR(255) NULL;
