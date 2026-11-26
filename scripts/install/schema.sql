CREATE TABLE IF NOT EXISTS agents (
  id INT NOT NULL AUTO_INCREMENT,
  code VARCHAR(12) NOT NULL,
  slug VARCHAR(64) NOT NULL,
  cat VARCHAR(32) NOT NULL DEFAULT 'text',
  title VARCHAR(200) NOT NULL,
  role LONGTEXT NOT NULL,
  models LONGTEXT NULL,
  pipeline LONGTEXT NULL,
  pipeline_v INT NOT NULL DEFAULT 1,
  inputs LONGTEXT NULL,
  outputs TEXT NULL,
  tokens INT NOT NULL DEFAULT 0,
  price DECIMAL(10,2) NOT NULL DEFAULT 0.00,
  unit VARCHAR(40) NOT NULL DEFAULT '',
  iter INT NOT NULL DEFAULT 0,
  run_count INT NOT NULL DEFAULT 0,
  orders_ok INT NOT NULL DEFAULT 0,
  orders_fail INT NOT NULL DEFAULT 0,
  orders_need INT NOT NULL DEFAULT 0,
  stability DECIMAL(5,2) NOT NULL DEFAULT 0.00,
  lessons LONGTEXT NULL,
  status VARCHAR(20) NOT NULL DEFAULT 'live',
  version VARCHAR(16) NOT NULL DEFAULT '1',
  kind VARCHAR(16) NOT NULL DEFAULT 'text',
  host VARCHAR(64) NOT NULL DEFAULT 'joblock-dev',
  endpoint VARCHAR(128) NOT NULL DEFAULT '/portal/ws/dc/text-copy',
  questions LONGTEXT NULL,
  limits LONGTEXT NULL,
  io LONGTEXT NULL,
  contract_version VARCHAR(8) NOT NULL DEFAULT '1',
  PRIMARY KEY (id), UNIQUE KEY uq_slug (slug), UNIQUE KEY uq_code (code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS orders (
  id INT NOT NULL AUTO_INCREMENT,
  number VARCHAR(40) NOT NULL,
  source VARCHAR(32) NOT NULL,
  job VARCHAR(64) NOT NULL,
  agent_code VARCHAR(12) NOT NULL,
  client VARCHAR(200) NOT NULL DEFAULT '',
  payload LONGTEXT NULL,
  amount DECIMAL(10,2) NOT NULL DEFAULT 0.00,
  tokens INT NOT NULL DEFAULT 0,
  status VARCHAR(16) NOT NULL DEFAULT 'new',
  result LONGTEXT NULL,
  created TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (id), UNIQUE KEY uq_number (number), KEY ix_orders_job_status (job,status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS presets (
  id INT NOT NULL AUTO_INCREMENT,
  code VARCHAR(64) NOT NULL,
  job VARCHAR(64) NOT NULL,
  title VARCHAR(200) NOT NULL DEFAULT '',
  prompt TEXT NULL,
  active TINYINT NOT NULL DEFAULT 0,
  PRIMARY KEY (id), UNIQUE KEY uq_preset (code,job)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS runs (
  id BIGINT NOT NULL AUTO_INCREMENT,
  sid VARCHAR(64) NOT NULL,
  job VARCHAR(64) NOT NULL,
  kind VARCHAR(16) NOT NULL,
  model VARCHAR(128) NOT NULL DEFAULT '',
  prompt TEXT NULL,
  in_file VARCHAR(255) NOT NULL DEFAULT '',
  out_file VARCHAR(255) NOT NULL DEFAULT '',
  ticks BIGINT NOT NULL DEFAULT 0,
  tok_in INT NOT NULL DEFAULT 0,
  tok_out INT NOT NULL DEFAULT 0,
  cost_usd DECIMAL(12,6) NOT NULL DEFAULT 0,
  ok TINYINT NOT NULL DEFAULT 1,
  err VARCHAR(255) NOT NULL DEFAULT '',
  ms INT NOT NULL DEFAULT 0,
  created TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (id), KEY ix_runs_sid (sid,job)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS tasks (
  id INT NOT NULL AUTO_INCREMENT,
  title VARCHAR(255) NOT NULL,
  status ENUM('todo','doing','done','blocked','failed') DEFAULT 'todo',
  progress INT DEFAULT 0,
  cat VARCHAR(32) DEFAULT '',
  agent_code VARCHAR(16) DEFAULT '',
  agent_slug VARCHAR(64) DEFAULT '',
  order_number VARCHAR(40) DEFAULT '',
  priority TINYINT DEFAULT 3,
  note TEXT NULL,
  created TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (id), KEY ix_task_status (status), KEY ix_task_agent_code (agent_code), KEY ix_task_order (order_number)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- Workspace Core v2 ---------------------------------------------------------
CREATE TABLE IF NOT EXISTS workspaces (
  id BIGINT NOT NULL AUTO_INCREMENT,
  workspace_id VARCHAR(32) NOT NULL,
  order_number VARCHAR(40) NOT NULL,
  agent_slug VARCHAR(64) NOT NULL,
  environment VARCHAR(64) NOT NULL DEFAULT 'text-basic',
  persistent TINYINT NOT NULL DEFAULT 0,
  status VARCHAR(20) NOT NULL DEFAULT 'active',
  meta_json LONGTEXT NULL,
  created TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (id), UNIQUE KEY uq_workspace_id (workspace_id), UNIQUE KEY uq_workspace_order (order_number),
  KEY ix_workspace_agent (agent_slug)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS job_events (
  id BIGINT NOT NULL AUTO_INCREMENT,
  order_number VARCHAR(40) NOT NULL,
  event_type VARCHAR(64) NOT NULL,
  label VARCHAR(255) NOT NULL DEFAULT '',
  data_json LONGTEXT NULL,
  visibility VARCHAR(16) NOT NULL DEFAULT 'public',
  source VARCHAR(32) NOT NULL DEFAULT 'runtime',
  created TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (id), KEY ix_job_events_order_id (order_number,id), KEY ix_job_events_type (event_type)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS artifacts (
  id BIGINT NOT NULL AUTO_INCREMENT,
  artifact_id VARCHAR(32) NOT NULL,
  order_number VARCHAR(40) NOT NULL,
  workspace_id VARCHAR(32) NOT NULL,
  type VARCHAR(32) NOT NULL DEFAULT 'file',
  mime VARCHAR(128) NOT NULL DEFAULT 'application/octet-stream',
  filename VARCHAR(200) NOT NULL,
  path VARCHAR(500) NOT NULL,
  size_bytes BIGINT NOT NULL DEFAULT 0,
  meta_json LONGTEXT NULL,
  created TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (id), UNIQUE KEY uq_artifact_id (artifact_id), KEY ix_artifact_order (order_number)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS approvals (
  id BIGINT NOT NULL AUTO_INCREMENT,
  approval_id VARCHAR(32) NOT NULL,
  order_number VARCHAR(40) NOT NULL,
  action VARCHAR(128) NOT NULL,
  reason TEXT NULL,
  risk VARCHAR(16) NOT NULL DEFAULT 'medium',
  payload_json LONGTEXT NULL,
  status VARCHAR(16) NOT NULL DEFAULT 'pending',
  decided_by VARCHAR(64) NOT NULL DEFAULT '',
  decided_at DATETIME NULL,
  created TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (id), UNIQUE KEY uq_approval_id (approval_id), KEY ix_approval_order_status (order_number,status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS connections (
  id BIGINT NOT NULL AUTO_INCREMENT,
  connection_id VARCHAR(32) NOT NULL,
  owner_key VARCHAR(128) NOT NULL DEFAULT '',
  type VARCHAR(32) NOT NULL,
  title VARCHAR(200) NOT NULL DEFAULT '',
  public_json LONGTEXT NULL,
  secret_ref VARCHAR(255) NOT NULL DEFAULT '',
  status VARCHAR(16) NOT NULL DEFAULT 'active',
  created TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (id), UNIQUE KEY uq_connection_id (connection_id), KEY ix_connections_owner (owner_key,type)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- Pricing & acquisition ------------------------------------------------------
CREATE TABLE IF NOT EXISTS model_pricing (
  model_slug VARCHAR(191) NOT NULL,
  input_markup DECIMAL(8,3) NOT NULL DEFAULT 3.000,
  output_markup DECIMAL(8,3) NOT NULL DEFAULT 3.000,
  fixed_markup_rub DECIMAL(10,2) NOT NULL DEFAULT 0.00,
  min_charge_rub DECIMAL(10,2) NOT NULL DEFAULT 0.00,
  enabled TINYINT NOT NULL DEFAULT 1,
  updated TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (model_slug)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS agent_pricing (
  agent_slug VARCHAR(64) NOT NULL,
  pricing_mode VARCHAR(24) NOT NULL DEFAULT 'metered',
  agent_markup DECIMAL(8,3) NOT NULL DEFAULT 1.000,
  min_charge_rub DECIMAL(10,2) NOT NULL DEFAULT 0.00,
  max_charge_rub DECIMAL(10,2) NOT NULL DEFAULT 0.00,
  updated TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (agent_slug)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS order_attribution (
  id BIGINT NOT NULL AUTO_INCREMENT,
  order_number VARCHAR(40) NOT NULL,
  landing_slug VARCHAR(96) NOT NULL DEFAULT '',
  utm_source VARCHAR(96) NOT NULL DEFAULT '',
  utm_medium VARCHAR(96) NOT NULL DEFAULT '',
  utm_campaign VARCHAR(191) NOT NULL DEFAULT '',
  utm_content VARCHAR(191) NOT NULL DEFAULT '',
  utm_term VARCHAR(255) NOT NULL DEFAULT '',
  yclid VARCHAR(255) NOT NULL DEFAULT '',
  referrer VARCHAR(500) NOT NULL DEFAULT '',
  created TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (id), UNIQUE KEY uq_attr_order (order_number), KEY ix_attr_campaign (utm_source,utm_campaign)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- MVP6 Production Lab -------------------------------------------------------
CREATE TABLE IF NOT EXISTS agent_versions (
  id BIGINT NOT NULL AUTO_INCREMENT,
  version_id VARCHAR(32) NOT NULL,
  agent_slug VARCHAR(64) NOT NULL,
  channel VARCHAR(24) NOT NULL DEFAULT 'candidate',
  package_json LONGTEXT NOT NULL,
  note VARCHAR(500) NOT NULL DEFAULT '',
  published_at DATETIME NULL,
  created TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (id), UNIQUE KEY uq_agent_version (version_id), KEY ix_agent_versions_slug_channel (agent_slug,channel,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS agent_eval_cases (
  id BIGINT NOT NULL AUTO_INCREMENT,
  eval_id VARCHAR(32) NOT NULL,
  agent_slug VARCHAR(64) NOT NULL,
  title VARCHAR(190) NOT NULL DEFAULT '',
  input_text LONGTEXT NOT NULL,
  expect_json LONGTEXT NULL,
  source_order VARCHAR(40) NOT NULL DEFAULT '',
  active TINYINT NOT NULL DEFAULT 1,
  created TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY(id), UNIQUE KEY uq_eval_id(eval_id), KEY ix_eval_agent(agent_slug,active,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS agent_eval_runs (
  id BIGINT NOT NULL AUTO_INCREMENT,
  run_id VARCHAR(32) NOT NULL,
  agent_slug VARCHAR(64) NOT NULL,
  version_id VARCHAR(32) NOT NULL DEFAULT '',
  kind VARCHAR(24) NOT NULL,
  passed TINYINT NOT NULL DEFAULT 0,
  score DECIMAL(6,2) NOT NULL DEFAULT 0,
  result_json LONGTEXT NULL,
  created TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY(id), UNIQUE KEY uq_eval_run(run_id), KEY ix_eval_run_agent(agent_slug,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS job_feedback (
  id BIGINT NOT NULL AUTO_INCREMENT,
  order_number VARCHAR(40) NOT NULL,
  rating TINYINT NOT NULL,
  reason VARCHAR(64) NOT NULL DEFAULT '',
  note VARCHAR(1000) NOT NULL DEFAULT '',
  created TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY(id), UNIQUE KEY uq_feedback_order(order_number), KEY ix_feedback_rating(rating)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS financial_ledger (
  id BIGINT NOT NULL AUTO_INCREMENT,
  entry_key VARCHAR(96) NOT NULL,
  order_number VARCHAR(40) NOT NULL DEFAULT '',
  kind VARCHAR(32) NOT NULL,
  amount_rub DECIMAL(14,4) NOT NULL DEFAULT 0,
  note VARCHAR(500) NOT NULL DEFAULT '',
  created TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY(id), UNIQUE KEY uq_ledger_entry(entry_key), KEY ix_ledger_order(order_number,id), KEY ix_ledger_kind(kind,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS agent_budget_policy (
  agent_slug VARCHAR(64) NOT NULL,
  max_retail_rub DECIMAL(12,2) NOT NULL DEFAULT 500,
  max_provider_rub DECIMAL(12,2) NOT NULL DEFAULT 150,
  max_model_calls INT NOT NULL DEFAULT 40,
  max_tool_calls INT NOT NULL DEFAULT 60,
  max_runtime_sec INT NOT NULL DEFAULT 900,
  updated TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY(agent_slug)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS cover_assets (
  id BIGINT NOT NULL AUTO_INCREMENT,
  cover_id VARCHAR(32) NOT NULL,
  agent_slug VARCHAR(64) NOT NULL,
  model VARCHAR(128) NOT NULL,
  prompt LONGTEXT NOT NULL,
  quality VARCHAR(16) NOT NULL DEFAULT 'low',
  aspect_ratio VARCHAR(16) NOT NULL DEFAULT '16:10',
  path VARCHAR(500) NOT NULL,
  public_url VARCHAR(500) NOT NULL,
  cost_usd DECIMAL(12,6) NOT NULL DEFAULT 0,
  status VARCHAR(16) NOT NULL DEFAULT 'candidate',
  created TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY(id), UNIQUE KEY uq_cover_id(cover_id), KEY ix_cover_agent_status(agent_slug,status,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS ui_experiments (
  id BIGINT NOT NULL AUTO_INCREMENT,
  experiment_id VARCHAR(32) NOT NULL,
  agent_slug VARCHAR(64) NOT NULL,
  surface VARCHAR(32) NOT NULL DEFAULT 'card',
  variant VARCHAR(32) NOT NULL,
  config_json LONGTEXT NULL,
  status VARCHAR(16) NOT NULL DEFAULT 'draft',
  impressions BIGINT NOT NULL DEFAULT 0,
  clicks BIGINT NOT NULL DEFAULT 0,
  starts BIGINT NOT NULL DEFAULT 0,
  paid BIGINT NOT NULL DEFAULT 0,
  created TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY(id), UNIQUE KEY uq_ui_exp(experiment_id), KEY ix_ui_exp_agent(agent_slug,status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS agent_rollouts (
  agent_slug VARCHAR(64) NOT NULL,
  candidate_version_id VARCHAR(32) NOT NULL DEFAULT '',
  percent TINYINT NOT NULL DEFAULT 0,
  enabled TINYINT NOT NULL DEFAULT 0,
  updated TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY(agent_slug)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- MVP8 Commerce & Acquisition ------------------------------------------------
CREATE TABLE IF NOT EXISTS agent_commerce (
  agent_slug VARCHAR(64) NOT NULL,
  launch_status VARCHAR(16) NOT NULL DEFAULT 'testing',
  target_cac_rub DECIMAL(10,2) NOT NULL DEFAULT 100.00,
  max_cac_rub DECIMAL(10,2) NOT NULL DEFAULT 150.00,
  avg_price_rub DECIMAL(10,2) NOT NULL DEFAULT 0.00,
  refund_reserve_pct DECIMAL(6,2) NOT NULL DEFAULT 5.00,
  payment_fee_pct DECIMAL(6,2) NOT NULL DEFAULT 3.50,
  legal_ready TINYINT NOT NULL DEFAULT 0,
  payment_ready TINYINT NOT NULL DEFAULT 0,
  analytics_ready TINYINT NOT NULL DEFAULT 1,
  portfolio_ready TINYINT NOT NULL DEFAULT 0,
  landing_ready TINYINT NOT NULL DEFAULT 0,
  direct_ready TINYINT NOT NULL DEFAULT 0,
  updated TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY(agent_slug)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS agent_landings (
  id BIGINT NOT NULL AUTO_INCREMENT,
  landing_id VARCHAR(32) NOT NULL,
  agent_slug VARCHAR(64) NOT NULL,
  slug VARCHAR(96) NOT NULL,
  title VARCHAR(220) NOT NULL DEFAULT '',
  subtitle TEXT NULL,
  benefits_json LONGTEXT NULL,
  faq_json LONGTEXT NULL,
  price_from_rub DECIMAL(10,2) NOT NULL DEFAULT 0.00,
  cta VARCHAR(120) NOT NULL DEFAULT 'Запустить агента',
  status VARCHAR(16) NOT NULL DEFAULT 'draft',
  created TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY(id), UNIQUE KEY uq_landing_id(landing_id), UNIQUE KEY uq_landing_slug(slug), KEY ix_landing_agent(agent_slug,status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS portfolio_cases (
  id BIGINT NOT NULL AUTO_INCREMENT,
  case_id VARCHAR(32) NOT NULL,
  agent_slug VARCHAR(64) NOT NULL,
  title VARCHAR(220) NOT NULL,
  description TEXT NULL,
  before_url VARCHAR(500) NOT NULL DEFAULT '',
  after_url VARCHAR(500) NOT NULL DEFAULT '',
  artifact_url VARCHAR(500) NOT NULL DEFAULT '',
  case_type VARCHAR(24) NOT NULL DEFAULT 'synthetic',
  active TINYINT NOT NULL DEFAULT 1,
  sort_order INT NOT NULL DEFAULT 100,
  created TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY(id), UNIQUE KEY uq_portfolio_case(case_id), KEY ix_portfolio_agent(agent_slug,active,sort_order)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS acquisition_keywords (
  id BIGINT NOT NULL AUTO_INCREMENT,
  keyword_id VARCHAR(32) NOT NULL,
  agent_slug VARCHAR(64) NOT NULL,
  landing_slug VARCHAR(96) NOT NULL DEFAULT '',
  campaign VARCHAR(191) NOT NULL DEFAULT '',
  phrase VARCHAR(255) NOT NULL,
  negatives TEXT NULL,
  ad_title VARCHAR(255) NOT NULL DEFAULT '',
  ad_text VARCHAR(500) NOT NULL DEFAULT '',
  max_cpc_rub DECIMAL(10,2) NOT NULL DEFAULT 0.00,
  status VARCHAR(16) NOT NULL DEFAULT 'draft',
  created TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY(id), UNIQUE KEY uq_keyword_id(keyword_id), KEY ix_keyword_agent(agent_slug,status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS funnel_events (
  id BIGINT NOT NULL AUTO_INCREMENT,
  event_id VARCHAR(32) NOT NULL,
  event_type VARCHAR(40) NOT NULL,
  agent_slug VARCHAR(64) NOT NULL DEFAULT '',
  landing_slug VARCHAR(96) NOT NULL DEFAULT '',
  order_number VARCHAR(40) NOT NULL DEFAULT '',
  visitor_id VARCHAR(96) NOT NULL DEFAULT '',
  value_rub DECIMAL(10,2) NOT NULL DEFAULT 0.00,
  data_json LONGTEXT NULL,
  created TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY(id), UNIQUE KEY uq_funnel_event(event_id), KEY ix_funnel_agent_type(agent_slug,event_type), KEY ix_funnel_order(order_number)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS payments (
  id BIGINT NOT NULL AUTO_INCREMENT,
  payment_id VARCHAR(64) NOT NULL,
  order_number VARCHAR(40) NOT NULL,
  provider VARCHAR(24) NOT NULL DEFAULT 'yookassa',
  amount_rub DECIMAL(10,2) NOT NULL,
  status VARCHAR(24) NOT NULL DEFAULT 'pending',
  confirmation_url VARCHAR(1000) NOT NULL DEFAULT '',
  provider_json LONGTEXT NULL,
  created TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY(id), UNIQUE KEY uq_payment_id(payment_id), KEY ix_payment_order(order_number,status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;


-- MVP9 Production Site ------------------------------------------------------
CREATE TABLE IF NOT EXISTS users (
  id BIGINT NOT NULL AUTO_INCREMENT, user_id VARCHAR(32) NOT NULL, email VARCHAR(191) NOT NULL, password_hash VARCHAR(255) NOT NULL, display_name VARCHAR(120) NOT NULL DEFAULT '', status VARCHAR(16) NOT NULL DEFAULT 'active', accepted_offer_at DATETIME NULL, accepted_privacy_at DATETIME NULL, created TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP, last_login_at DATETIME NULL, PRIMARY KEY (id), UNIQUE KEY uq_users_user_id(user_id), UNIQUE KEY uq_users_email(email)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
CREATE TABLE IF NOT EXISTS user_sessions (
  id BIGINT NOT NULL AUTO_INCREMENT, session_id VARCHAR(64) NOT NULL, user_id VARCHAR(32) NOT NULL, expires_at DATETIME NOT NULL, created TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(id), UNIQUE KEY uq_session_id(session_id), KEY ix_sessions_user(user_id), KEY ix_sessions_expires(expires_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS user_id VARCHAR(32) NULL AFTER client;
ALTER TABLE orders ADD COLUMN IF NOT EXISTS paid_at DATETIME NULL AFTER status;


-- Fabra V1.1 Admin & Wallet -------------------------------------------------
CREATE TABLE IF NOT EXISTS user_wallets (
  user_id VARCHAR(32) NOT NULL, balance_rub DECIMAL(14,2) NOT NULL DEFAULT 0.00, updated TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP, PRIMARY KEY(user_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
CREATE TABLE IF NOT EXISTS wallet_entries (
  id BIGINT NOT NULL AUTO_INCREMENT, entry_key VARCHAR(96) NOT NULL, user_id VARCHAR(32) NOT NULL, kind VARCHAR(32) NOT NULL, amount_rub DECIMAL(14,2) NOT NULL, balance_after_rub DECIMAL(14,2) NOT NULL, order_number VARCHAR(40) NOT NULL DEFAULT '', payment_id VARCHAR(64) NOT NULL DEFAULT '', note VARCHAR(500) NOT NULL DEFAULT '', created TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(id), UNIQUE KEY uq_wallet_entry(entry_key), KEY ix_wallet_user(user_id,id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
CREATE TABLE IF NOT EXISTS agent_catalog_settings (
  agent_slug VARCHAR(64) NOT NULL, visible TINYINT NOT NULL DEFAULT 1, deleted TINYINT NOT NULL DEFAULT 0, sort_order INT NOT NULL DEFAULT 100, card_title VARCHAR(200) NOT NULL DEFAULT '', card_subtitle VARCHAR(500) NOT NULL DEFAULT '', price_rub DECIMAL(10,2) NOT NULL DEFAULT 0.00, price_prefix VARCHAR(24) NOT NULL DEFAULT 'от', badge VARCHAR(40) NOT NULL DEFAULT '', cover_fit VARCHAR(16) NOT NULL DEFAULT 'cover', card_size VARCHAR(16) NOT NULL DEFAULT 'normal', updated TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP, PRIMARY KEY(agent_slug), KEY ix_catalog_sort(visible,sort_order)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
