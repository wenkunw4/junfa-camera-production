"""配置：环境变量优先，其次 config.yaml，最后内置默认。"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

try:
    import yaml
except ImportError:  # 同步脚本不强依赖 yaml
    yaml = None

ROOT = Path(__file__).resolve().parent.parent


@dataclass
class DBConfig:
    # 主机名和密码都从 DASH_DB_* 环境变量注入，代码里不留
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
    admin_chat_id: str = ""  # DASH_ADMIN_CHAT_ID：项目组管理员群，按固定 chat_id 同步
    base_url: str = "https://open.feishu.cn/open-apis"
    # 主 base：地块与点位主数据
    main_app_token: str = "U7BCbPxHeaA9ZLsnXU9cPVSanag"
    table_models: str = "tblsq0qKGr9gh2Iu"     # 模型配置，含业务表 token
    table_releases: str = "tblLoH8sXqiQCRsY"   # 版本发布，已上线机器
    table_points: str = "tblwHKS6ZNVRgtpo"     # 巡检点位
    # 各项目、城市公司位置地图：130 行，经纬度 100% 覆盖，按「标准化名称」匹配
    geo_app_token: str = "EfXXb5gjza8Jy3sVrg5cCkSnn4d"
    table_geo: str = "tbl6EAhpIFvULrkR"
    # 限流：飞书多数接口 20 次/秒起，这里保守取 8 QPS
    qps: float = 8.0
    max_retry: int = 5


@dataclass
class SyncConfig:
    full_refresh_hours: int = 20   # 每日调度可完整核对一次，覆盖小幅编辑和删除
    overlap_hours: int = 2          # 水位重叠窗口
    page_size: int = 500
    # revision 增量超过拉回行数的这个倍数时转全量重拉
    fallback_ratio: float = 3.0
    fallback_min_gap: int = 5       # 且绝对差额至少这么多，避免小表频繁全量


@dataclass
class APIConfig:
    host: str = "0.0.0.0"
    port: int = 13520
    session_hours: int = 12
    secret_key: str = ""
    # 飞书回调地址。留空则按请求推断，换端口/换机器不用改配置；
    # 但飞书后台登记的必须和实际发出去的完全一致，所以正式环境建议写死。
    feishu_redirect: str = ""
    # 关掉后只能用密码登录，排障时用
    feishu_login: bool = True
    # 已切换中台的地块，截图从中台取。不配的话那些图在看板上打不开，其余数字不受影响。
    hub_base: str = ""
    hub_admin_token: str = ""


@dataclass
class Config:
    db: DBConfig = field(default_factory=DBConfig)
    feishu: FeishuConfig = field(default_factory=FeishuConfig)
    sync: SyncConfig = field(default_factory=SyncConfig)
    api: APIConfig = field(default_factory=APIConfig)


def _apply(obj, data: dict) -> None:
    for k, v in (data or {}).items():
        if hasattr(obj, k):
            setattr(obj, k, type(getattr(obj, k))(v) if getattr(obj, k) is not None else v)


def load(path: str | Path | None = None) -> Config:
    cfg = Config()
    p = Path(path) if path else ROOT / "config.yaml"
    if p.exists() and yaml:
        raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        _apply(cfg.db, raw.get("db"))
        _apply(cfg.feishu, raw.get("feishu"))
        _apply(cfg.sync, raw.get("sync"))
        _apply(cfg.api, raw.get("api"))
    # 环境变量覆盖，便于 systemd 注入密码
    env = os.environ
    for k, attr in (("DASH_DB_HOST", "host"), ("DASH_DB_USER", "user"),
                    ("DASH_DB_PASS", "password"), ("DASH_DB_NAME", "database")):
        if env.get(k):
            setattr(cfg.db, attr, env[k])
    if env.get("DASH_DB_PORT"):
        cfg.db.port = int(env["DASH_DB_PORT"])
    if env.get("FEISHU_APP_ID"):
        cfg.feishu.app_id = env["FEISHU_APP_ID"]
    if env.get("FEISHU_APP_SECRET"):
        cfg.feishu.app_secret = env["FEISHU_APP_SECRET"]
    if "DASH_ADMIN_CHAT_ID" in env:
        cfg.feishu.admin_chat_id = env["DASH_ADMIN_CHAT_ID"].strip()
    if env.get("DASH_SECRET_KEY"):
        cfg.api.secret_key = env["DASH_SECRET_KEY"]
    if env.get("DASH_FEISHU_REDIRECT"):
        cfg.api.feishu_redirect = env["DASH_FEISHU_REDIRECT"]
    if env.get("DASH_HUB_BASE"):
        cfg.api.hub_base = env["DASH_HUB_BASE"].strip()
    if env.get("DASH_HUB_ADMIN_TOKEN"):
        cfg.api.hub_admin_token = env["DASH_HUB_ADMIN_TOKEN"].strip()
    return cfg
