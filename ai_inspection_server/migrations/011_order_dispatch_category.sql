ALTER TABLE ai_inspection_order ADD COLUMN dispatch_category VARCHAR(16) NOT NULL DEFAULT '' COMMENT '派单请求实际使用的类别：秩序、保洁或绿化';
