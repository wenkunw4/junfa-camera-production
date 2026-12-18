-- 恢复事件二审：挂起「现场已恢复」群提醒，经视觉大模型对比整改前后画面确认已恢复后再推群。
-- 每条 ALTER TABLE 只加一列，兼容离线 SQLite 测试转换器。

ALTER TABLE ai_inspection_event
  ADD COLUMN recovery_audit_state VARCHAR(24) NOT NULL DEFAULT '' COMMENT '恢复二审状态：空/pending/passed/blocked/blocked_uncertain/fallback_passed/skipped_closed';
ALTER TABLE ai_inspection_event
  ADD INDEX idx_event_recovery_audit_state (recovery_audit_state, updated_at);

CREATE TABLE IF NOT EXISTS ai_inspection_recovery_audit (
  id BIGINT NOT NULL AUTO_INCREMENT,
  event_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '关联 ai_inspection_event.event_id',
  mode VARCHAR(16) NOT NULL DEFAULT 'block' COMMENT 'block',
  status VARCHAR(16) NOT NULL DEFAULT 'done' COMMENT 'done/error/skipped/timeout/circuit_open/fallback',
  provider VARCHAR(16) NOT NULL DEFAULT 'ollama',
  model VARCHAR(64) NOT NULL DEFAULT '',
  verdict VARCHAR(16) NOT NULL DEFAULT '' COMMENT '已恢复/未恢复/存疑/解析失败',
  what_seen VARCHAR(255) NOT NULL DEFAULT '' COMMENT '恢复图原位置实际观察情况',
  reason VARCHAR(512) NOT NULL DEFAULT '' COMMENT '恢复二审判定理由',
  image_count INT NOT NULL DEFAULT 0 COMMENT '送审对比图片数',
  prompt_tokens INT NOT NULL DEFAULT 0,
  eval_tokens INT NOT NULL DEFAULT 0,
  cost_ms INT NOT NULL DEFAULT 0,
  attempts INT NOT NULL DEFAULT 1,
  last_error VARCHAR(512) NOT NULL DEFAULT '',
  raw_response TEXT NULL COMMENT '模型原始输出（截断保留）',
  created_at DATETIME NOT NULL,
  updated_at DATETIME NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_rec_audit_event (event_id),
  KEY idx_rec_audit_created (created_at),
  KEY idx_rec_audit_verdict (status, verdict, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='恢复事件视觉大模型二次审核记录';
