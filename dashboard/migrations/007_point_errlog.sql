-- 点位报错日志。实测「最后检测时间」和「报错日志」几乎完全重合
-- （594 有报错 / 1 无报错），说明这两个字段只在失败时写，写的是
-- 「最后一次失败」而不是「最后一次成功巡检」。
-- 所以它只能当故障信号用，不能当健康信号。
ALTER TABLE dash_point
  ADD COLUMN err_log   VARCHAR(512) NULL COMMENT '报错日志原文，只在失败时由巡检程序写' AFTER rule_codes,
  ADD COLUMN err_at    DATETIME     NULL COMMENT '最后检测时间，实为最后一次失败时间' AFTER err_log;
