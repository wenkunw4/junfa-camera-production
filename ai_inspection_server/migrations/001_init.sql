-- 巡检中台建表。约定：时间一律存北京时间；前缀 ai_inspection_；看板 dash_ 表不动。
-- 写法限制（离线测试要把它翻成 SQLite）：一行一列，索引只用 PRIMARY KEY / UNIQUE KEY / KEY。

CREATE TABLE IF NOT EXISTS ai_inspection_site (
  id BIGINT NOT NULL AUTO_INCREMENT,
  plot VARCHAR(64) NOT NULL COMMENT '标准地块',
  sub_plot VARCHAR(64) NOT NULL DEFAULT '' COMMENT '子地块，空串表示没有',
  channel VARCHAR(16) NOT NULL DEFAULT 'feishu' COMMENT '派单渠道 feishu/tianwen/none',
  mirror_feishu TINYINT NOT NULL DEFAULT 0 COMMENT '天问渠道下是否仍写飞书业务表',
  is_enabled TINYINT NOT NULL DEFAULT 1,
  biz_app_token VARCHAR(64) NOT NULL DEFAULT '' COMMENT '飞书业务表 token，来自模型配置表',
  biz_table_id VARCHAR(64) NOT NULL DEFAULT '',
  push_group_json TEXT NULL COMMENT '推送群原值',
  tw_owner_id VARCHAR(64) NOT NULL DEFAULT '' COMMENT '天问项目 ID',
  tw_room_id VARCHAR(64) NOT NULL DEFAULT '' COMMENT '天问公区房屋 ID',
  tw_cust_id VARCHAR(64) NOT NULL DEFAULT '' COMMENT '天问公区客户 ID',
  config_gen BIGINT NOT NULL DEFAULT 1 COMMENT '配置代数，任何会改变配置包的事都加一',
  created_at DATETIME NOT NULL,
  updated_at DATETIME NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_site (plot, sub_plot)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='地块：派单渠道和天问映射';

CREATE TABLE IF NOT EXISTS ai_inspection_machine (
  id BIGINT NOT NULL AUTO_INCREMENT,
  machine_id VARCHAR(64) NOT NULL COMMENT '机器标识，接入时指定',
  plot VARCHAR(64) NOT NULL,
  sub_plot VARCHAR(64) NOT NULL DEFAULT '',
  token_hash CHAR(64) NOT NULL COMMENT '令牌 SHA-256，原文只在生成时出现一次',
  is_enabled TINYINT NOT NULL DEFAULT 1,
  cur_version VARCHAR(32) NOT NULL DEFAULT '',
  config_version VARCHAR(32) NOT NULL DEFAULT '' COMMENT '现场上报的本地配置版本',
  config_stale TINYINT NOT NULL DEFAULT 0 COMMENT '现场上报：本地配置已过期',
  stats_json TEXT NULL,
  last_heartbeat_at DATETIME NULL,
  last_seen_at DATETIME NULL COMMENT '任何请求都刷新',
  offline_alerted TINYINT NOT NULL DEFAULT 0,
  rel_version VARCHAR(32) NOT NULL DEFAULT '' COMMENT '已回写版本发布表的版本',
  rel_written_at DATETIME NULL COMMENT '上次回写版本发布表的时间',
  upgrade_record_id VARCHAR(64) NOT NULL DEFAULT '',
  upgrade_result VARCHAR(512) NOT NULL DEFAULT '',
  upgrade_err VARCHAR(512) NOT NULL DEFAULT '',
  upgrade_pending TINYINT NOT NULL DEFAULT 0 COMMENT '升级结果待回写',
  created_at DATETIME NOT NULL,
  revoked_at DATETIME NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_machine (machine_id),
  UNIQUE KEY uk_token (token_hash),
  KEY idx_machine_site (plot, sub_plot)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='现场机器';

CREATE TABLE IF NOT EXISTS ai_inspection_point (
  id BIGINT NOT NULL AUTO_INCREMENT,
  record_id VARCHAR(64) NOT NULL COMMENT '飞书点位表 record_id',
  plot VARCHAR(64) NOT NULL DEFAULT '',
  sub_plot VARCHAR(64) NOT NULL DEFAULT '',
  name VARCHAR(255) NOT NULL DEFAULT '' COMMENT '摄像头名称',
  auto_no VARCHAR(64) NOT NULL DEFAULT '' COMMENT '自动编号',
  rule_code VARCHAR(64) NOT NULL DEFAULT '',
  scene VARCHAR(64) NOT NULL DEFAULT '' COMMENT '摄像头场景分类',
  record_type VARCHAR(32) NOT NULL DEFAULT '' COMMENT '录制类型',
  fields_enc MEDIUMTEXT NOT NULL COMMENT '整行字段，加密（含摄像头账号密码）',
  content_hash CHAR(64) NOT NULL COMMENT '不含状态类字段',
  is_deleted TINYINT NOT NULL DEFAULT 0,
  fs_status VARCHAR(16) NOT NULL DEFAULT '' COMMENT '飞书里当前的状态',
  status VARCHAR(16) NOT NULL DEFAULT '' COMMENT '取图状态，以现场上报为准',
  err_log VARCHAR(512) NOT NULL DEFAULT '',
  last_ok_at DATETIME NULL,
  last_fail_at DATETIME NULL,
  status_changed_at DATETIME NULL,
  writeback_pending TINYINT NOT NULL DEFAULT 0 COMMENT '状态待回写飞书',
  synced_at DATETIME NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_point (record_id),
  KEY idx_point_site (plot, sub_plot, is_deleted),
  KEY idx_point_wb (writeback_pending)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='点位：飞书只读副本 + 运行状态';

CREATE TABLE IF NOT EXISTS ai_inspection_rule (
  id BIGINT NOT NULL AUTO_INCREMENT,
  record_id VARCHAR(64) NOT NULL,
  rule_code VARCHAR(64) NOT NULL DEFAULT '',
  scene VARCHAR(128) NOT NULL DEFAULT '' COMMENT '规则名（场景）',
  fs_status VARCHAR(32) NOT NULL DEFAULT '',
  fields_json MEDIUMTEXT NOT NULL,
  content_hash CHAR(64) NOT NULL,
  is_deleted TINYINT NOT NULL DEFAULT 0,
  tw_type_value VARCHAR(32) NOT NULL DEFAULT '' COMMENT '天问分类 value（叶子）',
  tw_type_path VARCHAR(255) NOT NULL DEFAULT '',
  order_threshold INT NOT NULL DEFAULT 1 COMMENT '次数达到多少建天问单',
  sla_minutes INT NOT NULL DEFAULT 120 COMMENT '处理时限',
  tw_enabled TINYINT NOT NULL DEFAULT 1,
  synced_at DATETIME NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_rule (record_id),
  KEY idx_rule_code (rule_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='规则：飞书只读副本 + 天问映射';

CREATE TABLE IF NOT EXISTS ai_inspection_config_row (
  id BIGINT NOT NULL AUTO_INCREMENT,
  table_key VARCHAR(16) NOT NULL COMMENT 'models/releases/roster',
  record_id VARCHAR(64) NOT NULL,
  plot VARCHAR(64) NOT NULL DEFAULT '',
  sub_plot VARCHAR(64) NOT NULL DEFAULT '',
  fields_enc MEDIUMTEXT NOT NULL COMMENT '整行字段，加密（模型配置含 API KEY）',
  content_hash CHAR(64) NOT NULL,
  is_deleted TINYINT NOT NULL DEFAULT 0,
  synced_at DATETIME NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_cfgrow (table_key, record_id),
  KEY idx_cfgrow_site (table_key, plot, sub_plot)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='模型配置/版本发布/花名册的只读副本';

CREATE TABLE IF NOT EXISTS ai_inspection_sync_state (
  table_key VARCHAR(16) NOT NULL,
  revision BIGINT NOT NULL DEFAULT -1,
  row_count INT NOT NULL DEFAULT 0,
  last_ok_at DATETIME NULL,
  last_full_at DATETIME NULL,
  last_err VARCHAR(512) NOT NULL DEFAULT '',
  consecutive_err INT NOT NULL DEFAULT 0,
  alerted TINYINT NOT NULL DEFAULT 0,
  PRIMARY KEY (table_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='飞书同步状态';

CREATE TABLE IF NOT EXISTS ai_inspection_event (
  id BIGINT NOT NULL AUTO_INCREMENT,
  event_id CHAR(36) NOT NULL COMMENT '现场生成的 UUID',
  plot VARCHAR(64) NOT NULL,
  sub_plot VARCHAR(64) NOT NULL DEFAULT '',
  machine_id VARCHAR(64) NOT NULL DEFAULT '',
  point_record_id VARCHAR(64) NOT NULL DEFAULT '',
  point_key VARCHAR(64) NOT NULL DEFAULT '' COMMENT '点位自动编号，没有时是名称',
  point_name VARCHAR(255) NOT NULL DEFAULT '',
  unit_name VARCHAR(128) NOT NULL DEFAULT '' COMMENT '巡检单位，现场上报',
  rule_code VARCHAR(64) NOT NULL DEFAULT '',
  rule_name VARCHAR(128) NOT NULL DEFAULT '',
  scene VARCHAR(64) NOT NULL DEFAULT '',
  channel VARCHAR(16) NOT NULL DEFAULT 'feishu' COMMENT '建事件时地块的渠道',
  status VARCHAR(16) NOT NULL DEFAULT 'open' COMMENT 'open/closed',
  close_reason VARCHAR(64) NOT NULL DEFAULT '',
  is_misjudge TINYINT NOT NULL DEFAULT 0,
  alarm_count INT NOT NULL DEFAULT 1,
  last_seq INT NOT NULL DEFAULT 0 COMMENT '已处理的现场序号',
  ai_status VARCHAR(32) NOT NULL DEFAULT '',
  ai_reason TEXT NULL,
  boxes_json TEXT NULL,
  duration_ms INT NOT NULL DEFAULT 0,
  first_alarm_at DATETIME NOT NULL,
  last_alarm_at DATETIME NOT NULL,
  recovered_at DATETIME NULL,
  closed_at DATETIME NULL,
  fs_record_id VARCHAR(64) NOT NULL DEFAULT '',
  fs_app_token VARCHAR(64) NOT NULL DEFAULT '' COMMENT '记录建在哪张业务表，地块换表后老事件仍认原来那张',
  fs_table_id VARCHAR(64) NOT NULL DEFAULT '',
  fs_synced_seq INT NOT NULL DEFAULT 0,
  fs_synced_at DATETIME NULL,
  created_at DATETIME NOT NULL,
  updated_at DATETIME NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_event (event_id),
  KEY idx_event_site (plot, sub_plot, status),
  KEY idx_event_closed (status, closed_at),
  KEY idx_event_created (created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='事件库（权威）';

CREATE TABLE IF NOT EXISTS ai_inspection_event_image (
  id BIGINT NOT NULL AUTO_INCREMENT,
  event_id CHAR(36) NOT NULL,
  kind VARCHAR(16) NOT NULL COMMENT 'first/latest/recovery',
  state VARCHAR(16) NOT NULL DEFAULT 'ready' COMMENT 'ready/deleted',
  rel_path VARCHAR(255) NOT NULL DEFAULT '' COMMENT '相对图片根目录',
  taken_at DATETIME NULL COMMENT '拍摄时间，不是上传时间',
  width INT NOT NULL DEFAULT 0,
  height INT NOT NULL DEFAULT 0,
  boxes_json TEXT NULL COMMENT '0~1000 相对坐标',
  size_bytes BIGINT NOT NULL DEFAULT 0,
  sha256 CHAR(64) NOT NULL DEFAULT '' COMMENT '现场原始文件的哈希，用来去重',
  fs_file_token VARCHAR(64) NOT NULL DEFAULT '' COMMENT '已传到飞书业务表的附件',
  fs_image_key VARCHAR(64) NOT NULL DEFAULT '' COMMENT '已传到飞书的卡片图片',
  expire_at DATETIME NULL COMMENT '事件关闭后才有',
  deleted_at DATETIME NULL,
  created_at DATETIME NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_image (event_id, kind),
  KEY idx_image_expire (state, expire_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='事件图片元数据，文件在本机目录';

CREATE TABLE IF NOT EXISTS ai_inspection_order (
  id BIGINT NOT NULL AUTO_INCREMENT,
  event_id CHAR(36) NOT NULL,
  channel VARCHAR(16) NOT NULL DEFAULT 'tianwen',
  state VARCHAR(16) NOT NULL DEFAULT 'pending' COMMENT 'pending_config/pending/sending/created/failed/verifying/manual/cancelled',
  tw_owner_id VARCHAR(64) NOT NULL DEFAULT '',
  tw_order_id VARCHAR(64) NOT NULL DEFAULT '' COMMENT '天问工单号，按字符串存',
  tw_status VARCHAR(64) NOT NULL DEFAULT '' COMMENT '天问原始状态',
  tw_detail_url TEXT NULL,
  is_closed TINYINT NOT NULL DEFAULT 0,
  attempts INT NOT NULL DEFAULT 0,
  verify_count INT NOT NULL DEFAULT 0,
  last_error VARCHAR(512) NOT NULL DEFAULT '',
  due_at DATETIME NULL COMMENT '处理时限',
  overdue_notified TINYINT NOT NULL DEFAULT 0,
  sent_at DATETIME NULL,
  synced_at DATETIME NULL,
  closed_at DATETIME NULL,
  created_at DATETIME NOT NULL,
  updated_at DATETIME NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_order_event (event_id),
  KEY idx_order_state (state, is_closed),
  KEY idx_order_tw (tw_order_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='工单：一个事件最多一张';

CREATE TABLE IF NOT EXISTS ai_inspection_outbox (
  id BIGINT NOT NULL AUTO_INCREMENT,
  kind VARCHAR(32) NOT NULL,
  dedup_key VARCHAR(160) NOT NULL COMMENT '同一件事只排一次',
  event_id CHAR(36) NOT NULL DEFAULT '',
  payload_json TEXT NULL,
  state VARCHAR(16) NOT NULL DEFAULT 'pending' COMMENT 'pending/running/done/dead',
  attempts INT NOT NULL DEFAULT 0,
  next_run_at DATETIME NOT NULL,
  last_error VARCHAR(512) NOT NULL DEFAULT '',
  created_at DATETIME NOT NULL,
  done_at DATETIME NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_outbox (dedup_key),
  KEY idx_outbox_run (state, next_run_at),
  KEY idx_outbox_done (state, done_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='待执行的外部动作';

CREATE TABLE IF NOT EXISTS ai_inspection_call_log (
  id BIGINT NOT NULL AUTO_INCREMENT,
  target VARCHAR(16) NOT NULL COMMENT 'feishu/tianwen',
  action VARCHAR(96) NOT NULL,
  cost_ms INT NOT NULL DEFAULT 0,
  code VARCHAR(32) NOT NULL DEFAULT '',
  error VARCHAR(255) NOT NULL DEFAULT '' COMMENT '脱敏',
  created_at DATETIME NOT NULL,
  PRIMARY KEY (id),
  KEY idx_calllog_time (created_at),
  KEY idx_calllog_target (target, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='外部调用记录';

CREATE TABLE IF NOT EXISTS ai_inspection_kv (
  k VARCHAR(64) NOT NULL,
  v TEXT NULL,
  updated_at DATETIME NOT NULL,
  PRIMARY KEY (k)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='定时任务水位、告警去重等小状态';
