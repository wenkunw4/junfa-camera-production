-- 巡检业务表数值公式：报警时长，单位分钟。保留源值，展示时修正。
ALTER TABLE dash_record ADD COLUMN source_alarm_minutes DOUBLE NULL COMMENT '源报警时长（分钟）';
