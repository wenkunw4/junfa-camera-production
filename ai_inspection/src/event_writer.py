"""报警事件化编排：每个点位每一轮 —— 查未关闭记录 → 位置判断 → 裁局部比对 → 写飞书

判断规则全在 src/event_tracker.py（纯函数），这里只管取数据、调模型、写表。
由流水线的写飞书 worker 调用（Inspector._inspect_point_phased），一个点位一次。

本地只在内存里留两样东西，进程重启就丢，丢了也只是慢一两轮：
- 恢复计数（某条记录已连续判「不在」几轮）；
- 最近几分钟自己新建 / 改过的记录：飞书查询有延迟，刚建的记录下一轮可能还查不到，
  不补上就会把同一个问题再建一条、再派一张单。
"""
from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from src.crop_compare import ask_still_there
from src.event_tracker import (
    BLIND_RECOVER_ROUNDS,
    RECOVER_ROUNDS,
    Box,
    EventAction,
    Kind,
    OpenEvent,
    Verdict,
    boxes_from_ai,
    boxes_from_name,
    boxes_to_name_suffix,
    merge_boxes,
    plan_round,
    resolve_round,
    resolve_unplaced,
)
from src.feishu_business import list_open_records
from src.feishu_constants import (
    AI_NORMAL,
    AI_VIOLATION,
    FIELDS,
    REC_STATUS_FIRST,
    REC_STATUS_MULTI,
    REC_STATUS_NORMAL,
    REVIEW_RECOVERED,
    REVIEW_TRACKING,
)
from src.owners import OwnerResolver
from src.utils import get_logger

log = get_logger("events")

#: 自己刚建 / 刚改的记录在内存里留这么久，补飞书查询的延迟
RECENT_TTL_SEC = 600
#: 超过这么久仍未关闭的事件，每天在日志里点一次名（不设强制关闭，方案 3.4）
STALE_HOURS = 24


def _text(cell: Any) -> str:
    if isinstance(cell, list):
        return "".join(str(x.get("text", "")) if isinstance(x, dict) else str(x) for x in cell).strip()
    return str(cell or "").strip()


def _int(cell: Any, default: int) -> int:
    try:
        return max(int(float(cell)), 1)
    except (TypeError, ValueError):
        return default


def _rec_status(count: int) -> str:
    return REC_STATUS_MULTI if count >= 2 else REC_STATUS_FIRST


def _event_boxes(photos: list[dict]) -> list[Box] | None:
    """记录的位置 = 照片第 1 张（最近一次）和第 2 张（首次报警）文件名里的框合起来

    只看第 1 张的话，某一轮模型少框了一个（比如三袋垃圾只框了两袋），这条记录的位置就缩水了；
    下一轮再框到那一袋时会被当成新问题，多建一条、多派一张单。
    """
    return merge_boxes(*(boxes_from_name(str(p.get("name", ""))) for p in photos[:2])) or None


def _image_size(path: str) -> tuple[int, int]:
    from PIL import Image
    try:
        with Image.open(path) as img:
            return img.size
    except Exception:  # noqa: BLE001 - 读不了尺寸时只影响像素坐标换算
        return 0, 0


@dataclass
class _Tracked:
    event: OpenEvent
    photos: list[dict]          # 「照片」原值，第 1 张是最近一次看到这个问题的图
    desc: str                   # AI 识别结论（首次报警时的描述）
    fresh: bool = False         # 本进程刚建的（飞书可能还查不到）


@dataclass
class RoundResult:
    """一个点位一轮的结果（周期汇总和日志用）"""

    actions: list[EventAction] = field(default_factory=list)
    written: int = 0
    failed: int = 0
    skipped: str = ""           # 非空 = 这一轮没写，及原因


