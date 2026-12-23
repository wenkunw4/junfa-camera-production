-- Existing names are populated by inspection_tags.backfill after schema upgrade.
ALTER TABLE ai_inspection_rule
  ADD COLUMN tag VARCHAR(128) DEFAULT NULL COMMENT '巡检标签，按规则唯一，旧组合规则为空';
CREATE UNIQUE INDEX uk_inspection_rule_tag ON ai_inspection_rule(tag);
