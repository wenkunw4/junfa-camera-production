# -*- coding: utf-8 -*-
"""
摄像头智能巡检 — 安装器常量 (无 PyQt5 依赖)
=================================================
角色: 金柱 (全栈开发)
日期: 2026-07-01

把纯数据 (5 厂商默认值) 抽出来, 让 installer_core.py 和 test_installer.py
都能 import, 不用装 PyQt5 (PyQt5 80MB+, 沙箱装不上)

铁律:
  - 银柱架构 §1 + §7 已对齐 5 厂商
  - 王大人 10:23: DeepSeek 弹窗默认 [No] 切回智谱
"""

import os
import sys


# ── 版本号唯一来源 ─────────────────────────
# 以前 installer_core / installer_ui / installer_nssm / config.yaml 各写各的,
# 结果一路停在 2.5.8 没人同步。
# v2.7: 真正的源头是仓库根的 VERSION 文件, src/__init__.py 读的是同一份 ——
# 安装器和运行时各写各的版本号是老毛病, 收到一个文件里才守得住。
# PyInstaller 打包后路径会变, 所以带硬编码兜底 (build.py 已把 VERSION 打进 add-data)。
_APP_VERSION_FALLBACK = "3.0.10"


def _read_app_version() -> str:
    """按 开发树 → PyInstaller 解包目录 顺序找 VERSION"""
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(os.path.dirname(here), "VERSION"),   # 开发树: ai_inspection/VERSION
        os.path.join(here, "VERSION"),                     # 同级兜底
        os.path.join(getattr(sys, "_MEIPASS", here), "VERSION"),  # 打包后
    ]
    for path in candidates:
        try:
            with open(path, encoding="utf-8") as fh:
                v = fh.read().strip()
            if v:
                return v
        except OSError:
            continue
    return _APP_VERSION_FALLBACK


APP_VERSION = _read_app_version()


# ── 6 厂商下拉联动默认值 (银柱已对齐 6 厂商, BUG 38 拍板加 custom) ──
# 王大人 2026-07-10 13:52 拍板: 加 "其他(custom)" 让用户填任意 OpenAI 兼容大模型
PROVIDER_DEFAULTS = {
    "智谱":         ("https://open.bigmodel.cn/api/paas/v4/",            "glm-4.6v"),
    "通义千问":      ("https://dashscope.aliyuncs.com/compatible-mode/v1", "qwen-vl-plus"),
    "文心":         ("https://qianfan.baidubce.com/v2",                  "ernie-4.5-8k"),
    "豆包":         ("https://ark.cn-beijing.volces.com/api/v3",         "doubao-1-5-vision-pro-32k-250615"),
    "DeepSeek":     ("https://api.deepseek.com/v1",                       "deepseek-chat"),  # ⚠️ 无视觉
    "其他(custom)": ("",                                                  ""),                # BUG 38 新增: 留空, 用户自填
}

# 厂商 → (type, api_key_env) 映射 (写入 config.yaml 用)
# 王大人 2026-07-10 13:52 拍板 (BUG 38): 不限 4 厂商, 任何 OpenAI 兼容大模型都能用
# 原 mapping 中 "通义千问"→"qwen" 是错的 (业务代码 4 种不接 qwen), 改成 "tongyi"
PROVIDER_TYPE_MAP = {
    "智谱":         "zhipu",
    "通义千问":      "tongyi",    # BUG 38 修正 (原 "qwen" → "tongyi")
    "文心":         "wenxin",    # BUG 38 修正 (原 "ernie" → "wenxin" 业务代码统一)
    "豆包":         "doubao",
    "DeepSeek":     "deepseek",  # 业务代码通过 BUG 38b custom fallback 支持
    "其他(custom)": "custom",    # 新增: 用户自填, 走 custom fallback
}

PROVIDER_KEY_ENV_MAP = {
    "智谱":         "ZHIPU_KEY_1",
    "通义千问":      "TONGYI_KEY_1",  # BUG 38 修正 (原 "QWEN_KEY_1" → "TONGYI_KEY_1")
    "文心":         "WENXIN_KEY_1",  # BUG 38 修正 (原 "ERNIE_KEY_1" → "WENXIN_KEY_1")
    "豆包":         "DOUBAO_KEY_1",
    "DeepSeek":     "DEEPSEEK_KEY_1",
    "其他(custom)": "CUSTOM_KEY_1",  # 新增: 用户自填
}

# 哪些厂商支持视觉 (用于警告 + 后端兜底)
PROVIDER_VISION_SUPPORT = {
    "智谱":      True,
    "通义千问":   True,
    "文心":      True,
    "豆包":      True,
    "DeepSeek":  False,  # ⚠️ 无视觉
}

# v2.5.8 王大人当前用的默认值 (从 .env 读不到时 fallback)
# 王大人 2026-07-02 11:55 拍板: 改为王大人新飞书应用, 默认填好, Secret 隐藏显示

