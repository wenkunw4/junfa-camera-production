-- 中台视觉大模型二次审核记录（先支持影子模式：仅审核落库、不拦截派单）。
-- 写法保持一行一列，兼容离线 SQLite 测试转换器。

CREATE TABLE IF NOT EXISTS ai_inspection_audit (
  id BIGINT NOT NULL AUTO_INCREMENT,
  event_id CHAR(36) NOT NULL COMMENT '关联 ai_inspection_event.event_id',
  mode VARCHAR(16) NOT NULL DEFAULT 'shadow' COMMENT 'shadow/block',
  status VARCHAR(16) NOT NULL DEFAULT 'done' COMMENT 'done/retry/error/skipped',
  provider VARCHAR(16) NOT NULL DEFAULT 'ollama',
  model VARCHAR(64) NOT NULL DEFAULT '',
  verdict VARCHAR(16) NOT NULL DEFAULT '' COMMENT '确认/误判/存疑/解析失败',
  what_seen VARCHAR(255) NOT NULL DEFAULT '' COMMENT '审核模型识别到的画面对象',
  reason VARCHAR(512) NOT NULL DEFAULT '' COMMENT '审核判定理由',
  image_count INT NOT NULL DEFAULT 0 COMMENT '送审图片数（1全景+N局部放大）',
  prompt_tokens INT NOT NULL DEFAULT 0,
  eval_tokens INT NOT NULL DEFAULT 0,
  cost_ms INT NOT NULL DEFAULT 0,
  attempts INT NOT NULL DEFAULT 1,
  last_error VARCHAR(512) NOT NULL DEFAULT '',
  event_ai_reason TEXT NULL COMMENT '审核时快照的前序初筛结论',
  raw_response TEXT NULL COMMENT '模型原始输出（截断保留）',
  created_at DATETIME NOT NULL,
  updated_at DATETIME NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_audit_event (event_id),
  KEY idx_audit_created (created_at),
  KEY idx_audit_verdict (status, verdict, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='中台视觉大模型二次审核记录';
