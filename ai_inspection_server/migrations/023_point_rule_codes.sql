-- NULL inherits the Feishu/legacy rule. [] explicitly disables scheduled inspection.
ALTER TABLE ai_inspection_point
  ADD COLUMN rule_codes_json TEXT NULL COMMENT '中台维护的巡检规则编码数组';
