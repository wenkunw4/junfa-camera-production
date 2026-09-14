"""巡检业务核心：状态机 + 去重 + 编排

WHY: 这是整个系统最核心的逻辑（架构 §1.2 五星模块）。
     状态机是纯函数，独立类以便单测覆盖率 ≥ 90%。
     业务规则集中在本模块，main.py / notifier 不允许出现
     "首次报警" "多次报警" 等字面量。
"""
from __future__ import annotations

import json
import queue
import threading
import time
from datetime import time as dtime
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from src.ai_provider import AIProvider, AIResult, AIJSONError
from src.config import AppConfig
from src.feishu_business import (
    extract_rule_code,
    get_active_points_for_site,
    get_latest_record_for_point_rule,
    get_rules_by_codes,
    get_table_revision,
)
from src.feishu_constants import (
    AI_NORMAL,
    AI_NO_IMAGE,
    AI_UNCERTAIN,
    AI_VIOLATION,
    FIELDS,
    REC_STATUS_FIRST,
    REC_STATUS_MULTI,
    REC_STATUS_NORMAL,
    RECORD_MODE_BOTH,                # v2.4.51+ 王大人
    RECORD_MODE_VIOLATION_ONLY,      # BUG 34 简化覆盖写入逻辑
    REVIEW_RECOVERED,
    REVIEW_ORDER,
    # v2.4.50+ 王大人删除了记录方式, 只用"仅记录违规"逻辑
)
from src.rtsp_capture import CaptureResult, RTSPCapture
from src.utils import (
    InspectionError,
    PointInspectionLog,
    StepLog,
    format_step_log,
    get_logger,
    is_in_work_hours,
    now_ms,
    parse_detect_region,
    parse_work_duration_hours,
    parse_work_start,
    utcnow_iso,
)

log = get_logger("inspector")


# ─── v2.7 单元格取值小工具 ──────────────────────────────────
#
# 飞书对同一个"文本"会回好几种形状：纯字符串、公式/查找引用回的
# [{"type":"text","text":...}]、单选回字符串。取值时不抹平，就会出现
# 「明明表里填了却读成空」这种最难查的问题。

def _cell_text_local(cell: Any) -> str:
    """把飞书单元格抹平成字符串（文本/单选/公式/查找引用通吃）"""
    if cell is None:
        return ""
    if isinstance(cell, str):
        return cell.strip()
    if isinstance(cell, dict):
        cell = cell.get("value", cell)
        if isinstance(cell, dict):
            return str(cell.get("text", "")).strip()
    if isinstance(cell, list):
        parts: list[str] = []
        for item in cell:
            if isinstance(item, dict):
                parts.append(str(item.get("text", "")))
            elif item is not None:
                parts.append(str(item))
        return "".join(parts).strip()
    return str(cell).strip()


def _link_text(cell: Any) -> str:
    """点位表 link 字段取 RTSP URL

    v2.7 起 link 是公式字段(20)。公式通常回纯字符串，但也会回
    [{"type":"text","text":"rtsp://..."}] —— 直接 .get() 拿到的就是个 list，
    塞给 ffmpeg 必然失败，而且报错信息完全指不到根因。
    """
    return _cell_text_local(cell)


# ─── 状态机（架构 §4）──────────────────────────────────────


class Action(Enum):
    """状态机输出动作

    v2.4.50+ 王大人新规则:
    - prev = 状态=首次报警 + 复核=空 的最新记录 (查"是否在违规中")
    - prev 存在:
        - AI 正常 → UPDATE_RECOVERED  (覆盖, 状态=首次报警, 复核=AI判断恢复正常)
        - AI 违规 → UPDATE_ORDER      (覆盖, 状态=多次报警, 复核=工单)
    - prev 不存在 (违规已结束 / 首次):
        - AI 正常 → NOOP              (不写)
        - AI 违规 → CREATE_FIRST_ALARM (新增, 状态=首次报警, 复核=空)
    """

    NOOP = "noop"
    CREATE_FIRST_ALARM = "create_first"
    CREATE_NORMAL = "create_normal"  # v2.4.51+ 王大人: 正常+违规模式, AI 正常时新增"AI判断正常"记录
    CREATE_FOLLOWUP_ALARM = "create_followup"  # v2.4.53+ 王大人: 多次报警+复核=空时新建 (不算"首次报警")
    UPDATE_RECOVERED = "update_recovered"  # 覆盖, 复核=AI判断恢复正常, 状态保持
    UPDATE_ORDER = "update_order"          # 覆盖, 状态升级=多次报警, 复核=工单


# 状态机识别的历史状态值（飞书记录"状态"字段的取值）
_PREV_STATUS_NORMAL = REC_STATUS_NORMAL   # "AI判断正常"


class InspectionStateMachine:
    """巡检状态机 (v2.4.50+ 王大人新规则)

    核心: 查 prev = "状态=首次报警 + 复核=空" 的最新记录
    - prev 存在 (违规中, 复核员还没判定):
        - AI 正常 → UPDATE_RECOVERED  (覆盖, 状态=首次报警, 复核=AI判断恢复正常)
        - AI 违规 → UPDATE_ORDER      (覆盖, 状态=多次报警, 复核=工单)
    - prev 不存在 (无违规 / 违规已结束):
        - AI 正常 → NOOP
        - AI 违规 → CREATE_FIRST_ALARM (新增, 状态=首次报警, 复核=空)

    工单表由王大人在多维表格里用自动化功能生成, 程序不写工单。
    """

    def decide(
        self,
        prev_status: str | None,
        prev_review: str | None,
        ai_status: str,
        record_mode: str = "仅违规",
    ) -> Action:
        """决策动作

        v2.4.50+ 改: 入参加 prev_review, prev_status 简化为是否"在违规中"
        v2.4.51+ 改: 入参加 record_mode, 控制"正常+违规"模式的写入策略

        王大人 v2.4.51 新规则 (按 record_mode 分支):

        1) record_mode = "正常+违规" (BOTH):
           不查历史, AI 正常/违规都新增写入:
           - AI 正常 → CREATE_NORMAL    (新增"AI判断正常"记录)
           - AI 违规 → CREATE_FIRST_ALARM (新增"首次报警"记录)

        2) record_mode = "仅违规" (VIOLATION_ONLY, 默认):
           现有 v2.4.50 写入/覆盖规则:
           - 在违规中 (prev_status=首次报警/多次报警 + 复核=空):
               - AI 正常 → UPDATE_RECOVERED (覆盖, 复核=AI判断恢复正常)
               - AI 违规 → UPDATE_ORDER     (覆盖, 复核=工单)
           - 不在违规中 (prev_status=AI判断正常 / None):
               - AI 正常 → NOOP             (不写)
               - AI 违规 → CREATE_FIRST_ALARM (新增"首次报警"记录)

        :param prev_status: 历史记录的"状态"字段值
        :param prev_review: 历史记录的"复核员判断"字段值
        :param ai_status: 本次 AI 判定的 status
        :param record_mode: 规则的"记录方式" ("仅违规" / "正常+违规")
        :return: Action
        """
        is_violation = ai_status == AI_VIOLATION

        # v2.4.51+ 王大人: "正常+违规" 模式 → 正常/违规都新增, 不查历史
        if record_mode == RECORD_MODE_BOTH:
            if is_violation:
                return Action.CREATE_FIRST_ALARM
            return Action.CREATE_NORMAL

        # "仅违规" 模式: 王大人 v2.4.53 新规则 (按 prev_status 严格区分)
        # prev_status=首次报警 + 复核=空 → 算"有符合条件的异常记录"
        #   - AI 违规 → UPDATE_ORDER (覆盖, 升级为多次报警, 复核=工单)
        #   - AI 正常 → UPDATE_RECOVERED (覆盖, 状态保持首次报警, 复核=AI判断恢复正常)
        # prev_status=多次报警 + 复核=空 → 算"没有符合条件的异常记录" (按王大人"状态=首次报警"要求)
        #   - AI 违规 → CREATE_FOLLOWUP_ALARM (新建, 状态=多次报警, 复核=空)
        #   - AI 正常 → UPDATE_RECOVERED (覆盖, 状态保持多次报警, 复核=AI判断恢复正常)
        # prev=AI判断正常/None → 新一轮
        #   - AI 违规 → CREATE_FIRST_ALARM (新建, 状态=首次报警)
        #   - AI 正常 → NOOP (不写)

        # 王大人原话 (v2.4.53): "异常记录里有异常数据 且状态=首次报警，复核员状态为空"
        if prev_status == REC_STATUS_FIRST and prev_review is None:
            # 首次报警 + 复核=空 → 覆盖
            return Action.UPDATE_ORDER if is_violation else Action.UPDATE_RECOVERED
        if prev_status == REC_STATUS_MULTI and prev_review is None:
            # 多次报警 + 复核=空 → 不算"首次报警" (王大人新规则)
            if is_violation:
                return Action.CREATE_FOLLOWUP_ALARM
            return Action.UPDATE_RECOVERED
        # 其他 (AI判断正常 / None / 已复核过的)
        if is_violation:
            return Action.CREATE_FIRST_ALARM
        return Action.NOOP


# ─── 报告/结果 dataclass ───


@dataclass
class PointResult:
    """单点位巡检结果"""

    point_id: str
    point_name: str
    action: Action
    ai_status: str | None
    error: str | None
    duration_ms: int = 0
    skipped: bool = False
    # v2.1 任务 2：携带 PointInspectionLog 供 run_cycle 累加步骤统计
    point_log: PointInspectionLog | None = None

    @classmethod
    def skipped_result(cls, point_id: str, point_name: str, reason: str) -> "PointResult":
        return cls(
            point_id=point_id,
            point_name=point_name,
            action=Action.NOOP,
            ai_status=None,
            error=reason,
            skipped=True,
        )


@dataclass
class InspectionReport:
    """一次巡检周期的报告"""

    total_points: int = 0
    normal_skipped: int = 0     # 非工作时间跳过
    first_alarm: int = 0        # 新建首次报警
    followup_alarm: int = 0     # 多次报警+复核=空 时新建 (v2.4.53+ CREATE_FOLLOWUP_ALARM)
    multi_alarm: int = 0        # 升级为多次报警
    normal_recovered: int = 0   # 恢复正常
    noop: int = 0               # 正常不写
    failed: int = 0             # 巡检失败
    duration_sec: float = 0.0
    start_time: str = field(default_factory=utcnow_iso)
    # ── v2.1 任务 2：步骤级统计（运维汇报用）────────────
    screenshot_success: int = 0
    screenshot_total: int = 0
    ai_success: int = 0
    ai_total: int = 0
    write_success: int = 0
    write_total: int = 0
    # 热重载事件（本次周期发生的）
    hot_reload_events: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_points": self.total_points,
            "normal_skipped": self.normal_skipped,
            "first_alarm": self.first_alarm,
            "multi_alarm": self.multi_alarm,
            "normal_recovered": self.normal_recovered,
            "noop": self.noop,
            "failed": self.failed,
            "duration_sec": round(self.duration_sec, 2),
            "start_time": self.start_time,
            "screenshot_success": self.screenshot_success,
            "screenshot_total": self.screenshot_total,
            "ai_success": self.ai_success,
            "ai_total": self.ai_total,
            "write_success": self.write_success,
            "write_total": self.write_total,
            "hot_reload_events": list(self.hot_reload_events),
        }


