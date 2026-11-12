"""飞书多维表 field_id 与业务常量（独立文件以便 feishu_api.py 控制行数）

WHY: 字段 ID 是 reference §2 的硬编码，单独文件方便维护。

注意：v1 时期使用字段 ID 作为 fields dict 的 key，但飞书 list/get API
实际返回的是「中文字段名」作为 key。本文件常量已改为中文字段名。

字段名参考：
  点位表 (tblwHKS6ZNVRgtpo, v2.7 新表): 摄像头名称/标准地块/子地块/link/
                              巡检规则/检测点位/检测集/框选模式/频率/截取/
                              关键帧/录制类型/开始时间/工作时长/状态/
                              报错日志/最后检测时间/摄像头厂家/摄像头ip/...
  规则表 (tblu5NVTkmgm8mE7): 规则编码/Prompts/场景/标注/记录方式/状态/复核人员
  记录表 (tblBFdbifKvjHkbd): 巡检单位/巡检点位/巡检规则/Prompts/复核人员/
                              照片/AI 识别结论/AI 判定结果/复核员判定结果/
                              创建人/创建时间/巡检照片更新时间/状态/报警时长
  模型配置 (tblsq0qKGr9gh2Iu): 标准地块/子地块/状态/厂商/接口地址/模型版本/
                              API KEY/超时秒数/每分钟配额/并发上限/备注
  版本发布 (v2.7 新建): 标准地块/子地块/是否升级/目标版本/安装包URL/SHA256/
                              生效时间/升级结果/报错日志/备注

v2.7 变更（点位表换表 tblAy24TaPvMEoNQ → tblwHKS6ZNVRgtpo）：
  - 「巡检单位」link 字段消失，改为「标准地块」+「子地块」两个单选
  - 「巡检点位」改名「摄像头名称」
  - 「巡检规则」由 link(18) 改为查找引用(19)，产出的是**规则编码文本**而非 record_id
  - 「link」由文本改为公式(20)，由摄像头厂家/ip/通道/账号/密码/码流算出 RTSP URL
  - 新增「报错日志」「最后检测时间」，点位被判无效时写入
单位表 (tblzcmn03kwGznpY) 自 v2.7 起不再参与任何查询。
"""
from __future__ import annotations

from dataclasses import dataclass


# ─── Field Name（飞书 list/get 接口的 fields dict 实际用 key）──


