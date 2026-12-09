-- 046_ddi_mac_checks.sql — nightly DHCP MAC check for APs and cameras
-- (docs/spec/29-ddi-mac-check.md).
-- Target: MariaDB 10.x, InnoDB, utf8mb4.
--
--   * ddi_mac_checks  one row per AP/camera: does Micetro's DHCP agree with the
--                     MAC NetMon holds for the device at its IP.
--                     Replace-on-refresh after a SUCCESSFUL sweep only,
--                     checked_at/updated_at on every row, no history.
--
-- rollback:
--   DROP TABLE IF EXISTS ddi_mac_checks;
--   DELETE FROM schema_migrations WHERE version = '046';
--   Safe at any time: everything here is recomputed by the next sweep.

CREATE TABLE IF NOT EXISTS ddi_mac_checks (
    device_id   INT          NOT NULL,
    kind        VARCHAR(16)  NOT NULL,              -- ap, camera
    ip          VARCHAR(45)  NULL,
    mac         VARCHAR(17)  NULL,                  -- aa:bb:cc:dd:ee:ff
    verdict     VARCHAR(16)  NOT NULL,              -- ok, mismatch, unknown
    findings    TEXT         NULL,                  -- JSON list of {code, detail}
    scope_name  VARCHAR(255) NULL,
    checked_at  DATETIME     NOT NULL,
    updated_at  TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (device_id),
    KEY idx_ddi_mac_checks_verdict (verdict)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
