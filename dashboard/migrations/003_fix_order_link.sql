-- 修正一：工单↔记录关联缺少记录侧的 source_id
-- 工单表和巡检记录表是两个独立的 dash_source 行，id 不同。
-- 原来只存工单侧的 source_id，join 永远匹配不上，导致工单的位置/场景/
-- 责任人/升级层级全部为空。这里补一列并按 app_token 配对回填。

ALTER TABLE dash_order_record
  ADD COLUMN rec_source_id INT UNSIGNED NULL COMMENT '巡检记录所在数据源' AFTER source_id;

UPDATE dash_order_record orr
  JOIN dash_source so ON so.id = orr.source_id
  JOIN dash_source sr ON sr.app_token = so.app_token AND sr.table_kind = 'record'
   SET orr.rec_source_id = sr.id
 WHERE orr.rec_source_id IS NULL;

ALTER TABLE dash_order_record
  ADD KEY idx_rec (rec_source_id, insp_rec_id);

-- 修正二：filled_cnt 口径
-- 「审核人」实测全库 172 个场景一个都没填过，且不在升级链路上
-- （升级是 责任人→专业经理→地块主任→项目总→职能责任人）。
-- 把 filled_cnt 重新定义为这 5 个角色的填充数，满分 5。
ALTER TABLE dash_site_owner
  MODIFY COLUMN filled_cnt TINYINT NOT NULL DEFAULT 0
  COMMENT '升级链 5 个角色里填了几个：责任人/专业经理/地块主任/项目总/职能责任人';

UPDATE dash_site_owner SET filled_cnt =
    (owner      IS NOT NULL AND owner      <> '')
  + (manager    IS NOT NULL AND manager    <> '')
  + (director   IS NOT NULL AND director   <> '')
  + (proj_head  IS NOT NULL AND proj_head  <> '')
  + (func_head  IS NOT NULL AND func_head  <> '');
