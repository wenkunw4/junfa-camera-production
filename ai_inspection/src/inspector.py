"""巡检编排：点位 → 截图 → 大模型 → 报警事件化写飞书

v2.9 起一条巡检记录对应一个事件（《报警事件化改造方案》）：同一问题只累加次数、刷新照片，
由程序看图判断恢复。判断规则在 src/event_tracker.py，写飞书在 src/event_writer.py；
本模块只负责把点位送进「截图 → 大模型 → 写飞书」三段流水线。

常驻调度（main.build_per_point_scheduler）和 --once（run_cycle）走同一条流水线。
"""
from __future__ import annotations
from collections.abc import Callable

import queue
import threading
import re
import time
from dataclasses import dataclass, field, replace
from datetime import time as dtime
from pathlib import Path
from typing import Any

from src.utils import LocalModelLimitError, ZhipuRateLimitError, ZhipuTimeoutError
from src.ai_provider import AIProvider, AIResult, AIJSONError
from src.config import AppConfig
from src.event_tracker import Kind
from src.event_writer import EventWriter
from src.feishu_business import (
    extract_rule_code,
    get_active_points_for_site,
    get_rules_by_codes,
    get_table_revision,
)
from src.feishu_constants import (
    AI_NORMAL,
    AI_UNCERTAIN,
    AI_VIOLATION,
    FIELDS,
    REC_STATUS_NORMAL,
    RECORD_MODE_BOTH,
    RECORD_MODE_VIOLATION_ONLY,
)
from src.rtsp_capture import CaptureResult, RTSPCapture
from src.utils import (
    InspectionError,
    get_logger,
    is_in_work_hours,
    parse_detect_region,
    parse_work_duration_hours,
    parse_work_start,
    utcnow_iso,
)
from src.violation_check import check as check_violation
from src.ai_provider.base import CATEGORY_HINT
from src.inspection_tags import merge_scenes, point_rules, scene_prompt, tag_name

log = get_logger("inspector")

#: 大模型连续失败这么多次，打一条 ERROR（单次失败只是这一轮不写，方案 3.4）
AI_FAIL_ALERT_STREAK = 3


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



# ─── 周期报告 ───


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



class UnchangedFrame(Exception):
    """Explicit non-analysis outcome. Never feed synthetic normal events to the writer."""


