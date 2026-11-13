-- 巡检停滞检查：现场 3.0.3 起心跳由后台线程发，进程活着就有心跳，卡死的机器不会再「离线」。
-- 心跳里带 started_at / last_tick_at（现场时钟）；中台只记这组值最近一次变化时的中台时间，不直接比较时钟。
ALTER TABLE ai_inspection_machine
  ADD COLUMN tick_sig VARCHAR(40) NOT NULL DEFAULT '' COMMENT '最近一次心跳的 started_at:last_tick_at，空=现场版本不报' AFTER stats_json;
ALTER TABLE ai_inspection_machine
  ADD COLUMN tick_changed_at DATETIME NULL COMMENT 'tick_sig 最近一次变化的中台时间' AFTER tick_sig;
ALTER TABLE ai_inspection_machine
  ADD COLUMN stall_alerted TINYINT NOT NULL DEFAULT 0 COMMENT '这一次停滞已经告警过' AFTER tick_changed_at;
