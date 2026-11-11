-- 飞书的 record_id、表 ID、文件 token 区分大小写，而库的默认排序规则 utf8mb4_general_ci 不区分。
-- 2026-11-10 实测：点位表里有两条记录的 record_id 只差大小写，撞了唯一键。
-- 这些列改成 ascii_bin：按字节比较，唯一键和等值查询都区分大小写。

ALTER TABLE ai_inspection_point
  MODIFY record_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '飞书点位表 record_id';

ALTER TABLE ai_inspection_rule
  MODIFY record_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL;

ALTER TABLE ai_inspection_config_row
  MODIFY record_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL;

ALTER TABLE ai_inspection_site
  MODIFY biz_app_token VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT '' COMMENT '飞书业务表 token，来自模型配置表',
  MODIFY biz_table_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT '';

ALTER TABLE ai_inspection_machine
  MODIFY token_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '令牌 SHA-256，原文只在生成时出现一次',
  MODIFY upgrade_record_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT '';

ALTER TABLE ai_inspection_event
  MODIFY event_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '现场生成的 UUID，统一小写',
  MODIFY point_record_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT '',
  MODIFY fs_record_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT '',
  MODIFY fs_app_token VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT '' COMMENT '记录建在哪张业务表，地块换表后老事件仍认原来那张',
  MODIFY fs_table_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT '';

ALTER TABLE ai_inspection_event_image
  MODIFY event_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  MODIFY fs_file_token VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT '' COMMENT '已传到飞书业务表的附件',
  MODIFY fs_image_key VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT '' COMMENT '已传到飞书的卡片图片';

ALTER TABLE ai_inspection_order
  MODIFY event_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL;

ALTER TABLE ai_inspection_outbox
  MODIFY event_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT '';
