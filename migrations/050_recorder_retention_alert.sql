-- 050: recorder footage retention + storage headroom alerts (spec 35).
--
--   * `retention`, `storage_headroom`  new dimensions in device_state /
--       state_events / alert_rules, written by the Milestone agent state task
--       on recording servers only.
--   * three alert rules, enabled (owner-approved 2026-12-14):
--       recorder_retention_short     warn  median days held < target - 1
--       recorder_retention_critical  crit  median days held < target - 3
--       recorder_storage_tight       warn  live storage near its limit / disk
--                                          full / projected under 33 days,
--                                          held 30 min (5-minute data)
--     The daily measurement needs no hold time.
--
-- rollback:
--   DELETE FROM alerts WHERE rule_id IN (SELECT id FROM alert_rules WHERE name IN
--     ('recorder_retention_short','recorder_retention_critical','recorder_storage_tight'));
--   DELETE FROM alert_rules WHERE name IN
--     ('recorder_retention_short','recorder_retention_critical','recorder_storage_tight');
--   DELETE FROM device_state WHERE dimension IN ('retention','storage_headroom');
--   DELETE FROM state_events WHERE dimension IN ('retention','storage_headroom');
--     -- the one sanctioned delete on the append-only log: the dimensions
--     -- themselves are being removed, and the ENUM change would fail otherwise.
--   ALTER TABLE device_state / alert_rules / state_events
--     MODIFY dimension ENUM('ping','snmp','source_status','config_backup',
--       'recording','trunk','reachability','hardware') NOT NULL;
--   DELETE FROM snapshot_cache WHERE `key` = 'milestone_agent.retention';
--   DELETE FROM schema_migrations WHERE version = '050';
--   Safe at any time: everything is recomputed from the agent's data each cycle.

ALTER TABLE device_state
  MODIFY dimension ENUM('ping','snmp','source_status','config_backup','recording',
                        'trunk','reachability','hardware','retention',
                        'storage_headroom') NOT NULL;

ALTER TABLE alert_rules
  MODIFY dimension ENUM('ping','snmp','source_status','config_backup','recording',
                        'trunk','reachability','hardware','retention',
                        'storage_headroom') NOT NULL;

ALTER TABLE state_events
  MODIFY dimension ENUM('ping','snmp','source_status','config_backup','recording',
                        'trunk','reachability','hardware','retention',
                        'storage_headroom') NOT NULL;

INSERT INTO alert_rules (name, dimension, device_types, `condition`, severity,
                         min_duration_s, enabled)
VALUES ('recorder_retention_short', 'retention', 'recording_server',
        '{"op":"eq","value":"short"}', 'warn', 0, 1);

INSERT INTO alert_rules (name, dimension, device_types, `condition`, severity,
                         min_duration_s, enabled)
VALUES ('recorder_retention_critical', 'retention', 'recording_server',
        '{"op":"eq","value":"critical"}', 'crit', 0, 1);

INSERT INTO alert_rules (name, dimension, device_types, `condition`, severity,
                         min_duration_s, enabled)
VALUES ('recorder_storage_tight', 'storage_headroom', 'recording_server',
        '{"op":"eq","value":"tight"}', 'warn', 1800, 1);
