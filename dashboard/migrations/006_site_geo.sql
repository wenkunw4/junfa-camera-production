-- 地块坐标。飞书里没有任何地理信息（「摄像头位置」是「停车场」这种楼内描述，
-- 「项目|城市公司」是组织口径），所以坐标只能另存。
-- 免费地理编码实测不可用：10 个楼盘名只有 1 个对，其余匹配到动车段、
-- 翠湖公园、甚至大理祥云县。错坐标比没坐标更糟，所以不自动填。

ALTER TABLE dash_site
  ADD COLUMN lng DECIMAL(10,6) NULL COMMENT '经度，WGS84' AFTER point_count,
  ADD COLUMN lat DECIMAL(10,6) NULL COMMENT '纬度，WGS84' AFTER lng,
  ADD COLUMN district VARCHAR(32) NULL COMMENT '所属区县，用于区县级着色' AFTER lat,
  ADD COLUMN geo_source VARCHAR(16) NULL COMMENT 'manual=人工标 amap=高德编码' AFTER district;
