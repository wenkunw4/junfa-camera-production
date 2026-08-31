"""巡检业务核心：状态机 + 去重 + 编排

WHY: 这是整个系统最核心的逻辑（架构 §1.2 五星模块）。
     状态机是纯函数，独立类以便单测覆盖率 ≥ 90%。
     业务规则集中在本模块，main.py / notifier 不允许出现
     "首次报警" "多次报警" 等字面量。
"""
from __future__ import annotations

import threading
import time
from datetime import time as dtime
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from src.ai_provider import AIProvider, AIResult, AIJSONError
from src.config import AppConfig
from src.feishu_business import (
    get_active_points_for_units,
    get_existing_workorder_record_ids,
    get_latest_record_for_point_rule,
    get_rules_by_ids,
    get_table_revision,
)
from src.feishu_constants import (
    AI_NORMAL,
    AI_VIOLATION,
    FIELDS,
    REC_STATUS_FIRST,
    REC_STATUS_MULTI,
    REC_STATUS_NORMAL,
    RECORD_MODE_BOTH,
    RECORD_MODE_VIOLATION_ONLY,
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


# ─── 状态机（架构 §4）──────────────────────────────────────


class Action(Enum):
    """状态机输出动作"""

    NOOP = "noop"
    CREATE_FIRST_ALARM = "create_first"
    CREATE_FOLLOWUP_ALARM = "create_followup"  # v2.2 王大人决策：工单已发后再次异常写新条目
    UPDATE_MULTI_ALARM = "update_multi"
    UPDATE_NORMAL = "update_normal"


# 状态机识别的历史状态值（飞书记录"状态"字段的取值）
_PREV_STATUS_NORMAL = REC_STATUS_NORMAL   # "AI判断正常"


class InspectionStateMachine:
    """巡检状态机（纯函数 + 9 个 case）

    状态转换表（架构 §4.2 / v2.2 王大人决策）：
    | 当前状态          | AI判定 | 动作                      |
    |-------------------|--------|--------------------------|
    | NONE              | 正常   | NOOP                     |
    | NONE              | 违规   | CREATE_FIRST_ALARM       |
    | 首次报警          | 正常   | UPDATE_NORMAL            |
    | 首次报警          | 违规   | UPDATE_MULTI_ALARM       |
    | 多次报警          | 正常   | UPDATE_NORMAL            |
    | 多次报警          | 违规   | CREATE_FOLLOWUP_ALARM ⭐  |
    | AI判断正常        | 正常   | NOOP                     |
    | AI判断正常        | 违规   | CREATE_FIRST_ALARM       |

    v2.2 业务规则变更（王大人）：
    - 多次报警 + 违规时，工单已发 → 写新条目（不覆盖多次报警那条）
    - 状态仍记 REC_STATUS_MULTI（多次报警），便于后续回溯历史
    """

    def decide(self, prev_status: str | None, ai_status: str) -> Action:
        """决策动作

        :param prev_status: 历史记录的"状态"字段值；None 表示无历史
        :param ai_status: 本次 AI 判定的 status
        :return: Action
        """
        # 保守策略：只有 "违规" 算违规；其他（正常/无法判断/无相关图像）都算正常
        is_violation = ai_status == AI_VIOLATION

        # 边界 1: 没有历史记录
        if prev_status is None:
            return Action.CREATE_FIRST_ALARM if is_violation else Action.NOOP

        # 边界 2: 当前是 "AI判断正常"（业务上认定上一轮已结束）
        if prev_status == _PREV_STATUS_NORMAL:
            if is_violation:
                return Action.CREATE_FIRST_ALARM  # 开新一轮
            return Action.NOOP  # 一直正常，不写

        # 边界 3: 当前是 "首次报警" 或 "多次报警"（违规中）
        if is_violation:
            # v2.2 王大人决策：多次报警后再次违规（工单已发）→ 写新条目，不覆盖
            if prev_status == REC_STATUS_MULTI:
                return Action.CREATE_FOLLOWUP_ALARM
            # 首次报警 + 违规（首次升级）→ 覆盖原记录
            return Action.UPDATE_MULTI_ALARM
        return Action.UPDATE_NORMAL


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
    followup_alarm: int = 0     # v2.2 新增：多次报警后再次违规写新条目（跟进报警）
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
            "followup_alarm": self.followup_alarm,  # v2.2 新增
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
        # 0) 版本检查 + 热重载（v2.1）
        self._check_and_reload(report)
        report.hot_reload_events = list(self._hot_reload_events)
        # 1) 检查点位（用缓存）
        if self._points_cache is None:
            try:
                self._points_cache = get_active_points_for_units(
                    self._feishu, self._cfg.inspection_units,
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

        # 3) 加载规则（用缓存）
        rule_ids = list({
            self._extract_link_id(p.get("fields", {}).get(FIELDS.F_POINTS_RULE))
            for p in points
        } - {None})
        if self._rules_cache is None:
            try:
                self._rules_cache = get_rules_by_ids(self._feishu, rule_ids)
            except InspectionError as e:
                log.error("加载规则失败: %s", e)
                report.failed += 1
                report.duration_sec = time.monotonic() - t0
                return report
        rules = self._rules_cache

        # 4) 加载工单去重缓存
        try:
            existing_order_record_ids = get_existing_workorder_record_ids(self._feishu)
        except InspectionError as e:
            log.warning("加载工单缓存失败，降级为空集: %s", e)
            existing_order_record_ids = set()

        # 5) 并发跑点位
        max_workers = min(self._cfg.ai_provider.max_concurrency, len(points))
        log.info("开始巡检周期：%d 个点位，并发 %d", len(points), max_workers)
        with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="inspect") as pool:
            futures = {
                pool.submit(self._inspect_point, p, rules, existing_order_record_ids): p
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
        existing_order_record_ids: set[str],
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
                point, point_id, point_name, fields, rules, existing_order_record_ids,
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
        existing_order_record_ids: set[str],
    ) -> PointResult:
        """拿到周期锁后的实际巡检逻辑

        v2.1 任务 2：每步记录 PointInspectionLog 状态机中的
        截图 / AI / 写入 3 步，最终一次输出运维可读的汇总行。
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
        if not is_in_work_hours(work_start, work_dur):
            point_log.skipped = True
            point_log.skip_reason = "非工作时间"
            log.info(format_step_log(point_log))
            return PointResult.skipped_result(point_id, point_name, "非工作时间")

        # 2) 拿关联规则（预检阶段，不计入 3 步）
        rule_id = self._extract_link_id(fields.get(FIELDS.F_POINTS_RULE))
        if not rule_id or rule_id not in rules:
            point_log.skipped = True
            point_log.skip_reason = "未关联有效规则"
            log.info(format_step_log(point_log))
            return PointResult.skipped_result(point_id, point_name, "未关联有效规则")
        rule = rules[rule_id]
        prompt = rule.get("fields", {}).get(FIELDS.F_RULES_PROMPT, "")
        if not prompt:
            point_log.skipped = True
            point_log.skip_reason = "规则 Prompts 为空"
            log.info(format_step_log(point_log))
            return PointResult.skipped_result(point_id, point_name, "规则 Prompts 为空")

        # 3) 步骤 1：截图
        step_t0 = time.monotonic()
        log.info("[step=1/3] 截图中: point=%s (%s)", point_id, point_name)
        rtsp_url = fields.get(FIELDS.F_POINTS_LINK, "")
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
            point_id, self._ai._cfg.type,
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

        # 6) 查历史最新记录
        try:
            latest = get_latest_record_for_point_rule(self._feishu, point_id, rule_id)
        except Exception as e:
            log.warning("点位 %s 查历史记录失败，按 NONE 处理: %s", point_id, e)
            latest = None
        prev_status = None
        latest_record_id: str | None = None
        if latest:
            latest_record_id = latest["record_id"]
            prev_status = (latest.get("fields", {})
                           .get(FIELDS.F_REC_STATUS))

        # 7) 状态机决策
        action = self._sm.decide(prev_status, ai_result.status)

        # 8) 步骤 3：写入飞书
        step_t0 = time.monotonic()
        log.info(
            "[step=3/3] 写入中: point=%s action=%s",
            point_id, action.value,
        )
        unit_id = self._extract_link_id(fields.get(FIELDS.F_POINTS_UNIT))
        # v2.3 任务 4：计算总耗时（亳秒）并传递给 _execute_action
        duration_ms = int((time.monotonic() - t0) * 1000)
        try:
            wrote = self._execute_action(
                action=action,
                point_id=point_id,
                point_name=point_name,
                unit_id=unit_id,
                rule_id=rule_id,
                file_token=file_token,
                ai_result=ai_result,
                latest_record_id=latest_record_id,
                existing_order_record_ids=existing_order_record_ids,
                duration_ms=duration_ms,  # v2.3 任务 4
            )
            # v2.3: 被跳过的动作（仅违规模式 + AI 正常）改为 NOOP，避免 normal_recovered 误计
            if not wrote:
                action = Action.NOOP
            step_ms = int((time.monotonic() - step_t0) * 1000)
            # v2.4.13 王大人反馈：写入成功后删除本地截图
            if wrote and cap.file_path:
                self._delete_screenshot(cap.file_path, point_id)
            # v2.4.9 修：write_detail 不要写死文案
            if wrote:
                write_detail = f"record_id={latest_record_id}" if latest_record_id else "成功"
            else:
                # 根据 record_mode 显示原因
                rule = self._rules_cache.get(rule_id, {}) if self._rules_cache else {}
                rule_fields = rule.get("fields", {}) if isinstance(rule, dict) else {}
                rm = rule_fields.get(FIELDS.F_RULES_RECORD_MODE, RECORD_MODE_BOTH) or RECORD_MODE_BOTH
                if rm == RECORD_MODE_VIOLATION_ONLY:
                    write_detail = "跳过（仅违规模式）"
                else:
                    write_detail = "跳过（无变化）"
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

    # ─── 内部：执行飞书写入 ────────────────────────────────

    def _execute_action(
        self,
        action: Action,
        point_id: str,
        point_name: str,
        unit_id: str | None,
        rule_id: str,
        file_token: str,
        ai_result: AIResult,
        latest_record_id: str | None,
        existing_order_record_ids: set[str],
        duration_ms: int = 0,  # v2.3 任务 4：本次巡检耗时（亳秒）
    ) -> bool:
        """根据 action 执行飞书写操作（架构 §2.5 伪代码）

        v2.3 增强：
        - 任务 3：读 F_RULES_RECORD_MODE，“仅违规”模式下 AI 正常 / NOOP 跳过
        - 任务 4：写入 F_REC_DURATION 字段（亳秒）

        :return: True=实际写入了飞书；False=被跳过（仅违规模式等）
                 调用方应根据 False 把 action 改为 NOOP，避免统计误差。
        """
        # v2.3 任务 3：记录方式控制
        # 仅违规模式下，AI 判定正常 / NOOP 跳过不写记录
        rule = self._rules_cache.get(rule_id, {}) if self._rules_cache else {}
        rule_fields = rule.get("fields", {}) if isinstance(rule, dict) else {}
        record_mode = rule_fields.get(FIELDS.F_RULES_RECORD_MODE, RECORD_MODE_BOTH) or RECORD_MODE_BOTH
        if record_mode not in (RECORD_MODE_VIOLATION_ONLY, RECORD_MODE_BOTH):
            # 未知取值 → 默认 “正常+违规”（向后兼容）
            record_mode = RECORD_MODE_BOTH

        rec_table = self._cfg.feishu.tables.records
        ord_table = self._cfg.feishu.tables.orders

        if action == Action.NOOP:
            # v2.4.9 王大人反馈：点位配“正常+违规”模式下，第一次正常也该写记录
            # (之前 v2.3 写死 NOOP 不写，导致“正常+违规”配置实际仍仅记违规)
            if record_mode == RECORD_MODE_BOTH and latest_record_id is None:
                # 第一次正常结果 + “正常+违规”模式 → 创一条 AI判断正常 记录
                fields = {
                    FIELDS.F_REC_POINT: [point_id],
                    FIELDS.F_REC_RULE: [rule_id],
                    FIELDS.F_REC_PHOTO: [{"file_token": file_token}],
                    FIELDS.F_REC_AI_REASON: ai_result.reason,
                    FIELDS.F_REC_AI_RESULT: AI_NORMAL,
                    FIELDS.F_REC_STATUS: REC_STATUS_NORMAL,
                    FIELDS.F_REC_DURATION: duration_ms,
                }
                if unit_id:
                    fields[FIELDS.F_REC_UNIT] = [unit_id]
                self._feishu.create_record(rec_table, fields)
                log.info("点位 %s 首次正常结果写入（正常+违规模式）", point_id)
                return True
            if record_mode == RECORD_MODE_VIOLATION_ONLY and latest_record_id is not None:
                log.debug(
                    "点位 %s 规则为「仅违规」模式，NOOP 跳过不写",
                    point_id,
                )
            else:
                log.debug("点位 %s NOOP（一直正常或无变化）", point_id)
            return False

        # 仅违规 + AI 判定正常 → 跳过不写（UPDATE_NORMAL / 等价 NOOP 语义）
        if (record_mode == RECORD_MODE_VIOLATION_ONLY
                and action == Action.UPDATE_NORMAL
                and latest_record_id is not None):
            log.debug(
                "点位 %s 规则为「仅违规」模式，AI 判定正常 → 跳过记录",
                point_id,
            )
            return False

        if action == Action.CREATE_FIRST_ALARM:
            fields = {
                FIELDS.F_REC_POINT: [point_id],
                FIELDS.F_REC_RULE: [rule_id],
                FIELDS.F_REC_PHOTO: [{"file_token": file_token}],
                FIELDS.F_REC_AI_REASON: ai_result.reason,
                FIELDS.F_REC_AI_RESULT: ai_result.status,
                FIELDS.F_REC_STATUS: REC_STATUS_FIRST,
                FIELDS.F_REC_DURATION: duration_ms,  # v2.3 任务 4
            }
            if unit_id:
                fields[FIELDS.F_REC_UNIT] = [unit_id]
            self._feishu.create_record(rec_table, fields)
            log.info("点位 %s 新建首次报警记录", point_id)
            return True

        if action == Action.UPDATE_MULTI_ALARM:
            assert latest_record_id is not None
            self._feishu.update_record(rec_table, latest_record_id, {
                FIELDS.F_REC_PHOTO: [{"file_token": file_token}],
                FIELDS.F_REC_AI_REASON: ai_result.reason,
                FIELDS.F_REC_AI_RESULT: ai_result.status,
                FIELDS.F_REC_STATUS: REC_STATUS_MULTI,
                FIELDS.F_REC_DURATION: duration_ms,  # v2.3 任务 4
            })
            log.info("点位 %s 更新为多次报警", point_id)
            # 检查去重：同 record_id 全局只建一次工单
            if latest_record_id not in existing_order_record_ids:
                self._feishu.create_record(ord_table, {
                    FIELDS.F_ORD_RECORD: [latest_record_id],
                    FIELDS.F_ORD_STATUS: "待整改",
                    FIELDS.F_ORD_REASON: "操作不合规",
                    FIELDS.F_ORD_DETAIL: ai_result.reason,
                })
                existing_order_record_ids.add(latest_record_id)
                log.info("点位 %s 新建工单（record=%s）", point_id, latest_record_id)
            else:
                log.debug("点位 %s 已有工单，跳过", point_id)
            return True

        if action == Action.CREATE_FOLLOWUP_ALARM:
            # v2.2 王大人决策：多次报警后再次违规 → 写新条目，不建工单（已发过）
            # 状态仍记 REC_STATUS_MULTI，便于后续回溯历史
            fields = {
                FIELDS.F_REC_POINT: [point_id],
                FIELDS.F_REC_RULE: [rule_id],
                FIELDS.F_REC_PHOTO: [{"file_token": file_token}],
                FIELDS.F_REC_AI_REASON: ai_result.reason,
                FIELDS.F_REC_AI_RESULT: ai_result.status,
                FIELDS.F_REC_STATUS: REC_STATUS_MULTI,
                FIELDS.F_REC_DURATION: duration_ms,  # v2.3 任务 4
            }
            if unit_id:
                fields[FIELDS.F_REC_UNIT] = [unit_id]
            self._feishu.create_record(rec_table, fields)
            log.info("点位 %s 新建跟进报警记录（多次报警后再次违规，不建工单）", point_id)
            return True

        if action == Action.UPDATE_NORMAL:
            assert latest_record_id is not None
            self._feishu.update_record(rec_table, latest_record_id, {
                FIELDS.F_REC_PHOTO: [{"file_token": file_token}],
                FIELDS.F_REC_AI_REASON: ai_result.reason,
                FIELDS.F_REC_AI_RESULT: AI_NORMAL,
                FIELDS.F_REC_STATUS: REC_STATUS_NORMAL,
                FIELDS.F_REC_DURATION: duration_ms,  # v2.3 任务 4
            })
            log.info("点位 %s 恢复为 AI判断正常", point_id)
            return True

        # 防御：未来新增 Action 时不要静默
        raise InspectionError(f"未实现的 Action: {action}")

    # ─── 内部：辅助方法 ─────────────────────────────────────

    @staticmethod
    def _extract_link_id(link: Any) -> str | None:
        """从飞书 link 字段中提取 record_id

        飞书 list/get 接口的 link 字段返回两种结构：
        - new: [{'record_ids': ['xxx'], 'text_arr': ['name'], 'table_id': '...'}]
        - old (v1): [{'record_id': 'xxx'}] 或 'xxx'
        """
        if not link:
            return None
        if isinstance(link, list) and link:
            first = link[0]
            if isinstance(first, dict):
                # new format: record_ids 是数组
                rids = first.get("record_ids")
                if isinstance(rids, list) and rids:
                    return rids[0]
                # old format
                if first.get("record_id"):
                    return first.get("record_id")
            if isinstance(first, str):
                return first
        if isinstance(link, str):
            return link
        return None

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
            report.followup_alarm += 1  # v2.2 新增
        elif result.action == Action.UPDATE_MULTI_ALARM:
            report.multi_alarm += 1
        elif result.action == Action.UPDATE_NORMAL:
            report.normal_recovered += 1
        elif result.action == Action.NOOP:
            report.noop += 1
        if result.error:
            report.failed += 1
