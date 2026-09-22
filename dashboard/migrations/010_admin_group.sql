-- 管理员群成员独立于人工角色保存，退群后撤销群授权，不覆盖人工管理员。
CREATE TABLE IF NOT EXISTS dash_admin_group_member (
  chat_id     VARCHAR(64) NOT NULL,
  open_id     VARCHAR(64) NOT NULL,
  name        VARCHAR(64) NOT NULL DEFAULT '',
  synced_at   DATETIME NOT NULL,
  PRIMARY KEY (chat_id, open_id),
  KEY idx_open_id (open_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='管理员群成员完整快照，首次登录即可授权';
