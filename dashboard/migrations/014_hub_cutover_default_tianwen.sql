-- 新增切入中台的地块默认渠道与中台一致（默认 tianwen；存量行不改）。
ALTER TABLE dash_hub_cutover
  MODIFY COLUMN channel VARCHAR(16) NOT NULL DEFAULT 'tianwen' COMMENT 'feishu 时工单仍同步飞书；tianwen 时工单改读中台';