# ── 飞书应用凭证（不硬编码，见下）──────────────────────
#
# WHY 不写死在这里：本文件在版本库中，硬编码等于把生效中的飞书应用凭证
# 明文提交。取值顺序：
#   ① 环境变量 AI_INSPECTION_APP_ID / AI_INSPECTION_APP_SECRET
#   ② 打包时由 build.py 生成的 _secrets.py（已 .gitignore，只存在于构建机与 exe 内）
#   ③ 空串 —— UI 字段留空，由安装人员现场填写
#
# 打包前在构建机上先 export 这两个环境变量，build.py 会把它们烧进 exe。


def _load_secret(name: str) -> str:
    """按 环境变量 → _secrets.py → 空串 的顺序取凭证"""
    val = os.environ.get(f"AI_INSPECTION_{name}", "").strip()
    if val:
        return val
    try:
        import _secrets  # 打包产物，源码树中不存在
    except ImportError:
        return ""
    return str(getattr(_secrets, name, "") or "").strip()


DEFAULT_APP_ID      = _load_secret("APP_ID")
DEFAULT_APP_SECRET  = _load_secret("APP_SECRET")
DEFAULT_PROVIDER    = "智谱"

# 业务包下载 URL (王大人 2026-07-02 15:00 拍板)
# 本地找不到时, EXE 装时自动从 URL 下载
# 默认填 + 隐藏显示 + 可改 (像 Secret 一样)
# 基础表配置 (王大人 2026-07-02 15:25 拍板: 加 Tab 4, 方便换 base 表)
# 默认值取自 20260701 终版 config.yaml
DEFAULT_BASE_TOKEN = "U7BCbPxHeaA9ZLsnXU9cPVSanag"     # 基础表 app_token (王大人共享, units/points/rules)
DEFAULT_TABLE_RULES  = "tblu5NVTkmgm8mE7"               # 巡检规则表 id
DEFAULT_TABLE_POINTS = "tblwHKS6ZNVRgtpo"               # v2.7 新点位表（标准地块+子地块+规则编码文本）
DEFAULT_TABLE_UNITS  = "tblzcmn03kwGznpY"               # 巡检单位表 id（v2.7 起未使用）
# v2.6 模型配置表：一个地块一行，安装器据此把「地块」做成下拉并校验该地块
# 是否已配置模型。留空 = 关闭远端配置（config.yaml 的 tables.models 也会留空）。
DEFAULT_TABLE_MODELS = "tblsq0qKGr9gh2Iu"

# v2.7 版本发布表：一个地块一行，「是否升级」=是 才触发自动升级。
# 留空 = 关闭自动升级（现场先手工升到 v2.7，把表建好再填这里）。
DEFAULT_TABLE_RELEASES = "tblLoH8sXqiQCRsY"
# v2.9 花名册（主 base）：报警事件化按标准地块取责任人写进巡检记录
DEFAULT_TABLE_ROSTER = "tbljps5EtNkAqTnc"

# v2.8.4 业务表（异常记录）的兜底值。
# v2.8 起安装界面不再收这两项 —— 运行时由「模型配置」表按地块下发。
# 但下发只有在那张表的「业务表token / 业务表id」两列填了值时才生效，
# 现在 171 行全是空的，回落到 config.yaml 就必须有个能用的值；
# 否则装出来的机器 records 为空，连自己的 check_config 闸门都过不了，
# 一条巡检记录都写不了。远端填好之后会覆盖这里。
DEFAULT_BIZ_APP_TOKEN = "Bxdgbi0RTau5mBsb09qcaufcncE"
DEFAULT_BIZ_TABLE_RECORDS = "tblFSL6TvXDoiKPb"


# ── 业务包 ─────────────────────────────────────────────
# 业务包 = 装到目标机器上的应用本体 (main.py / src / config.yaml / deploy / ...)。
# EXE 只是安装向导，两者分开发布。
#
# 文件名按顺序尝试：新名在前，老名兜底（老 EXE 打的包仍能被认出来）。
# WHY 提成常量：之前硬编码成 ..._20260701_final_full.tar.gz，每发一版都要改代码。
BIZ_PKG_NAME = "ai_inspection_business.tar.gz"
BIZ_PKG_NAMES = (
    BIZ_PKG_NAME,
    "ai_inspection_20260701_final_full.tar.gz",   # 兼容 v2.5 及更早
)

# ── 业务包下载 URL (王大人 7/2 20:35 拍板, 隐藏可改) ──
# 隐藏: 不在 UI 显示 URL 字段, 不让用户改
# 可改: 编辑此常量即可 (源码级可改, 改完重打 EXE)
# 默认: 王大人服务器 (用 http, 王大人内网可访问)
# 王大人 2026-07-02 21:20 拍板: 业务包改 .zip 格式
DEFAULT_BIZ_PKG_URL = "http://47.98.208.142:9901/ai_inspection_20260701_final_full.zip"
# 备份 URL (主 URL 失败时, 金柱自动试)
BACKUP_BIZ_PKG_URLS = [
    # "http://47.98.208.142:9901/ai_inspection_20260701_final_full.tar.gz",  # 王大人服务器
    # "http://backup-server/...",  # 备份服务器 (王大人有再加)
]
