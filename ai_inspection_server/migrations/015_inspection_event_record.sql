CREATE TABLE IF NOT EXISTS ai_inspection_event_record (
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  event_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '关联中台巡检事件',
  seq BIGINT NOT NULL COMMENT '客户端事件上报序号，用于去重',
  action VARCHAR(16) NOT NULL COMMENT '首次报警、持续报警或恢复，对应 create/bump/close',
  machine_id VARCHAR(128) NOT NULL COMMENT '本次上报的终端',
  observed_at DATETIME(3) NOT NULL COMMENT '客户端巡检时间',
  received_at DATETIME(3) NOT NULL COMMENT '中台接收时间',
  ai_reason TEXT NOT NULL COMMENT '本次上报的 AI 分析说明',
  PRIMARY KEY (id),
  UNIQUE KEY uk_event_record_seq (event_id, seq)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='巡检记录明细，每个已接收的事件序号保存一条，上报重试自动去重；地块、点位及工单通过事件关联';
