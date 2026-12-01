CREATE TABLE IF NOT EXISTS ai_inspection_point_runtime (
  record_id VARCHAR(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
  machine_id VARCHAR(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
  checked_at DATETIME NOT NULL,
  received_at DATETIME NOT NULL,
  run_status VARCHAR(16) NOT NULL,
  error_code VARCHAR(32) NOT NULL DEFAULT '',
  last_ai_at DATETIME NULL,
  PRIMARY KEY (record_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
