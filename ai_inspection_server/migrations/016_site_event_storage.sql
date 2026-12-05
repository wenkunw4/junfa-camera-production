ALTER TABLE ai_inspection_site
  ADD COLUMN hub_records_only TINYINT NOT NULL DEFAULT 0 COMMENT '按标准地块和子地块切换巡检记录，仅存中台时停止飞书业务表读写';