class EventWriter:
    def __init__(self, inspector: Any, backend: Any = None):
        self._ins = inspector
        self._backend = backend
        self._owners = OwnerResolver(inspector._feishu, inspector._cfg)
        self._lock = threading.Lock()
        self._recovery: dict[str, dict[str, int]] = {}
        self._recent: dict[str, dict[str, tuple[float, _Tracked]]] = {}
        self._closed: dict[str, dict[str, float]] = {}
        self._stale_warned: dict[str, str] = {}
        # v3.0.1 接入中台：切换那几十秒不写飞书，否则中台导入之后飞书里又冒出新记录
        self._paused = ""
        self._inflight = 0
        self._idle = threading.Condition()

    # ─── 暂停（接入中台用）──────────────────────────────────

    def pause(self, reason: str) -> None:
        with self._idle:
            self._paused = reason or "暂停写入"

    def resume(self) -> None:
        with self._idle:
            self._paused = ""

    def wait_idle(self, timeout: float) -> bool:
        """等正在写的那几轮写完。返回是否等到了。"""
        with self._idle:
            return self._idle.wait_for(lambda: self._inflight == 0, timeout=timeout)

    def recent_record_ids(self) -> list[str]:
        """最近 10 分钟自己建过、改过的飞书记录号。飞书检索有延迟，接入中台时带给中台按号补读。"""
        cutoff = time.monotonic() - RECENT_TTL_SEC
        with self._lock:
            return sorted({rid for per_point in self._recent.values()
                           for rid, (at, _t) in per_point.items() if at >= cutoff})

    # ─── 入口 ──────────────────────────────────────────────

    def process(self, **kw: Any) -> RoundResult:
        with self._idle:
            if self._paused:
                return RoundResult(skipped=self._paused)
            self._inflight += 1
        try:
            return self._process(**kw)
        finally:
            with self._idle:
                self._inflight -= 1
                self._idle.notify_all()

    def _process(
        self, *, point: dict, rule: dict, cap: Any, ai_result: Any,
        point_name: str, point_auto: str, unit_name: str, rule_auto: str, duration_ms: int,
    ) -> RoundResult:
        status = ai_result.status
        if status not in (AI_VIOLATION, AI_NORMAL):
            return RoundResult(skipped=f"AI 结论={status}，不动")
        point_id = point["record_id"]
        point_key = point_auto or point_name
        try:
            if self._backend is not None:
                rows = self._backend.list_open(point_key)
            else:
                rows = self._ins._feishu_with_retry(
                    lambda: list_open_records(self._ins._feishu, point_key),
                )
        except Exception as e:  # noqa: BLE001
            log.warning("点位 %s 查未关闭记录失败，这一轮不写: %s", point_id, e)
            return RoundResult(skipped=f"查未关闭记录失败: {e}")

        tracked, unverified = self._merge(point_id, [self._from_row(r) for r in rows])
        for rid in unverified:
            try:
                alive = self._still_tracking(rid)
            except Exception as e:  # noqa: BLE001
                log.warning("点位 %s 核对刚建的记录 %s 失败，这一轮不写: %s", point_id, rid, e)
                return RoundResult(skipped=f"查未关闭记录失败（核对 {rid}）: {e}")
            if not alive:
                tracked.pop(rid, None)
                self._drop(point_id, rid)
        events = [t.event for t in tracked.values()]
        self._warn_stale(point_id, point_name, events)

        boxes: list[Box] = []
        if status == AI_VIOLATION:
            boxes = boxes_from_ai(ai_result.bboxes, *_image_size(cap.file_path))
        # v2.9.3 复核：框画偏了、整图确认有问题 —— 不知道在哪，已有记录按正常轮次比对
        unplaced = status == AI_VIOLATION and not boxes and getattr(ai_result, "unplaced", False)
        plan = plan_round(AI_NORMAL if unplaced else status, boxes, events)
        verdicts = {rid: self._compare(point_id, rid, tracked[rid], cap.file_path)
                    for rid in plan.compare}
        with self._lock:
            recovery = dict(self._recovery.get(point_id, {}))
        if unplaced:
            actions, new_recovery = resolve_unplaced(events, plan, verdicts, recovery)
        else:
            actions, new_recovery = resolve_round(
                status, boxes, events, plan, verdicts, recovery,
                merge_matches=len(getattr(ai_result, "matched_rule_codes", ())) > 1,
            )

        ctx = _WriteCtx(self, point, rule, cap, ai_result, point_name, point_auto,
                        unit_name, rule_auto, duration_ms)
        result = RoundResult(actions=actions)
        for a in actions:
            try:
                self._execute(a, tracked.get(a.record_id), ctx)
                result.written += 1
            except Exception as e:  # noqa: BLE001 - 一条写失败不影响同一轮的其他动作
                result.failed += 1
                log.error("点位 %s %s %s 失败: %s", point_id, a.kind.value, a.record_id or "新记录", e)
                if a.kind == Kind.CLOSE:
                    # 关闭没写成：下一轮再判一次「不在」就关，不用从头数
                    blind = tracked[a.record_id].event.boxes is None
                    new_recovery[a.record_id] = (BLIND_RECOVER_ROUNDS if blind else RECOVER_ROUNDS) - 1
        with self._lock:
            self._recovery[point_id] = new_recovery

        compare_log = ", ".join(f"{rid}:{v.value if v else '失败'}" for rid, v in verdicts.items())
        log.info(
            "点位 %s 事件: AI=%s 框=%d 未关闭=%d 比对=[%s] → %s",
            point_id, status, len(boxes), len(events), compare_log,
            ", ".join(f"{a.kind.value}{(' ' + a.record_id) if a.record_id else ''}(次数{a.count})"
                      for a in actions) or "不写",
        )
        # 推中台在后台线程做。放在这里的话，中台超时会按积压条数把巡检线程拖住。
        return result

    # ─── 取数 ──────────────────────────────────────────────

    @staticmethod
    def _from_row(row: dict) -> _Tracked:
        f = row.get("fields", {})
        photos = [p for p in (f.get(FIELDS.F_REC_PHOTO) or [])
                  if isinstance(p, dict) and p.get("file_token")]
        event = OpenEvent(
            record_id=row.get("record_id", ""),
            count=_int(f.get(FIELDS.F_REC_ALARM_STREAK), 1),
            boxes=_event_boxes(photos),
            created_ms=int(row.get("created_time") or 0),
        )
        return _Tracked(event, photos, _text(f.get(FIELDS.F_REC_AI_REASON)))

    def _merge(self, point_id: str, queried: list[_Tracked]) -> tuple[dict[str, _Tracked], list[str]]:
        """查询结果 + 最近自己写过的记录（补飞书查询延迟）− 刚关掉的记录

        :return: (合并后的记录, 查询里没有、靠本地补上的记录 —— 调用方要逐条核对)
        """
        now = time.monotonic()
        with self._lock:
            recent = self._recent.setdefault(point_id, {})
            closed = self._closed.setdefault(point_id, {})
            for d in (recent, closed):
                for rid in [r for r, v in d.items() if now - (v[0] if isinstance(v, tuple) else v) > RECENT_TTL_SEC]:
                    del d[rid]
            merged = {t.event.record_id: t for t in queried if t.event.record_id not in closed}
            unverified: list[str] = []
            for rid, (_, mine) in recent.items():
                seen = merged.get(rid)
                if seen is None:
                    # 自己刚建、飞书还查不到 → 先补上，由调用方单独核对；只是改过的查不到了，
                    # 多半是人工改了复核员判定结果、移出了跟踪，以查询为准
                    if mine.fresh:
                        merged[rid] = mine
                        unverified.append(rid)
                elif mine.event.count > seen.event.count:
                    merged[rid] = mine      # 查到的比自己刚写的旧 → 以自己写的为准
        return merged, unverified

    def _still_tracking(self, record_id: str) -> bool:
        """查询里没有的、本进程刚建的记录：单独取一次，看复核员判定结果是不是还是 AI跟踪中

        查不到可能是飞书查询延迟（还在跟踪），也可能是有人刚把它判成误报（移出了跟踪）。
        后一种当成延迟的话，会继续给一条已经被人关掉的记录累加次数、触发升级推送，
        两轮「不在」之后还会用 AI判断恢复正常 盖掉人工的结论。

        取不到（包括「记录不存在」—— 也可能是刚建的记录还没同步）一律抛出，调用方这一轮不写；
        真被删了的话，本地缓存 10 分钟后过期，之后照常判断。
        """
        if self._backend is not None:
            return self._backend.still_tracking(record_id)
        ins = self._ins
        rec = ins._feishu_with_retry(
            lambda: ins._feishu.get_record(ins._cfg.feishu.tables.records, record_id),
        )
        return _text((rec or {}).get("fields", {}).get(FIELDS.F_REC_REVIEW)) == REVIEW_TRACKING

    def _remember(self, point_id: str, tracked: _Tracked) -> None:
        with self._lock:
            self._recent.setdefault(point_id, {})[tracked.event.record_id] = (time.monotonic(), tracked)

    def _drop(self, point_id: str, record_id: str) -> None:
        """人工移出了跟踪：本地不再补它，陈旧的查询结果里再出现也不认（10 分钟内）"""
        with self._lock:
            self._recent.get(point_id, {}).pop(record_id, None)
            self._closed.setdefault(point_id, {})[record_id] = time.monotonic()

    def _forget(self, point_id: str, record_id: str) -> None:
        with self._lock:
            self._recent.get(point_id, {}).pop(record_id, None)
            self._closed.setdefault(point_id, {})[record_id] = time.monotonic()

    def _compare(self, point_id: str, record_id: str, tracked: _Tracked, now_path: str) -> Verdict | None:
        if not tracked.photos:
            log.warning("点位 %s 记录 %s 没有可比对的上一张图，这一轮不动", point_id, record_id)
            return None
        token = tracked.photos[0]["file_token"]
        try:
            if self._backend is not None:
                prev = self._backend.read_image(token)
            else:
                prev = self._ins._feishu_with_retry(lambda: self._ins._feishu.download_media(token))
            now = Path(now_path).read_bytes()
        except Exception as e:  # noqa: BLE001
            log.warning("点位 %s 记录 %s 取比对图失败，这一轮不动: %s", point_id, record_id, e)
            return None
        return ask_still_there(self._ins._ai, prev, now, tracked.event.boxes or [],
                               tracked.desc, point_id=point_id)

    def _warn_stale(self, point_id: str, point_name: str, events: list[OpenEvent]) -> None:
        today = time.strftime("%Y-%m-%d")
        now_ms = time.time() * 1000
        for e in events:
            if not e.created_ms or now_ms - e.created_ms < STALE_HOURS * 3600 * 1000:
                continue
            with self._lock:
                if self._stale_warned.get(e.record_id) == today:
                    continue
                self._stale_warned[e.record_id] = today
            log.warning(
                "[事件汇总] 点位 %s(%s) 记录 %s 已 %d 小时未关闭，持续报警 %d 次，请人工抽查",
                point_id, point_name, e.record_id, (now_ms - e.created_ms) // 3_600_000, e.count,
            )

    # ─── 写飞书 ────────────────────────────────────────────

    def _execute(self, a: EventAction, tracked: _Tracked | None, ctx: "_WriteCtx") -> None:
        if self._backend is not None:
            self._backend.apply(a, tracked, ctx)
            return
        ins, table = self._ins, self._ins._cfg.feishu.tables.records
        point_id = ctx.point["record_id"]
        if a.kind == Kind.CREATE:
            token, name = ctx.upload_marked(a.boxes) if a.boxes else ctx.upload_raw()
            fields = ins._build_record_fields(
                point_name=ctx.point_name, point_auto=ctx.point_auto, unit_name=ctx.unit_name,
                rule_auto=ctx.rule_auto, photo_token=token,
                ai_reason=ctx.ai_result.reason, ai_status=ctx.ai_result.status,
                rec_status=REC_STATUS_FIRST, duration_ms=ctx.duration_ms,
                scene=ctx.scene, alarm_streak=1,
            )
            fields[FIELDS.F_REC_REVIEW] = REVIEW_TRACKING
            fields.update(ctx.owners())
            # 同一个 client_token 重发不会多建一条（超时后飞书其实已经建好的情况）
            client_token = str(uuid.uuid4())
            rid = ins._feishu_with_retry(
                lambda: ins._feishu.create_record(table, fields, client_token=client_token),
            )
            photos = [{"file_token": token, "name": name}]
            self._remember(point_id, _Tracked(
                OpenEvent(rid, 1, _event_boxes(photos), int(time.time() * 1000)),
                photos, ctx.ai_result.reason, fresh=True,
            ))
            return
        assert tracked is not None, f"{a.kind} 缺少记录 {a.record_id}"
        if a.kind == Kind.CLOSE:
            token, _ = ctx.upload_raw()
            fields = {
                FIELDS.F_REC_STATUS: REC_STATUS_NORMAL,
                FIELDS.F_REC_REVIEW: REVIEW_RECOVERED,
                FIELDS.F_REC_RECOVERY_PHOTO: [{"file_token": token}],
            }
            ins._feishu_with_retry(lambda: ins._feishu.update_record(table, a.record_id, fields))
            self._forget(point_id, a.record_id)
            return
        fields = {
            FIELDS.F_REC_ALARM_STREAK: a.count,
            FIELDS.F_REC_STATUS: _rec_status(a.count),
            **ctx.owners(),
        }
        photos, boxes = tracked.photos, tracked.event.boxes
        if a.kind == Kind.BUMP:
            token, name = ctx.upload_marked(a.boxes)
            old = tracked.photos
            first = old[1] if len(old) >= 2 else (old[0] if old else None)
            photos = [{"file_token": token, "name": name}] + ([first] if first else [])
            fields[FIELDS.F_REC_PHOTO] = [{"file_token": p["file_token"]} for p in photos]
            boxes = _event_boxes(photos)
        ins._feishu_with_retry(lambda: ins._feishu.update_record(table, a.record_id, fields))
        e = tracked.event
        self._remember(point_id, _Tracked(OpenEvent(e.record_id, a.count, boxes, e.created_ms),
                                          photos, tracked.desc, tracked.fresh))


