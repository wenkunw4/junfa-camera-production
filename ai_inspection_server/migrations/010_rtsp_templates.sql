CREATE TABLE IF NOT EXISTS ai_inspection_rtsp_template (
  brand VARCHAR(128) NOT NULL,
  path_prefix VARCHAR(512) NOT NULL,
  stream_suffix VARCHAR(256) NOT NULL,
  PRIMARY KEY (brand)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='摄像头 RTSP 厂家模板：路径前缀和码流后缀';
