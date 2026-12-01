CREATE TABLE IF NOT EXISTS camera_management_department_role (
  department_id VARCHAR(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '飞书开放部门 ID',
  role VARCHAR(16) NOT NULL COMMENT 'admin=管理部门，overview=职能部门只读总览',
  department_name VARCHAR(128) NOT NULL COMMENT '部门显示名称，按 ID 授权',
  PRIMARY KEY (department_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='摄像头管理后台：飞书部门角色授权';
