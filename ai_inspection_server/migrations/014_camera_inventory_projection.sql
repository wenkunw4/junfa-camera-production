ALTER TABLE ai_inspection_point
  ADD COLUMN inventory_enc MEDIUMTEXT NULL COMMENT '管理后台点位摘要：原密文SHA256及加密摘要，不含连接凭据';