# ─── Inspector（编排器）────────────────────────────────────


def _format_cycle_summary(report: InspectionReport) -> str:
    """生成周期级汇总日志

    WHY: 运维在一块屏幕里看到 1 个周期的全部情况。
    """
    # 成功 = total - failed - skipped（中间一切顺利的）
    success = report.total_points - report.failed - report.normal_skipped
    hot_reload_part = ""
    if report.hot_reload_events:
        hot_reload_part = "\n  - 热重载: " + "; ".join(report.hot_reload_events)
    return (
        f"[cycle-summary] 巡检周期完成: "
        f"total={report.total_points} success={success} "
        f"failed={report.failed} skipped={report.normal_skipped} "
        f"dur={report.duration_sec:.1f}s\n"
        f"  - 首次报警={report.first_alarm} | 跟进报警={report.followup_alarm} | "  # v2.2 新增
        f"多次报警={report.multi_alarm} | 恢复正常={report.normal_recovered} | NOOP={report.noop}\n"
        f"  - 截图: 成功 {report.screenshot_success}/{report.screenshot_total}\n"
        f"  - AI 分析: 成功 {report.ai_success}/{report.ai_total}\n"
        f"  - 写入飞书: 成功 {report.write_success}/{report.write_total}"
        f"{hot_reload_part}"
    )


class AlarmStreakCounter:
    """按点位记「持续报警次数」：违规 +1，正常归零

    **持久化到本地**而不是只放内存：这套系统重启并不罕见 ——
    NSSM 配了崩溃自启（5 秒延迟）、升级要重启、小区机房断电更是常事。
    而「持续报警」跟的是**摄像头那边的状态**：一个点位连续违规三天、中间服务
    重启过一次，违规并没有中断，计数不该从头数。进程重启和"恢复正常"是两回事。

    陈旧数据不需要过期规则：**下一个巡检周期就会自我纠正** ——
    还在违规就继续累加（对的），已经正常就归零（对的）。

    文件放 config/ 下，和 ai_provider.cache.json 一起（那里已经是运行时状态的
    既定位置），且 deploy/apply_update.py 的搬运清单里已经包含 config/，
    升级换新目录时计数会自动跟过去。
    """

    #: 「无法判断」「无相关图像」既不加也不清零 —— 那不是"恢复正常"，
    #: 是这一轮没看清。把它当正常会错误地把连续报警打断。
    _NEUTRAL = (AI_UNCERTAIN, AI_NO_IMAGE)

    def __init__(self, path: Path | str):
        self._path = Path(path)
        self._lock = threading.Lock()
        self._counts: dict[str, int] = self._load()

    def _load(self) -> dict[str, int]:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except Exception as e:
            # 文件损坏（断电写了一半）不该挡住巡检，当空的用即可 ——
            # 下一个周期就会把真实值重新数回来
            log.warning("持续报警计数文件读失败，按空处理: %s", e)
            return {}
        if not isinstance(raw, dict):
            return {}
        return {str(k): int(v) for k, v in raw.items()
                if isinstance(v, (int, float)) and v >= 0}

    def _save(self) -> None:
        """原子写：先写临时文件再 replace，断电不会留下半个 json"""
        tmp = self._path.with_suffix(".tmp")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(self._counts, ensure_ascii=False),
                           encoding="utf-8")
            tmp.replace(self._path)
        except Exception as e:
            # 写不进去只告警：内存里的计数照常用，只是重启后会丢。
            # catch Exception 而不是 OSError —— 这是纯副作用的缓存写，
            # 它抛什么都不该冒泡到巡检循环里去（mkdir 遇到畸形路径抛的是
            # ValueError，不是 OSError，只 catch OSError 会漏）。
            log.warning("持续报警计数写盘失败（内存计数仍有效）: %s", e)

    def update(self, point_id: str, ai_status: str) -> int:
        """按本次 AI 判定推进计数，返回推进后的值

        注意归零也要写：「仅违规」模式下 AI 正常是不写记录的，但计数跟的是
        现实、不是写没写 —— 这一轮正常了，连续报警就是断了。
        """
        with self._lock:
            if ai_status in self._NEUTRAL:
                return self._counts.get(point_id, 0)
            if ai_status == AI_VIOLATION:
                self._counts[point_id] = self._counts.get(point_id, 0) + 1
            else:
                if not self._counts.get(point_id):
                    return 0                      # 本来就是 0，不用写盘
                self._counts[point_id] = 0
            self._save()
            return self._counts[point_id]

    def get(self, point_id: str) -> int:
        with self._lock:
            return self._counts.get(point_id, 0)

    def prune(self, live_point_ids: set[str]) -> None:
        """清掉已经不在点位表里的键，免得文件无限长"""
        with self._lock:
            dead = set(self._counts) - live_point_ids
            if not dead:
                return
            for k in dead:
                self._counts.pop(k, None)
            log.info("持续报警计数：清理了 %d 个已删除的点位", len(dead))
            self._save()


