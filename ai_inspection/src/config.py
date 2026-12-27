"""配置加载：dataclass + YAML + 环境变量注入

WHY: YAML 易编辑 + dataclass 提供类型提示
     比 pydantic 轻量、比纯 dict 严格。

v2 变更：
- 新增 AIProviderConfig（替换 v1 的 ZhipuConfig）
- AppConfig.inspection_units: list[str] → inspection_unit: str（每台电脑 1 个单位）
- ScreenshotConfig 新增 source（camera/screenshot）和 screenshot_region
- AI API KEY 改按 ai_provider.api_key_env 动态读取

v2.4 变更：
- AIProviderConfig 支持多 KEY 池（api_keys: list[APIKey]）
  - 60+ 小区部署：每小区启动时随机选 1 个 KEY，失败切下个 KEY
  - 向后兼容：保留 api_key_env / api_key 单 KEY 模式
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import yaml

from src.feishu_constants import ROSTER_TABLE_DEFAULT
from src.utils import ConfigError, get_env, get_logger, require_env

# validate() 跑在 setup_logging() 之前，这里的 warning 走 logging 的 lastResort
# 兜底 handler（WARNING+ 直接进 stderr），NSSM 下会落到 service.err.log。
log = get_logger("config")


# ─── 子配置 dataclass ──────────────────────────────────────


@dataclass
class FeishuTables:
    """表的 table_id

    v2.6 新增 models：大模型配置表（可选）。
    留空 = 关闭远端配置特性，完全走 config.yaml，行为与 v2.5 一致。
    """

    units: str
    points: str
    rules: str
    records: str
    orders: str
    models: str = ""      # v2.6 大模型配置表（可选，留空则特性关闭）
    releases: str = ""    # v2.7 版本发布表（可选，留空则自动升级关闭）
    roster: str = ROSTER_TABLE_DEFAULT   # v2.9 花名册（主 base）；老 config.yaml 没有这一项
    #: v2.7: units 表自 v2.7 起不再参与任何查询（点位改由「标准地块」直接匹配）。
    #: 字段保留只为兼容老 config.yaml 不报错。


@dataclass
class FeishuConfig:
    """飞书配置（凭证来自环境变量）

    v2.5.0+ 王大人多小区架构:
    - app_token: 基础表 (units/points/rules) 所在多维表 - 王大人共享, 所有小区读
    - biz_app_token: 业务表 (records/orders) 所在多维表 - 各小区独立, 仅本小区写
    - 默认 biz_app_token = ""  → 缺省时 _from_dict 自动 = app_token (兼容单小区)
    - 飞书 app 凭证 (app_id/app_secret) 共享, 通过授权访问各小区业务表
    """

    app_token: str                  # 基础表多维表 (王大人共享, 只读点位/规则/单位)
    app_id: str
    app_secret: str
    tables: FeishuTables
    biz_app_token: str = ""         # 业务表多维表 (各小区独立, 写异常记录) - 缺省=app_token
    models_app_token: str = ""      # v2.6 模型配置表所在多维表 - 缺省=app_token
    http_timeout_sec: int = 15
    max_retries: int = 3

    def get_app_token(self, table_id: str) -> str:
        """根据表 ID 返回对应 app_token (基础表 → app_token, 业务表 → biz_app_token)

        v2.5.0+ 王大人多小区架构:
        - 基础表 (units/points/rules) → app_token (王大人多维表, 所有小区读)
        - 业务表 (records/orders) → biz_app_token (各小区多维表, 本小区写)
        """
        if table_id in (self.tables.records, self.tables.orders):
            return self.biz_app_token or self.app_token  # 缺省回退 app_token
        # v2.6 模型配置表: 可独立 base (权限收紧), 缺省回退 app_token
        if self.tables.models and table_id == self.tables.models:
            return self.models_app_token or self.app_token
        # v2.7 版本发布表: 与模型配置表同 base（都是"按地块下发的运维配置"）
        if self.tables.releases and table_id == self.tables.releases:
            return self.models_app_token or self.app_token
        return self.app_token


@dataclass
class APIKey:
    """单个 API KEY（v2.4 新增：多 KEY 池中的一个）

    WHY: 60+ 小区独立部署时，1 个 KEY 会被 60+ 进程争用 → 触发 60/min
         限流。解决：每小区准备 N 个 KEY（5~10），启动时随机选 1 个，
         失败时轮询切下个 KEY。

    密钥安全：KEY 实际值（key 字段）从环境变量读，永不入 yaml。
    """

    env: str             # 环境变量名（如 "ZHIPU_KEY_1"）
    key: str = ""        # 实际 KEY 值（从 env 加载后填入）


@dataclass
class AIProviderConfig:
    """大模型厂商配置（v2 新增，替换 v1 的 ZhipuConfig）

    WHY: 4 家厂商都用 OpenAI 兼容协议，差异只在 base_url/model/api_key。
         api_key_env 让部署时可按厂商切换环境变量（智谱 KEY / 通义 KEY 等）。

    v2.4 增强：
    - api_keys: list[APIKey]：多 KEY 池（推荐部署模式）
    - 保留 api_key_env / api_key：单 KEY 兼容（v2.3 旧配置不改动也能跑）
    """

    type: str                              # zhipu / tongyi / doubao / wenxin
    # ⭐v2.4：多 KEY 池（从环境变量读，永不入 yaml）
    api_keys: list[APIKey] = field(default_factory=list)
    # 向后兼容：单 KEY 模式（v2.3 及更早的 config.yaml）
    api_key: str = ""
    api_key_env: str = ""
    base_url: str = ""
    model: str = ""
    qpm_limit: int = 60
    max_concurrency: int = 8
    max_retries: int = 3
    retry_backoff: list[float] = field(default_factory=lambda: [1.0, 2.0, 4.0])
    request_timeout_sec: int = 30

    def get_all_keys(self) -> list[str]:
        """返回所有 KEY 列表（多 KEY 池 → 单 KEY 池 → 空）

        WHY: BaseAIProvider 启动时根据这个初始化 KEY 池。
             优先级：api_keys > api_key > 空
        """
        if self.api_keys:
            return [k.key for k in self.api_keys if k.key]
        if self.api_key:
            return [self.api_key]
        return []

    # ─── v2.6 远端配置合并 ───────────────────────────────

    #: 数值字段的合法区间。越界视为误填，回落本地值而非整行作废。
    #: WHY 要有上限：运营在多维表里手滑把「并发上限」填成 800 而不是 8，
    #: 会瞬间打爆厂商配额；有下限是因为超时填 3 秒会让所有调用必超时。
    _NUMERIC_RANGES = {
        "request_timeout_sec": (5, 300),
        "qpm_limit": (1, 1000),
        "max_concurrency": (1, 64),
    }

    #: 接口地址域名白名单。
    #: WHY: Key 与 base_url 同在一行，能改表的人可把 base_url 指向自有端点，
    #: 摄像头截图会连同 API Key 一起发过去。不在白名单只告警不拦截，
    #: 因为自建/私有化端点是合理场景，但必须在日志里留痕。
    _URL_WHITELIST = (
        "open.bigmodel.cn",          # 智谱
        "dashscope.aliyuncs.com",    # 通义
        "ark.cn-beijing.volces.com", # 豆包
        "aip.baidubce.com",          # 文心
    )

    def with_overrides(self, remote: dict[str, Any], *, local_ollama=False) -> "AIProviderConfig":
        """用远端（飞书多维表）配置生成**新实例**

        :param remote: 归一化后的远端配置，键为英文（由 feishu_business 产出）
        :return: 合并后的新 AIProviderConfig
        :raises ConfigError: 身份字段不齐或非法 —— 调用方应据此回落本地配置

        合并规则（方案定稿 §5）：

        - **身份字段全有或全无**：type / base_url / model / keys 缺任一即整行作废。
          绝不允许「模型换了但 Key 没换」这种半套状态生效。
        - **数值字段逐项回落**：空值 / 非数字 / 越界 → 该项单独用本地值，
          不影响同行的模型切换。粒度这样定是因为不能因一个调优参数手滑
          就丢掉整套模型配置。
        - **不可原地修改**：返回新实例。BaseAIProvider 在 __init__ 里就把
          OpenAI client、每 KEY 的 TokenBucket 与 Semaphore 建好了，
          改字段不会生效，必须整体重建 provider。
        """
        missing = [k for k in ("type", "base_url", "model")
                   if not str(remote.get(k) or "").strip()]
        keys = [str(k).strip() for k in (remote.get("keys") or []) if str(k).strip()]
        if not keys:
            missing.append("keys")
        if missing:
            raise ConfigError(f"远端大模型配置身份字段缺失 {missing}（全有或全无）")

        base_url = str(remote["base_url"]).strip()
        if not base_url.startswith("https://") and not (local_ollama and base_url in ("http://127.0.0.1:11434", "http://127.0.0.1:18139/v1")):
            raise ConfigError(f"远端 base_url 必须是 https：{base_url!r}")

        merged = replace(
            self,
            type=str(remote["type"]).strip(),
            base_url=base_url,
            model=str(remote["model"]).strip(),
            api_keys=[APIKey(env="<remote>", key=k) for k in keys],
            api_key="",        # 清掉单 KEY 兼容字段，避免与 api_keys 混淆
            api_key_env="",
        )
        for attr, (lo, hi) in self._NUMERIC_RANGES.items():
            raw = remote.get(attr)
            if raw is None or raw == "":
                continue                       # 留空 → 沿用本地值
            try:
                val = int(float(raw))
            except (TypeError, ValueError):
                continue                       # 非数字 → 沿用本地值
            if lo <= val <= hi:
                merged = replace(merged, **{attr: val})
            # 越界 → 沿用本地值（调用方负责告警，此处静默以免拖慢启动）
        return merged

    def url_in_whitelist(self) -> bool:
        """base_url 的域名是否在白名单内（不在则调用方告警，不拦截）"""
        try:
            host = self.base_url.split("//", 1)[1].split("/", 1)[0].split(":")[0]
        except IndexError:
            return False
        return any(host == w or host.endswith("." + w) for w in self._URL_WHITELIST)

    def get_initial_key(self) -> str:
        """启动时随机选 1 个 KEY（每个小区 1 个 KEY）

        WHY: 60+ 小区共用 N 个 KEY → 随机分摊 = 概率均分。
             同 KEY 在同一时刻被触发的概率 ≈ 1/N。
        """
        keys = self.get_all_keys()
        if not keys:
            raise ConfigError(
                f"{self.type} 未配置任何 API KEY（api_keys / api_key 均为空）"
            )
        return random.choice(keys)


@dataclass
class ScreenshotConfig:
    """RTSP / 截屏配置（v2 增强：支持 screenshot 模式）

    :param source: "camera" = ffmpeg 拉 RTSP 摄像头；
                   "screenshot" = mss 截桌面（开发/调试用）
    :param screenshot_region: None=全屏；(x, y, w, h)=指定区域
    """

    source: str = "camera"
    output_dir: str = "/tmp/ai_inspection/screenshots"
    quality: int = 2
    timeout_sec: float = 10.0
    max_consecutive_failures: int = 3
    #: v2.7 失败计数的时间窗（秒）。超过这么久没再失败，计数重新起算。
    #: WHY: 原来的计数没有时间概念 —— 频率 300s 的点位，三天里各抖一次
    #: 和 15 分钟内连挂三次，判罚完全相同，这是"点位状态不准"的主因之一。
    #: 1800s 在默认 300s 频率下约 6 次尝试，比 3 次阈值宽裕，又足够排除"昨天那次"。
    failure_window_sec: int = 1800
    screenshot_region: tuple[int, int, int, int] | None = None


@dataclass
class ScheduleConfig:
    """调度配置

    v2.3 增强：
    - default_point_freq_sec：点位无 freq 字段时使用的默认频率（兜底）
    - min_point_freq_sec：最小频率（防误配置，如"1"被解释为每秒）
    """

    interval_minutes: int = 10
    cycle_window_sec: int = 60
    default_point_freq_sec: int = 300   # 5 分钟兜底
    min_point_freq_sec: int = 10        # 最小 10 秒


@dataclass
class NotifierConfig:
    """飞书机器人推送配置"""

    enabled: bool = False
    webhook_url: str = ""
    webhook_url_env: str = "FEISHU_WEBHOOK_URL"


def default_hub_data_dir(config_path: str) -> str:
    """中台模式的本地库（配置缓存、未推送的事件、比对用的图）放在版本目录**之外**。

    远程升级装的是新目录（D:\\ai_inspection_3.0.2），只搬 config.yaml/.env/config/python。
    本地库放在版本目录里的话，升级一次就丢下还没推到中台的事件。
    放在安装目录的上一级，新旧版本共用同一份。
    """
    install = Path(config_path).resolve().parent
    shared = install.parent / "ai_inspection_hub"
    legacy = install / "data" / "hub"
    # 3.0.0 的默认位置在版本目录里。那里已经有库、新位置还没有的，继续用旧的，不丢未推送的事件。
    if not (shared / "hub.sqlite3").exists() and (legacy / "hub.sqlite3").exists():
        return str(legacy)
    return str(shared)


@dataclass
class HubConfig:
    """v3.0 巡检中台。enabled=false 时行为和 2.9 一样，直接读写飞书。"""

    enabled: bool = False
    base_url: str = "https://chat.wy-jf.com:13121/ai_inspection/v1"
    token: str = ""
    data_dir: str = ""
    cache_hours: int = 24


@dataclass
class LoggingConfig:
    """日志配置"""

    level: str = "INFO"
    file: str = ""
    max_size_mb: int = 100
    backup_count: int = 10


@dataclass
class AppConfig:
    """全局应用配置

    v2 变更：
    - zhipu: ZhipuConfig → ai_provider: AIProviderConfig
    - inspection_units: list[str] → inspection_unit: str（单值）
    """

    feishu: FeishuConfig
    ai_provider: AIProviderConfig
    screenshot: ScreenshotConfig
    schedule: ScheduleConfig
    notifier: NotifierConfig
    logging: LoggingConfig
    site_name: str = ""          # v2.7 标准地块（点位表/模型配置表/版本发布表的匹配键）
    #: v2.7 子地块。与 site_name 组成二元组，**严格精确相等**匹配点位。
    #: 空串只匹配子地块同样为空的点位 —— 宁可拉空也不要串地块：
    #: 逸天峰拆成 2 地块 / 3 地块两台机器，模糊匹配会让一台机器抢走另一台的摄像头。
    sub_plot: str = ""
    #: v2.6 config.yaml + .env 的原始大模型配置快照（**不可变**）
    #:
    #: WHY 必须单独存：热切换会把 ai_provider 整个替换成远端配置。若继续拿
    #: ai_provider 当"本地值"，第一次切换后本地基准就永久丢失了 ——
    #: 之后「状态=无效」想回滚会退到上一次的远端配置而不是 config.yaml，
    #: 数值字段"留空沿用本地值"也会变成"沿用上次远端值"。
    local_ai_provider: "AIProviderConfig | None" = None
    hub: HubConfig = field(default_factory=HubConfig)

    # ─── 地块名解析 ────────────────────────────────────────

    #: v2.6 及更早的 inspection_unit 相对地块名的专业后缀。
    #: 老安装器写的是 f"{site}秩序,{site}环境"。v2.7 已不再生成，只用于读老配置。
    _UNIT_SUFFIXES = ("秩序", "环境")

    #: v2.6 及更早 config.yaml 里的 inspection_unit（已废弃）。
    #: 保留纯粹是为了让**现场已经装好的机器**升级到 v2.7 后仍能起来：
    #: 「不写兼容分支」那条决策针对的是飞书表结构，不是别人硬盘上的 config.yaml。
    _legacy_units: list[str] = field(default_factory=list)

    def local_ai(self) -> AIProviderConfig:
        """返回本地（config.yaml + .env）的大模型配置基准

        热切换替换 ai_provider 后，这里仍返回启动时的原始值。
        """
        return self.local_ai_provider or self.ai_provider

    def resolve_site_name(self) -> tuple[str, str]:
        """确定本机的「标准地块」名，返回 (地块名, 来源说明)

        WHY 需要单独一个字段：模型配置表的主字段是「标准地块」（如 "俊发城茉莉苑"），
        而 config.yaml 存的是加了专业后缀的巡检单位（"俊发城茉莉苑秩序,俊发城茉莉苑环境"），
        两者不能直接相等匹配。

        WHY 不用前缀匹配：134 个地块里存在前缀包含关系 ——
        「俊发城芙蓉苑」是「俊发城芙蓉苑公寓」的前缀，前缀匹配会让
        "俊发城芙蓉苑公寓" 的机器同时命中两行。必须精确相等。

        优先级：
          1. config.yaml 的 site_name（安装器写入，权威）
          2. 由 inspection_units 去掉专业后缀推导（兼容 v2.5 及更早的装机，
             无需重装；推导成功时调用方应打 WARNING 提示补配置）
          3. 推导不出唯一值 → 返回空串，调用方回落本地配置
        """
        if self.site_name.strip():
            return self.site_name.strip(), "config.site_name"
        derived: set[str] = set()
        for unit in self._legacy_units:
            name = unit.strip()
            for suffix in self._UNIT_SUFFIXES:
                if name.endswith(suffix):
                    name = name[: -len(suffix)]
                    break
            if name:
                derived.add(name)
        if len(derived) == 1:
            return derived.pop(), "由 inspection_unit 去专业后缀推导（建议补 site_name）"
        return "", f"无法推导地块名（去后缀后得到 {sorted(derived)}）"

    def site(self) -> str:
        """本机标准地块名（取不到返回空串，由调用方决定怎么报错）"""
        return self.resolve_site_name()[0]

    def plot_key(self) -> tuple[str, str]:
        """本机身份二元组 (标准地块, 子地块)，点位/模型/版本三张表统一用它匹配"""
        return self.site(), self.sub_plot.strip()

    # ─── 加载入口 ──────────────────────────────────────────

    @classmethod
    def load(cls, path: str = "config.yaml") -> "AppConfig":
        """加载 + 注入环境变量 + 校验"""
        data = cls._read_yaml(path)
        cfg = cls._from_dict(data)
        if cfg.hub.enabled and not cfg.hub.data_dir:
            cfg.hub.data_dir = default_hub_data_dir(path)
        cfg.validate()
        return cfg

    # ─── YAML 读取 ──────────────────────────────────────────

    @staticmethod
    def _read_yaml(path: str) -> dict[str, Any]:
        p = Path(path)
        if not p.exists():
            raise ConfigError(f"配置文件不存在: {path}")
        try:
            with p.open("r", encoding="utf-8") as f:
                data = yaml.safe_load(f)
        except yaml.YAMLError as e:
            raise ConfigError(f"YAML 解析失败: {e}") from e
        if not isinstance(data, dict):
            raise ConfigError("配置文件根节点必须是 dict")
        return data

    # ─── 解析 ──────────────────────────────────────────────

    @classmethod
    def _from_dict(cls, data: dict[str, Any]) -> "AppConfig":
        # 飞书
        feishu_raw = data.get("feishu", {}) or {}
        tables_raw = feishu_raw.get("tables", {}) or {}
        hub_raw = data.get("hub") or {}
        hub_on = bool(hub_raw.get("enabled", False))
        if hub_on:
            token = require_env(str(hub_raw.get("token_env") or "AI_INSPECTION_MACHINE_TOKEN"))
            hub = HubConfig(
                enabled=True,
                base_url=str(hub_raw.get("base_url") or HubConfig.base_url).strip().rstrip("/"),
                token=token,
                data_dir=str(hub_raw.get("data_dir") or "").strip(),
                cache_hours=int(hub_raw.get("cache_hours", 24)),
            )
        else:
            hub = HubConfig()

        def _table(key: str, required: bool) -> str:
            value = str(tables_raw.get(key) or "").strip()
            if required and not value and not hub_on:
                raise ConfigError(f"feishu.tables.{key} 不能为空")
            return value or ("hub" if hub_on else "")

        tables = FeishuTables(
            # v2.7: units 已不参与任何查询，老 config.yaml 里还留着，缺了也不报错
            units=str(tables_raw.get("units") or "").strip(),
            points=_table("points", True),
            rules=_table("rules", True),
            records=_table("records", True),
            orders=_table("orders", True),
            # v2.6 可选：留空 = 关闭远端大模型配置，行为与 v2.5 一致
            models=str(tables_raw.get("models") or "").strip(),
            # v2.7 可选：留空 = 关闭自动升级
            releases=str(tables_raw.get("releases") or "").strip(),
            # v2.9：远程升级沿用现场的 config.yaml，里面没有这一项
            roster=str(tables_raw.get("roster") or ROSTER_TABLE_DEFAULT).strip(),
        )
        # 凭证从环境变量注入（铁柱部署时补）
        app_id_env = feishu_raw.get("app_id_env", "FEISHU_APP_ID")
        app_secret_env = feishu_raw.get("app_secret_env", "FEISHU_APP_SECRET")
        app_id = get_env(app_id_env) if hub_on else require_env(app_id_env)
        app_secret = get_env(app_secret_env) if hub_on else require_env(app_secret_env)
        # v2.5.0+ 王大人多小区: biz_app_token 可独立配置, 缺省 = app_token (兼容单小区)
        app_token = str(feishu_raw.get("app_token") or ("hub" if hub_on else "")).strip()
        if not app_token:
            raise ConfigError("feishu.app_token 不能为空")
        biz_app_token = feishu_raw.get("biz_app_token") or app_token
        feishu = FeishuConfig(
            app_token=app_token,
            biz_app_token=biz_app_token,
            app_id=app_id,
            app_secret=app_secret,
            tables=tables,
            models_app_token=str(feishu_raw.get("models_app_token") or "").strip(),
            http_timeout_sec=int(feishu_raw.get("http_timeout_sec", 15)),
            max_retries=int(feishu_raw.get("max_retries", 3)),
        )

        # AI Provider（v2 新增）
        ai_raw = data.get("ai_provider", {})
        if not ai_raw:
            raise ConfigError("ai_provider 配置缺失（v2 必填）")
        # ⭐v2.4：双模式加载
        # 模式 1（新）：api_keys: list[{env: "ZHIPU_KEY_1"}, ...]
        # 模式 2（兼容）：api_key_env: "AI_API_KEY"（单 KEY）
        # ⭐v2.6：配了 models 表时 KEY 可能整个来自飞书，本地环境变量缺失不算错。
        # 必须在这里放行，不能只放宽 validate() —— require_env 会在 _from_dict
        # 阶段就抛 ConfigError，进程连配置都加载不完，根本走不到远端降级那一步。
        # 真正的"必须有 KEY"校验在 main.resolve_ai_config 三级降级之后。
        _key_from_env = get_env if (tables.models or hub_on) else require_env
        api_keys: list[APIKey] = []
        raw_keys = ai_raw.get("api_keys")
        if raw_keys:
            for item in raw_keys:
                env_name = item.get("env") if isinstance(item, dict) else None
                if not env_name:
                    raise ConfigError(
                        f"ai_provider.api_keys 项缺少 env 字段: {item!r}"
                    )
                api_keys.append(APIKey(env=env_name, key=_key_from_env(env_name)))
        # 单 KEY 兼容模式
        api_key_env = ai_raw.get("api_key_env", "")
        api_key_value = ""
        if not api_keys and api_key_env:
            api_key_value = _key_from_env(api_key_env)
        backoff_raw = ai_raw.get("retry_backoff", [1, 2, 4])
        # 统一转成 list[float]（YAML 可能是 int）
        backoff_list: list[float] = [float(x) for x in backoff_raw]
        ai_provider = AIProviderConfig(
            type=ai_raw["type"],
            api_keys=api_keys,
            api_key=api_key_value,
            api_key_env=api_key_env,
            base_url=ai_raw["base_url"],
            model=ai_raw["model"],
            qpm_limit=int(ai_raw.get("qpm_limit", 60)),
            max_concurrency=int(ai_raw.get("max_concurrency", 8)),
            max_retries=int(ai_raw.get("max_retries", 3)),
            retry_backoff=backoff_list,
            request_timeout_sec=int(ai_raw.get("request_timeout_sec", 30)),
        )

        # 截图
        sshot_raw = data.get("screenshot", {})
        source = sshot_raw.get("source", "camera")
        if source not in ("camera", "screenshot"):
            raise ConfigError(
                f"screenshot.source 必须是 'camera' 或 'screenshot'，当前: {source!r}"
            )
        # 解析 screenshot_region：[x, y, w, h] 或 None
        region_raw = sshot_raw.get("screenshot_region")
        screenshot_region: tuple[int, int, int, int] | None
        if region_raw is None:
            screenshot_region = None
        else:
            try:
                screenshot_region = (
                    int(region_raw[0]), int(region_raw[1]),
                    int(region_raw[2]), int(region_raw[3]),
                )
            except (TypeError, ValueError, IndexError) as e:
                raise ConfigError(
                    f"screenshot.screenshot_region 格式错误: {region_raw!r}（应为 [x,y,w,h]）"
                ) from e
        screenshot = ScreenshotConfig(
            source=source,
            output_dir=sshot_raw.get("output_dir", "/tmp/ai_inspection/screenshots"),
            quality=int(sshot_raw.get("quality", 2)),
            timeout_sec=float(sshot_raw.get("timeout_sec", 10)),
            max_consecutive_failures=int(sshot_raw.get("max_consecutive_failures", 3)),
            failure_window_sec=int(sshot_raw.get("failure_window_sec", 1800)),
            screenshot_region=screenshot_region,
        )

        # 调度
        sched_raw = data.get("schedule", {})
        schedule = ScheduleConfig(
            interval_minutes=int(sched_raw.get("interval_minutes", 10)),
            cycle_window_sec=int(sched_raw.get("cycle_window_sec", 60)),
            default_point_freq_sec=int(sched_raw.get("default_point_freq_sec", 300)),
            min_point_freq_sec=int(sched_raw.get("min_point_freq_sec", 10)),
        )

        # 通知
        notif_raw = data.get("notifier", {})
        notifier = NotifierConfig(
            enabled=bool(notif_raw.get("enabled", False)),
            webhook_url=notif_raw.get("webhook_url", ""),
            webhook_url_env=notif_raw.get("webhook_url_env", "FEISHU_WEBHOOK_URL"),
        )

        # 日志
        log_raw = data.get("logging", {})
        logging_cfg = LoggingConfig(
            level=log_raw.get("level", "INFO"),
            file=log_raw.get("file", ""),
            max_size_mb=int(log_raw.get("max_size_mb", 100)),
            backup_count=int(log_raw.get("backup_count", 10)),
        )

        # v2.6 及更早的 inspection_unit（已废弃）。只读不写：v2.7 的身份是
        # site_name + sub_plot，这里读出来仅供 resolve_site_name() 给老机器兜底。
        units_raw = data.get("inspection_unit") or data.get("inspection_units")
        legacy_units: list[str] = []
        if isinstance(units_raw, list):
            legacy_units = [str(u).strip() for u in units_raw if str(u).strip()]
        elif isinstance(units_raw, str):
            # 支持逗号/中文逗号分隔
            legacy_units = [u.strip() for u in units_raw.replace("，", ",").split(",") if u.strip()]
        return cls(
            feishu=feishu,
            ai_provider=ai_provider,
            screenshot=screenshot,
            schedule=schedule,
            notifier=notifier,
            logging=logging_cfg,
            site_name=str(data.get("site_name") or "").strip(),
            sub_plot=str(data.get("sub_plot") or "").strip(),
            _legacy_units=legacy_units,
            # 同一个对象即可：AIProviderConfig 从不原地修改，只整体替换
            local_ai_provider=ai_provider,
            hub=hub,
        )

    # ─── 校验 ──────────────────────────────────────────────

    def validate(self) -> None:
        """启动期校验：任何失败都直接拒绝启动"""
        # v2.7 本机身份：标准地块必须能确定，否则点位/模型/版本三张表都匹配不上
        site, source = self.resolve_site_name()
        if not site:
            raise ConfigError(
                "site_name 不能为空（v2.7 标准地块，须与点位表「标准地块」单选值完全一致）"
            )
        if source != "config.site_name":
            log.warning(
                "site_name 未直接配置，%s → %r。建议在 config.yaml 补 site_name，"
                "推导逻辑是给 v2.6 之前的老机器兜底的，随时可能移除。",
                source, site,
            )
        # 王大人 2026-07-10 13:52 拍板 (BUG 38): 大模型API配置信息 不做任何限制
        # 不只支持 zhipu/tongyi/doubao/wenxin, 任何 OpenAI 兼容大模型
        # (Anthropic/Azure/Moonshot/Kimi/...) 都能用, 只要填对应 base_url + model + API key
        # 兜底由 src/ai_provider/base.py 的 get_ai_provider (BUG 38b 修法) 提供
        # ⭐v2.4：多 KEY / 单 KEY 两种模式都必须有可用 KEY
        # ⭐v2.6：配了 models 表时，KEY 允许在启动后从远端加载，
        # 故此处放行空 KEY 池；校验点后移到 provider 构造前（main.resolve_ai_config），
        # **不是取消校验** —— 远端也拿不到 KEY 时仍会拒绝启动。
        if self.hub.enabled:
            if not self.hub.base_url.startswith("https://"):
                raise ConfigError("hub.base_url 必须是 https")
            if not self.hub.token:
                raise ConfigError("中台机器令牌为空")
            if not 1 <= self.hub.cache_hours <= 168:
                raise ConfigError("hub.cache_hours 必须在 1 到 168 之间")
        all_keys = self.ai_provider.get_all_keys()
        if not all_keys and not (self.feishu.tables.models or self.hub.enabled):
            raise ConfigError(
                f"{self.ai_provider.type} 未配置任何 API KEY（"
                "需设置 api_keys: list 或 api_key_env）"
            )
        # BUG 38 (王大人 7/10 13:52 拍板): 不限 API KEY 长度
        # 不同厂商的 key 长度差异巨大 (Claude/Anthropic 短, OpenAI/Azure 长, 本地 Ollama 几乎无 key)
        # 任何非空字符串都接受
        if self.ai_provider.qpm_limit <= 0:
            raise ConfigError("ai_provider.qpm_limit 必须 > 0")
        if self.ai_provider.max_concurrency <= 0:
            raise ConfigError("ai_provider.max_concurrency 必须 > 0")
        if self.ai_provider.max_retries < 0:
            raise ConfigError("ai_provider.max_retries 必须 >= 0")
        # 截图
        if self.screenshot.quality < 1 or self.screenshot.quality > 31:
            raise ConfigError("screenshot.quality 必须在 1-31（ffmpeg -q:v）")
        if self.screenshot.source == "screenshot" and self.screenshot.screenshot_region is not None:
            x, y, w, h = self.screenshot.screenshot_region
            if w <= 0 or h <= 0:
                raise ConfigError("screenshot.screenshot_region 的宽高必须 > 0")
        # 调度
        if self.schedule.interval_minutes < 1:
            raise ConfigError("schedule.interval_minutes 必须 >= 1")
        if self.schedule.default_point_freq_sec < self.schedule.min_point_freq_sec:
            raise ConfigError(
                "schedule.default_point_freq_sec 必须 >= min_point_freq_sec"
            )
        # 路径父目录可创建性
        for p in [self.screenshot.output_dir, self.logging.file]:
            if not p:
                continue
            parent = Path(p).parent if Path(p).suffix else Path(p)
            try:
                parent.mkdir(parents=True, exist_ok=True)
            except OSError as e:
                raise ConfigError(f"路径不可写: {p} ({e})") from e
