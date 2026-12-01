ALTER TABLE ai_inspection_order ADD COLUMN handling_status TINYINT NOT NULL DEFAULT 0;
ALTER TABLE ai_inspection_order ADD COLUMN ai_misjudge_note TEXT NULL;
