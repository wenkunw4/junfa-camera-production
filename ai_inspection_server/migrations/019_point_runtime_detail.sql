ALTER TABLE ai_inspection_point_runtime ADD COLUMN error_detail VARCHAR(512) NOT NULL DEFAULT '';
ALTER TABLE ai_inspection_point_runtime ADD COLUMN checked_at_ms BIGINT NOT NULL DEFAULT 0;
