-- 上线标记。看板只展示版本发布表里有上报记录的地块——
-- 建了业务表不等于上线，机器没装、没联网就不该出现在热力图上，
-- 否则会显示成一个没有任何数据的空地块，看的人以为是系统漏数。

ALTER TABLE dash_site
  ADD COLUMN cur_version  VARCHAR(32) NULL COMMENT '机器上报的当前版本' AFTER geo_source,
  ADD COLUMN reported_at  DATETIME    NULL COMMENT '最后上报时间，判定在线用' AFTER cur_version,
  ADD KEY idx_reported (reported_at);
