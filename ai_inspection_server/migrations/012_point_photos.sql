CREATE TABLE IF NOT EXISTS ai_inspection_point_photo (
  id BIGINT NOT NULL AUTO_INCREMENT,
  point_record_id VARCHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  photo_id CHAR(32) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
  feishu_token VARCHAR(128) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT '',
  sort_order INT NOT NULL DEFAULT 0,
  content MEDIUMBLOB NOT NULL,
  PRIMARY KEY (id),
  UNIQUE KEY uk_point_photo (photo_id),
  KEY idx_point_photos (point_record_id, sort_order)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='摄像头点位照片，按点位记录关联，存储飞书导入和后台上传的图片';

ALTER TABLE ai_inspection_point
  ADD COLUMN photos_managed TINYINT NOT NULL DEFAULT 0 COMMENT '点位照片已由管理后台维护';
