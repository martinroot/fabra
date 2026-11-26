-- Apply after 20260923_market_agent_simulation.sql.
CREATE TABLE IF NOT EXISTS market_calibrations (
  session_id CHAR(36) NOT NULL PRIMARY KEY,
  project_id BIGINT NOT NULL,
  agent_slug VARCHAR(64) NOT NULL,
  pack_id VARCHAR(32) NOT NULL,
  status VARCHAR(24) NOT NULL,
  phase VARCHAR(32) NOT NULL,
  step_busy TINYINT(1) NOT NULL DEFAULT 0,
  iteration TINYINT UNSIGNED NOT NULL DEFAULT 1,
  turn_count SMALLINT UNSIGNED NOT NULL DEFAULT 0,
  state_json LONGTEXT NOT NULL,
  calls SMALLINT UNSIGNED NOT NULL DEFAULT 0,
  cost_usd DECIMAL(10,5) NOT NULL DEFAULT 0,
  budget_usd DECIMAL(10,2) NOT NULL DEFAULT 3,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  KEY idx_calibration_queue (status,updated_at),
  KEY idx_calibration_project (project_id,created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS market_calibration_events (
  id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
  session_id CHAR(36) NOT NULL,
  iteration TINYINT UNSIGNED NOT NULL,
  actor VARCHAR(24) NOT NULL,
  kind VARCHAR(32) NOT NULL,
  payload_json LONGTEXT NOT NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  KEY idx_calibration_events (session_id,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
