CREATE TABLE IF NOT EXISTS ai_inspection_plot_project (
  plot VARCHAR(64) NOT NULL COMMENT '标准地块名称，同一标准地块的全部子地块共用此映射',
  project VARCHAR(128) NOT NULL COMMENT '所属项目名称',
  PRIMARY KEY (plot),
  KEY idx_project (project)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='标准地块与所属项目的统一映射，供各业务模块联动筛选';
