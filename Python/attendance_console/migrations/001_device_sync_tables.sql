-- Device user synchronisation tracking tables.
-- Additive only: creates two NEW tables. Does not touch employee, employee_attendance
-- or any other existing table. Safe to run more than once (IF NOT EXISTS).
-- Apply with:  python device_sync.py init-db
-- Remove with: DROP TABLE hik_device_sync_log; DROP TABLE hik_device_employee_state;

CREATE TABLE IF NOT EXISTS hik_device_sync_log (
    id                      BIGSERIAL PRIMARY KEY,
    run_id                  VARCHAR(40)  NOT NULL,
    employee_id             VARCHAR(32)  NOT NULL,          -- device employeeNo (= employee.attendance_id)
    source_device           VARCHAR(64)  NOT NULL,
    destination_device      VARCHAR(64)  NOT NULL,
    operation               VARCHAR(32)  NOT NULL
        CHECK (operation IN ('create_user', 'add_face', 'add_fingerprints')),
    synchronization_status  VARCHAR(16)  NOT NULL
        CHECK (synchronization_status IN ('started', 'success', 'failed', 'skipped', 'verified', 'verify_failed')),
    biometric_type          VARCHAR(16)
        CHECK (biometric_type IS NULL OR biometric_type IN ('face', 'fingerprint')),
    details                 JSONB,                           -- never contains biometric data
    error_message           TEXT,
    created_at              TIMESTAMPTZ  NOT NULL DEFAULT now(),
    completed_at            TIMESTAMPTZ,
    CHECK (source_device <> destination_device)
);

CREATE INDEX IF NOT EXISTS idx_hik_sync_log_employee   ON hik_device_sync_log (employee_id);
CREATE INDEX IF NOT EXISTS idx_hik_sync_log_run        ON hik_device_sync_log (run_id);
CREATE INDEX IF NOT EXISTS idx_hik_sync_log_created    ON hik_device_sync_log (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_hik_sync_log_status     ON hik_device_sync_log (synchronization_status);

CREATE TABLE IF NOT EXISTS hik_device_employee_state (
    id                    BIGSERIAL PRIMARY KEY,
    employee_id           VARCHAR(32)  NOT NULL,
    device_label          VARCHAR(64)  NOT NULL,
    device_ip             VARCHAR(45)  NOT NULL,
    user_exists           BOOLEAN      NOT NULL,
    employee_name         VARCHAR(128),
    face_enrolled         BOOLEAN      NOT NULL DEFAULT FALSE,
    fingerprint_count     SMALLINT     NOT NULL DEFAULT 0 CHECK (fingerprint_count BETWEEN 0 AND 10),
    fingerprint_enrolled  BOOLEAN GENERATED ALWAYS AS (fingerprint_count > 0) STORED,
    last_checked_at       TIMESTAMPTZ  NOT NULL,
    last_synced_at        TIMESTAMPTZ,
    sync_status           VARCHAR(24)  NOT NULL DEFAULT 'unknown',
    CONSTRAINT uq_hik_state_employee_device UNIQUE (employee_id, device_ip)
);

CREATE INDEX IF NOT EXISTS idx_hik_state_status ON hik_device_employee_state (sync_status);
