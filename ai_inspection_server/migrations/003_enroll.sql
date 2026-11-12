-- 现场机器远程接入中台用的一次性接入码。
-- 运维在中台生成接入码，填进飞书版本发布表该地块那一行的「中台接入码」；
-- 现场程序（3.0.1 起）读到后来换机器令牌，自己打开中台模式。
-- 库里只存接入码的 SHA-256。

CREATE TABLE IF NOT EXISTS ai_inspection_enroll (
  id BIGINT NOT NULL AUTO_INCREMENT,
  code_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '接入码 SHA-256',
  machine_id VARCHAR(64) NOT NULL,
  plot VARCHAR(64) NOT NULL,
  sub_plot VARCHAR(64) NOT NULL DEFAULT '',
  expire_at DATETIME NOT NULL,
  claimed_at DATETIME NULL COMMENT '正在换令牌（导入跟踪中的记录）的开始时间，防止并发重复导入',
  used_at DATETIME NULL COMMENT '换出令牌的时间',
  used_version VARCHAR(32) NOT NULL DEFAULT '' COMMENT '现场程序版本',
  import_json TEXT NULL COMMENT '换令牌时导入飞书跟踪中记录的统计',
  created_at DATETIME NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_enroll_code (code_hash),
  KEY idx_enroll_site (plot, sub_plot)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='现场机器接入码';
