CREATE TABLE IF NOT EXISTS camera_management_department (
  department_id VARCHAR(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
  plot VARCHAR(64) NOT NULL,
  PRIMARY KEY (department_id, plot)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='摄像头点位维护：飞书部门与标准地块的授权关系';

CREATE TABLE IF NOT EXISTS camera_management_point_audit (
  id BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
  actor VARCHAR(128) NOT NULL,
  action VARCHAR(16) NOT NULL,
  record_id VARCHAR(64) NOT NULL,
  plot VARCHAR(64) NOT NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='摄像头点位维护：新增编辑删除的操作审计';