@dataclass(frozen=True)
class FieldNames:
    """5 张表的中文字段名（与飞书 API 返回一致）"""

    # 巡检单位
    F_UNITS_NAME = "单位名称"
    F_UNITS_CODE = "编码"
    F_UNITS_OWNER = "负责人"
    F_UNITS_STATUS = "状态"

    # 巡检点位（v2.7 新表 tblwHKS6ZNVRgtpo）
    F_POINTS_AUTO = "自动编号"
    F_POINTS_CODE = "编码"
    # v2.7: 原「巡检点位」改名「摄像头名称」。保留符号名不动，
    # 免得 8 处调用点和记录表「位置」的写入路径跟着churn。
    F_POINTS_NAME = "摄像头名称"
    # v2.7: 取代原「巡检单位」link + 「标准地块名称」lookup 两个字段
    F_POINTS_PLOT = "标准地块"
    F_POINTS_SUBPLOT = "子地块"
    # v2.7: 公式字段，直接产出完整 RTSP URL（原为纯文本）
    F_POINTS_LINK = "link"
    F_POINTS_RULE = "巡检规则"
    F_POINTS_FREQ = "频率"
    F_POINTS_CAPTURE = "截取"
    F_POINTS_KEYFRAME = "关键帧"
    F_POINTS_DETECT = "检测点位"  # v2.3 任务 2 的坐标字段（之前 v2.3 错读 F_POINTS_DETECT 实际是"检测集"）
    F_POINTS_DETECT_TYPE = "检测集"  # 多选：人/车/卡车/垃圾
    F_POINTS_BOX_MODE = "框选模式"
    F_POINTS_RECORD_TYPE = "录制类型"
    F_POINTS_WORK_START = "开始时间"
    F_POINTS_WORK_DUR = "工作时长"
    F_POINTS_STATUS = "状态"
    # v2.7 新增：点位判定为无效时写入，让运维在飞书上直接看到坏在哪
    F_POINTS_ERR_LOG = "报错日志"
    F_POINTS_LAST_CHECK = "最后检测时间"
    #: v2.8 摄像头场景分类（单选：环境类/秩序类/监控室类/门岗类）。
    #: 原名「摄像头位置分类」、选项是 公区/停车场，v2.8 前后被改名并换了选项集，
    #: field_id 没变（fldcdCT4m0）—— 光看 id 看不出来，只能按字段名取。
    #: 这个值原样回填业务记录表的同名字段。
    F_POINTS_SCENE_CLASS = "摄像头场景分类"
    #: ⚠️ 「巡检场景选择」是查找引用，回的是**选项 ID**（["optkNZ4KrE"]）而不是
    #: 文字，直接往记录里写会写进一串 optXXXX。要人读的场景一律用
    #: F_POINTS_SCENE_CLASS，别用这个。
    F_POINTS_SCENE_SELECT = "巡检场景选择"
    F_POINTS_CAM_VENDOR = "摄像头厂家"
    F_POINTS_CAM_IP = "摄像头ip"
    F_POINTS_CAM_CHANNEL = "摄像头通道"

    # 巡检规则
    # v2.7: 点位表用「规则编码」文本关联本表（原为 link → record_id）
    F_RULES_AUTO = "规则编码"
    F_RULES_SCENE = "场景"
    F_RULES_CAM_CLASS = "摄像头位置分类"
    F_RULES_PROMPT = "Prompts"
    F_RULES_LABEL = "标注"
    F_RULES_RECORD_MODE = "记录方式"
    F_RULES_STATUS = "状态"
    F_RULES_REVIEWER = "复核人员"
    F_RULES_FUNC_OWNER = "职能负责人"   # v2.9 新增列（人员），写进巡检记录

    # 巡检记录
    F_REC_AUTO = "记录编号"
    F_REC_UNIT = "巡检单位"
    F_REC_POINT = "巡检点位"
    F_REC_RULE = "巡检规则"
    F_REC_LOCATION = "位置"  # v2.5.1 王大人新增: 写入点位中文名
    F_REC_PHOTO = "照片"
    F_REC_AI_REASON = "AI 识别结论"
    F_REC_AI_RESULT = "AI 判定结果"
    F_REC_REVIEW = "复核员判定结果"
    F_REC_STATUS = "状态"
    F_REC_DURATION = "报警时长"
    # v2.8 新增（业务回填表 tblFSL6TvXDoiKPb）
    #: 摄像头场景分类 ← 点位表的「巡检场景选择」原样带过来
    F_REC_SCENE = "摄像头场景分类"
    #: 持续报警次数：按点位计数，违规 +1、正常归零。数字字段。
    F_REC_ALARM_STREAK = "持续报警次数"
    # v2.9 报警事件化：责任人写进巡检记录，推送只读这一张表
    F_REC_RECOVERY_PHOTO = "恢复照片"
    F_REC_OWNER = "责任人"              # 查找引用 → 人员（接口原地改类型）
    F_REC_PUSH_GROUP = "推送群组"        # 查找引用 → 群组
    F_REC_PROJECT_OWNER = "项目责任人"
    F_REC_PLOT_DIRECTOR = "地块主任"
    F_REC_PROJECT_HEAD = "项目总"
    F_REC_FUNC_OWNER = "职能负责人"

    # 模型配置 (v2.6 新增, tblsq0qKGr9gh2Iu)
    # 一个地块一行; 「标准地块」是主字段(单选), 必填, 不允许空行做全局默认
    F_MODEL_PLOT = "标准地块"
    F_MODEL_SUBPLOT = "子地块"   # v2.7: 与点位表一样按二元组匹配
    F_MODEL_STATUS = "状态"
    F_MODEL_TYPE = "厂商"
    F_MODEL_BASE_URL = "接口地址"
    F_MODEL_MODEL = "模型版本"
    F_MODEL_API_KEY = "API KEY"
    # v2.8 业务表下发：装机只选地块，业务表 token/ID 由这张表带下来
    F_MODEL_BIZ_TOKEN = "业务表token"
    F_MODEL_BIZ_TABLE = "业务表id"
    F_MODEL_TIMEOUT = "超时秒数"
    F_MODEL_QPM = "每分钟配额"
    F_MODEL_CONCURRENCY = "并发上限"
    F_MODEL_NOTE = "备注"
    F_MODEL_PUSH_GROUP = "推送群"       # v2.9 新增列（群组）
    # 花名册 (tbljps5EtNkAqTnc)：按标准地块一行，人员列名照抄表里的写法（不统一）
    F_ROSTER_PLOT = "标准地块"
    F_ROSTER_ENV_SUPERVISOR = "地块环境主管姓名 (人员 )"
    F_ROSTER_ORDER_SUPERVISOR = "地块秩序主管"
    F_ROSTER_PROJECT_ENV = "项目环境负责人姓名 (人员 )"
    F_ROSTER_PROJECT_ORDER = "项目秩序负责人姓名 (人员 )"
    F_ROSTER_DIRECTOR = "地块主任姓名 (人员 )"
    F_ROSTER_PROJECT_HEAD = "项目总姓名 (人员 )"

    # 版本发布 (v2.7 新增)
    # 一个（标准地块, 子地块）一行；「是否升级」是运维的开关，客户端只读不写
    F_REL_PLOT = "标准地块"
    F_REL_SUBPLOT = "子地块"
    F_REL_ENABLED = "是否升级"
    #: v2.7 本机实际在跑的版本，由进程启动时自行上报（升级完新版起来也会刷新它）。
    #: 有了它这张表就是一份部署现状看板：哪个地块在哪个版本上，一眼能看到。
    F_REL_CURRENT = "当前版本"
    #: 上一次上报的时刻。**这是心跳**，不是"装机时间" —— 只在启动时写一次的话，
    #: 一台健康跑了三个月的机器和三个月前挂掉的机器，时间戳长得一模一样，
    #: 那这个字段就白加了。所以进程在运行期也按 TTL 周期性刷新它。
    F_REL_REPORTED_AT = "上报时间"
    F_REL_VERSION = "目标版本"
    F_REL_URL = "安装包URL"
    F_REL_SHA256 = "SHA256"
    F_REL_EFFECTIVE_AT = "生效时间"
    F_REL_RESULT = "升级结果"
    F_REL_ERR_LOG = "报错日志"
    F_REL_NOTE = "备注"
    F_REL_HUB_CODE = "中台接入码"            # v3.0.1：运维填一次性接入码，现场自己接入中台

    # 工单
    F_ORD_AUTO = "工单编号"
    F_ORD_RECORD = "违规记录"
    F_ORD_STATUS = "工单状态"
    F_ORD_REASON = "问题原因"
    F_ORD_DETAIL = "工单详情"


