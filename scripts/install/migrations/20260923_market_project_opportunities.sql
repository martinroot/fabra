-- Run once after the existing market_projects migration. Does not modify orders or payments.
CREATE TABLE IF NOT EXISTS market_project_opportunities (
    project_id BIGINT NOT NULL PRIMARY KEY,
    stage VARCHAR(32) NOT NULL DEFAULT 'triage',
    route VARCHAR(32) NOT NULL DEFAULT '',
    agent_slug VARCHAR(96) NOT NULL DEFAULT '',
    material_request_json LONGTEXT NULL,
    materials_json LONGTEXT NULL,
    proposal_json LONGTEXT NULL,
    smoke_json LONGTEXT NULL,
    economics_json LONGTEXT NULL,
    outcome_json LONGTEXT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    KEY idx_stage_updated (stage, updated_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS market_project_opportunity_events (
    id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    project_id BIGINT NOT NULL,
    stage VARCHAR(32) NOT NULL,
    action VARCHAR(64) NOT NULL,
    details_json LONGTEXT NULL,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    KEY idx_project_events (project_id, id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS market_project_trials (
    id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    project_id BIGINT NOT NULL,
    revision CHAR(64) NOT NULL,
    run_mode VARCHAR(24) NOT NULL,
    input_reference VARCHAR(500) NOT NULL,
    result_reference VARCHAR(500) NOT NULL,
    output_excerpt MEDIUMTEXT NULL,
    candidate_json LONGTEXT NULL,
    auto_checks_json LONGTEXT NULL,
    qa_json LONGTEXT NULL,
    status VARCHAR(24) NOT NULL DEFAULT 'awaiting_qa',
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    KEY idx_project_trial (project_id, id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
