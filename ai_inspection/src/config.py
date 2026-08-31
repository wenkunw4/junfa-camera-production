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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from src.utils import ConfigError, require_env


# ─── 子配置 dataclass ──────────────────────────────────────


@dataclass
class FeishuTables:
    """5 张表的 table_id"""

    units: str
    points: str
    rules: str
    records: str
    orders: str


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
    inspection_units: list[str]  # v2.4.14 王大人：支持多小区
    screenshot: ScreenshotConfig
    schedule: ScheduleConfig
    notifier: NotifierConfig
    logging: LoggingConfig

    # ─── 加载入口 ──────────────────────────────────────────

    @classmethod
    def load(cls, path: str = "config.yaml") -> "AppConfig":
        """加载 + 注入环境变量 + 校验"""
        data = cls._read_yaml(path)
        cfg = cls._from_dict(data)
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
        feishu_raw = data.get("feishu", {})
        tables_raw = feishu_raw.get("tables", {})
        tables = FeishuTables(
            units=tables_raw["units"],
            points=tables_raw["points"],
            rules=tables_raw["rules"],
            records=tables_raw["records"],
            orders=tables_raw["orders"],
        )
        # 凭证从环境变量注入（铁柱部署时补）
        app_id = require_env(feishu_raw.get("app_id_env", "FEISHU_APP_ID"))
        app_secret = require_env(feishu_raw.get("app_secret_env", "FEISHU_APP_SECRET"))
        # v2.5.0+ 王大人多小区: biz_app_token 可独立配置, 缺省 = app_token (兼容单小区)
        biz_app_token = feishu_raw.get("biz_app_token") or feishu_raw["app_token"]
        feishu = FeishuConfig(
            app_token=feishu_raw["app_token"],
            biz_app_token=biz_app_token,
            app_id=app_id,
            app_secret=app_secret,
            tables=tables,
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
        api_keys: list[APIKey] = []
        raw_keys = ai_raw.get("api_keys")
        if raw_keys:
            for item in raw_keys:
                env_name = item.get("env") if isinstance(item, dict) else None
                if not env_name:
                    raise ConfigError(
                        f"ai_provider.api_keys 项缺少 env 字段: {item!r}"
                    )
                api_keys.append(APIKey(env=env_name, key=require_env(env_name)))
        # 单 KEY 兼容模式
        api_key_env = ai_raw.get("api_key_env", "")
        api_key_value = ""
        if not api_keys and api_key_env:
            api_key_value = require_env(api_key_env)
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

        # 巡检单位（v2.4.14 王大人：支持多小区 — list 或逗号分隔）
        units_raw = data.get("inspection_unit") or data.get("inspection_units")
        inspection_units: list[str] = []
        if isinstance(units_raw, list):
            inspection_units = [str(u).strip() for u in units_raw if str(u).strip()]
        elif isinstance(units_raw, str):
            # 支持逗号/中文逗号分隔
            inspection_units = [u.strip() for u in units_raw.replace("，", ",").split(",") if u.strip()]
        return cls(
            feishu=feishu,
            ai_provider=ai_provider,
            inspection_units=inspection_units,
            screenshot=screenshot,
            schedule=schedule,
            notifier=notifier,
            logging=logging_cfg,
        )

    # ─── 校验 ──────────────────────────────────────────────

    def validate(self) -> None:
        """启动期校验：任何失败都直接拒绝启动"""
        if not self.inspection_units:
            raise ConfigError(
                "inspection_unit 不能为空（v2.4.14 多小区：list 或逗号分隔字符串）"
            )
        # 王大人 2026-07-10 13:52 拍板 (BUG 38): 大模型API配置信息 不做任何限制
        # 不只支持 zhipu/tongyi/doubao/wenxin, 任何 OpenAI 兼容大模型
        # (Anthropic/Azure/Moonshot/Kimi/...) 都能用, 只要填对应 base_url + model + API key
        # 兜底由 src/ai_provider/base.py 的 get_ai_provider (BUG 38b 修法) 提供
        # ⭐v2.4：多 KEY / 单 KEY 两种模式都必须有可用 KEY
        all_keys = self.ai_provider.get_all_keys()
        if not all_keys:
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