FIELDS = FieldNames()


# ─── 字段 ID（reference，备用，不用于 fields dict 访问）──


@dataclass(frozen=True)
class FieldIds:
    """5 张表的 field_id（reference 用，不直接访问 fields dict）"""

    F_UNITS_NAME = "fldCQcSQPL"
    F_UNITS_CODE = "fldReOaQwJ"
    F_UNITS_OWNER = "fldu1LHZzO"
    F_UNITS_STATUS = "fldybxcgV8"

    # ⚠️ v2.7: 点位表已换到 tblwHKS6ZNVRgtpo，下面这组 field_id 属于旧表
    #    tblAy24TaPvMEoNQ，**仅供考古，禁止用于取值**。取值一律走 FieldNames
    #    的中文字段名（飞书 list/get 返回的就是中文名做 key）。
    F_POINTS_AUTO = "fldddwZdKe"
    F_POINTS_CODE = "fld5yD7Qsa"
    F_POINTS_NAME = "fldU7o3bfk"
    F_POINTS_PLOT = "fldXispESi"   # 新表该 id 是「标准地块」，旧表是「巡检单位」
    F_POINTS_SUBPLOT = "fldC5XSBwG"
    F_POINTS_LINK = "fldaO7xtS8"
    F_POINTS_RULE = "fldYTBFz8b"
    F_POINTS_FREQ = "fldSTLy5rC"
    F_POINTS_CAPTURE = "fldGaP98SK"
    F_POINTS_KEYFRAME = "fldHRndQA3"
    F_POINTS_DETECT = "fldREImnyE"  # 实际是"检测集"多选，不是坐标点
    F_POINTS_DETECT_COORD = "fldSmni3l7"  # 真正的"检测点位"坐标字段（v2.3 漏读）
    F_POINTS_BOX_MODE = "fldPvjiHmg"
    F_POINTS_RECORD_TYPE = "fld6sVRmYa"
    F_POINTS_WORK_START = "fldMQr8pu3"
    F_POINTS_WORK_DUR = "fld8nxlhxx"
    F_POINTS_STATUS = "fldMcSlCnX"

    F_RULES_AUTO = "fldwWFYpzv"
    F_RULES_SCENE = "fldrf2VjvD"
    F_RULES_PROMPT = "fldSSK0X82"
    F_RULES_LABEL = "fld7oyWFnq"
    F_RULES_RECORD_MODE = "fldwQeypgM"
    F_RULES_STATUS = "fldwB9P12e"
    F_RULES_REVIEWER = "fldXQ8H2Nc"

    F_REC_AUTO = "fldDrPbNJ3"
    F_REC_UNIT = "fldHBe6hKz"
    F_REC_POINT = "flda27KIpp"
    F_REC_RULE = "fldmIQYT9M"
    F_REC_PHOTO = "fldWRw0RhY"
    F_REC_AI_REASON = "fldggHOxJ9"
    F_REC_AI_RESULT = "fldpjnkjDQ"
    F_REC_REVIEW = "flduuyaomN"
    F_REC_STATUS = "fldiDeZjGq"
    F_REC_DURATION = "fldcXB7WYx"

    # 模型配置 (v2.6)
    F_MODEL_PLOT = "fldtkiNDBM"
    F_MODEL_SUBPLOT = "fldoGsZUEC"   # v2.7
    F_MODEL_STATUS = "fldqVfY9TA"
    F_MODEL_TYPE = "fldNVDEIw2"
    F_MODEL_BASE_URL = "fldfJX8459"
    F_MODEL_MODEL = "fldoLc9pzg"
    F_MODEL_API_KEY = "fldXL2CegJ"
    F_MODEL_TIMEOUT = "fld71B7XYJ"
    F_MODEL_QPM = "fldqMLddOF"
    F_MODEL_CONCURRENCY = "fldKdUNDto"
    F_MODEL_NOTE = "fldLCj0oPS"

    F_ORD_AUTO = "fldb0FO0pT"
    F_ORD_RECORD = "fldhweFsrE"
    F_ORD_STATUS = "fldnffWAT5"
    F_ORD_REASON = "fldsDkI5mk"
    F_ORD_DETAIL = "fld5SLPIoN"


