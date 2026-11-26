-- Apply after 20260923_market_project_opportunities.sql.
CREATE TABLE IF NOT EXISTS market_sandbox_files (
    file_id CHAR(36) NOT NULL PRIMARY KEY,
    project_id BIGINT NOT NULL,
    original_name VARCHAR(255) NOT NULL,
    mime VARCHAR(120) NOT NULL,
    sha256 CHAR(64) NOT NULL,
    size_bytes BIGINT NOT NULL,
    path VARCHAR(1000) NOT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    KEY idx_sandbox_files_project (project_id, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS market_sandbox_jobs (
    run_id CHAR(36) NOT NULL PRIMARY KEY,
    project_id BIGINT NOT NULL,
    status VARCHAR(24) NOT NULL DEFAULT 'queued',
    input_text MEDIUMTEXT NULL,
    file_ids_json LONGTEXT NOT NULL,
    package_json LONGTEXT NOT NULL,
    settings_json LONGTEXT NOT NULL,
    result_json LONGTEXT NULL,
    error_text TEXT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    started_at DATETIME NULL,
    finished_at DATETIME NULL,
    KEY idx_sandbox_queue (status, created_at),
    KEY idx_sandbox_project (project_id, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
