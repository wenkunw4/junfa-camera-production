-- 飞书身份与授权
-- 设计要点：密码账号和飞书账号共用 dash_user，下游权限逻辑不区分来源。
-- 授权单元是 (地块, 场景)，NULL 当通配符，所以管理层一行就是全量。

ALTER TABLE dash_user
  ADD COLUMN open_id VARCHAR(64) NULL COMMENT '飞书 open_id，免登用户有值' AFTER username,
  ADD COLUMN source  VARCHAR(16) NOT NULL DEFAULT 'local'
             COMMENT 'local=密码账号 feishu=免登自动创建' AFTER role,
  ADD UNIQUE KEY uk_openid (open_id);

-- 密码账号的 pwd_hash 必填，免登账号没有密码
ALTER TABLE dash_user MODIFY COLUMN pwd_hash VARCHAR(255) NULL COMMENT 'pbkdf2_sha256，免登账号为空';

CREATE TABLE IF NOT EXISTS dash_grant (
  id          INT UNSIGNED NOT NULL AUTO_INCREMENT,
  user_id     INT UNSIGNED NOT NULL,
  site_id     INT UNSIGNED NULL COMMENT '地块，NULL=全部地块',
  scene       VARCHAR(32)  NULL COMMENT '场景，NULL=全部场景',
  origin      VARCHAR(8)   NOT NULL COMMENT 'owner=责任人配置推导 manual=人工授予',
  role_label  VARCHAR(32)  NULL COMMENT '地块责任人/专业经理/… 仅用于展示授权来源',
  created_at  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  UNIQUE KEY uk_grant (user_id, site_id, scene, origin),
  KEY idx_user (user_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='数据授权，owner 来源每次同步重建，manual 保留';

-- 责任人表补 open_id。免登拿到的是 open_id，只存姓名对不上。
ALTER TABLE dash_site_owner
  ADD COLUMN owner_ids     VARCHAR(512) NULL COMMENT '责任人 open_id，逗号分隔'   AFTER owner,
  ADD COLUMN reviewer_ids  VARCHAR(512) NULL COMMENT '审核人 open_id'            AFTER reviewer,
  ADD COLUMN manager_ids   VARCHAR(512) NULL COMMENT '专业经理 open_id'          AFTER manager,
  ADD COLUMN director_ids  VARCHAR(512) NULL COMMENT '地块主任 open_id'          AFTER director,
  ADD COLUMN proj_head_ids VARCHAR(512) NULL COMMENT '项目总 open_id'            AFTER proj_head,
  ADD COLUMN func_head_ids VARCHAR(512) NULL COMMENT '职能责任人 open_id'        AFTER func_head;

-- 已有的本地账号：all_sites=1 的给一条通配授权，其余按 dash_user_site 迁移
INSERT IGNORE INTO dash_grant (user_id, site_id, scene, origin, role_label)
  SELECT id, NULL, NULL, 'manual', '管理员' FROM dash_user WHERE all_sites = 1;

INSERT IGNORE INTO dash_grant (user_id, site_id, scene, origin, role_label)
  SELECT us.user_id, us.site_id, NULL, 'manual', '人工授权'
    FROM dash_user_site us
    JOIN dash_user u ON u.id = us.user_id AND u.all_sites = 0;
