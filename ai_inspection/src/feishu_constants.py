"""飞书多维表 field_id 与业务常量（独立文件以便 feishu_api.py 控制行数）

WHY: 字段 ID 是 reference §2 的硬编码，单独文件方便维护。

注意：v1 时期使用字段 ID 作为 fields dict 的 key，但飞书 list/get API
实际返回的是「中文字段名」作为 key。本文件常量已改为中文字段名。

字段名参考：
  单位表 (tblzcmn03kwGznpY): 单位名称/编码/负责人/状态/创建人/创建时间
  点位表 (tblAy24TaPvMEoNQ): 巡检点位/巡检单位/link/巡检规则/检测点位/
                              检测集/框选模式/频率/截取/关键帧/录制类型/
                              开始时间/工作时长/状态/创建人/创建时间
  规则表 (tblu5NVTkmgm8mE7): Prompts/场景/标注/记录方式/状态/复核人员/
                              创建人/创建时间
  记录表 (tblBFdbifKvjHkbd): 巡检单位/巡检点位/巡检规则/Prompts/复核人员/
                              照片/AI 识别结论/AI 判定结果/复核员判定结果/
                              创建人/创建时间/巡检照片更新时间/状态/报警时长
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

    # 巡检点位
    F_POINTS_AUTO = "自动编号"
    F_POINTS_CODE = "编码"
    F_POINTS_NAME = "巡检点位"
    F_POINTS_UNIT = "巡检单位"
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

    # 巡检规则
    F_RULES_AUTO = "规则编码"
    F_RULES_SCENE = "场景"
    F_RULES_PROMPT = "Prompts"
    F_RULES_LABEL = "标注"
    F_RULES_RECORD_MODE = "记录方式"
    F_RULES_STATUS = "状态"
    F_RULES_REVIEWER = "复核人员"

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

    # 模型配置 (v2.6 新增, tblsq0qKGr9gh2Iu)
    # 一个地块一行; 「标准地块」是主字段(单选), 必填, 不允许空行做全局默认
    F_MODEL_PLOT = "标准地块"
    F_MODEL_STATUS = "状态"
    F_MODEL_TYPE = "厂商"
    F_MODEL_BASE_URL = "接口地址"
    F_MODEL_MODEL = "模型版本"
    F_MODEL_API_KEY = "API KEY"
    F_MODEL_TIMEOUT = "超时秒数"
    F_MODEL_QPM = "每分钟配额"
    F_MODEL_CONCURRENCY = "并发上限"
    F_MODEL_NOTE = "备注"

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

    F_POINTS_AUTO = "fldddwZdKe"
    F_POINTS_CODE = "fld5yD7Qsa"
    F_POINTS_NAME = "fldU7o3bfk"
    F_POINTS_UNIT = "fldXispESi"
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
REC_STATUS_FIRST = "首次报警"
REC_STATUS_MULTI = "多次报警"
REC_STATUS_NORMAL = "AI判断正常"
REC_STATUS_RECOVERED = "AI判断恢复正常"  # v2.4.34+ 王大人：违规后 AI 恢复 = 变这个状态
REVIEW_RECOVERED = "AI判断恢复正常"      # v2.4.34+ 复核员判定结果 - AI 恢复
REVIEW_ORDER = "工单"                      # v2.4.34+ 复核员判定结果 - 已派单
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
