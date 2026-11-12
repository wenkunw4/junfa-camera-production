-- 天问新工单接口：按 AI 给的类别（保洁/绿化/秩序）选天问分类
ALTER TABLE ai_inspection_event
  ADD COLUMN category VARCHAR(16) NOT NULL DEFAULT '' COMMENT '现场 AI 给的类别：保洁/绿化/秩序，空=没给' AFTER ai_reason;
