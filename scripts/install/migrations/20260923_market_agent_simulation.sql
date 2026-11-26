-- Apply after 20260923_market_sandbox_backend.sql.
CREATE TABLE IF NOT EXISTS market_agent_simulations (
  id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  run_id CHAR(36) NOT NULL UNIQUE,
  project_id BIGINT NOT NULL,
  agent_slug VARCHAR(64) NOT NULL,
  pack_id VARCHAR(32) NOT NULL,
  status VARCHAR(24) NOT NULL,
  input_text TEXT,
  file_ids_json JSON NOT NULL,
  settings_json JSON NOT NULL,
  result_json JSON NULL,
  error_text TEXT NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  started_at DATETIME NULL,
  finished_at DATETIME NULL,
  KEY idx_project (project_id,created_at),
  KEY idx_queue (status,created_at)
);
CREATE TABLE IF NOT EXISTS market_agent_simulation_events (
  id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  run_id CHAR(36) NOT NULL,
  attempt TINYINT UNSIGNED NOT NULL,
  actor VARCHAR(24) NOT NULL,
  payload_json JSON NOT NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  KEY idx_run (run_id,id)
);
