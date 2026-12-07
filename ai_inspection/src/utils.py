"""工具层：日志 / 时间 / 异常基类 / 临时文件管理

WHY: 三个外部依赖的失败语义不同，必须用异常基类层次清晰表达
     （FeishuError / ZhipuError / RTSPError），上层做精细处理（重试 / 告警 / 跳过）。
"""
from __future__ import annotations

import logging
import os
import re
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, time as dtime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

# ─── 异常基类层级（架构 §2.7）───────────────────────────────


class InspectionError(Exception):
    """巡检系统所有异常的根基类"""


# ─── 飞书相关 ───
class FeishuError(InspectionError):
    """飞书多维表相关错误的基类"""


class FeishuAuthError(FeishuError):
    """飞书鉴权失败（401），需刷新 token"""


class FeishuRateLimitError(FeishuError):
    """飞书限流（429），按 Retry-After 退避"""


class FeishuServerError(FeishuError):
    """飞书服务端错误（5xx），可重试"""


class FeishuClientError(FeishuError):
    """飞书客户端错误（4xx 非 401/429），不可重试（如字段格式错）"""


# ─── 智谱相关 ───
class ZhipuError(InspectionError):
    """智谱 AI 相关错误的基类"""


class ZhipuRateLimitError(ZhipuError):
    """智谱限流（429）"""


