CREATE TABLE IF NOT EXISTS ai_inspection_client_release (
  id BIGINT NOT NULL AUTO_INCREMENT,
  machine_pk BIGINT NOT NULL COMMENT '关联现场机器 ai_inspection_machine.id',
  dispatch_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '本次下发标识，客户端回报时原样携带',
  plot VARCHAR(64) NOT NULL,
  sub_plot VARCHAR(64) NOT NULL DEFAULT '',
  target_version VARCHAR(32) NOT NULL,
  package_url VARCHAR(2048) NOT NULL,
  sha256 CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  published_at DATETIME NOT NULL,
  sent_at DATETIME NULL,
  reported_at DATETIME NULL,
  cancelled_at DATETIME NULL,
  result VARCHAR(512) NOT NULL DEFAULT '',
  error_log VARCHAR(512) NOT NULL DEFAULT '',
  PRIMARY KEY (id),
  UNIQUE KEY uk_client_release_machine (machine_pk),
  UNIQUE KEY uk_client_release_dispatch (dispatch_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='客户端定向升级，记录每台机器最近一次发布及对应的回报状态';
