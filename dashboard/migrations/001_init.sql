-- AI 巡检业务看板 · 初始表结构
-- 库 aivideo / utf8mb4 / MySQL 5.7
-- 可重复执行：全部 CREATE TABLE IF NOT EXISTS

-- ───────────────────────── 维度 ─────────────────────────

CREATE TABLE IF NOT EXISTS dash_site (
  id            INT UNSIGNED NOT NULL AUTO_INCREMENT,
  project       VARCHAR(64)  NOT NULL DEFAULT ''  COMMENT '项目名，从标准地块推导或人工维护',
  std_site      VARCHAR(64)  NOT NULL             COMMENT '标准地块',
  sub_site      VARCHAR(64)  NOT NULL DEFAULT ''  COMMENT '子地块，无子地块时与标准地块同名',
  onboard_date  DATE         NULL                 COMMENT '接入日期',
  is_active     TINYINT(1)   NOT NULL DEFAULT 1   COMMENT '是否在运行',
  point_count   INT          NOT NULL DEFAULT 0   COMMENT '点位数，由点位表统计回填',
  created_at    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  UNIQUE KEY uk_site (std_site, sub_site),
  KEY idx_project (project)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='地块维度';

CREATE TABLE IF NOT EXISTS dash_source (
  id              INT UNSIGNED NOT NULL AUTO_INCREMENT,
  app_token       VARCHAR(40)  NOT NULL            COMMENT '飞书 base token',
  table_id        VARCHAR(40)  NOT NULL            COMMENT '飞书 table id',
  table_kind      VARCHAR(16)  NOT NULL            COMMENT 'record=巡检记录 order=工单 owner=责任人',
  base_name       VARCHAR(128) NOT NULL DEFAULT '' COMMENT 'base 名称，便于排错',
  last_revision   BIGINT       NOT NULL DEFAULT -1 COMMENT '上次同步时的表 revision，-1 表示从未同步',
  watermark       DATETIME     NULL                COMMENT '增量水位线',
  last_sync_at    DATETIME     NULL                COMMENT '上次成功同步时间',
  last_error      VARCHAR(512) NULL                COMMENT '上次错误，成功时清空',
  consecutive_err INT          NOT NULL DEFAULT 0  COMMENT '连续失败次数',
  is_active       TINYINT(1)   NOT NULL DEFAULT 1,
  created_at      DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at      DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  UNIQUE KEY uk_source (app_token, table_id),
  KEY idx_kind (table_kind, is_active)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='飞书数据源，一张业务表一行';

-- 共享表：一个 app_token 可能服务多个子地块（如滇池ONE 5 个子地块共用一张表）
CREATE TABLE IF NOT EXISTS dash_source_site (
  source_id   INT UNSIGNED NOT NULL,
  site_id     INT UNSIGNED NOT NULL,
  is_primary  TINYINT(1)   NOT NULL DEFAULT 0 COMMENT '共享表时的主归属，用于无法按内容归属的兜底',
  PRIMARY KEY (source_id, site_id),
  KEY idx_site (site_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='数据源与地块的映射，支持共享表';

CREATE TABLE IF NOT EXISTS dash_point (
  id           INT UNSIGNED NOT NULL AUTO_INCREMENT,
  record_id    VARCHAR(40)  NOT NULL            COMMENT '点位表 record_id',
  point_code   VARCHAR(64)  NOT NULL DEFAULT '' COMMENT '点位自动编号',
  point_name   VARCHAR(128) NOT NULL DEFAULT '' COMMENT '摄像头名称',
  site_id      INT UNSIGNED NULL,
  std_site     VARCHAR(64)  NOT NULL DEFAULT '',
  sub_site     VARCHAR(64)  NOT NULL DEFAULT '',
  scene        VARCHAR(32)  NULL                COMMENT '场景分类',
  rule_codes   VARCHAR(255) NULL                COMMENT '规则编码，逗号分隔',
  is_active    TINYINT(1)   NOT NULL DEFAULT 1,
  synced_at    DATETIME     NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_point (record_id),
  KEY idx_site (site_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='巡检点位，不存 RTSP 地址与密码';

-- ───────────────────────── 事实 ─────────────────────────

CREATE TABLE IF NOT EXISTS dash_record (
  id              BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  source_id       INT UNSIGNED NOT NULL           COMMENT '数据源',
  record_id       VARCHAR(40)  NOT NULL           COMMENT '飞书 record_id',
  site_id         INT UNSIGNED NULL               COMMENT '地块，未匹配为 NULL',
  auto_no         VARCHAR(64)  NULL               COMMENT '记录编号',
  unit_name       VARCHAR(128) NULL               COMMENT '巡检单位',
  point_code      VARCHAR(64)  NULL               COMMENT '巡检点位',
  rule_code       VARCHAR(64)  NULL               COMMENT '巡检规则',
  location        VARCHAR(255) NULL               COMMENT '位置',
  scene           VARCHAR(32)  NULL               COMMENT '摄像头场景分类原始值',
  std_scene       VARCHAR(32)  NOT NULL DEFAULT 'unknown' COMMENT '归类后场景',
  ai_verdict      VARCHAR(255) NULL               COMMENT 'AI 判定结果原始值，可能是整段自由文本',
  std_ai_verdict  VARCHAR(16)  NOT NULL DEFAULT 'unknown' COMMENT 'violation/normal/uncertain/unknown',
  ai_conclusion   TEXT         NULL               COMMENT 'AI 识别结论原文',
  review_verdict  VARCHAR(64)  NULL               COMMENT '复核员判定结果原始值',
  std_review      VARCHAR(16)  NOT NULL DEFAULT 'none' COMMENT 'confirmed/false_positive/auto_cleared/escalated/resolved/none/unknown',
  raw_status      VARCHAR(64)  NULL               COMMENT '状态原始值',
  std_status      VARCHAR(16)  NOT NULL DEFAULT 'unknown' COMMENT 'first_alarm/repeat_alarm/auto_cleared/unknown',
  alarm_times     INT          NULL               COMMENT '持续报警次数',
  escalation_lv   TINYINT      NOT NULL DEFAULT 0 COMMENT '升级层级 0-5，由 alarm_times 推导',
  is_misjudge     VARCHAR(16)  NULL               COMMENT '是否属于AI误判原始值',
  misjudge_note   TEXT         NULL               COMMENT 'AI误判说明',
  photo_tokens    TEXT         NULL               COMMENT '截图 file_token JSON 数组，不落图片',
  src_created_at  DATETIME     NULL               COMMENT '源创建时间',
  src_updated_at  DATETIME     NULL               COMMENT '源完成状态更新时间，只在复核结果变化时刷新',
  synced_at       DATETIME     NOT NULL           COMMENT '本次同步时间',
  content_hash    CHAR(32)     NULL               COMMENT '内容哈希，跳过无变化写入',
  is_deleted      TINYINT(1)   NOT NULL DEFAULT 0 COMMENT '软删除，仅对账确认后置位',
  PRIMARY KEY (id),
  UNIQUE KEY uk_src_rec (source_id, record_id),
  KEY idx_site_created (site_id, src_created_at),
  KEY idx_scene_created (std_scene, src_created_at),
  KEY idx_updated (src_updated_at),
  KEY idx_created (src_created_at),
  KEY idx_status (std_status, src_created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='巡检记录明细，只存实体字段';

CREATE TABLE IF NOT EXISTS dash_order (
  id              BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  source_id       INT UNSIGNED NOT NULL,
  record_id       VARCHAR(40)  NOT NULL           COMMENT '工单自身的飞书 record_id',
  site_id         INT UNSIGNED NULL,
  order_no        VARCHAR(64)  NULL               COMMENT '工单编号',
  raw_status      VARCHAR(64)  NULL               COMMENT '工单状态原始值',
  std_status      VARCHAR(16)  NOT NULL DEFAULT 'unknown' COMMENT 'open/reviewing/done/rejected/unknown',
  reason          VARCHAR(128) NULL               COMMENT '问题原因',
  reason_detail   TEXT         NULL               COMMENT '原因详情',
  is_misjudge     VARCHAR(16)  NULL               COMMENT '是否属于AI误判',
  misjudge_note   TEXT         NULL               COMMENT 'AI误判说明',
  src_created_at  DATETIME     NULL,
  src_updated_at  DATETIME     NULL               COMMENT '源更新时间，覆盖工单自身全部实体字段',
  src_finished_at DATETIME     NULL               COMMENT '状态首次变为 done 的时间，由状态历史推导',
  synced_at       DATETIME     NOT NULL,
  content_hash    CHAR(32)     NULL,
  is_deleted      TINYINT(1)   NOT NULL DEFAULT 0,
  PRIMARY KEY (id),
  UNIQUE KEY uk_src_ord (source_id, record_id),
  KEY idx_site_created (site_id, src_created_at),
  KEY idx_status (std_status, src_created_at),
  KEY idx_updated (src_updated_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='工单，只存实体字段，派生值由 SQL 关联重算';

-- 工单↔巡检记录 多对多，派生字段全部从这里关联重算
CREATE TABLE IF NOT EXISTS dash_order_record (
  source_id     INT UNSIGNED NOT NULL,
  order_rec_id  VARCHAR(40)  NOT NULL COMMENT '工单的 record_id',
  insp_rec_id   VARCHAR(40)  NOT NULL COMMENT '巡检记录的 record_id',
  PRIMARY KEY (source_id, order_rec_id, insp_rec_id),
  KEY idx_insp (source_id, insp_rec_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='工单与巡检记录的关联，防止放大计数';

CREATE TABLE IF NOT EXISTS dash_site_owner (
  id          INT UNSIGNED NOT NULL AUTO_INCREMENT,
  source_id   INT UNSIGNED NOT NULL,
  site_id     INT UNSIGNED NULL,
  scene       VARCHAR(32)  NOT NULL            COMMENT '场景分类',
  owner       VARCHAR(255) NULL                COMMENT '责任人',
  reviewer    VARCHAR(255) NULL                COMMENT '审核人',
  manager     VARCHAR(255) NULL                COMMENT '专业经理',
  director    VARCHAR(255) NULL                COMMENT '地块主任',
  proj_head   VARCHAR(255) NULL                COMMENT '项目总',
  func_head   VARCHAR(255) NULL                COMMENT '职能责任人',
  chat_json   TEXT         NULL                COMMENT '推送群组 JSON',
  filled_cnt  TINYINT      NOT NULL DEFAULT 0  COMMENT '6 个角色里填了几个',
  synced_at   DATETIME     NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_owner (source_id, scene),
  KEY idx_site (site_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='责任人配置，缺口可查';

CREATE TABLE IF NOT EXISTS dash_status_history (
  id           BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  entity       VARCHAR(8)   NOT NULL COMMENT 'record 或 order',
  source_id    INT UNSIGNED NOT NULL,
  record_id    VARCHAR(40)  NOT NULL,
  from_status  VARCHAR(16)  NULL,
  to_status    VARCHAR(16)  NOT NULL,
  src_time     DATETIME     NULL     COMMENT '源更新时间',
  found_at     DATETIME     NOT NULL COMMENT '同步发现时间，与源时间区分',
  PRIMARY KEY (id),
  KEY idx_ent (entity, source_id, record_id),
  KEY idx_found (found_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='状态变更历史';

-- ───────────────────────── 配置与运维 ─────────────────────────

CREATE TABLE IF NOT EXISTS dash_status_map (
  id          INT UNSIGNED NOT NULL AUTO_INCREMENT,
  field       VARCHAR(32)  NOT NULL COMMENT '源字段名',
  match_type  VARCHAR(8)   NOT NULL COMMENT 'exact 精确 / contains 关键词',
  pattern     VARCHAR(128) NOT NULL COMMENT '匹配值',
  std_value   VARCHAR(32)  NOT NULL COMMENT '标准值',
  priority    INT          NOT NULL DEFAULT 100 COMMENT '越小越先匹配，exact 应排在 contains 前',
  note        VARCHAR(255) NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_map (field, match_type, pattern),
  KEY idx_field (field, priority)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='状态归类配置，不硬编码在代码里';

CREATE TABLE IF NOT EXISTS dash_unknown_value (
  id         INT UNSIGNED NOT NULL AUTO_INCREMENT,
  field      VARCHAR(32)  NOT NULL,
  raw_value  VARCHAR(512) NOT NULL,
  hit_count  INT          NOT NULL DEFAULT 1,
  first_seen DATETIME     NOT NULL,
  last_seen  DATETIME     NOT NULL,
  resolved   TINYINT(1)   NOT NULL DEFAULT 0 COMMENT '人工处理后置 1',
  PRIMARY KEY (id),
  UNIQUE KEY uk_unknown (field, raw_value(200))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='未知枚举值告警，替代静默归类';

CREATE TABLE IF NOT EXISTS dash_sync_job (
  id           BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  job_type     VARCHAR(16)  NOT NULL COMMENT 'full/incr/reconcile',
  started_at   DATETIME     NOT NULL,
  finished_at  DATETIME     NULL,
  status       VARCHAR(16)  NOT NULL DEFAULT 'running' COMMENT 'running/success/partial/failed',
  src_total    INT          NOT NULL DEFAULT 0 COMMENT '涉及数据源数',
  src_skipped  INT          NOT NULL DEFAULT 0 COMMENT 'revision 未变被跳过',
  src_ok       INT          NOT NULL DEFAULT 0,
  src_failed   INT          NOT NULL DEFAULT 0,
  rows_upsert  INT          NOT NULL DEFAULT 0,
  api_calls    INT          NOT NULL DEFAULT 0,
  detail       MEDIUMTEXT   NULL COMMENT '逐源结果 JSON',
  error        TEXT         NULL,
  PRIMARY KEY (id),
  KEY idx_started (started_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='同步作业记录';

CREATE TABLE IF NOT EXISTS dash_user (
  id          INT UNSIGNED NOT NULL AUTO_INCREMENT,
  username    VARCHAR(64)  NOT NULL,
  display_name VARCHAR(64) NOT NULL DEFAULT '',
  pwd_hash    VARCHAR(255) NOT NULL COMMENT 'pbkdf2_sha256',
  role        VARCHAR(16)  NOT NULL DEFAULT 'viewer' COMMENT 'admin/viewer',
  all_sites   TINYINT(1)   NOT NULL DEFAULT 0 COMMENT '1=可见全部地块，免维护映射',
  is_active   TINYINT(1)   NOT NULL DEFAULT 1,
  last_login  DATETIME     NULL,
  created_at  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  UNIQUE KEY uk_user (username)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='看板用户';

CREATE TABLE IF NOT EXISTS dash_user_site (
  user_id  INT UNSIGNED NOT NULL,
  site_id  INT UNSIGNED NOT NULL,
  PRIMARY KEY (user_id, site_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='用户可见地块';