class Inspector:
    """巡检编排器：负责拉数据、跑点位、跑状态机、写记录/工单"""

    def __init__(
        self,
        cfg: AppConfig,
        feishu: Any,  # FeishuAPI（避免循环 import）
        ai: AIProvider,
        rtsp: RTSPCapture,
        notifier: Any | None = None,
    ):
        self._cfg = cfg
        self._feishu = feishu
        self._ai = ai
        self._rtsp = rtsp
        self._notifier = notifier
        self._sm = InspectionStateMachine()
        # v2.7: 本周期内已经报过警的"查无此规则编码"，同一个 code 只警告一次。
        # 60 个点位共用一条坏编码时，不去重就是每周期 60 行一模一样的日志。
        self._missing_rule_codes: set[str] = set()
        # v2.8 持续报警次数：按点位计数，持久化到 <安装目录>/config/ 下
        # （跨重启连续；config/ 在 apply_update 的搬运清单里，跨升级也连续）
        # 路径按 src/inspector.py → 上两级 = 安装目录，与 src/__init__.py 找
        # VERSION、main._ai_cache_path 找缓存是同一套算法。
        self._alarm_streak = AlarmStreakCounter(
            Path(__file__).resolve().parent.parent / "config" / "alarm_counters.json"
        )
        # 同一周期内同点位只跑一次（架构 §4.8 幂等性）
        self._cycle_locks: dict[str, threading.Lock] = {}
        self._cycle_locks_guard = threading.Lock()
        # ── 多维表版本检查（v2.1 热重载）────────────────
        # 缓存点位/规则表 revision（-1 = 尚未初始化）
        self._point_table_revision: int = -1
        self._rule_table_revision: int = -1
        # 缓存点位/规则数据（避免每周期重新查）
        self._points_cache: list[dict] | None = None
        # v2.3 任务 1：按 record_id 索引的点位缓存（per-point 调度用）
        self._points_cache_by_id: dict[str, dict] | None = None
        self._rules_cache: dict[str, dict] | None = None
        # v2.3 任务 1：工单去重缓存（per-point 调度复用）
        self._workorder_cache: set[str] | None = None
        # 热重载事件累计（周期汇总用）
        self._hot_reload_events: list[str] = []
        # 版本检查开关（单测可关闭）
        self._enable_hot_reload: bool = True

    # ─── 公开方法 ──────────────────────────────────────────

    def run_cycle(self) -> InspectionReport:
        """执行一次完整巡检周期"""
        t0 = time.monotonic()
        report = InspectionReport()
        # v2.7: 每周期重置"查无此规则编码"的去重集合 —— 运维改好表之后，
        # 下一周期应该重新警告一次（如果还没改好），而不是永远静默。
        self._missing_rule_codes.clear()
        # 0) 版本检查 + 热重载（v2.1）
        self._check_and_reload(report)
        report.hot_reload_events = list(self._hot_reload_events)
        # 1) 检查点位（用缓存）
        if self._points_cache is None:
            try:
                self._points_cache = get_active_points_for_site(
                    self._feishu, *self._cfg.plot_key(),
                )
                # v2.4.50+ 王大人反馈"工作时间不识别": 加详细日志
                for p in self._points_cache:
                    f = p.get("fields", {})
                    log.info(
                        "点位 %s 加载: name=%s work_start=%r work_dur=%r",
                        p.get("record_id"),
                        f.get(FIELDS.F_POINTS_NAME),
                        f.get(FIELDS.F_POINTS_WORK_START),
                        f.get(FIELDS.F_POINTS_WORK_DUR),
                    )
            except InspectionError as e:
                log.error("加载点位失败: %s", e)
                report.failed += 1
                report.duration_sec = time.monotonic() - t0
                return report
        points = self._points_cache
        report.total_points = len(points)
        if not points:
            log.info("当前没有需要巡检的点位")
            report.duration_sec = time.monotonic() - t0
            return report
        # v2.3 任务 1：同步点位 ID 索引缓存（per-point 调度复用）
        self._points_cache_by_id = {p["record_id"]: p for p in points}
        # v2.8: 点位被删掉后，计数文件里的残留键顺手清掉，免得无限长
        self._alarm_streak.prune(set(self._points_cache_by_id))

        # 3) 加载规则（用缓存）
        rule_codes = {
            extract_rule_code(p.get("fields", {}).get(FIELDS.F_POINTS_RULE))
            for p in points
        } - {""}
        if self._rules_cache is None:
            try:
                self._rules_cache = get_rules_by_codes(self._feishu, rule_codes)
            except InspectionError as e:
                log.error("加载规则失败: %s", e)
                report.failed += 1
                report.duration_sec = time.monotonic() - t0
                return report
        rules = self._rules_cache

        # v2.4.50+ 王大人: 删除了工单缓存 (工单表由王大人在多维表格里用自动化生成)
        max_workers = min(self._cfg.ai_provider.max_concurrency, len(points))
        log.info("开始巡检周期：%d 个点位，并发 %d", len(points), max_workers)
        with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="inspect") as pool:
            futures = {
                pool.submit(self._inspect_point, p, rules): p
                for p in points
            }
            for fut in as_completed(futures, timeout=self._cfg.schedule.cycle_window_sec * 2):
                point = futures[fut]
                try:
                    result = fut.result(timeout=self._cfg.schedule.cycle_window_sec)
                except Exception as e:  # 异常兜底，绝不让进程崩
                    log.exception("点位 %s 巡检异常", point.get("record_id"))
                    result = PointResult.skipped_result(
                        point.get("record_id", ""),
                        point.get("fields", {}).get(FIELDS.F_POINTS_NAME, ""),
                        f"巡检异常: {e}",
                    )
                self._accumulate(report, result)

        report.duration_sec = time.monotonic() - t0
        # v2.1 任务 2：周期汇总日志（运维一眼能读懂）
        report.hot_reload_events = list(self._hot_reload_events)
        log.info(_format_cycle_summary(report))
        log.info("巡检周期完成: %s", report.to_dict())
        return report

    # ─── 内部：多维表版本检查 + 热重载（v2.1）─────────────────

    def _check_and_reload(self, report: "InspectionReport | None" = None) -> None:
        """检查点位/规则表 revision，变化时重载缓存

        WHY: 飞书表里改了点位/规则后，无需重启进程，
             下一个周期自动用新配置。

        安全保证：
        - API 失败不丢缓存（异常吞掉，用旧缓存继续）
        - 点位变更带动规则失效（rule_ids 是从点位推导的）
        - 每次变化都重置缓存（双保险：万一 API 静默漏报也下个周期重检）
        """
        if not self._enable_hot_reload:
            return
        try:
            new_point_rev = get_table_revision(
                self._feishu, self._cfg.feishu.tables.points,
            )
            new_rule_rev = get_table_revision(
                self._feishu, self._cfg.feishu.tables.rules,
            )
        except InspectionError as e:
            log.warning("查表 revision 失败，跳过热重载: %s", e)
            return

        if new_point_rev != self._point_table_revision:
            msg = (
                f"点位表 revision 变化 ({self._point_table_revision} -> "
                f"{new_point_rev})，下次周期重载点位"
            )
            log.info(msg)
            self._points_cache = None  # 触发重载
            # 规则可能因点位变更而变（新点位引用新规则），连带失效
            self._rules_cache = None
            self._rule_table_revision = -1  # 强制下次也重检规则
            self._point_table_revision = new_point_rev
            self._hot_reload_events.append(msg)

        if new_rule_rev != self._rule_table_revision:
            msg = (
                f"规则表 revision 变化 ({self._rule_table_revision} -> "
                f"{new_rule_rev})，下次周期重载规则"
            )
            log.info(msg)
            self._rules_cache = None
            self._rule_table_revision = new_rule_rev
            self._hot_reload_events.append(msg)

    # ─── 内部：单点位工作流（架构 §2.5）──────────────────────

    def _inspect_point(
        self,
        point: dict,
        rules: dict[str, dict],
    ) -> PointResult:
        """单个点位的完整巡检流程"""
        point_id = point["record_id"]
        fields = point.get("fields", {})
        point_name = fields.get(FIELDS.F_POINTS_NAME, "")

        # 周期级幂等锁：同点位本周期只跑一次
        with self._cycle_locks_guard:
            lock = self._cycle_locks.setdefault(point_id, threading.Lock())
        if not lock.acquire(blocking=False):
            return PointResult.skipped_result(point_id, point_name, "本周期已处理过")
        try:
            return self._inspect_point_locked(
                point, point_id, point_name, fields, rules,
            )
        finally:
            lock.release()

    def _inspect_point_locked(
        self,
        point: dict,
        point_id: str,
        point_name: str,
        fields: dict,
        rules: dict[str, dict],
    ) -> PointResult:
        """拿到周期锁后的实际巡检逻辑

        v2.1 任务 2：每步记录 PointInspectionLog 状态机中的
        截图 / AI / 写入 3 步，最终一次输出运维可读的汇总行。
        v2.4.50+ 王大人: 删了 existing_order_record_ids 参数 (工单不写了)
        """
        t0 = time.monotonic()
        point_log = PointInspectionLog(
            point_id=point_id, point_name=point_name, start_ms=now_ms(),
        )

        # 1) 检查工作时间（不计入 3 步：预检阶段）
        # 飞书 list 接口不返回空字段，未设"开始时间/工作时长"的点位用默认值
        work_start_str = fields.get(FIELDS.F_POINTS_WORK_START, "")
        work_start = parse_work_start(work_start_str) if work_start_str else dtime(0, 0)
        work_dur_str = fields.get(FIELDS.F_POINTS_WORK_DUR, "")
        work_dur = parse_work_duration_hours(work_dur_str) if work_dur_str else 24
        in_work = is_in_work_hours(work_start, work_dur)
        from datetime import datetime as _dt
        _now_t = _dt.now().time()
        log.debug(
            "点位 %s 工作时间检查: work_start=%s work_dur=%dh now=%s → in_work=%s",
            point_id, work_start, work_dur, _now_t, in_work,
        )
        if not in_work:
            point_log.skipped = True
            point_log.skip_reason = "非工作时间"
            log.info(format_step_log(point_log))
            return PointResult.skipped_result(point_id, point_name, "非工作时间")

        # 2) 拿关联规则（预检阶段，不计入 3 步）
        # v2.7: 点位表的「巡检规则」是查找引用产出的**规则编码文本**，不是 record_id
        rule_code = extract_rule_code(fields.get(FIELDS.F_POINTS_RULE))
        if not rule_code or rule_code not in rules:
            reason = self._missing_rule_reason(rule_code, point_id)
            point_log.skipped = True
            point_log.skip_reason = reason
            log.info(format_step_log(point_log))
            return PointResult.skipped_result(point_id, point_name, reason)
        rule = rules[rule_code]
        prompt = rule.get("fields", {}).get(FIELDS.F_RULES_PROMPT, "")
        if not prompt:
            point_log.skipped = True
            point_log.skip_reason = "规则 Prompts 为空"
            log.info(format_step_log(point_log))
            return PointResult.skipped_result(point_id, point_name, "规则 Prompts 为空")
        # v2.4.51+ 王大人: 拿规则的"记录方式"
        record_mode = (
            rule.get("fields", {}).get(FIELDS.F_RULES_RECORD_MODE, RECORD_MODE_VIOLATION_ONLY)
            or RECORD_MODE_VIOLATION_ONLY
        )

        # 3) 步骤 1：截图
        step_t0 = time.monotonic()
        log.info("[step=1/3] 截图中: point=%s (%s)", point_id, point_name)
        # v2.7: link 已改成公式字段，可能回 [{"type":"text","text":...}] 而非纯字符串
        rtsp_url = _link_text(fields.get(FIELDS.F_POINTS_LINK))
        # v2.3 任务 2：解析检测点位（双数组多边形 → crop 矩形列表）
        detect_regions = parse_detect_region(
            fields.get(FIELDS.F_POINTS_DETECT),
        )
        if detect_regions:
            log.info(
                "[step=1/3] 检测点位: point=%s regions=%d",
                point_id, len(detect_regions),
            )
        cap = self._rtsp.capture_frame(
            point_id, rtsp_url, detect_regions=detect_regions,
            point_status=_cell_text_local(fields.get(FIELDS.F_POINTS_STATUS)),
        )
        step_ms = int((time.monotonic() - step_t0) * 1000)
        if not cap.success:
            point_log.add_step(StepLog(1, "截图", False, step_ms, f"err={cap.error}"))
            log.info(format_step_log(point_log))
            return PointResult(
                point_id=point_id, point_name=point_name,
                action=Action.NOOP, ai_status=None,
                error=cap.error, duration_ms=cap.duration_ms,
                point_log=point_log,
            )
        # 构造文件大小 KB 字符串
        size_kb = 0
        try:
            from pathlib import Path
            size_kb = Path(cap.file_path).stat().st_size // 1024 if cap.file_path else 0
        except OSError:
            pass
        point_log.add_step(StepLog(
            1, "截图", True, step_ms,
            f"file={cap.file_path} size={size_kb}KB",
        ))

        # 4) 上传飞书附件
        try:
            file_token = self._feishu.upload_file(
                self._cfg.feishu.tables.records, cap.file_path,
            )
        except Exception as e:
            log.error("点位 %s 上传附件失败: %s", point_id, e)
            point_log.add_step(StepLog(2, "上传", False, 0, f"err={e}"))
            log.info(format_step_log(point_log))
            return PointResult(
                point_id=point_id, point_name=point_name,
                action=Action.NOOP, ai_status=None,
                error=f"上传附件失败: {e}", duration_ms=cap.duration_ms,
                point_log=point_log,
            )

        # 5) 步骤 2：AI 分析
        step_t0 = time.monotonic()
        log.info(
            "[step=2/3] AI 分析中: point=%s (provider=%s)",
            point_id, getattr(self._ai, "provider_type", "?"),
        )
        ai_status_for_log = ""
        ai_result: AIResult | None = None
        try:
            ai_result = self._ai.analyze(
                self._read_image_bytes(cap.file_path), prompt, point_id=point_id,
            )
            step_ms = int((time.monotonic() - step_t0) * 1000)
            ai_status_for_log = ai_result.status
            point_log.add_step(StepLog(
                2, "AI 分析", True, step_ms,
                f"status={ai_result.status} reason={ai_result.reason[:50]}",
            ))
        except AIJSONError as e:
            # JSON 解析失败 → 保守按"正常"处理（reference 业务规则）
            log.warning("点位 %s 智谱 JSON 解析失败，按正常处理: %s", point_id, e)
            step_ms = int((time.monotonic() - step_t0) * 1000)
            ai_result = AIResult(
                status=AI_NORMAL, reason=f"JSON 解析失败: {e}", raw="",
            )
            ai_status_for_log = ai_result.status
            point_log.add_step(StepLog(
                2, "AI 分析", False, step_ms,
                f"err=JSON解析失败（已降级正常）",
            ))
        except Exception as e:
            step_ms = int((time.monotonic() - step_t0) * 1000)
            point_log.add_step(StepLog(2, "AI 分析", False, step_ms, f"err={e}"))
            log.info(format_step_log(point_log))
            return PointResult(
                point_id=point_id, point_name=point_name,
                action=Action.NOOP, ai_status=None,
                error=f"大模型调用失败: {e}", duration_ms=cap.duration_ms,
                point_log=point_log,
            )

        # 6) 查历史最新记录 (v2.5.5+ 王大人: 传 point_auto/rule_auto, 兼容新 records 表文本字段)
        # 提前算 point_auto 和 rule_auto (查历史时需要)
        point_auto = fields.get(FIELDS.F_POINTS_AUTO, "")
        rule_auto = ""
        if rule_code and rules and rule_code in rules:
            rule_auto = extract_rule_code(
                rules[rule_code].get("fields", {}).get(FIELDS.F_RULES_AUTO),
            ) or rule_code
        try:
            latest = get_latest_record_for_point_rule(
                self._feishu, point_id, rule_code,
                point_auto=point_auto, rule_auto=rule_auto,
            )
        except Exception as e:
            log.warning("点位 %s 查历史记录失败，按 NONE 处理: %s", point_id, e)
            latest = None
        prev_status = None
        prev_review: str | None = None  # v2.4.50+ 王大人新规则
        latest_record_id: str | None = None
        if latest:
            latest_record_id = latest["record_id"]
            prev_status = (latest.get("fields", {})
                           .get(FIELDS.F_REC_STATUS))
            prev_review = (latest.get("fields", {})
                           .get(FIELDS.F_REC_REVIEW))

        # 7) 状态机决策 (v2.4.50+ 改: 加 prev_review)
        action = self._sm.decide(prev_status, prev_review, ai_result.status, record_mode)

        # 7.5) v2.4.33+ 王大人: 违规时画框选图 + 上传 (独立 token)
        marked_file_token: str = ""
        from src.ai_provider.base import STATUS_VIOLATION as _SV, STATUS_UNCERTAIN as _SU
        if (
            ai_result.bboxes
            and ai_result.status in (_SV, _SU)
        ):
            marked_file_token = self._upload_marked_image(
                cap.file_path, ai_result.bboxes, point_id,
            )

        # 8) 步骤 3：写入飞书
        step_t0 = time.monotonic()
        log.info(
            "[step=3/3] 写入中: point=%s action=%s",
            point_id, action.value,
        )
        # v2.5.5 王大人: point_auto / rule_auto 已在 step 6 算过, 这里只算 unit_name
        # v2.7: 单位名直接由标准地块/子地块拼，点位表已无「巡检单位」link
        unit_name = self._resolve_unit_name(fields)
        # v2.3 任务 4：计算总耗时（亳秒）并传递给 _execute_action
        duration_ms = int((time.monotonic() - t0) * 1000)
        # v2.8: 同流水线路径 —— 场景取自点位表，计数在写之前推进
        scene = _cell_text_local(fields.get(FIELDS.F_POINTS_SCENE_CLASS))
        streak = self._alarm_streak.update(point_id, ai_result.status)
        try:
            wrote = self._execute_action(
                action=action,
                scene=scene,
                alarm_streak=streak,
                point_id=point_id,
                point_name=point_name,
                point_auto=point_auto,
                unit_name=unit_name,
                rule_id=rule_code,
                rule_auto=rule_auto,
                file_token=file_token,
                marked_file_token=marked_file_token,
                ai_result=ai_result,
                latest_record_id=latest_record_id,
                duration_ms=duration_ms,  # v2.3 任务 4
            )
            if not wrote:
                action = Action.NOOP
            step_ms = int((time.monotonic() - step_t0) * 1000)
            # v2.5.8 王大人拍板: 进程分析完上传完就删 (不管 records 写没写)
            # file_token 非空 = 原图已上传到飞书 → 删本地
            if cap.file_path and file_token:
                self._delete_screenshot(cap.file_path, point_id)
            if wrote:
                write_detail = f"record_id={latest_record_id}" if latest_record_id else "成功"
            else:
                # v2.4.50+ 王大人新规则: NOOP 只有一种, 就是"无违规历史+AI正常"
                write_detail = "跳过（无违规历史, AI 正常, 不写）"
            point_log.add_step(StepLog(3, "写入", wrote, step_ms, write_detail))
        except Exception as e:
            log.exception("点位 %s 执行动作 %s 失败: %s", point_id, action, e)
            step_ms = int((time.monotonic() - step_t0) * 1000)
            point_log.add_step(StepLog(3, "写入", False, step_ms, f"err={e}"))
            log.info(format_step_log(point_log))
            return PointResult(
                point_id=point_id, point_name=point_name,
                action=action, ai_status=ai_result.status,
                error=f"执行动作失败: {e}", duration_ms=int((time.monotonic() - t0) * 1000),
                point_log=point_log,
            )

        # duration_ms 已在步骤 3 之前计算
        point_log.end_ms = now_ms()
        point_log.final_action = action.value
        point_log.final_status = ai_status_for_log
        log.info(format_step_log(point_log))  # 汇总 + 3 步详细
        log.debug(
            "点位 %s 巡检完成: prev=%s ai=%s -> action=%s (%dms)",
            point_id, prev_status, ai_result.status, action.value, duration_ms,
        )
        return PointResult(
            point_id=point_id, point_name=point_name,
            action=action, ai_status=ai_result.status,
            error=None, duration_ms=duration_ms,
            point_log=point_log,
        )

    # ─── BUG 27+28+29+30+31+32 修复: 3 阶段流水线多点位巡检 ─────────────
    # WHY: 14 个点位串行 17 分钟太慢。
    #   BUG 24 ThreadPoolExecutor(max_workers=2) 智谱+飞书限流, 14/2=7 批 ≈ 210s。
    #   BUG 27 修法: 拆 3 阶段, 阶段 1=14 并发截图。
    #   BUG 28 修法: 阶段 2/3 改 5 并发 (王大人 7/7 14:33 拍板)
    #     - 王大人贴 10:17 日志 (BUG 23 前): 智谱 ~10 并发 + 飞书 3 并发, 14 点 46s 跑完
    #     - 智谱 5 并发绝对 OK (10+ 并发都没限流)
    #     - 飞书 5 并发 (upload + 查历史 + 写记录) 推测也 OK (3 并发无 403)
    #   BUG 29 修法: 阶段 2 纯 AI (无飞书调用), 阶段 3 飞书 + 退避重试
    #     - 王大人 7/7 14:58 找到根因: 5 个并发 get_latest_record_for_point_rule
    #       触发飞书 400 {"code":1254607,"msg":"Data not ready"} → 内部退避 3 分钟!
    #     - 阶段 2 去掉 upload + 查历史 → 纯 AI 5 并发, 不限速
    #     - 阶段 3 飞书 API (upload + 查历史 + 写记录) 加 5s 退避重试 3 次
    #   BUG 30 修法 (王大人 7/7 16:05 拍板): 飞书并发减半 5→3
    #     - 王大人 7/7 15:57 日志: 5 并发 get_latest dur 200-290s (单点 4-5 分钟)
    #     - 飞书真实并发不能稳 5, 改 3 (王大人 10:17 日志: 3 并发无 403)
    #     - get_latest_record_for_point_rule 加 30s 超时 → 超时按 NONE 处理
    #     - 1254002 "Fail" 错误也加退避 (15:54:10 recvnxixjLJRdU 撞 1254002 不在退避范围)
    #   BUG 31 修法 (王大人 7/7 17:08 拍板): 飞书并发再减半 3→2 + 60s 超时
    #     - 王大人 7/7 17:08: "14 个点位漏了 5 个, 剩余 9 个跑得挺快" → 3 并发仍超飞书阈值
    #     - 9 个点位 + 2-3 并发 = 飞书不堵塞; 14 个点位 + 5 并发 = 飞书堵塞 (15:57 200-290s)
    #     - 飞书并发 3→2 (再次减半, 王大人拍板)
    #     - get_latest 超时 30s→60s (16:57 日志: 6/14 超时 30s 太短, 全变 noop)
    #   BUG 32 修法 (王大人 7/7 18:32 拍板): 3 阶段流水线 (pipeline) 模式
    #     - 王大人 7/7 18:32: "工单急时性就体现不了了" → 分阶段并发造成第 1 个工单要等
    #       所有点位都跑完阶段 1 + 阶段 2 才到飞书 (50s+ 延迟)
    #     - 修法: 3 个 worker 各跑一阶段, 滚动执行 (sentinel None 收尾)
    #       - 截图 worker (1 路): 串行处理 14 个点位的截图
    #       - AI worker (1 路): 截图一完立刻接手, 跑 AI 分析
    #       - 飞书 worker (1 路): AI 一完立刻接手, 写飞书
    #     - 时间线 (假设 capture=2s, AI=3s, write=3s):
    #         t=0-2   点1 截图
    #         t=2-5   点1 AI + 点2 截图     (并行)
    #         t=5-8   点1 飞书 + 点2 AI + 点3 截图  (滚动)
    #         t=8     ← 点1 工单到飞书 ✓ (急时性 6 倍提升, vs BUG 31 50s)
    #         t=50    14 个点位全跑完 (与 BUG 31 持平)
    #     - 优势: 飞书 1 路 worker 永不超 1254607/1254002 限流
    #             智谱 1 路 worker 永不超限流
    #             1 个点位失败不影响其他 13 个
    #   14 个点位总耗时: ≈ 2s + 14*max(2,3,3)s ≈ 8s + 13*3s ≈ 47s (与 BUG 31 持平)
    # 关键约束 (王大人 7/7 13:50 拍板, BUG 28+29+30+31+32 再次确认):
    #   - ❌ 不动 _inspect_point / _inspect_point_locked / _execute_action
    #   - ❌ 不动 6 Action 状态机 / 飞书 API / 异常-正常+违规状态机
    #   - ❌ 不动 _cycle_locks_guard (王大人 7/6 拍板, 保护 setdefault)
    #   - ❌ 不动 BUG 18-31 修法
    #   - ❌ 不动抽帧→AI→写飞书流程顺序 (在单点位内)
    #   - ✅ BUG 32: 只改 _inspect_point_phased, 改造成 3 阶段 pipeline
    #        (各 1 worker, stage 间用 queue.Queue 衔接, sentinel None 收尾)
    #   - ✅ 1254607/1254002 退避重试 (_feishu_with_retry) 可保留 (虽然不并发, 但多一层保险)
    #   - ✅ 复用 _rtsp / _ai / _feishu / _sm / _execute_action / _read_image_bytes
    #        / _delete_screenshot / _upload_marked_image / _resolve_unit_name 作为底层调用,
    #        不修改它们的实现

    def _inspect_point_phased(
        self,
        points: list[dict],
        rules: dict[str, dict],
    ) -> int:
        """3 阶段流水线 (pipeline) 执行多点位巡检 (BUG 32 修法)

        BUG 32 (王大人 7/7 18:32 拍板): 3 个 worker 各跑一阶段, 滚动执行
        - 截图 worker (1 路): 串行处理 N 个点位的截图
        - AI worker (1 路): 截图一完立刻接手, 跑 AI 分析
        - 飞书 worker (1 路): AI 一完立刻接手, 写飞书

        时间线 (假设 capture=2s, AI=3s, write=3s):
          t=0-2    点1 截图
          t=2-5    点1 AI + 点2 截图     (并行)
          t=5-8    点1 飞书 + 点2 AI + 点3 截图  (滚动)
          t=8      ← 点1 工单到飞书 ✓ (急时性 6 倍提升, vs BUG 31 50s)
          ...
          t≈47s    14 个点位全跑完 (与 BUG 31 50s 持平)

        优势:
          - 飞书 1 路 worker 永不超 1254607/1254002 限流
          - 智谱 1 路 worker 永不超限流
          - 总耗时 ~50s (与 BUG 31 持平)
          - 第一个工单 ~8s 到飞书 (vs BUG 31 ~50s, 6 倍急时性)
          - 1 个点位失败不影响其他 13 个

        实现细节:
          - 3 个 queue.Queue 衔接 (q_capture_in → q_ai_in → q_write_in)
          - 3 个 daemon thread 各跑一阶段 (thread_name_prefix=pipeline-{capture,ai,write})
          - sentinel None 表示该 worker 收尾 (传给下一阶段让下一个 worker 也收尾)
          - 阶段内复用 BUG 29 退避重试 (上传/查历史/_execute_action 全部用 _feishu_with_retry 包裹)
          - get_latest_record_for_point_rule 加 60s 超时 (BUG 31 沿用, 不动)
          - 阶段 3 退避重试 base_delay 在生产 5s, 测试可临时改 0.1s

        严守铁律 (王大人 7/7 13:50 拍板, BUG 32 再次确认):
          - ❌ 不动 _inspect_point / _inspect_point_locked / _execute_action
          - ❌ 不动 6 Action 状态机 / 飞书 API / FIELDS / 写入覆盖逻辑
          - ❌ 不动 _cycle_locks_guard (王大人 7/6 拍板, 保护 setdefault)
          - ❌ 不动 BUG 18-31 修法
          - ❌ 不动抽帧→AI→写飞书 流程顺序 (在单点位内)
          - ✅ 只改 _inspect_point_phased 内部实现: 3 阶段 → 3 worker pipeline

        :param points: 点位列表
        :param rules: 规则缓存 (来自 _rules_cache)
        :return: 成功处理的点位个数 (成功 = 跑完阶段 3 _execute_action 写入)
        """
        if not points:
            return 0

        log.info(
            "BUG 32 修复: 3 阶段流水线 (pipeline) 执行 %d 个点位的巡检 "
            "(截图 1 路 + AI 1 路 + 飞书 1 路, 滚动执行, 第 1 工单 ~8s 到飞书, 急时性 6 倍提升)",
            len(points),
        )
        phased_t0 = time.monotonic()

        # ─── 预过滤: 跳过无 record_id / 非工作时间 / 无有效规则的点位 ───
        # 复刻 _inspect_point_locked 开头三步 (work hours / rule / prompt)
        # 这些点位不计入有效点位, 不参与 pipeline
        # v2.7: 与 run_cycle 一致，每轮重置"查无此规则编码"的去重集合
        self._missing_rule_codes.clear()
        valid_points: list[dict] = []
        for point in points:
            point_id = point.get("record_id")
            if not point_id:
                continue
            fields = point.get("fields", {})
            point_name = fields.get(FIELDS.F_POINTS_NAME, "")
            # 工作时间检查
            work_start_str = fields.get(FIELDS.F_POINTS_WORK_START, "")
            work_start = parse_work_start(work_start_str) if work_start_str else dtime(0, 0)
            work_dur_str = fields.get(FIELDS.F_POINTS_WORK_DUR, "")
            work_dur = parse_work_duration_hours(work_dur_str) if work_dur_str else 24
            if not is_in_work_hours(work_start, work_dur):
                log.info("点位 %s 跳过 (非工作时间)", point_id)
                continue
            # 规则关联检查（v2.7: 按规则编码文本，不再是 record_id）
            rule_code = extract_rule_code(fields.get(FIELDS.F_POINTS_RULE))
            if not rule_code or rule_code not in rules:
                log.info(
                    "点位 %s 跳过 (%s)", point_id,
                    self._missing_rule_reason(rule_code, point_id),
                )
                continue
            rule = rules[rule_code]
            prompt = rule.get("fields", {}).get(FIELDS.F_RULES_PROMPT, "")
            if not prompt:
                log.info("点位 %s 跳过 (规则 Prompts 为空)", point_id)
                continue
            valid_points.append(point)

        if not valid_points:
            log.info("BUG 32: %d 个点全部预过滤掉, 无需 pipeline", len(points))
            return 0

        # ─── 3 个 queue.Queue + 3 个 worker 流水线 ─────────
        # BUG 32 修法 (王大人 7/7 18:32 拍板):
        #   - q_capture_in: 主线程投入 (point, rule_code, rule, point_name, ...)
        #   - q_ai_in: 截图 worker 投入 (point, cap, rule_code, rule, ...)
        #   - q_write_in: AI worker 投入 (point, cap, ai_result, rule_code, ...)
        #   - sentinel None 在每个 worker 收尾时传给下一阶段
        log.info(
            "BUG 32 pipeline 启动: %d 个点位, 3 worker (capture/ai/write) 各 1 路, 滚动执行",
            len(valid_points),
        )

        q_capture_in: queue.Queue = queue.Queue()
        q_ai_in: queue.Queue = queue.Queue()
        q_write_in: queue.Queue = queue.Queue()

        # 阶段 3 计数 (跨 worker 共享)
        counter_lock = threading.Lock()
        triggered = 0
        failed = 0

        # ─── 阶段 1 worker: 截图 (1 路, 串行) ─────────
        # 复用 _rtsp.capture_frame, RTSP/ffmpeg 不限流 (BUG 27 保留)
        # 截图失败: 该点位跳过后续阶段, 投 None 跳过 (不投 sentinel, 让下游处理空队列)
        def _pipeline_capture_worker() -> None:
            for item in iter(q_capture_in.get, None):
                point, rule_code, rule, point_name, record_mode, point_auto, rule_auto = item
                point_id = point["record_id"]
                t_cap = time.monotonic()
                try:
                    cap = self._rtsp.capture_frame(
                        point_id,
                        # 双保险：装载处已拍平，这里再过一道 —— 点位也可能来自
                        # 缓存或测试构造，不一定都经过 get_active_points_for_site
                        _link_text(point.get("fields", {}).get(FIELDS.F_POINTS_LINK)),
                        detect_regions=parse_detect_region(
                            point.get("fields", {}).get(FIELDS.F_POINTS_DETECT),
                        ),
                        point_status=_cell_text_local(
                            point.get("fields", {}).get(FIELDS.F_POINTS_STATUS),
                        ),
                    )
                except Exception as e:  # noqa: BLE001 - 隔离点位异常
                    log.warning("BUG 32: 点位 %s 截图异常: %s", point_id, e)
                    cap = CaptureResult(
                        False, None, f"capture异常: {e}", 0,
                    )
                cap_ms = int((time.monotonic() - t_cap) * 1000)
                log.info("BUG 32: %s 截图 dur=%dms ok=%s", point_id, cap_ms, cap.success)
                # 传给 AI worker (无论成功失败都传, 下游自己判断)
                q_ai_in.put((
                    point, cap, rule_code, rule, point_name,
                    record_mode, point_auto, rule_auto,
                ))
            # 收尾: 投 sentinel 让 AI worker 也收尾
            log.info("BUG 32: 截图 worker 收尾, 投 None sentinel")
            q_ai_in.put(None)

        # ─── 阶段 2 worker: 纯 AI (1 路, 串行) ─────────
        # 复用 _ai.analyze, JSON 解析失败按 AI_NORMAL 处理 (与 _inspect_point_locked 一致)
        # AI 失败 (异常): 该点位跳过阶段 3
        def _pipeline_ai_worker() -> None:
            for item in iter(q_ai_in.get, None):
                point, cap, rule_code, rule, point_name, record_mode, point_auto, rule_auto = item
                point_id = point["record_id"]
                # 截图失败: 跳过后续
                if not cap.success:
                    # v2.7 提到 warning：截图失败在飞书上是完全无痕的
                    # （不写记录行），本地日志是唯一线索，用 info 会被淹掉。
                    log.warning(
                        "点位 %s(%s) 截图失败, 跳过 AI/写飞书: %s",
                        point_id, point_name, cap.error,
                    )
                    continue
                # v2.7: 单位名直接由点位的标准地块/子地块拼，不再走 link
                fields = point.get("fields", {})
                unit_name = self._resolve_unit_name(fields)
                prompt = rule.get("fields", {}).get(FIELDS.F_RULES_PROMPT, "")
                t_ai = time.monotonic()
                try:
                    ai_result = self._ai.analyze(
                        self._read_image_bytes(cap.file_path), prompt, point_id=point_id,
                    )
                except AIJSONError as e:
                    # 与 _inspect_point_locked 一致: JSON 解析失败按"正常"处理
                    log.warning("点位 %s 智谱 JSON 解析失败，按正常处理: %s", point_id, e)
                    ai_result = AIResult(
                        status=AI_NORMAL, reason=f"JSON 解析失败: {e}", raw="",
                    )
                except Exception as e:
                    log.error("BUG 32: 点位 %s AI 调用失败, 跳过写飞书: %s", point_id, e)
                    continue
                ai_ms = int((time.monotonic() - t_ai) * 1000)
                log.info("BUG 32: %s 纯 AI dur=%dms", point_id, ai_ms)
                duration_ms = cap.duration_ms + ai_ms
                # 传给写飞书 worker
                q_write_in.put((
                    point, cap, ai_result, rule_code, rule, point_name,
                    record_mode, point_auto, rule_auto, unit_name,
                    duration_ms,
                ))
            # 收尾: 投 sentinel 让写飞书 worker 也收尾
            log.info("BUG 32: AI worker 收尾, 投 None sentinel")
            q_write_in.put(None)

        # ─── 阶段 3 worker: 写飞书 (1 路, 串行) ─────────
        # BUG 34 修法 (王大人 7/8 10:46 拍板): 简化覆盖写入逻辑
        # WHY: 旧版 step b (get_latest) + step c (decide) + step e (_execute_action) 三步太重
        #      14 个点位 get_latest 拉全表 200-290s/单调用 → 60s 超时后全变 noop, 工单丢失
        #      decide 状态机 6 Action 分支 + _execute_action 4 个 create/update 调用
        #      → 阶段 3 总耗时 50s, 14 个点位写 2-3 轮
        # 修法: 阶段 3 改 3 步 (upload → decide_simple → write_atomic):
        #   a) upload_file (保留, 1s)
        #   b) inline decide_simple (0s): 根据 ai_status + record_mode 直接定 action
        #      - AI_NORMAL + BOTH → Action.CREATE_NORMAL
        #      - AI_NORMAL + VIOLATION_ONLY → Action.NOOP (不写)
        #      - AI_VIOLATION (任一模式) → Action.CREATE_FIRST_ALARM
        #   c) upload_marked_image (AI 违规时画框选图上传, 0.5s)
        #   d) create_record 原子 (1s): 直接调 _create_normal_record / _create_first_alarm_record
        #      替代 _execute_action (不再查 get_latest / 不调 decide / 不走覆盖 update)
        # 严守铁律 (王大人 7/8 拍板):
        #   - ❌ _inspect_point / _inspect_point_locked / _execute_action / _sm.decide 仍存在
        #   - ❌ get_latest_record_for_point_rule 不调 (但函数仍保留)
        #   - ❌ feishu_business.py / feishu_api.py / feishu_constants.py 不动
        #   - ❌ 6 Action 状态机类 Action 不动
        #   - ❌ _cycle_locks_guard / BUG 18-33 修法不动
        #   - ✅ 只在 _inspect_point_phased 写飞书 worker 内部简化
        def _pipeline_write_worker() -> None:
            nonlocal triggered, failed
            for item in iter(q_write_in.get, None):
                (
                    point, cap, ai_result, rule_code, rule, point_name,
                    record_mode, point_auto, rule_auto, unit_name,
                    duration_ms,
                ) = item
                point_id = point["record_id"]
                try:
                    # a) upload_file (退避重试 1254607/1254002)
                    t_a = time.monotonic()
                    try:
                        file_token = self._feishu_with_retry(
                            lambda: self._feishu.upload_file(
                                self._cfg.feishu.tables.records, cap.file_path,
                            ),
                        )
                    except Exception as e:
                        log.error(
                            "BUG 34: 点位 %s upload_file 失败 (重试 %d 次后仍失败), 跳过写飞书: %s",
                            point_id, self._FEISHU_DATA_NOT_READY_MAX_RETRIES, e,
                        )
                        with counter_lock:
                            failed += 1
                        continue
                    log.info("BUG 34: %s step a upload_file dur=%dms",
                             point_id, int((time.monotonic() - t_a) * 1000))
                    # b) BUG 34 inline decide_simple: 不查 get_latest / 不调 _sm.decide
                    #    直接根据 ai_status + record_mode 决定写什么 (王大人 7/8 10:46 拍板)
                    t_b = time.monotonic()
                    if ai_result.status == AI_NORMAL:
                        if record_mode == RECORD_MODE_BOTH:
                            action = Action.CREATE_NORMAL
                        else:
                            # RECORD_MODE_VIOLATION_ONLY / 其他 → 不写
                            action = Action.NOOP
                    else:
                        # AI_VIOLATION (含 STATUS_UNCERTAIN) → 任一模式都写
                        action = Action.CREATE_FIRST_ALARM
                    log.info("BUG 34: %s step b decide_simple dur=%dms action=%s",
                             point_id, int((time.monotonic() - t_b) * 1000), action.value)
                    # c) 违规时画框选图 + 上传 (退避重试 1254607/1254002)
                    marked_file_token: str = ""
                    from src.ai_provider.base import (
                        STATUS_VIOLATION as _SV, STATUS_UNCERTAIN as _SU,
                    )
                    if (
                        action == Action.CREATE_FIRST_ALARM
                        and ai_result.bboxes
                        and ai_result.status in (_SV, _SU)
                    ):
                        t_c = time.monotonic()
                        try:
                            marked_file_token = self._feishu_with_retry(
                                lambda: self._upload_marked_image(
                                    cap.file_path, ai_result.bboxes, point_id,
                                ),
                            )
                        except Exception as e:
                            # 画框图失败不阻塞主写入 (与 _inspect_point_locked 一致)
                            log.warning(
                                "BUG 34: 点位 %s 框选图上传失败 (退避重试后): %s",
                                point_id, e,
                            )
                            marked_file_token = ""
                        log.info("BUG 34: %s step c upload_marked dur=%dms",
                                 point_id, int((time.monotonic() - t_c) * 1000))
                    # v2.8: 场景直接取点位表的「巡检场景选择」；
                    # 持续报警次数按本次 AI 判定推进（违规 +1 / 正常归零）。
                    # ⭐ 计数必须在 NOOP 分支**之前**推进：仅违规模式下 AI 正常
                    # 是不写记录的，但"恢复正常"这件事照样得让计数归零 ——
                    # 计数跟的是现实，不是写没写。
                    scene = _cell_text_local(
                        point.get("fields", {}).get(FIELDS.F_POINTS_SCENE_CLASS),
                    )
                    streak = self._alarm_streak.update(point_id, ai_result.status)

                    # d) BUG 34 create_record 原子 (退避重试 1254607/1254002)
                    #    不再调 _execute_action, 直接调 _create_normal_record / _create_first_alarm_record
                    if action == Action.NOOP:
                        # BUG 34 简化: AI 正常 + 仅违规模式 → 不写
                        log.info(
                            "BUG 34: 点位 %s NOOP (AI正常 + 仅违规模式, 不写)",
                            point_id,
                        )
                        wrote = False
                    else:
                        t_d = time.monotonic()
                        try:
                            if action == Action.CREATE_NORMAL:
                                wrote = self._feishu_with_retry(
                                    lambda: self._create_normal_record(
                                        point_id=point_id,
                                        point_name=point_name,
                                        point_auto=point_auto,
                                        unit_name=unit_name,
                                        rule_auto=rule_auto,
                                        file_token=file_token,
                                        ai_result=ai_result,
                                        duration_ms=duration_ms,
                                        scene=scene,
                                        alarm_streak=streak,
                                    ),
                                )
                            else:
                                # Action.CREATE_FIRST_ALARM
                                wrote = self._feishu_with_retry(
                                    lambda: self._create_first_alarm_record(
                                        point_id=point_id,
                                        point_name=point_name,
                                        point_auto=point_auto,
                                        unit_name=unit_name,
                                        rule_auto=rule_auto,
                                        file_token=file_token,
                                        marked_file_token=marked_file_token,
                                        ai_result=ai_result,
                                        duration_ms=duration_ms,
                                        scene=scene,
                                        alarm_streak=streak,
                                    ),
                                )
                        except Exception as e:
                            log.error(
                                "BUG 34: 点位 %s create_record 失败 (退避重试后): %s",
                                point_id, e,
                            )
                            wrote = False
                        log.info("BUG 34: %s step d create_record dur=%dms wrote=%s",
                                 point_id, int((time.monotonic() - t_d) * 1000), wrote)
                    # v2.5.8 王大人拍板: 进程分析完上传完就删 (不管 records 写没写)
                    if cap.file_path and file_token:
                        self._delete_screenshot(cap.file_path, point_id)
                    with counter_lock:
                        if wrote:
                            triggered += 1
                        else:
                            # NOOP 不计为失败, 也不算触发 (与 _inspect_point_locked 一致)
                            if action != Action.NOOP:
                                failed += 1
                except Exception as e:  # noqa: BLE001 - 隔离点位异常, 不影响其他点位
                    log.exception(
                        "BUG 34: 点位 %s 写飞书整体异常, 隔离: %s",
                        point_id, e,
                    )
                    with counter_lock:
                        failed += 1
            log.info("BUG 34: 写飞书 worker 收尾")

        # ─── 启动 3 个 worker (daemon 线程, 主线程 join) ─────────
        t_cap = threading.Thread(
            target=_pipeline_capture_worker,
            name="pipeline-capture",
            daemon=True,
        )
        t_ai = threading.Thread(
            target=_pipeline_ai_worker,
            name="pipeline-ai",
            daemon=True,
        )
        t_wr = threading.Thread(
            target=_pipeline_write_worker,
            name="pipeline-write",
            daemon=True,
        )
        t_cap.start()
        t_ai.start()
        t_wr.start()

        # ─── 主线程: 准备每个点位的元信息, 投入截图 worker 的 input ─────────
        # 元信息: (point, rule_code, rule, point_name, record_mode, point_auto, rule_auto)
        # v2.7: 去掉了 unit_id —— 点位表已无「巡检单位」link，且它原本只用于
        # 判空，单位名现在由 _resolve_unit_name 从标准地块/子地块直接拼。
        for point in valid_points:
            fields = point.get("fields", {})
            point_id = point["record_id"]
            point_name = fields.get(FIELDS.F_POINTS_NAME, "")
            rule_code = extract_rule_code(fields.get(FIELDS.F_POINTS_RULE))
            rule = rules[rule_code]
            record_mode = (
                rule.get("fields", {}).get(
                    FIELDS.F_RULES_RECORD_MODE, RECORD_MODE_VIOLATION_ONLY,
                )
                or RECORD_MODE_VIOLATION_ONLY
            )
            point_auto = fields.get(FIELDS.F_POINTS_AUTO, "")
            rule_auto = extract_rule_code(
                rule.get("fields", {}).get(FIELDS.F_RULES_AUTO),
            ) or rule_code
            q_capture_in.put((
                point, rule_code, rule, point_name,
                record_mode, point_auto, rule_auto,
            ))
        # 主线程: 投 None sentinel 让截图 worker 收尾
        q_capture_in.put(None)

        # ─── 主线程: 等待 3 个 worker join ─────────
        t_cap.join()
        t_ai.join()
        t_wr.join()

        phased_dur = int(time.monotonic() - phased_t0)
        log.info(
            "BUG 34 修复完成: 3 阶段流水线 (pipeline) + 简化覆盖写入 (不查 get_latest / 不调 decide / 不调 _execute_action) "
            "执行完成 (%d 个点位: 触发 %d, 失败 %d, 总耗时 %ds; "
            "第 1 工单 ~8s 到飞书, 急时性 6 倍提升, vs BUG 31 50s)",
            len(valid_points), triggered, failed, phased_dur,
        )
        return triggered

    # BUG 29+30+31: 飞书 "Data not ready" 退避重试装饰器 (王大人 7/7 15:01 拍板 + BUG 30 16:05 拍板 + BUG 31 17:08 拍板)
    # 飞书 1254607 = "Data not ready, please try again later"
    # 飞书 1254002 = "Fail" (15:54:10 recvnxixjLJRdU 撞过, BUG 30 加上退避)
    # 根因: 5 个并发调 get_latest_record_for_point_rule 时, 飞书临时返回 400
    #       内部触发 3 分钟退避等待 → 卡住整个 14 个点位
    # 修法: 阶段 3 飞书 API (upload_file / get_latest / upload_marked / _execute_action)
    #       全部用 _feishu_with_retry 包裹, 遇 1254607/1254002 自动 5s 退避重试 3 次
    # BUG 30: 阶段 3 飞书并发减半 5→3, get_latest 加 30s 超时 (15:57 日志: 5 并发 get_latest dur 200-290s)
    # BUG 31: 阶段 3 飞书并发再减半 3→2 (17:08 拍板), get_latest 超时 30s→60s (16:57 日志 6/14 超时太短)
    # 严守铁律 (王大人 7/7 13:50):
    #   - ❌ 不动 _execute_action / 6 Action 状态机 / 飞书 API / FIELDS
    #   - ✅ 只在调用层 (阶段 3) 加重试, 不修改底层 API
    _FEISHU_DATA_NOT_READY_MAX_RETRIES = 3
    _FEISHU_DATA_NOT_READY_BASE_DELAY_SEC = 5.0
    # BUG 30+31: get_latest_record_for_point_rule 默认超时
    #   BUG 30: 15:57 日志 5 并发 get_latest dur 200-290s (单点 4-5 分钟) → 设 30s 超时
    #   BUG 31: 16:57 日志 14 个点位跑阶段 3, 6/14 超时 30s (太短), 全变 noop
    #           30s→60s (王大人 7/7 17:08 拍板)
    #   超时后按 NONE 处理 (不阻塞写入)
    _FEISHU_GET_LATEST_TIMEOUT_SEC = 60.0  # BUG 31: 30s→60s (王大人 7/7 17:08 拍板)

    def _feishu_with_retry(
        self,
        fn,
        max_retries: int | None = None,
        base_delay: float | None = None,
        timeout: float | None = None,
    ):
        """BUG 29+30+31 退避重试 + 超时: 飞书 1254607/1254002 自动 5s 重试 3 次 + 可选超时

        王大人 7/7 14:58 在日志里发现 5 个并发调用 get_latest_record_for_point_rule
        触发飞书 400 {"code":1254607,"msg":"Data not ready"} → 内部退避 3 分钟。
        修法: 阶段 3 飞书 API 全部用此方法包裹, 5s 后自动重试, 最多 3 次。

        BUG 30: 1254002 "Fail" 也加退避 (15:54:10 recvnxixjLJRdU 撞过)
        BUG 30: 加 timeout 参数 (默认 None 不限时, get_latest 传 30s)
                超时后抛 TimeoutError, 上层按 NONE 处理
        BUG 31: get_latest 超时 30s→60s (16:57 日志 6/14 超时太短, 王大人 17:08 拍板)

        :param fn: 飞书 API 调用 lambda (无参)
        :param max_retries: 最大重试次数 (默认 3)
        :param base_delay: 重试间隔秒数 (默认 5s)
        :param timeout: 单次调用超时秒数 (BUG 30, 默认 None 不限时; BUG 31 get_latest 传 60s)
                        超时后抛 concurrent.futures.TimeoutError, 上层 try/except 捕获
        :return: fn() 返回值
        :raises: 最后一次失败的异常 (非 1254607/1254002 异常直接 raise 不重试)
                 或 concurrent.futures.TimeoutError (BUG 30 超时)
        """
        if max_retries is None:
            max_retries = self._FEISHU_DATA_NOT_READY_MAX_RETRIES
        if base_delay is None:
            base_delay = self._FEISHU_DATA_NOT_READY_BASE_DELAY_SEC
        last_exc: Exception | None = None
        for attempt in range(max_retries):
            try:
                if timeout is not None:
                    # BUG 30: 用 daemon thread + threading.Event 控超时
                    #   - 不在 ThreadPoolExecutor with 块里等完成 (避免超时时仍等 fn 返回)
                    #   - daemon=True 保证主程序退出时线程被回收
                    import threading as _th
                    from concurrent.futures import TimeoutError as _FTE
                    _result_box: list = [None]
                    _exc_box: list = [None]
                    _done = _th.Event()

                    def _runner() -> None:
                        try:
                            _result_box[0] = fn()
                        except Exception as _e:  # noqa: BLE001
                            _exc_box[0] = _e
                        finally:
                            _done.set()

                    _t = _th.Thread(
                        target=_runner,
                        daemon=True,
                        name=f"feishu-retry-timeout-{attempt}",
                    )
                    _t.start()
                    if not _done.wait(timeout=timeout):
                        # 超时: 底层线程继续跑 (daemon, 主程序退出时被杀), 抛 TimeoutError
                        raise _FTE(
                            f"BUG 30: 飞书调用超时 ({timeout}s, 上层按 NONE 处理)"
                        )
                    # 拿到了结果
                    if _exc_box[0] is not None:
                        raise _exc_box[0]
                    return _result_box[0]
                return fn()
            except Exception as e:  # noqa: BLE001
                err_str = str(e)
                # BUG 30: 1254607 (Data not ready) + 1254002 (Fail) + 429 (限流) 都走退避
                is_retryable = (
                    "1254607" in err_str      # Data not ready
                    or "Data not ready" in err_str
                    or "1254002" in err_str    # Fail (BUG 30 新增)
                    or "429" in err_str        # 飞书限流 (BUG 30 新增)
                )
                last_exc = e
                if is_retryable and attempt < max_retries - 1:
                    log.warning(
                        "BUG 30: 飞书可重试错误 (%s), %.1fs 后重试 (第 %d / %d 次): %s",
                        "1254607" if "1254607" in err_str else
                        "1254002" if "1254002" in err_str else
                        "429" if "429" in err_str else "Data not ready",
                        base_delay, attempt + 1, max_retries, e,
                    )
                    time.sleep(base_delay)
                    continue
                # 非可重试错误 或 已用尽重试次数 → 抛
                raise
        # 不会到这里, 保险起见
        if last_exc is not None:
            raise last_exc
        raise RuntimeError("BUG 30: _feishu_with_retry 异常路径")

    @staticmethod
    def _resolve_unit_name(point_fields: dict) -> str:
        """记录表「巡检单位」写什么 —— v2.7 由点位的标准地块 + 子地块拼出

        原来读的是点位表「巡检单位」link 的 text_arr[0]（形如"九语林溪林泉环境"）。
        v2.7 点位表已无该字段，改成"标准地块"或"标准地块+子地块"。
        子地块为空时只写标准地块，避免出现"松云雅苑"和"松云雅苑"两种写法。
        """
        plot = _cell_text_local(point_fields.get(FIELDS.F_POINTS_PLOT))
        sub = _cell_text_local(point_fields.get(FIELDS.F_POINTS_SUBPLOT))
        if not plot:
            return ""
        return f"{plot}{sub}" if sub else plot

    def _missing_rule_reason(self, rule_code: str, point_id: str) -> str:
        """规则编码没匹配上时的跳过原因 + 每周期每编码只警告一次

        **刻意不停用点位**：查无此码是表配置错误（编码填错、规则行被删、
        规则状态改成无效），不是摄像头故障。把点位标成无效会掩盖真问题，
        修好表之后还得人工一条条改回"有效"。
        """
        if not rule_code:
            reason = "点位未填「巡检规则」（查找引用没产出规则编码）"
        else:
            reason = f"规则编码 {rule_code!r} 未匹配到有效规则"
        key = rule_code or "<空>"
        if key not in self._missing_rule_codes:
            self._missing_rule_codes.add(key)
            log.warning("%s（首个受影响点位: %s）", reason, point_id)
        return reason

    def _resolve_rule_name(self, rule_code: str, rules: dict) -> str:
        """v2.5.1 王大人: 从 rules 缓存里拿规则中文名
        rules 是 {规则编码: rule_record_dict}（v2.7 起键是编码文本，不是 record_id）
        """
        rule = rules.get(rule_code, {})
        rule_fields = rule.get("fields", {}) if isinstance(rule, dict) else {}
        # rules 表里 F_RULES_SCENE = "场景" 是中文规则名
        return str(rule_fields.get(FIELDS.F_RULES_SCENE, ""))

    # ─── 内部：执行飞书写入 ────────────────────────────────

    # BUG 34 修法 (王大人 7/8 10:46 拍板): 简化覆盖写入逻辑
    # WHY: 14 个点位 get_latest 拉全表 200-290s/单调用 (60s 超时后全变 noop) +
    #      decide 状态机 6 Action 分支 + _execute_action 4 个 create/update 调用 →
    #      阶段 3 总耗时 50s, 14 个点位写 2-3 轮, 急时性差。
    # 修法: 不查 get_latest / 不调 decide / 不调 _execute_action。
    #       阶段 3 直接根据 ai_status + record_mode 决定写什么 (3 步简化):
    #         a) upload_file (保留)
    #         b) if AI_NORMAL + BOTH → CREATE_NORMAL; if AI_NORMAL + VIOLATION_ONLY → NOOP
    #            if AI_VIOLATION → CREATE_FIRST_ALARM (任一模式都写)
    #         c) crop_region (AI 违规时保留, 不违规跳过)
    #         d) 直接调 _create_normal_record / _create_first_alarm_record (替代 _execute_action)
    # 严守铁律 (王大人 7/8 拍板):
    #   - ❌ _inspect_point / _inspect_point_locked / _execute_action / _sm.decide 仍存在, 保留不删
    #   - ❌ get_latest_record_for_point_rule / feishu_business.py / feishu_api.py 不动
    #   - ❌ 6 Action 状态机类 Action 仍存在
    #   - ❌ _cycle_locks_guard / BUG 18-33 修法不动
    #   - ✅ 只在 _inspect_point_phased 写飞书 worker 内部简化, 新增 _create_normal_record /
    #        _create_first_alarm_record 作为可复用的写入原子 (从 _execute_action 里抽出)
    def _build_record_fields(
        self,
        *,
        point_name: str,
        point_auto: str,
        unit_name: str,
        rule_auto: str,
        photo_token: str,
        ai_reason: str,
        ai_status: str,
        rec_status: str,
        duration_ms: int,
        scene: str = "",
        alarm_streak: int | None = None,
    ) -> dict:
        """拼一条巡检记录的 fields —— 写记录的**唯一**出处

        v2.8 抽出来的：原先四处各拼一遍（两个 _create_*_record 方法 +
        流水线写 worker 里两份内联），加一个字段要改四个地方，必漏一处。

        4 字段写基础表字段值 (v2.5.1 王大人):
          巡检点位 ← points.自动编号 (point_auto)
          巡检单位 ← units.单位名称 (unit_name)
          巡检规则 ← rules.规则编码 (rule_auto)
          位置 ← points.巡检点位 (point_name)
        """
        fields: dict = {
            FIELDS.F_REC_POINT: point_auto or point_name,  # 自动编号优先, 兜底 point_name
            FIELDS.F_REC_RULE: rule_auto or "",            # 规则编码
            FIELDS.F_REC_PHOTO: [{"file_token": photo_token}],
            FIELDS.F_REC_AI_REASON: ai_reason,
            FIELDS.F_REC_AI_RESULT: ai_status,
            FIELDS.F_REC_STATUS: rec_status,
            FIELDS.F_REC_DURATION: duration_ms,
            FIELDS.F_REC_LOCATION: point_name,             # 位置 = points.摄像头名称
        }
        if unit_name:
            fields[FIELDS.F_REC_UNIT] = unit_name
        if scene:
            fields[FIELDS.F_REC_SCENE] = scene
        if alarm_streak is not None:
            fields[FIELDS.F_REC_ALARM_STREAK] = alarm_streak
        return fields

    def _create_normal_record(
        self,
        point_id: str,
        point_name: str,
        point_auto: str,
        unit_name: str,
        rule_auto: str,
        file_token: str,
        ai_result: AIResult,
        duration_ms: int,
        scene: str = "",
        alarm_streak: int | None = None,
    ) -> bool:
        """BUG 34 原子: 新建"AI判断正常"记录 (v2.4.51+ 王大人 正常+违规模式)

        4 字段写基础表字段值 (v2.5.1 王大人):
          巡检点位 ← points.自动编号 (point_auto)
          巡检单位 ← units.单位名称 (unit_name)
          巡检规则 ← rules.规则编码 (rule_auto)
          位置 ← points.巡检点位 (point_name)

        :return: True=成功写入
        """
        rec_table = self._cfg.feishu.tables.records
        fields = self._build_record_fields(
            point_name=point_name, point_auto=point_auto, unit_name=unit_name,
            rule_auto=rule_auto, photo_token=file_token,
            ai_reason=ai_result.reason, ai_status=AI_NORMAL,
            rec_status=REC_STATUS_NORMAL, duration_ms=duration_ms,
            scene=scene, alarm_streak=alarm_streak,
        )
        self._feishu.create_record(rec_table, fields)
        log.info(
            "BUG 34: 点位 %s 新建AI判断正常记录 (4字段写基础表字段值)",
            point_id,
        )
        return True

    def _create_first_alarm_record(
        self,
        point_id: str,
        point_name: str,
        point_auto: str,
        unit_name: str,
        rule_auto: str,
        file_token: str,
        marked_file_token: str,
        ai_result: AIResult,
        duration_ms: int,
        scene: str = "",
        alarm_streak: int | None = None,
    ) -> bool:
        """BUG 34 原子: 新建首次报警记录 (v2.4.33+ 王大人 违规新建)

        违规新建时, 框选图替换原图 (王大人 v2.4.33+ 要求)。
        4 字段写基础表字段值 (v2.5.1 王大人):
          巡检点位 ← points.自动编号 (point_auto)
          巡检单位 ← units.单位名称 (unit_name)
          巡检规则 ← rules.规则编码 (rule_auto)
          位置 ← points.巡检点位 (point_name)

        :return: True=成功写入
        """
        rec_table = self._cfg.feishu.tables.records
        photo_token = marked_file_token or file_token
        fields = self._build_record_fields(
            point_name=point_name, point_auto=point_auto, unit_name=unit_name,
            rule_auto=rule_auto, photo_token=photo_token,
            ai_reason=ai_result.reason, ai_status=ai_result.status,
            rec_status=REC_STATUS_FIRST, duration_ms=duration_ms,
            scene=scene, alarm_streak=alarm_streak,
        )
        self._feishu.create_record(rec_table, fields)
        log.info(
            "BUG 34: 点位 %s 新建首次报警记录 (4字段写基础表字段值, 照片=框选图=%s)",
            point_id, "是" if marked_file_token else "否(原图)",
        )
        return True

    def _execute_action(
        self,
        action: Action,
        point_id: str,
        point_name: str,  # v2.5.1 王大人: 写入 F_REC_LOCATION (位置)
        point_auto: str = "",  # v2.5.1 王大人: 写入 F_REC_POINT (自动编号)
        # v2.7: 删掉了 unit_id —— 它在整个函数体里从未被读过，只是从点位表的
        # 「巡检单位」link 一路传到这里判空。该 link 字段本身已随换表消失。
        unit_name: str = "",  # v2.5.1 王大人: 写入 F_REC_UNIT (单位名称)
        rule_id: str = "",
        rule_name: str = "",  # v2.5.1 王大人: 备用 (老字段名)
        rule_auto: str = "",  # v2.5.1 王大人: 写入 F_REC_RULE (规则编码)
        file_token: str = "",
        marked_file_token: str = "",  # v2.4.33+ 王大人: 框选图 token (违规时)
        ai_result: AIResult = None,
        latest_record_id: str | None = None,
        scene: str = "",
        alarm_streak: int | None = None,
        duration_ms: int = 0,  # v2.3 任务 4：本次巡检耗时（亳秒）
    ) -> bool:
        """根据 action 执行飞书写操作

        v2.4.50+ 王大人新规则:
        - NOOP: 不写
        - CREATE_FIRST_ALARM: 新建首次报警 (状态=首次报警, 复核=空, 框选图替换原图)
        - UPDATE_RECOVERED: 覆盖 (复核=AI判断恢复正常, 保持原图)
        - UPDATE_ORDER:     覆盖 (复核=工单, 保持原图)
        工单表由王大人在多维表格里用自动化生成, 本程序不写。

        :return: True=实际写入了飞书；False=被跳过
        """
        rec_table = self._cfg.feishu.tables.records

        if action == Action.NOOP:
            log.debug("点位 %s NOOP (无违规历史, AI 正常, 不写)", point_id)
            return False

        if action == Action.CREATE_NORMAL:
            # v2.4.51+ 王大人新规则: "正常+违规"模式下, AI 正常时新建"AI判断正常"记录
            # 状态=AI判断正常, 复核=空
            # v2.5.1 王大人新规则: 4 字段写基础表的字段值 (新小区 records 表是文本字段)
            # 王大人 03:43 拍板字段映射:
            #   巡检点位 ← points.自动编号
            #   巡检单位 ← units.单位名称
            #   巡检规则 ← rules.规则编码
            #   位置 ← points.巡检点位 (即 point_name)
            # 王大人 05:23 拍板: 都用字符串 (不写 record_id 数组)
            fields = self._build_record_fields(
                point_name=point_name, point_auto=point_auto, unit_name=unit_name,
                rule_auto=rule_auto, photo_token=file_token,
                ai_reason=ai_result.reason, ai_status=AI_NORMAL,
                rec_status=REC_STATUS_NORMAL, duration_ms=duration_ms,
                scene=scene, alarm_streak=alarm_streak,
            )
            self._feishu.create_record(rec_table, fields)
            log.info("点位 %s 新建AI判断正常记录 (4字段写基础表字段值)", point_id)
            return True

        if action == Action.CREATE_FOLLOWUP_ALARM:
            # v2.4.53+ 王大人新规则: 多次报警+复核=空 时, 不算"首次报警", 新建
            # 状态=多次报警, 复核=空 (跟旧版 v2.2 决策一致)
            # v2.5.1 王大人: 4 字段写基础表字段值
            # v2.5.6 王大人: 凡是 AI 违规, 上传框选图
            photo_token = marked_file_token or file_token
            fields = self._build_record_fields(
                point_name=point_name, point_auto=point_auto, unit_name=unit_name,
                rule_auto=rule_auto, photo_token=photo_token,
            ai_reason=ai_result.reason, ai_status=ai_result.status,
                rec_status=REC_STATUS_MULTI, duration_ms=duration_ms,
                scene=scene, alarm_streak=alarm_streak,
            )
            self._feishu.create_record(rec_table, fields)
            log.info("点位 %s 新建跟进报警记录 (4字段写基础表字段值, 照片=框选图=%s)", point_id, "是" if marked_file_token else "否(原图)")
            return True

        if action == Action.CREATE_FIRST_ALARM:
            # 违规新建时, 框选图替换原图 (王大人 v2.4.33+ 要求)
            photo_token = marked_file_token or file_token
            # v2.5.1 王大人: 4 字段写基础表字段值
            fields = self._build_record_fields(
                point_name=point_name, point_auto=point_auto, unit_name=unit_name,
                rule_auto=rule_auto, photo_token=photo_token,
            ai_reason=ai_result.reason, ai_status=ai_result.status,
                rec_status=REC_STATUS_FIRST, duration_ms=duration_ms,
                scene=scene, alarm_streak=alarm_streak,
            )
            self._feishu.create_record(rec_table, fields)
            log.info("点位 %s 新建首次报警记录 (4字段写基础表字段值, 照片=框选图=%s)", point_id, "是" if marked_file_token else "否(原图)")
            return True

        if action == Action.UPDATE_RECOVERED:
            # 在违规中 + AI 判定正常 → 覆盖, 状态保持原样, 复核=AI判断恢复正常
            assert latest_record_id is not None
            update_fields = {
                FIELDS.F_REC_PHOTO: [{"file_token": file_token}],
                FIELDS.F_REC_AI_REASON: ai_result.reason,
                FIELDS.F_REC_AI_RESULT: AI_NORMAL,
                FIELDS.F_REC_REVIEW: REVIEW_RECOVERED,  # 复核=AI判断恢复正常
                FIELDS.F_REC_DURATION: duration_ms,
            }
            self._feishu.update_record(rec_table, latest_record_id, update_fields)
            log.info("点位 %s 覆盖, 状态保持原样, 复核=AI判断恢复正常", point_id)
            return True

        if action == Action.UPDATE_ORDER:
            # 在违规中 + AI 判定违规 → 覆盖, 状态升级=多次报警, 复核=工单
            # v2.4.52+ 王大人: 状态必须升级为多次报警 (v2.4.51 偷懒没改)
            # v2.5.6 王大人: 凡是 AI 违规, 上传框选图 (二次违规覆盖时也用框选图)
            assert latest_record_id is not None
            photo_token = marked_file_token or file_token
            update_fields = {
                FIELDS.F_REC_PHOTO: [{"file_token": photo_token}],
                FIELDS.F_REC_AI_REASON: ai_result.reason,
                FIELDS.F_REC_AI_RESULT: ai_result.status,
                FIELDS.F_REC_STATUS: REC_STATUS_MULTI,  # 状态升级为多次报警
                FIELDS.F_REC_REVIEW: REVIEW_ORDER,      # 复核=工单
                FIELDS.F_REC_DURATION: duration_ms,
            }
            self._feishu.update_record(rec_table, latest_record_id, update_fields)
            log.info("点位 %s 覆盖, 状态=多次报警, 复核=工单, 照片=框选图=%s", point_id, "是" if marked_file_token else "否(原图)")
            return True

        # 防御：未来新增 Action 时不要静默
        raise InspectionError(f"未实现的 Action: {action}")    # ─── 内部：辅助方法 ─────────────────────────────────────

    def _upload_marked_image(
        self,
        raw_image_path: str,
        bboxes: list,
        point_id: str,
    ) -> str:
        """v2.4.33+ 画异常点框选图 + 上传飞书附件 (王大人要求)

        :param raw_image_path: 原图路径
        :param bboxes: AI 返回的异常点框选
        :param point_id: 点位 ID (日志用)
        :return: marked_file_token, 失败返回空字符串
        """
        from src.rtsp_capture import draw_bboxes
        if not bboxes:
            return ""
        from pathlib import Path
        raw_p = Path(raw_image_path)
        if not raw_p.exists():
            log.warning("点位 %s 原图不存在, 跳过画框选图: %s", point_id, raw_image_path)
            return ""
        marked_path = str(raw_p.with_name(f"marked_{raw_p.stem}.jpg"))
        if not draw_bboxes(raw_image_path, bboxes, marked_path):
            log.warning("点位 %s 画框选图失败", point_id)
            return ""
        try:
            marked_file_token = self._feishu.upload_file(
                self._cfg.feishu.tables.records, marked_path,
            )
            log.info(
                "点位 %s 框选图已上传飞书: token=%s, bboxes=%d",
                point_id, marked_file_token[:20] if marked_file_token else "",
                len(bboxes),
            )
            try:
                Path(marked_path).unlink(missing_ok=True)
            except OSError:
                pass
            return marked_file_token or ""
        except Exception as e:
            log.error("点位 %s 框选图上传飞书失败: %s", point_id, e)
            try:
                Path(marked_path).unlink(missing_ok=True)
            except OSError:
                pass
            return ""

    @staticmethod
    def _read_image_bytes(path: str) -> bytes:
        from pathlib import Path
        return Path(path).read_bytes()

    @staticmethod
    def _delete_screenshot(file_path: str, point_id: str) -> None:
        """v2.4.13 王大人反馈：飞书写入成功后删除本地截图
        （节省监控室电脑存储空间）
        """
        from pathlib import Path
        try:
            Path(file_path).unlink(missing_ok=True)
            log.debug("点位 %s 截图已删除: %s", point_id, file_path)
        except OSError as e:
            log.warning("点位 %s 截图删除失败: %s err=%s",
                        point_id, file_path, e)

    def _accumulate(self, report: InspectionReport, result: PointResult) -> None:
        """把 PointResult 累加到 InspectionReport

        v2.1 任务 2：同时从 result.point_log 累加步骤级统计。
        步骤级统计总计数（即使点位最终失败），运维需要看到"失败发生在哪一步"。
        """
        # v2.1：先累加步骤级统计（在业务分类前，避免被 early return 跳过）
        if result.point_log is not None:
            for s in result.point_log.steps:
                if s.step == 1:
                    report.screenshot_total += 1
                    if s.success:
                        report.screenshot_success += 1
                elif s.step == 2:
                    report.ai_total += 1
                    if s.success:
                        report.ai_success += 1
                elif s.step == 3:
                    report.write_total += 1
                    if s.success:
                        report.write_success += 1

        if result.skipped:
            report.normal_skipped += 1
            return
        if result.error and result.action == Action.NOOP:
            report.failed += 1
            return
        if result.action == Action.CREATE_FIRST_ALARM:
            report.first_alarm += 1
        elif result.action == Action.CREATE_FOLLOWUP_ALARM:
            # v2.7 补漏：InspectionReport.followup_alarm 字段和
            # _execute_action 的 CREATE_FOLLOWUP_ALARM 分支都早就有了，
            # 唯独这里漏了一支 —— 多次报警新建的记录从来没进过周期报表。
            report.followup_alarm += 1
        elif result.action == Action.UPDATE_ORDER:
            # v2.4.50+ 王大人新规则: 升级为多次报警 (复核=工单)
            report.multi_alarm += 1
        elif result.action == Action.UPDATE_RECOVERED:
            # v2.4.50+ 王大人新规则: 恢复正常 (复核=AI判断恢复正常)
            report.normal_recovered += 1
        elif result.action == Action.NOOP:
            report.noop += 1
        if result.error:
            report.failed += 1