class Inspector:
    """巡检编排器：拉点位 / 规则，跑三段流水线"""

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
        # v2.7: 本周期内已经报过警的"查无此规则编码"，同一个 code 只警告一次。
        self._missing_rule_codes: set[str] = set()
        # v2.9 报警事件化：未关闭记录、比对、写飞书都在这里；恢复计数只在内存。
        # v3.0 中台模式把写飞书换成本地发件箱。只认显式挂上的 hub，
        # 不能用 getattr：测试里的 MagicMock 对任何属性都会变出一个假对象。
        raw = getattr(feishu, "__dict__", None)
        self._hub = raw.get("hub") if isinstance(raw, dict) else None
        self._events = EventWriter(self, backend=self._hub)
        self._ai_fail_streak = 0
        # ── 多维表版本检查（v2.1 热重载）────────────────
        self._point_table_revision: int = -1
        self._rule_table_revision: int = -1
        self._points_cache: list[dict] | None = None
        self._points_cache_by_id: dict[str, dict] | None = None
        self._rules_cache: dict[str, dict] | None = None
        self._hot_reload_events: list[str] = []
        self._enable_hot_reload: bool = True

    # ─── 公开方法 ──────────────────────────────────────────

    def run_cycle(self) -> InspectionReport:
        """跑一遍全部点位（--once 用），与常驻调度走同一条流水线"""
        t0 = time.monotonic()
        report = InspectionReport()
        self._missing_rule_codes.clear()
        self._check_and_reload(report)
        report.hot_reload_events = list(self._hot_reload_events)
        if self._points_cache is None:
            try:
                self._points_cache = self.reload_points()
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
        self._points_cache_by_id = {p["record_id"]: p for p in points}
        rule_codes = {code for p in points for code in point_rules(p)}
        if self._rules_cache is None:
            try:
                self._rules_cache = self.reload_rules(rule_codes)
            except InspectionError as e:
                log.error("加载规则失败: %s", e)
                report.failed += 1
                report.duration_sec = time.monotonic() - t0
                return report
        self._inspect_point_phased(points, self._rules_cache, report=report)
        report.duration_sec = time.monotonic() - t0
        log.info(_format_cycle_summary(report))
        log.info("巡检周期完成: %s", report.to_dict())
        return report

    # ─── 内部：多维表版本检查 + 热重载（v2.1）─────────────────

    # ─── 内部：多维表版本检查 + 热重载（v2.1）─────────────────

    def reload_points(self) -> list[dict]:
        if self._hub is not None:
            return self._hub.points()
        return get_active_points_for_site(self._feishu, *self._cfg.plot_key())

    def reload_rules(self, rule_codes: set[str]) -> dict[str, dict]:
        if self._hub is not None:
            rules = self._hub.rules()
            return {code: rules[code] for code in rule_codes if code in rules}
        return get_rules_by_codes(self._feishu, rule_codes)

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
        if self._hub is not None:
            try:
                if self._hub.refresh():
                    self._points_cache = None
                    self._rules_cache = None
                    self._hot_reload_events.append("中台配置已更新")
            except Exception as e:  # noqa: BLE001 - 中台暂时不可用时沿用上一版配置
                log.warning("中台配置刷新失败，沿用本地缓存: %s", e)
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


    # ─── 三段流水线（BUG 32：截图 / 大模型 / 写飞书各 1 路，滚动执行）─────────

    def _valid_points(self, points: list[dict], rules: dict[str, dict],
                      report: "InspectionReport | None") -> list[dict]:
        """预过滤：没有 record_id / 非工作时间 / 规则对不上 / 规则没有 Prompts 的点位不进流水线"""
        valid: list[dict] = []
        for point in points:
            point_id = point.get("record_id")
            if not point_id:
                continue
            fields = point.get("fields", {})
            work_start_str = fields.get(FIELDS.F_POINTS_WORK_START, "")
            work_start = parse_work_start(work_start_str) if work_start_str else dtime(0, 0)
            work_dur_str = fields.get(FIELDS.F_POINTS_WORK_DUR, "")
            work_dur = parse_work_duration_hours(work_dur_str) if work_dur_str else 24
            if not is_in_work_hours(work_start, work_dur):
                log.info("点位 %s 跳过 (非工作时间)", point_id)
                if report is not None:
                    report.normal_skipped += 1
                continue
            codes = point_rules(point)
            missing = next((code for code in codes if code not in rules), None)
            if not codes or missing:
                log.info("点位 %s 跳过 (%s)", point_id,
                         self._missing_rule_reason(missing or "", point_id))
                if report is not None:
                    report.normal_skipped += 1
                continue
            if not all(rules[code].get("fields", {}).get(FIELDS.F_RULES_PROMPT, "") for code in codes):
                log.info("点位 %s 跳过 (规则 Prompts 为空)", point_id)
                if report is not None:
                    report.normal_skipped += 1
                continue
            valid.append(point)
        return valid

    def _inspect_point_phased(
        self,
        points: list[dict],
        rules: dict[str, dict],
        report: "InspectionReport | None" = None,
        *, staged: bool = False,
    ) -> int | Callable:
        """三段流水线跑一批点位：截图 worker → 大模型 worker → 写飞书 worker

        各 1 路、用队列滚动衔接：第一个点位截完图就进大模型、分析完就写飞书，
        不用等整批截完（BUG 32）。飞书和大模型都只有 1 路并发，不会撞限流。

        :param report: 传入时把各阶段的计数累加进去（--once 的周期汇总用）
        :return: 这一批里写了飞书的点位数
        """
        if not points:
            return 0
        self._missing_rule_codes.clear()
        valid_points = self._valid_points(points, rules, report)
        if not valid_points:
            log.info("%d 个点位全部预过滤掉，无需巡检", len(points))
            return 0
        t0 = time.monotonic()
        log.info("流水线启动: %d 个点位（截图 / 大模型 / 写飞书各 1 路）", len(valid_points))

        q_capture_in: queue.Queue = queue.Queue()
        q_ai_in: queue.Queue = queue.Queue()
        q_write_in: queue.Queue = queue.Queue()
        counter_lock = threading.Lock()
        totals = {"triggered": 0, "failed": 0}

        def _count(**kw: int) -> None:
            with counter_lock:
                for k, v in kw.items():
                    if k in totals:
                        totals[k] += v
                    if report is not None and hasattr(report, k):   # failed 两边都要记
                        setattr(report, k, getattr(report, k) + v)

        def _report_runtime(point_id, status, code='', ai_at=None, heartbeat_at=None, detail=''):
            reporter = getattr(getattr(self, '_hub', None), 'record_runtime', None)
            if callable(reporter):
                try:
                    if detail:
                        reporter(point_id, status, code, ai_at, error_detail=detail)
                    elif heartbeat_at is not None:
                        reporter(point_id, status, code, ai_at, heartbeat_at=heartbeat_at)
                    else:
                        reporter(point_id, status, code, ai_at)
                except Exception:
                    log.warning('点位运行结果暂存失败，不影响巡检')

        from .central_capture import record_round

        def _capture_worker() -> None:
            for item in iter(q_capture_in.get, None):
                point, codes, rule, point_name, record_mode, point_auto, rule_auto = item
                point_id = point["record_id"]
                fields = point.get("fields", {})
                t_cap = time.monotonic()
                _report_runtime(point_id, 'checking', heartbeat_at=int(time.time()*1000))
                try:
                    cap = self._rtsp.capture_frame(
                        point_id,
                        _link_text(fields.get(FIELDS.F_POINTS_LINK)),
                        detect_regions=parse_detect_region(fields.get(FIELDS.F_POINTS_DETECT)),
                        point_status=_cell_text_local(fields.get(FIELDS.F_POINTS_STATUS)),
                    )
                except Exception as e:  # noqa: BLE001 - 隔离点位异常
                    log.warning("点位 %s 截图异常: %s", point_id, e)
                    cap = CaptureResult(False, None, f"capture异常: {e}", 0)
                log.info("点位 %s 截图 dur=%dms ok=%s", point_id,
                         int((time.monotonic() - t_cap) * 1000), cap.success)
                _count(screenshot_total=1, screenshot_success=int(cap.success))
                if not cap.success:
                    from src.rtsp_capture import _is_local_fault
                    err = str(cap.error).lower()
                    if _is_local_fault(err):
                        code = 'capture_error'
                    elif '鉴权' in err or '401' in err or 'unauthorized' in err:
                        code = 'stream_auth'
                    elif '路径不存在' in err or '404' in err:
                        code = 'stream_path'
                    elif any(x in err for x in ('超时', 'timeout', 'timed out')):
                        code = 'stream_timeout'
                    elif any(x in err for x in ('connection refused', '无法连接', '连接失败', 'network is unreachable', 'no route to host')):
                        code = 'stream_unreachable'
                    else:
                        code = 'capture_error'
                    detail = re.sub(r"(?i)(?:rtsps?|https?)://[^\s]+", "[连接地址已隐藏]", str(cap.error or ""))
                    detail = re.sub(r"(?i)((?:password|passwd|pwd|secret|token|密码)\s*[:=]\s*)[^\s,;]+", r"\1***", detail)
                    _report_runtime(point_id, 'offline' if code in ('stream_auth', 'stream_unreachable') else 'error', code, detail=detail[:512])
                    record_round(point_id, "截图失败", detail, cap.duration_ms, 0)
                    # 截图失败在飞书上是完全无痕的，本地日志是唯一线索
                    log.warning("点位 %s(%s) 截图失败, 跳过 AI/写飞书: %s",
                                point_id, point_name, cap.error)
                    _count(failed=1)
                    continue
                _report_runtime(point_id, "online", "ai_pending")
                if staged:
                    report.frame_path = cap.file_path
                    report.event_key = point_auto or point_name
                q_ai_in.put((point, cap, codes, rule, point_name,
                             record_mode, point_auto, rule_auto))

        def _ai_worker() -> None:
            for item in iter(q_ai_in.get, None):
                point, cap, codes, rule, point_name, record_mode, point_auto, rule_auto = item
                point_id = point["record_id"]
                t_ai = time.monotonic()
                try:
                    ai_result = self._analyze_scenes(point_id, cap.file_path, codes, rules, "rule_codes" in point)
                    if "rule_codes" in point and getattr(ai_result, "matched_rule_codes", None):
                        rule_auto = ai_result.matched_rule_codes[0]
                        rule = rules[rule_auto]
                    _report_runtime(point_id, 'online', ai_at=int(time.time()*1000))
                except UnchangedFrame:
                    _report_runtime(point_id, "online", "ai_unchanged")
                    _count(normal_skipped=1)
                    sample = getattr(report, "frame_sample", None)
                    source = record_round(point_id, "画面未变", "未调用模型", cap.duration_ms, 0,
                                          image_path=cap.file_path, reference=getattr(sample, "reference", None))
                    if sample is not None:
                        sample.source = source
                    self._delete_screenshot(cap.file_path, point_id)
                    continue
                except AIJSONError as e:
                    _report_runtime(point_id, 'online', 'ai_parse_error')
                    record_round(point_id, "分析失败", "ai_parse_error", cap.duration_ms, int((time.monotonic()-t_ai)*1000),
                                 getattr(e, "scene_outcomes", None) or dict.fromkeys(codes, "分析失败"), image_path=cap.file_path)
                    # v2.9: 解析不出结论 = 这一轮没看清，不动（以前按「正常」处理，
                    # 事件化之后「正常」会触发比对，不能拿解析失败去推进恢复）
                    log.warning("点位 %s 大模型返回解析失败，按「无法判断」处理: %s", point_id, e)
                    _count(ai_total=1, failed=1)
                    if cap.file_path:
                        self._delete_screenshot(cap.file_path, point_id)
                    continue
                except Exception as e:  # noqa: BLE001
                    self._ai_fail_streak += 1
                    code = (e.code if isinstance(e, LocalModelLimitError) else
                            'ai_provider_rate_limit' if isinstance(e, ZhipuRateLimitError) else
                            'ai_queue_expired' if getattr(e, 'queue_expired', False) else
                            'ai_timeout' if isinstance(e, ZhipuTimeoutError) else 'ai_error')
                    _report_runtime(point_id, 'online', code)
                    record_round(point_id, "分析失败", code, cap.duration_ms, int((time.monotonic()-t_ai)*1000),
                                 dict.fromkeys(codes, "分析失败"), image_path=cap.file_path)
                    level = log.error if self._ai_fail_streak >= AI_FAIL_ALERT_STREAK else log.warning
                    level("点位 %s 大模型调用失败（连续 %d 次），这一轮不写: %s",
                          point_id, self._ai_fail_streak, e)
                    _count(ai_total=1, failed=1)
                    if cap.file_path:
                        self._delete_screenshot(cap.file_path, point_id)
                    continue
                self._ai_fail_streak = 0
                log.info("点位 %s 大模型 dur=%dms status=%s", point_id,
                         int((time.monotonic() - t_ai) * 1000), ai_result.status)
                ai_ms = int((time.monotonic() - t_ai) * 1000)
                if staged and ai_result.status in (AI_NORMAL, AI_VIOLATION):
                    report.clear_at = time.time()
                outcomes = ({codes[0]: ai_result.status} if len(codes) == 1
                            else getattr(ai_result, "scene_outcomes", None))
                source = record_round(point_id, ai_result.status, ai_result.reason, cap.duration_ms, ai_ms,
                                      outcomes, image_path=cap.file_path, boxes=getattr(ai_result, "bboxes", None))
                if staged and ai_result.status == AI_NORMAL and getattr(report, "frame_sample", None):
                    report.frame_sample.source = source
                _count(ai_total=1, ai_success=1)
                q_write_in.put((
                    point, cap, ai_result, rule, point_name, record_mode, point_auto, rule_auto,
                    self._resolve_unit_name(point.get("fields", {})), cap.duration_ms + ai_ms,
                ))

        def _write_worker() -> None:
            for item in iter(q_write_in.get, None):
                (point, cap, ai_result, rule, point_name, record_mode, point_auto, rule_auto,
                 unit_name, duration_ms) = item
                point_id = point["record_id"]
                try:
                    if self._write_point(
                        point, cap, ai_result, rule, point_name, record_mode,
                        point_auto, rule_auto, unit_name, duration_ms, _count,
                    ):
                        _count(triggered=1)
                except Exception as e:  # noqa: BLE001 - 隔离点位异常，不影响其他点位
                    log.exception("点位 %s 写飞书异常: %s", point_id, e)
                    _count(failed=1, write_total=1)
                finally:
                    # 本地不存图：分析完、写完（不管成没成）就删
                    if cap.file_path:
                        self._delete_screenshot(cap.file_path, point_id)

        def _then_close(worker, q_out: queue.Queue):
            """线程无论正常结束还是异常退出，都给下游放结束信号（否则下游一直等、整条流水线卡死）"""
            def run() -> None:
                try:
                    worker()
                except Exception as e:  # noqa: BLE001
                    log.exception("流水线线程异常退出，这一批剩下的点位不再处理: %s", e)
                finally:
                    q_out.put(None)
            return run

        workers = [] if getattr(self,"fleet_single",False) else [
            threading.Thread(target=_then_close(_capture_worker, q_ai_in), name="pipeline-capture", daemon=True),
            threading.Thread(target=_then_close(_ai_worker, q_write_in), name="pipeline-ai", daemon=True),
            threading.Thread(target=_write_worker, name="pipeline-write", daemon=True),
        ]
        for t in workers:
            t.start()
        for point in valid_points:
            fields = point.get("fields", {})
            codes = point_rules(point)
            rule_code = codes[0]
            rule = rules[rule_code]
            record_mode = (
                rule.get("fields", {}).get(FIELDS.F_RULES_RECORD_MODE, RECORD_MODE_VIOLATION_ONLY)
                or RECORD_MODE_VIOLATION_ONLY
            )
            rule_auto = extract_rule_code(rule.get("fields", {}).get(FIELDS.F_RULES_AUTO)) or rule_code
            q_capture_in.put((
                point, codes, rule, fields.get(FIELDS.F_POINTS_NAME, ""),
                record_mode, fields.get(FIELDS.F_POINTS_AUTO, ""), rule_auto,
            ))
        q_capture_in.put(None)
        if staged and not workers:
            # Fleet passes a single point. Hand off only when the preceding stage succeeded.
            def write_stage():
                _write_worker()

            def analyze_stage():
                try:
                    _ai_worker()
                except Exception:
                    if report.frame_path:
                        self._delete_screenshot(report.frame_path, points[0]["record_id"])
                    raise
                q_write_in.put(None)
                if report.ai_success:
                    return write_stage

            _then_close(_capture_worker, q_ai_in)()
            if report.screenshot_success:
                report.model_ready = time.monotonic()
                return analyze_stage
            return 0
        if not workers:
            _then_close(_capture_worker,q_ai_in)()
            _then_close(_ai_worker,q_write_in)()
            _write_worker()
        for t in workers:
            t.join()
        # 中间某个线程异常退出时，排在它后面的截图没人处理：本地不存图，删掉
        for q in (q_ai_in, q_write_in):
            while True:
                try:
                    item = q.get_nowait()
                except queue.Empty:
                    break
                if item is not None and item[1].file_path:
                    self._delete_screenshot(item[1].file_path, item[0]["record_id"])
        log.info(
            "流水线完成: %d 个点位, 写了飞书 %d, 失败 %d, 总耗时 %ds",
            len(valid_points), totals["triggered"], totals["failed"], int(time.monotonic() - t0),
        )
        return totals["triggered"]

    def _analyze_scenes(self, point_id: str, image_path: str, codes: list[str],
                        rules: dict, tagged: bool, *, provider=None, image=None, compact=False) -> AIResult:
        ai = provider if provider is not None else self._ai

        def verify(result, rejected=None):
            try:
                return check_violation(ai, image_path, result, point_id=point_id,
                                       rejected_boxes=rejected)
            except Exception as exc:  # 复核不可用时保留原结论
                if rejected is not None:
                    rejected.clear()
                log.exception("点位 %s 违规复核异常，按原判断: %s", point_id, exc)
                return result

        rule = rules[codes[0]]
        if len(codes) > 1:
            prompt = scene_prompt(codes, rules)
        else:
            prompt = rule["fields"][FIELDS.F_RULES_PROMPT]
            if tagged:
                prompt = f"当前巡检标签【{tag_name(codes[0], rule)}】\n" + prompt
            if self._hub is not None:
                prompt += CATEGORY_HINT
        if compact:
            prompt += ("\n输出紧凑JSON，不要解释推理过程。正常项只保留code和status，"
                       "无法判断项加简短reason。违规项保留全部字段及定位框，依据简洁。"
                       if len(codes) > 1 else
                       "\n输出紧凑JSON，正常只需status和简短reason。违规保留原因、分类和全部定位框。")
        result = ai.analyze(image if image is not None else self._read_image_bytes(image_path),
                            prompt, point_id=point_id)
        if len(codes) > 1:
            return merge_scenes(result, codes, rules, verify)
        if result.status == AI_VIOLATION and result.bboxes:
            result = verify(result)
        if tagged and result.status == AI_VIOLATION:
            result = replace(result, matched_rule_codes=codes,
                             reason=f"【{tag_name(codes[0], rule)}】{result.reason}")
        return result

    def _write_point(
        self, point: dict, cap: CaptureResult, ai_result: AIResult, rule: dict,
        point_name: str, record_mode: str, point_auto: str, rule_auto: str,
        unit_name: str, duration_ms: int, count,
    ) -> bool:
        """一个点位一轮的写飞书：报警事件化 +「正常+违规」规则的正常记录

        :return: 这一轮有没有写飞书
        """
        point_id = point["record_id"]
        outcome = self._events.process(
            point=point, rule=rule, cap=cap, ai_result=ai_result,
            point_name=point_name, point_auto=point_auto, unit_name=unit_name,
            rule_auto=rule_auto, duration_ms=duration_ms,
        )
        written, failed = outcome.written, outcome.failed
        if outcome.skipped.startswith("查未关闭记录失败"):
            failed += 1
        if ai_result.status == AI_NORMAL and record_mode == RECORD_MODE_BOTH:
            # 「正常+违规」规则：正常时照旧另记一条 AI判断正常（不参与事件跟踪）
            try:
                token = self._feishu_with_retry(
                    lambda: self._feishu.upload_file(self._cfg.feishu.tables.records, cap.file_path),
                )
                self._feishu_with_retry(lambda: self._create_normal_record(
                    point_id=point_id, point_name=point_name, point_auto=point_auto,
                    unit_name=unit_name, rule_auto=rule_auto, file_token=token,
                    ai_result=ai_result, duration_ms=duration_ms,
                    scene=_cell_text_local(point.get("fields", {}).get(FIELDS.F_POINTS_SCENE_CLASS)),
                ))
                written += 1
            except Exception as e:  # noqa: BLE001
                log.error("点位 %s 新建正常记录失败: %s", point_id, e)
                failed += 1
        kinds = [a.kind for a in outcome.actions]
        count(
            failed=int(failed > 0),
            write_total=int(bool(outcome.actions) or written > 0 or failed > 0),
            write_success=int(written > 0 and failed == 0),
            first_alarm=kinds.count(Kind.CREATE),
            multi_alarm=kinds.count(Kind.BUMP) + kinds.count(Kind.CONFIRM),
            normal_recovered=kinds.count(Kind.CLOSE),
            noop=int(not outcome.actions and written == 0 and failed == 0),
        )
        return written > 0

    # 飞书偶发 1254607 (Data not ready) / 1254002 (Fail) / 429：退避重试（BUG 29~31）
    _FEISHU_DATA_NOT_READY_MAX_RETRIES = 3
    _FEISHU_DATA_NOT_READY_BASE_DELAY_SEC = 5.0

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

    # ─── 内部：执行飞书写入 ────────────────────────────────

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
