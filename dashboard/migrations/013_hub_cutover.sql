-- 已切到巡检中台的地块。这些地块的新事件和天问工单由看板读 ai_inspection_*，
-- 不再从飞书业务表同步巡检记录（天问渠道的工单表也不再同步）。
-- 切之前的历史记录留在 dash_record / dash_order。

CREATE TABLE IF NOT EXISTS dash_hub_cutover (
  id          INT UNSIGNED NOT NULL AUTO_INCREMENT,
  plot        VARCHAR(64)  NOT NULL,
  sub_plot    VARCHAR(64)  NOT NULL DEFAULT '',
  site_id     INT UNSIGNED NULL,
  channel     VARCHAR(16)  NOT NULL DEFAULT 'feishu' COMMENT 'feishu 时工单仍同步飞书；tianwen 时工单改读中台',
  cutover_at  DATETIME     NOT NULL,
  created_at  DATETIME     NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_hub_site (plot, sub_plot)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='已切换中台的地块';