FIELD_IDS = FieldIds()


# ─── 业务常量 ───

POINT_STATUS_ACTIVE = "有效"
# v2.7: 之前 "无效" 是散在 feishu_business / rtsp_capture 里的裸字面量
POINT_STATUS_INACTIVE = "无效"
REC_STATUS_FIRST = "首次报警"
REC_STATUS_MULTI = "多次报警"
REC_STATUS_NORMAL = "AI判断正常"
REC_STATUS_RECOVERED = "AI判断恢复正常"  # v2.4.34+ 王大人：违规后 AI 恢复 = 变这个状态
REVIEW_RECOVERED = "AI判断恢复正常"      # v2.4.34+ 复核员判定结果 - AI 恢复
REVIEW_ORDER = "工单"                      # v2.4.34+ 复核员判定结果 - 已派单
#: v2.9 报警事件化：程序新建事件时写这个值；复核员判定结果 = AI跟踪中 即「未关闭记录」。
#: 这个字段归程序管，飞书流程不得修改（改了记录就被移出跟踪，下一轮重复新建）。
REVIEW_TRACKING = "AI跟踪中"
#: 摄像头场景分类里只有这一类取花名册的环境列，其余一律取秩序列
SCENE_ENV = "环境类"
#: 花名册在主 base，表 ID 固定；config.yaml 可覆盖
ROSTER_TABLE_DEFAULT = "tbljps5EtNkAqTnc"
AI_NORMAL = "正常"
AI_VIOLATION = "违规"
AI_UNCERTAIN = "无法判断"
AI_NO_IMAGE = "无相关图像"
RECORD_TYPE_SCREENSHOT = "截图"

# 王大人 2026-06-29: 飞书 rules 表"记录方式"字段实际单选选项是"仅记录违规"(不是"仅违规")
# 之前 v2.4.32 写错成"仅违规",导致 record_mode 永远匹配不上,被回退到 RECORD_MODE_BOTH
RECORD_MODE_VIOLATION_ONLY = "仅记录违规"
RECORD_MODE_BOTH = "正常+违规"

# v2.6 模型配置表状态 (空值视为有效, 与点位表 POINT_STATUS_ACTIVE 约定一致)
MODEL_STATUS_ACTIVE = "有效"

# v2.7 规则表状态。约定与点位表一致：**空值视为有效**，只有显式 "无效" 才停用。
# 不做「非有效即停用」—— 该字段的选项里混进了 "仅记录违规" 这类脏值，
# 从严会把线上正在用的规则误杀。
RULE_STATUS_INACTIVE = "无效"

# v2.7 版本发布表：「是否升级」是运维的开关，只有显式 "是" 才触发升级
RELEASE_ENABLED_YES = "是"
