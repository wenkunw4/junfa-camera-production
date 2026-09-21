-- 白名单：不在责任人配置里、但需要看数据的人
-- 集团品质/环境/秩序线条负责人、项目组成员、管理员。
-- 与 dash_grant 的关系：这张表是「意图」，同步时展开成 origin='manual' 的授权。
-- 分开存是因为：人可能还没登录过看板，dash_grant 需要 user_id，这时还没有。

CREATE TABLE IF NOT EXISTS dash_whitelist (
  id          INT UNSIGNED NOT NULL AUTO_INCREMENT,
  open_id     VARCHAR(64)  NOT NULL COMMENT '飞书 open_id',
  name        VARCHAR(64)  NOT NULL DEFAULT '' COMMENT '姓名，仅用于人看',
  site_id     INT UNSIGNED NULL COMMENT '地块，NULL=全部',
  scene       VARCHAR(32)  NULL COMMENT '场景，NULL=全部',
  role_label  VARCHAR(32)  NOT NULL DEFAULT '白名单' COMMENT '授权理由，展示用',
  note        VARCHAR(255) NULL,
  is_active   TINYINT(1)   NOT NULL DEFAULT 1,
  created_at  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  UNIQUE KEY uk_wl (open_id, site_id, scene),
  KEY idx_open (open_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='白名单授权，不在责任人配置里的人';
