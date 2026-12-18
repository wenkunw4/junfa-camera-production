-- 新增地块默认接入天问派单渠道（存量地块不改，保留各自当前配置）。
ALTER TABLE ai_inspection_site
  MODIFY COLUMN channel VARCHAR(16) NOT NULL DEFAULT 'tianwen' COMMENT '派单渠道 feishu/tianwen/none';