class LocalModelLimitError(ZhipuRateLimitError):
    """The local client could not acquire its rate or concurrency slot."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class ZhipuTimeoutError(ZhipuError):
    """智谱请求超时"""


class ZhipuServerError(ZhipuError):
    """智谱 5xx 错误"""


class ZhipuAuthError(ZhipuError):
    """智谱 401 / API KEY 错"""


class ZhipuJSONError(ZhipuError):
    """智谱返回 JSON 解析失败（不重试）—— 保留为 v1 兼容层，新代码用 AIJSONError"""


class AIJSONError(InspectionError):
    """大模型返回 JSON 解析失败（不重试）

    WHY: v2 抽象层统一异常类型。4 家厂商共用这一个异常，
         inspector.py 只需 catch AIJSONError 即可应用保守策略。
    """


class AllKeysExhaustedError(InspectionError):
    """同厂商多 KEY 池全部失败（v2.4 新增）

    WHY: 60+ 小区部署时每小区 1 个 KEY，整个 KEY 池都触发 429/5xx
         时不应无限重试 —— 必须快速失败让调度器进入下个周期。
    """


# ─── RTSP 相关 ───
class RTSPError(InspectionError):
    """RTSP 截图相关错误的基类"""


class RTSPTimeoutError(RTSPError):
    """ffmpeg 截图超时"""


class RTSPAuthError(RTSPError):
    """RTSP 鉴权失败（用户/密码错）"""


class RTSPConnectError(RTSPError):
    """RTSP 连接失败（摄像头离线 / 网络）"""


# ─── 业务异常 ───
class ConfigError(InspectionError):
    """配置加载 / 校验失败"""


# ─── 时间工具 ───

UTC = timezone.utc
# 飞书记录中的"开始时间"字段格式如 "04:00"、"17:00"
_WORK_START_PATTERN = re.compile(r"^(\d{1,2}):(\d{2})$")


def parse_work_start(s: str) -> dtime:
    """解析"04:00" 格式字符串为 time 对象

    WHY: 点位表"开始时间"字段是 SingleSelect 但存的是字符串，
         需要单独解析为 time 与"工作时长"字段做运算。
    """
    if not s:
        raise ConfigError(f"工作开始时间不能为空: {s!r}")
    m = _WORK_START_PATTERN.match(s.strip())
    if not m:
        raise ConfigError(f"工作开始时间格式不合法: {s!r}（应为 HH:MM）")
    return dtime(int(m.group(1)), int(m.group(2)))


def parse_work_duration_hours(s: str) -> int:
    """解析"工作时长"字段（字符串如"6"或"6小时"）"""
    if not s:
        raise ConfigError(f"工作时长不能为空: {s!r}")
    # 数字 + 可选"小时"字样
    m = re.match(r"^\s*(\d+)\s*(?:小时|h|H)?\s*$", str(s))
    if not m:
        raise ConfigError(f"工作时长格式不合法: {s!r}")
    n = int(m.group(1))
    if not (1 <= n <= 24):
        raise ConfigError(f"工作时长越界（1-24）: {n}")
    return n


def is_in_work_hours(work_start: dtime, duration_h: int, now: datetime | None = None) -> bool:
    """判断当前时间是否在点位的工作时段内

    工作时段跨越午夜的场景（如 22:00 开始的 6 小时到次日 04:00）需特殊处理。
    """
    if now is None:
        now = datetime.now()

    start_minutes = work_start.hour * 60 + work_start.minute
    end_minutes = start_minutes + duration_h * 60
    now_minutes = now.hour * 60 + now.minute

    if end_minutes <= 24 * 60:
        # 不跨天
        return start_minutes <= now_minutes < end_minutes
    # 跨天：end_minutes > 1440
    wrapped_end = end_minutes - 24 * 60
    return now_minutes >= start_minutes or now_minutes < wrapped_end


def utcnow_iso() -> str:
    """当前 UTC 时间的 ISO 字符串（无微秒 + Z 后缀）"""
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


# ─── 频率解析（v2.3 任务 1）─────────────────────────────


_FREQ_PATTERN = re.compile(
    r"^\s*(\d+(?:\.\d+)?)\s*(s|sec|secs|second|seconds|m|min|mins|minute|minutes|h|hr|hour|hours)?\s*$",
    re.IGNORECASE,
)


def parse_frequency(s: Any) -> int:
    """解析频率字段为秒数

    WHY: 点位表的"频率"字段格式多样（aily 部署指南说"30"=30秒，
         王大人实际填的是"300"=300秒=5分钟），统一解析为秒数。

    支持格式：
    - 纯数字："30" / "300" / "60"（默认单位=秒）
    - 带单位："30s" / "5min" / "1h" / "1.5h"
    - 大小写不敏感

    :param s: 频率字符串 / 数字 / None
    :return: 秒数（int）
    :raises ConfigError: 解析失败 / 负数 / 0
    """
    if s is None or s == "":
        raise ConfigError("频率字段为空")
    text = str(s).strip()
    if not text:
        raise ConfigError("频率字段为空")
    m = _FREQ_PATTERN.match(text)
    if not m:
        raise ConfigError(f"频率格式不合法: {s!r}（支持 '30' / '30s' / '5min' / '1h'）")
    value = float(m.group(1))
    unit = (m.group(2) or "s").lower()
    if unit in ("s", "sec", "secs", "second", "seconds"):
        seconds = value
    elif unit in ("m", "min", "mins", "minute", "minutes"):
        seconds = value * 60
    elif unit in ("h", "hr", "hour", "hours"):
        seconds = value * 3600
    else:
        raise ConfigError(f"频率单位不支持: {unit!r}")
    seconds_int = int(seconds)
    if seconds_int <= 0:
        raise ConfigError(f"频率必须 > 0 秒: {s!r}（解析为 {seconds_int}s）")
    return seconds_int


# ─── 检测点位解析（v2.3 任务 2）─────────────────────────


def parse_detect_region(
    raw: Any,
) -> list[tuple[int, int, int, int]] | None:
    """解析检测点位字段，返回 crop 矩形列表

    WHY: 飞书点位表的"检测点位"字段存的是多边形顶点（双数组格式），
         需要转成 ffmpeg crop filter 能用的 (x, y, w, h) 矩形。

    支持格式（aily 部署指南）：
    - None / [] / "" / "[]" → None（无区域，保持向后兼容 = 全图分析）
    - 字符串 "[[(338, 330), (266, 1002), ...]]" → ast.literal_eval 后取外接矩形
    - 双数组 [[(x, y), ...]] → 每个内层数组是一个多边形 → 最小外接矩形
    - 单数组 [(x, y), ...] → 当作单个多边形

    :param raw: 多维表字段值
    :return: [(x, y, w, h), ...] 每个矩形 = 一个 crop 区域；空返回 None
    """
    if raw is None:
        return None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            import ast
            raw = ast.literal_eval(text)
        except (ValueError, SyntaxError) as e:
            log.warning(
                "检测点位字段 parse 失败: %s | raw=%s", e, text[:100],
            )
            return None
    if not raw:
        return None
    if not isinstance(raw, list):
        log.warning("检测点位字段类型不合法: %s", type(raw).__name__)
        return None

    # 兼容"单数组"：[[(x, y), ...]] 或 [(x, y), ...]
    # 如果内层第一个元素是 tuple/list of 2 numbers，当作单个多边形
    polygons: list[list] = []
    if raw and isinstance(raw[0], (list, tuple)) and len(raw[0]) >= 2:
        first_elem = raw[0]
        if isinstance(first_elem[0], (int, float)):
            # 单数组格式：[(x, y), ...]
            polygons = [raw]
        else:
            # 双数组格式：[[(x, y), ...], [(x, y), ...]]
            polygons = raw
    else:
        log.warning("检测点位字段结构不合法: %s", str(raw)[:100])
        return None

    rects: list[tuple[int, int, int, int]] = []
    for polygon in polygons:
        if not isinstance(polygon, (list, tuple)) or not polygon:
            continue
        xs: list[int] = []
        ys: list[int] = []
        for p in polygon:
            if isinstance(p, (list, tuple)) and len(p) >= 2:
                try:
                    xs.append(int(p[0]))
                    ys.append(int(p[1]))
                except (TypeError, ValueError):
                    continue
        if xs and ys:
            x_min, x_max = min(xs), max(xs)
            y_min, y_max = min(ys), max(ys)
            w = x_max - x_min
            h = y_max - y_min
            if w > 0 and h > 0:
                rects.append((x_min, y_min, w, h))
    return rects if rects else None


# ─── 临时文件管理 ───


@dataclass
class TempFile:
    """临时文件句柄：上下文管理器退出时自动清理"""

    path: Path
    auto_delete: bool = True

    def __enter__(self) -> Path:
        return self.path

    def __exit__(self, *exc: Any) -> None:
        if self.auto_delete and self.path.exists():
            try:
                self.path.unlink()
            except OSError:
                # 静默：临时文件清理失败不影响业务
                pass


def make_temp_file(output_dir: str, prefix: str = "screenshot", suffix: str = ".jpg") -> Path:
    """在指定目录生成一个临时文件路径（不实际创建文件）"""
    Path(output_dir).mkdir(parents=True, exist_ok=True)
    return Path(output_dir) / f"{prefix}_{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}{suffix}"


# ─── 日志配置 ───


def setup_logging(level: str = "INFO", log_file: str | None = None,
                  max_size_mb: int = 100, backup_count: int = 10) -> logging.Logger:
    """初始化统一日志

    WHY: 使用 RotatingFileHandler 防止日志文件无限增长；
         同时输出到 stdout（systemd journald 友好）。
    """
    root = logging.getLogger("ai_inspection")
    root.setLevel(level.upper())
    # 避免重复添加 handler
    if root.handlers:
        return root

    fmt = "%(asctime)s %(levelname)-7s [%(name)s] %(message)s"
    formatter = logging.Formatter(fmt, datefmt="%Y-%m-%d %H:%M:%S")

    # stdout
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(formatter)
    root.addHandler(sh)

    # 文件（可选）
    if log_file:
        log_path = Path(log_file)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        fh = RotatingFileHandler(
            log_path, maxBytes=max_size_mb * 1024 * 1024,
            backupCount=backup_count, encoding="utf-8",
        )
        fh.setFormatter(formatter)
        root.addHandler(fh)

    return root


def get_logger(name: str) -> logging.Logger:
    """获取子 logger"""
    return logging.getLogger(f"ai_inspection.{name}")


# 本模块 logger（在 get_logger 定义后才能使用）
log = get_logger("utils")


# ─── 环境变量工具 ───


def require_env(name: str) -> str:
    """读取必填环境变量，缺失时抛 ConfigError"""
    val = os.environ.get(name, "").strip()
    if not val:
        raise ConfigError(f"环境变量未设置: {name}")
    return val


def get_env(name: str, default: str = "") -> str:
    """读取可选环境变量，缺失返回默认值"""
    return os.environ.get(name, default).strip()


# ─── 限流通用工具 ───


def compute_backoff(attempt: int, base: float = 1.0,
                    max_delay: float = 30.0, jitter_ratio: float = 0.1) -> float:
    """指数退避 + 抖动

    WHY: 加 jitter 避免多个失败请求同时重试造成雪崩。
    """
    import random
    delay = min(base * (2 ** attempt), max_delay)
    jitter = random.uniform(0, delay * jitter_ratio)
    return delay + jitter


# ─── 结构化日志数据类型（v2.1 任务 2）─────────────────────────


@dataclass
class StepLog:
    """单步执行结果（用于结构化日志）

    WHY: 王大人运维需求：一眼看出每个点位 3 步状态（截图/AI/写入）的
         成败和耗时。StepLog 是不可变记录，存到 PointInspectionLog.steps。

    :param step: 步号 (1=截图, 2=AI, 3=写入)
    :param name: 步骤名称（"截图" / "AI 分析" / "写入飞书"）
    :param success: 是否成功
    :param duration_ms: 耗时（毫秒）
    :param detail: 详情（file_path / status / record_id / err）
    :param extra: 额外信息（可选）
    """

    step: int
    name: str
    success: bool
    duration_ms: int
    detail: str = ""
    extra: dict = field(default_factory=dict)


@dataclass
class PointInspectionLog:
    """单点位完整巡检日志（3 步 + 汇总）

    WHY: 运维看日志能直接读懂一个点位发生了什么。运维优先于机器友好。
    """

    point_id: str
    point_name: str
    steps: list[StepLog] = field(default_factory=list)
    final_action: str = ""         # 状态机输出的动作
    final_status: str = ""         # 正常/违规/无法判断/无相关图像
    skipped: bool = False
    skip_reason: str = ""
    start_ms: int = 0
    end_ms: int = 0

    def add_step(self, step: StepLog) -> None:
        """添加一步执行结果"""
        self.steps.append(step)

    def total_duration_ms(self) -> int:
        """点位总耗时"""
        if self.end_ms and self.start_ms:
            return self.end_ms - self.start_ms
        # 备选：按各步求和
        return sum(s.duration_ms for s in self.steps)

    def summary_line(self) -> str:
        """生成点位行汇总（运维可肉眼读）

        格式：
        [point-summary] P-001 地下车库入口 | 截图=✓ 15ms | AI=✓ 违规 1234ms | 写入=✓ 89ms | 动作=CREATE_FIRST_ALARM | 总=1338ms
        """
        if self.skipped:
            return (
                f"[point-summary] {self.point_id} {self.point_name} | "
                f"跳过: {self.skip_reason} | 总=0ms"
            )

        def _fmt_step(target_step: int) -> str:
            s = next((x for x in self.steps if x.step == target_step), None)
            if s is None:
                return "⏭ 跳过"
            mark = "✓" if s.success else "✗"
            return f"{mark} {s.detail}".strip()

        # 点位名取前面 8 个字符避免过长
        short_name = (self.point_name or "")[:8]
        action = self.final_action or "N/A"
        total = self.total_duration_ms()
        return (
            f"[point-summary] {self.point_id} {short_name} | "
            f"截图={_fmt_step(1)} | AI={_fmt_step(2)} | "
            f"写入={_fmt_step(3)} | 动作={action} | 总={total}ms"
        )


def now_ms() -> int:
    """当前时间的毫秒数（单调递增不推荐，使用 wall clock）"""
    return int(time.time() * 1000)


def format_step_log(log_entry: PointInspectionLog) -> str:
    """把 PointInspectionLog 格式化成运维友好的多行字符串

    输出：
    - 每个 step 一行（步骤状态 + point_id + 详情 + 耗时）
    - 最后一行：点位汇总

    运维一眼能看懂：「这个点位截图失败 → AI 跳过 → 写入跳过」。
    """
    lines: list[str] = []
    for s in log_entry.steps:
        verb = "成功" if s.success else "失败"
        lines.append(
            f"[step={s.step}/3] {s.name}{verb}: "
            f"point={log_entry.point_id} {s.detail} dur={s.duration_ms}ms"
        )
    lines.append(log_entry.summary_line())
    return "\n".join(lines)
