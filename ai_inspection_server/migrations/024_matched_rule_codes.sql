-- One event, one dispatch, multiple matched rules.
ALTER TABLE ai_inspection_event
  ADD COLUMN matched_rule_codes_json TEXT NULL COMMENT '命中巡检规则编码，存量事件按原规则统计';
