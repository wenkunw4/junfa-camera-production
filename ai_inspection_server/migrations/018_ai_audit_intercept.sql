-- 中台视觉大模型二次审核升级：支持全量拦截模式、邻近框冷却去重与人工捞回审计。
-- 每条 ALTER TABLE 只加一列，兼容离线 SQLite 测试转换器。

ALTER TABLE ai_inspection_event
  ADD COLUMN audit_state VARCHAR(24) NOT NULL DEFAULT '' COMMENT '二审状态：空/pending/passed/passed_uncertain/blocked/fallback_passed/rescued/skipped_closed';
ALTER TABLE ai_inspection_event
  ADD INDEX idx_event_audit_state (audit_state, created_at);

ALTER TABLE ai_inspection_audit
  ADD COLUMN rule_code VARCHAR(64) NOT NULL DEFAULT '' COMMENT '命中的巡检规则编码';
ALTER TABLE ai_inspection_audit
  ADD COLUMN boxes_json TEXT NULL COMMENT '审核时快照的归一化框坐标（用于同位置误判冷却去重）';
ALTER TABLE ai_inspection_audit
  ADD COLUMN manual_override VARCHAR(24) NOT NULL DEFAULT '' COMMENT '人工复核覆盖：空/rescued/confirmed_misjudge';
ALTER TABLE ai_inspection_audit
  ADD COLUMN override_by VARCHAR(64) NOT NULL DEFAULT '' COMMENT '人工操作人';
ALTER TABLE ai_inspection_audit
  ADD COLUMN override_at DATETIME NULL COMMENT '人工操作时间';
ALTER TABLE ai_inspection_audit
  ADD COLUMN override_note VARCHAR(255) NOT NULL DEFAULT '' COMMENT '人工操作说明';
