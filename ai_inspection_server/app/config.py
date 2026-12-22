"""配置：环境变量优先，其次 config.yaml，最后内置默认。密码和密钥只走环境变量。"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

ROOT = Path(__file__).resolve().parent.parent
API_PREFIX = "/ai_inspection/v1"


@dataclass
class DBConfig:
    host: str = ""
    port: int = 3306
    user: str = "aivideo"
    password: str = ""
    database: str = "aivideo"
    charset: str = "utf8mb4"


@dataclass
class FeishuConfig:
    app_id: str = ""
    app_secret: str = ""
    base_url: str = "https://open.feishu.cn/open-apis"
    main_app_token: str = "U7BCbPxHeaA9ZLsnXU9cPVSanag"
    table_points: str = "tblwHKS6ZNVRgtpo"
    table_rules: str = "tblu5NVTkmgm8mE7"
    table_models: str = "tblsq0qKGr9gh2Iu"
    table_releases: str = "tblLoH8sXqiQCRsY"
    table_roster: str = "tbljps5EtNkAqTnc"
    qps: float = 4.0
    max_retry: int = 4
    timeout_sec: int = 30
    ops_chat_id: str = ""      # 运维群，中台自身的告警发这里


@dataclass
class SyncConfig:
    interval_sec: int = 120        # 多久看一次飞书有没有变化
    full_refresh_sec: int = 900    # revision 没变也整表重读一次的间隔
    page_size: int = 500
    shrink_guard: float = 0.5      # 行数比上次少一半以上就拒绝发布


@dataclass
class ImageConfig:
    root: str = "/data/ai_inspection_images"
    quota_gb: float = 30.0
    max_edge: int = 1280
    jpeg_quality: int = 80
    max_upload_mb: int = 15
    keep_closed_days: int = 90
    keep_misjudge_days: int = 180
    soft_ratio: float = 0.80       # 图片用到限额的多少开始提前清
    target_ratio: float = 0.70     # 清到多少为止
    hard_ratio: float = 0.90       # 用到多少暂停收图
    disk_soft_ratio: float = 0.80  # 整块盘
    disk_hard_ratio: float = 0.85
    protect_days: int = 7          # 最近关闭的事件，提前清理时不动
    url_ttl_sec: int = 180 * 86400


@dataclass
class TianwenConfig:
    """天问新工单接口（2026-11 起）：登录拿 roadflow-token，JSON 建单。旧的 XML/MD5 接口已停用。"""
    base_url: str = "https://twhr.wy-jf.com"
    crm_prefix: str = "/crm"
    account: str = "AI视频巡检"
    password: str = ""             # 环境变量 AI_INSPECTION_TW_PASSWORD；不配就不建单
    reporter: str = "AI视频巡检"
    phone: str = "10000000001"
    incident_method: int = 8       # 报事方式：自查报事
    #: AI 类别 → 天问分类 id（物业类下的叶子）
    type_ids: Dict[str, str] = field(default_factory=lambda: {
        "秩序": "76b4bbea-0b15-4261-b8db-94e5da1065df",
        "保洁": "bea0164c-f247-488c-81ce-89800c31e1c2",
        "绿化": "3c3a7927-0438-4853-a7b6-9e74f77d01dd",
    })
    refresh_days: int = 3          # token 剩不到几天就重新登录
    login_attempts: int = 6        # 验证码认错时重试几次
    timeout_sec: int = 20
    query_enabled: bool = False    # 天问还没有查询接口：结果不明的单转人工，不做状态同步
    poll_sec: int = 300
    daily_limit: int = 500
    max_attempts: int = 5
    first_image_wait_sec: int = 300
    closed_states: List[str] = field(default_factory=lambda: ["已完成", "已关闭", "已结单", "已办结"])
    void_states: List[str] = field(default_factory=lambda: ["已作废", "已撤销", "无效报事", "误报"])


@dataclass
class APIConfig:
    host: str = "0.0.0.0"
    port: int = 13121
    public_base: str = "https://chat.wy-jf.com:13121"
    admin_token: str = ""          # 运维接口令牌
    data_key: str = ""             # 加密点位/模型配置的密钥（Fernet）
    url_secret: str = ""           # 图片链接签名
    closed_event_days: int = 3     # 配置包里带最近几天关闭的事件
    heartbeat_offline_min: int = 15
    stall_min: int = 30             # 心跳正常但定时任务这么久没跑：巡检卡住了
    stall_first_round_min: int = 60 # 重启后第一轮巡检还没跑完的宽限（200 个点位的地块第一轮要半小时）
    release_writeback_min: int = 30
    feishu_readback_sec: int = 300
    log_keep_days: int = 30


@dataclass
class AuditConfig:
    """中台视觉大模型二次审核配置。支持 off / shadow（只审不拦）/ block（先审后派单）。"""
    enabled: bool = False          # AI_INSPECTION_AUDIT_ENABLED=1 开启（也可由管理后台动态切换）
    mode: str = "shadow"           # off / shadow / block
    provider: str = "ollama"       # ollama / openai
    base_url: str = "http://127.0.0.1:11434"
    model: str = "qwen3.8:27b-q4_K_M"
    api_key: str = ""              # 本地 Ollama 留空；云端 OpenAI 兼容接口填密钥
    think: bool = False            # 实测关闭思考耗时 5~7s 且召回与拦截更稳
    timeout_sec: int = 45          # 单次推理超时秒数（P99 约 15s）
    max_crops: int = 2             # 最多附带几张红框局部放大原图
    cooldown_sec: int = 3          # 影子模式两次审核间隔，避免与同卡服务争抢单槽 GPU
    max_attempts: int = 2          # 影子模式单事件最多重试次数
    retry_delay_sec: int = 120     # 影子模式失败重试退避秒数
    max_age_hours: int = 24        # 超过此时长的旧事件不再补审
    keep_days: int = 180           # 审核记录保留天数
    daily_report_hour: int = 9     # 每日几点推送昨日误判识别日报到运维群（-1 表示关闭）
    max_block_wait_sec: int = 120  # 拦截模式首图就绪后最长等待审核秒数，超时自动降级放行
    auditor_stale_sec: int = 60    # 独立审核进程心跳失联超过此秒数时，主 worker 兜底放行 pending 事件
    dedup_cooldown_min: int = 30   # 同点位+同规则+邻近框误判冷却分钟数（0 表示关闭）
    breaker_threshold: int = 3     # 连续失败达到阈值进入熔断冷却
    breaker_pause_sec: int = 180   # 熔断冷却秒数（拦截模式期间直接降级放行）
    recovery_template: str = ""
    prompt_template: str = ""      # 可选：管理后台覆盖的全局二审模板（空则用内置默认模板）


@dataclass
class Config:
    db: DBConfig = field(default_factory=DBConfig)
    feishu: FeishuConfig = field(default_factory=FeishuConfig)
    sync: SyncConfig = field(default_factory=SyncConfig)
    image: ImageConfig = field(default_factory=ImageConfig)
    tianwen: TianwenConfig = field(default_factory=TianwenConfig)
    api: APIConfig = field(default_factory=APIConfig)
    audit: AuditConfig = field(default_factory=AuditConfig)


def _cast(cur, val):
    if isinstance(cur, bool):
        if isinstance(val, bool):
            return val
        return str(val).strip().lower() in ("1", "true", "yes", "on")
    if isinstance(cur, list):
        return list(val)
    return type(cur)(val)


def _apply(obj, data: Optional[dict]) -> None:
    for k, v in (data or {}).items():
        if not hasattr(obj, k):
            continue
        setattr(obj, k, _cast(getattr(obj, k), v))


_ENV = (
    ("AI_INSPECTION_DB_HOST", "db", "host"), ("AI_INSPECTION_DB_PORT", "db", "port"),
    ("AI_INSPECTION_DB_USER", "db", "user"), ("AI_INSPECTION_DB_PASS", "db", "password"),
    ("AI_INSPECTION_DB_NAME", "db", "database"),
    ("FEISHU_APP_ID", "feishu", "app_id"), ("FEISHU_APP_SECRET", "feishu", "app_secret"),
    ("AI_INSPECTION_OPS_CHAT_ID", "feishu", "ops_chat_id"),
    ("AI_INSPECTION_IMAGE_ROOT", "image", "root"),
    ("AI_INSPECTION_TW_ACCOUNT", "tianwen", "account"),
    ("AI_INSPECTION_TW_PASSWORD", "tianwen", "password"),
    ("AI_INSPECTION_TW_BASE_URL", "tianwen", "base_url"),
    ("AI_INSPECTION_ADMIN_TOKEN", "api", "admin_token"),
    ("AI_INSPECTION_DATA_KEY", "api", "data_key"),
    ("AI_INSPECTION_URL_SECRET", "api", "url_secret"),
    ("AI_INSPECTION_PUBLIC_BASE", "api", "public_base"),
    ("AI_INSPECTION_AUDIT_ENABLED", "audit", "enabled"),
    ("AI_INSPECTION_AUDIT_MODE", "audit", "mode"),
    ("AI_INSPECTION_AUDIT_PROVIDER", "audit", "provider"),
    ("AI_INSPECTION_AUDIT_BASE_URL", "audit", "base_url"),
    ("AI_INSPECTION_AUDIT_MODEL", "audit", "model"),
    ("AI_INSPECTION_AUDIT_API_KEY", "audit", "api_key"),
    ("AI_INSPECTION_AUDIT_THINK", "audit", "think"),
    ("AI_INSPECTION_AUDIT_TIMEOUT_SEC", "audit", "timeout_sec"),
    ("AI_INSPECTION_AUDIT_MAX_CROPS", "audit", "max_crops"),
    ("AI_INSPECTION_AUDIT_COOLDOWN_SEC", "audit", "cooldown_sec"),
    ("AI_INSPECTION_AUDIT_MAX_ATTEMPTS", "audit", "max_attempts"),
    ("AI_INSPECTION_AUDIT_RETRY_DELAY_SEC", "audit", "retry_delay_sec"),
    ("AI_INSPECTION_AUDIT_MAX_AGE_HOURS", "audit", "max_age_hours"),
    ("AI_INSPECTION_AUDIT_KEEP_DAYS", "audit", "keep_days"),
    ("AI_INSPECTION_AUDIT_REPORT_HOUR", "audit", "daily_report_hour"),
    ("AI_INSPECTION_AUDIT_MAX_BLOCK_WAIT_SEC", "audit", "max_block_wait_sec"),
    ("AI_INSPECTION_AUDIT_STALE_SEC", "audit", "auditor_stale_sec"),
    ("AI_INSPECTION_AUDIT_DEDUP_MIN", "audit", "dedup_cooldown_min"),
    ("AI_INSPECTION_AUDIT_BREAKER_THRESHOLD", "audit", "breaker_threshold"),
    ("AI_INSPECTION_AUDIT_BREAKER_PAUSE_SEC", "audit", "breaker_pause_sec"),
)


def load(path: "str | Path | None" = None) -> Config:
    cfg = Config()
    p = Path(path) if path else Path(os.environ.get("AI_INSPECTION_CONFIG", ROOT / "config.yaml"))
    if p.exists() and yaml:
        raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        for name in ("db", "feishu", "sync", "image", "tianwen", "api", "audit"):
            _apply(getattr(cfg, name), raw.get(name))
    for env, section, attr in _ENV:
        val = os.environ.get(env)
        if val is not None and val != "":
            obj = getattr(cfg, section)
            setattr(obj, attr, _cast(getattr(obj, attr), val))
    return cfg
