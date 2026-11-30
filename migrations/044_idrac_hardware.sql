-- 044_idrac_hardware.sql — recorder hardware health from iDRAC9 Redfish
-- (docs/spec/27-idrac-dvr-health.md; owner carve-out 2026-11-30).
-- Target: MariaDB 10.x, InnoDB, utf8mb4.
--
--   * server_hardware   one row per recording server matched to its iDRAC.
--                       Descriptive facts + `detail` JSON for the drill-down;
--                       replace-on-refresh, updated_at, no history.
--   * `hardware`        new dimension in device_state / state_events /
--                       alert_rules (all three, as 024 did for reachability).
--   * two alert rules   seeded DISABLED; the owner enables them after a shadow week.
--
-- rollback:
--   DELETE FROM alert_rules WHERE name IN
--     ('recorder_hardware_critical','recorder_hardware_degraded');
--   DELETE FROM device_state WHERE dimension = 'hardware';
--   DELETE FROM state_events WHERE dimension = 'hardware';   -- the one sanctioned
--     -- delete on the append-only log: the dimension itself is being removed,
--     -- and the ENUM change below would fail on these rows otherwise.
--   ALTER TABLE device_state MODIFY dimension ENUM('ping','snmp','source_status',
--     'config_backup','recording','trunk','reachability') NOT NULL;
--   ALTER TABLE alert_rules  MODIFY dimension ENUM('ping','snmp','source_status',
--     'config_backup','recording','trunk','reachability') NOT NULL;
--   ALTER TABLE state_events MODIFY dimension ENUM('ping','snmp','source_status',
--     'config_backup','recording','trunk','reachability') NOT NULL;
--   DROP TABLE IF EXISTS server_hardware;
--   DELETE FROM snapshot_cache WHERE `key` = 'idrac.overview';
--   DELETE FROM schema_migrations WHERE version = '044';
--   Safe at any time: everything here is re-read from the iDRACs next cycle.

CREATE TABLE IF NOT EXISTS server_hardware (
    device_id          BIGINT       NOT NULL,
    idrac_host         VARCHAR(128) NOT NULL,      -- remembered so a dead iDRAC still maps to its recorder
    reported_hostname  VARCHAR(255) NULL,
    service_tag        VARCHAR(32)  NULL,
    model              VARCHAR(128) NULL,
    bios_version       VARCHAR(32)  NULL,
    idrac_firmware     VARCHAR(32)  NULL,
    power_state        VARCHAR(16)  NULL,
    verdict            VARCHAR(16)  NULL,          -- ok|degraded|critical (mirrors device_state.hardware)
    system_health      VARCHAR(16)  NULL,
    storage_health     VARCHAR(16)  NULL,
    drives_total       INT          NULL,
    drives_bad         INT          NULL,
    drives_predicted   INT          NULL,
    volumes_bad        INT          NULL,
    psus_bad           INT          NULL,
    fans_bad           INT          NULL,
    temps_bad          INT          NULL,
    inlet_temp_c       DOUBLE       NULL,
    power_watts        DOUBLE       NULL,
    detail             MEDIUMTEXT   NULL,          -- JSON: drives, volumes, psus, problems, sel
    updated_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (device_id),
    UNIQUE KEY uq_server_hardware_idrac (idrac_host),
    CONSTRAINT fk_hw_device FOREIGN KEY (device_id) REFERENCES devices (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

ALTER TABLE device_state
  MODIFY dimension ENUM('ping','snmp','source_status','config_backup',
                        'recording','trunk','reachability','hardware') NOT NULL;

ALTER TABLE alert_rules
  MODIFY dimension ENUM('ping','snmp','source_status','config_backup',
                        'recording','trunk','reachability','hardware') NOT NULL;

ALTER TABLE state_events
  MODIFY dimension ENUM('ping','snmp','source_status','config_backup',
                        'recording','trunk','reachability','hardware') NOT NULL;

-- A failed or failing component (drive, RAID volume, PSU, fan, temperature,
-- CPU/memory, or the server powered off). Disabled until the owner enables it.
INSERT INTO alert_rules (name, dimension, device_types, `condition`, severity,
                         min_duration_s, enabled)
VALUES ('recorder_hardware_critical', 'hardware', 'recording_server',
        '{"op":"eq","value":"critical"}', 'crit', 300, 0);

-- Degraded but still running: a predicted drive failure, a rebuilding array,
-- one PSU of two. Worth a ticket, not a page.
INSERT INTO alert_rules (name, dimension, device_types, `condition`, severity,
                         min_duration_s, enabled)
VALUES ('recorder_hardware_degraded', 'hardware', 'recording_server',
        '{"op":"eq","value":"degraded"}', 'warn', 900, 0);
