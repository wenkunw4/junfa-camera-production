-- 状态归类种子数据
-- exact 优先于 contains（priority 小的先匹配）
-- 依据：飞书源表字段字典.md 实测选项

INSERT IGNORE INTO dash_status_map (field, match_type, pattern, std_value, priority, note) VALUES
-- 状态：只认三个已知值，其余落 unknown 并告警（实测混入过时间戳）
('status',      'exact',    '首次报警',        'first_alarm',   10, NULL),
('status',      'exact',    '多次报警',        'repeat_alarm',  10, NULL),
('status',      'exact',    'AI判断正常',      'auto_cleared',  10, NULL),

-- AI 判定结果：单选被 AI 自由文本写脏，必须关键词归类
('ai_verdict',  'exact',    '违规',            'violation',     10, NULL),
('ai_verdict',  'exact',    '正常',            'normal',        10, NULL),
('ai_verdict',  'contains', '无法判断',        'uncertain',     50, '含"（需提供图片）"等变体'),
('ai_verdict',  'contains', '无相关',          'uncertain',     50, '无相关图像，无法判定'),
('ai_verdict',  'contains', '违规',            'violation',     60, '兜底，自由文本里含违规'),
('ai_verdict',  'contains', '正常',            'normal',        61, '兜底，排在违规之后'),

-- 复核员判定结果
('review',      'exact',    '违规',            'confirmed',     10, NULL),
('review',      'exact',    '正常',            'false_positive',10, NULL),
('review',      'exact',    'AI判断恢复正常',  'auto_cleared',  10, NULL),
('review',      'exact',    '工单',            'escalated',     10, '已派单，工单由自动化生成'),
('review',      'exact',    '已处理',          'resolved',      10, '语义待业务确认'),

-- 工单状态：选项干净，四个全覆盖（实测目前只出现过待整改）
('order_status','exact',    '待整改',          'open',          10, NULL),
('order_status','exact',    '待复核',          'reviewing',     10, NULL),
('order_status','exact',    '已完成',          'done',          10, NULL),
('order_status','exact',    'AI误判',          'rejected',      10, NULL),

-- 场景分类：同名直通
('scene',       'exact',    '环境类',          '环境类',        10, NULL),
('scene',       'exact',    '秩序类',          '秩序类',        10, NULL),
('scene',       'exact',    '监控室类',        '监控室类',      10, NULL),
('scene',       'exact',    '门岗类',          '门岗类',        10, NULL);