class _WriteCtx:
    """一个点位一轮写飞书要用的东西；原图、责任人按需取、只取一次"""

    def __init__(self, writer: EventWriter, point: dict, rule: dict, cap: Any, ai_result: Any,
                 point_name: str, point_auto: str, unit_name: str, rule_auto: str, duration_ms: int):
        self._writer = writer
        self.point, self.rule, self.cap, self.ai_result = point, rule, cap, ai_result
        self.point_name, self.point_auto = point_name, point_auto
        self.unit_name, self.rule_auto, self.duration_ms = unit_name, rule_auto, duration_ms
        fields = point.get("fields", {})
        self.scene = _text(fields.get(FIELDS.F_POINTS_SCENE_CLASS))
        self._raw: tuple[str, str] | None = None
        self._owner_fields: dict | None = None

    def owners(self) -> dict:
        if self._owner_fields is None:
            self._owner_fields = self._writer._owners.fields_for(
                self.point.get("fields", {}), self.rule.get("fields", {}),
            )
        return self._owner_fields

    def upload_raw(self) -> tuple[str, str]:
        if self._raw is None:
            ins = self._writer._ins
            path = self.cap.file_path
            token = ins._feishu_with_retry(
                lambda: ins._feishu.upload_file(ins._cfg.feishu.tables.records, path),
            )
            self._raw = (token, Path(path).name)
        return self._raw

    def upload_marked(self, boxes: list[Box]) -> tuple[str, str]:
        """只画这条记录的框；框坐标写进飞书里的文件名，下一轮从附件名取回位置

        本地临时文件用短名：Windows 路径有 260 字符上限，坐标串只放在上传给飞书的文件名里。
        """
        from src.rtsp_capture import draw_bboxes
        ins = self._writer._ins
        raw = Path(self.cap.file_path)
        name = f"marked_{raw.stem}{boxes_to_name_suffix(boxes)}.jpg"
        out = raw.with_name(f"marked_{raw.stem}.jpg")
        if not draw_bboxes(str(raw), [b.to_bbox() for b in boxes], str(out)):
            raise RuntimeError("画框失败")
        try:
            token = ins._feishu_with_retry(
                lambda: ins._feishu.upload_file(ins._cfg.feishu.tables.records, str(out),
                                                file_name=name),
            )
        finally:
            out.unlink(missing_ok=True)
        return token, name
