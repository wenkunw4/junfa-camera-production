-- 仅保存反馈是否存在；NULL 表示尚未同步或无法识别，不当作未反馈。
ALTER TABLE dash_order
  ADD COLUMN has_order_feedback TINYINT(1) NULL COMMENT '工单反馈查找引用非空',
  ADD COLUMN has_ai_feedback TINYINT(1) NULL COMMENT 'AI误判反馈进度为已反馈';
