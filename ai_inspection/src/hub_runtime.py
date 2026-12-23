"""中台模式的运行时：配置包、本地未关闭事件、发件箱。

飞书直连仍是默认。config.yaml 里 hub.enabled=true 之后，点位、规则、模型、
版本、事件、图片、点位状态和心跳都走这里，不再调用飞书。
"""
from __future__ import annotations

import json
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from src.event_tracker import Box, Kind, boxes_to_name_suffix, merge_boxes
from src.feishu_business import override_from_fields, release_from_fields
from src.feishu_constants import (
    FIELDS,
    POINT_STATUS_ACTIVE,
    POINT_STATUS_INACTIVE,
    REVIEW_TRACKING,
)
from src.hub_client import HubClient, HubError
from src.hub_store import HubStore
from src.utils import get_logger

log = get_logger("hub")

_HEARTBEAT_SEC = 300
_HEARTBEAT_RETRY_SEC = 60     # 心跳失败后多久再试：后台线程每 15 秒转一圈，不能每圈都去撞断线的中台
_HEARTBEAT_LOOP_SEC = 15
_POINT_SUMMARY_SEC = 3600
_REFRESH_SEC = 30


def flatten_value(value: Any) -> Any:
    """search 接口的公式 / 查找引用包了一层，抹平成现场程序原来拿得到的值。"""
    if isinstance(value, dict) and "value" in value and "file_token" not in value and "id" not in value:
        value = value["value"]
    if isinstance(value, list) and value:
        if all(not isinstance(item, dict) for item in value):
            return value[0] if len(value) == 1 else "".join(str(item) for item in value)
        if all(isinstance(item, dict) and "text" in item and "id" not in item and "file_token" not in item
               for item in value):
            return "".join(str(item.get("text") or "") for item in value)
    if isinstance(value, dict) and "text" in value and "id" not in value and "file_token" not in value:
        return str(value.get("text") or "")
    return value


def flatten_fields(fields: dict | None) -> dict:
    return {key: flatten_value(val) for key, val in (fields or {}).items()}


def _boxes_json(boxes: list[Box] | None) -> str:
    return json.dumps([b.to_bbox() for b in boxes], ensure_ascii=False) if boxes else ""


def _load_boxes(raw: str | None) -> list[Box]:
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    out = []
    for item in data if isinstance(data, list) else []:
        coords = item.get("box_2d") if isinstance(item, dict) else None
        if not isinstance(coords, list) or len(coords) != 4:
            continue
        try:
            x1, y1, x2, y2 = (int(v) for v in coords)
        except (TypeError, ValueError):
            continue
        if x2 > x1 and y2 > y1:
            out.append(Box(x1, y1, x2, y2, str(item.get("label") or "")))
    return out


class HubRuntime:
    def __init__(self, cfg: Any, store: HubStore, client: HubClient):
        self.cfg = cfg
        self.store = store
        self.client = client
        self.package: dict | None = None
        self.version = ""
        self.fetched_at = 0.0
        self.stale = False
        self.closed_ids: set[str] = set()
        self._lock = threading.Lock()
        self._flush_lock = threading.Lock()
        self._last_refresh = 0.0
        self._last_heartbeat = 0.0
        self._last_heartbeat_try = 0.0
        self._heartbeat_lock = threading.Lock()
        self._adopted = False
        self._pusher: threading.Thread | None = None
        self._beater: threading.Thread | None = None
        self._stop = threading.Event()
        # v3.0.3 心跳改由后台线程发，进程活着就有心跳；巡检是否在走，另报这两个时间给中台判断
        self.app_version = ""
        self.started_at = time.time()
        self.last_tick_at = 0.0

    @classmethod
    def open(cls, cfg: Any, pusher: bool = True) -> "HubRuntime":
        """pusher=False 给升级自检用：本地库和老服务共用，自检进程不能也去推发件箱。"""
        store = HubStore(cfg.hub.data_dir)
        client = HubClient(cfg.hub.base_url, cfg.hub.token)
        runtime = cls(cfg, store, client)
        runtime.load()
        if pusher:
            runtime.start_pusher()
        else:
            # 自检进程和老服务共用本地库：不拉回远端事件，免得把老服务刚关掉的事件写回 open
            runtime._adopted = True
        return runtime

    def start_pusher(self) -> None:
        """发件箱在后台推。不能放在巡检线程里，中台一超时就会把这一轮巡检拖住。"""
        if not getattr(self, "relay_mode", False) and not (self._pusher and self._pusher.is_alive()):
            self._pusher = threading.Thread(target=self._push_loop, name="hub-outbox", daemon=True)
            self._pusher.start()
        from .central_capture import is_worker
        if is_worker():
            return
        # v3.0.3：心跳原来挂在全局兜底任务上，重启后要等所有点位先巡检一轮才开始转，
        # 点位多的地块（H3 123 个点停了 15 分钟）会被中台误报离线。
        # 单独一条线程，也不和发件箱挤：传图慢的时候心跳不跟着等。
        if not (self._beater and self._beater.is_alive()):
            self._beater = threading.Thread(target=self._heartbeat_loop, name="hub-heartbeat", daemon=True)
            self._beater.start()

        from . import preview_relay
        if not isinstance(self.client, HubClient):
            return

        if not getattr(self, "_preview_thread", None):
            preview_client = HubClient(self.client.base, self.client.token, timeout=5)
            self._preview_thread = threading.Thread(target=preview_relay.run, args=(self, preview_client),
                                                    name="hub-preview", daemon=True)
            self._preview_thread.start()

    def _heartbeat_loop(self) -> None:
        while not self._stop.is_set():
            try:
                if self.app_version:
                    self.maybe_heartbeat(self.app_version)
            except Exception:  # noqa: BLE001 - 心跳线程不能退出
                log.exception("心跳异常")
            self._stop.wait(_HEARTBEAT_LOOP_SEC)

    def stop_threads(self, timeout: float = 5.0) -> None:
        """停掉发件箱和心跳两条后台线程（测试用；服务退出时进程直接结束，不需要调）"""
        self._stop.set()
        for t in (self._pusher, self._beater):
            if t and t.is_alive():
                t.join(timeout)

    def note_tick(self) -> None:
        """全局兜底任务跑了一次：说明调度器在转（第一轮巡检跑完后才开始转）"""
        self.last_tick_at = time.time()

    def _push_loop(self) -> None:
        last_purge = 0.0
        while not self._stop.is_set():
            try:
                self.flush()
                if time.time() - last_purge >= 3600:
                    self.store.purge()
                    last_purge = time.time()
            except Exception:  # noqa: BLE001 - 推送线程不能退出
                log.exception("发件箱推送异常")
            self._stop.wait(5)

    def load(self) -> None:
        version, package, fetched = self.store.load_config()
        self.version = version
        self.package = package
        self.fetched_at = fetched
        self._remember_closed(package)

    def _remember_closed(self, package: dict | None) -> None:
        closed = (package or {}).get("closed_events") or []
        self.closed_ids = {str(item.get("event_id")) for item in closed if isinstance(item, dict) and item.get("event_id")}
        self.store.mark_closed(self.closed_ids)

    @property
    def config_stale(self) -> bool:
        if not self.fetched_at:
            return True
        return time.time() - self.fetched_at > self.cfg.hub.cache_hours * 3600

    def refresh(self, force: bool = False) -> bool:
        """拉配置。没变化或暂时失败都沿用缓存。返回配置包是否换了。"""
        now = time.monotonic()
        if not force and self._last_refresh and now - self._last_refresh < _REFRESH_SEC:
            return False
        self._last_refresh = now
        changed = False
        try:
            data = (self.client._request("GET","/config",params={"relay":1,"version":self.version})
                    if getattr(self,"relay_mode",False) else self.client.config(self.version))
            self.fetched_at = time.time()
            if data.get("changed", True):
                package = data.get("config") if isinstance(data.get("config"), dict) else None
                version = str(data.get("version") or "")
                if package is not None and version and version != self.version:
                    self.package = package
                    self.version = version
                    self.store.save_config(version, package)
                    changed = True
                elif package is not None:
                    self.package = package
                    self.store.save_config(self.version, package)
            else:
                self.store.kv_set("config_fetched_at", str(self.fetched_at))
            self._remember_closed(self.package)
            self.stale = False
            if not self._adopted:
                self.adopt_remote()
                self._adopted = True
        except HubError as e:
            self.stale = self.config_stale
            log.warning("拉中台配置失败，继续用本地缓存（过期=%s）: %s", self.stale, e)
        return changed

    def adopt_remote(self) -> None:
        """重装或本地库是空的时，把中台还开着的事件和图片拉回来。"""
        try:
            remote = self.client.open_events()
        except HubError as e:
            log.warning("拉未关闭事件失败，本轮只用本地的: %s", e)
            return
        for item in remote:
            event_id = str(item.get("event_id") or "")
            if not event_id or self.store.has_pending(event_id):
                continue
            local = self.store.get_event(event_id)
            remote_seq = int(item.get("last_seq") or 0)
            if local and local["seq"] >= remote_seq and local["status"] == "open":
                continue
            boxes = _load_boxes(json.dumps(item.get("boxes") or []))
            self.store.upsert_event({
                "event_id": event_id,
                "point_record_id": str(item.get("point_record_id") or ""),
                "point_key": self._point_key(str(item.get("point_record_id") or "")),
                "count": int(item.get("alarm_count") or 1),
                "boxes_json": _boxes_json(boxes),
                "first_boxes_json": _boxes_json(boxes),
                "ai_reason": str(item.get("ai_reason") or ""),
                "created_ms": int(item.get("first_alarm_at") or 0),
                "seq": remote_seq,
                "status": "open",
                "latest_path": (local or {}).get("latest_path", ""),
                "first_path": (local or {}).get("first_path", ""),
                "recovery_path": "",
            })
            self._fetch_image(event_id, "latest")
            self._fetch_image(event_id, "first")

    def _point_key(self, record_id: str) -> str:
        for point in (self.package or {}).get("points") or []:
            if point.get("record_id") == record_id:
                return str(point.get("auto_no") or point.get("name") or "")
        return ""

    def _fetch_image(self, event_id: str, kind: str) -> None:
        row = self.store.get_event(event_id) or {}
        column = "latest_path" if kind == "latest" else "first_path"
        if row.get(column) and Path(row[column]).is_file():
            return
        try:
            raw = self.client.get_image(event_id, kind)
        except HubError:
            return
        if not raw:
            return
        path = self.store.images / event_id / f"{kind}.jpg"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        row[column] = str(path)
        row["event_id"] = event_id
        self.store.upsert_event(row)

    # ── 给巡检主循环的配置 ──

    def points(self) -> list[dict]:
        out = []
        for point in (self.package or {}).get("points") or []:
            fields = flatten_fields(point.get("fields"))
            if point.get("link"):
                fields[FIELDS.F_POINTS_LINK] = point["link"]
            if point.get("rule_code"):
                fields[FIELDS.F_POINTS_RULE] = point["rule_code"]
            if point.get("name"):
                fields.setdefault(FIELDS.F_POINTS_NAME, point["name"])
            if point.get("auto_no"):
                fields.setdefault(FIELDS.F_POINTS_AUTO, point["auto_no"])
            if point.get("scene"):
                fields.setdefault(FIELDS.F_POINTS_SCENE_CLASS, point["scene"])
            fields.setdefault(FIELDS.F_POINTS_PLOT, (self.package or {}).get("plot") or self.cfg.site_name)
            fields.setdefault(FIELDS.F_POINTS_SUBPLOT, (self.package or {}).get("sub_plot") or self.cfg.sub_plot)
            if point.get("status"):
                fields[FIELDS.F_POINTS_STATUS] = point["status"]
            entry = {"record_id": point.get("record_id") or "", "fields": fields}
            # 缺少此键为旧版单规则，显式空列表为未绑定，不能回退到表中旧值。
            if "rule_codes" in point:
                entry["rule_codes"] = point["rule_codes"]
            out.append(entry)
        return out

    def rules(self) -> dict[str, dict]:
        out = {}
        for code, row in ((self.package or {}).get("rules") or {}).items():
            if not isinstance(row, dict):
                continue
            out[str(code)] = {"record_id": row.get("record_id") or "", "fields": flatten_fields(row.get("fields"))}
            if row.get("tag"):
                out[str(code)]["tag"] = row["tag"]
        return out

    def model_override(self) -> dict | None:
        model = (self.package or {}).get("model") or {}
        if not isinstance(model, dict):
            return None
        return override_from_fields(flatten_fields(model.get("fields")), self.cfg.site_name)

    def release_for_upgrade(self) -> dict | None:
        release = (self.package or {}).get("release") or {}
        if not isinstance(release, dict):
            return None
        return release_from_fields(
            flatten_fields(release.get("fields")), str(release.get("record_id") or ""),
            self.cfg.site_name, self.cfg.sub_plot,
        )

    # ── 事件后端（EventWriter 调用）──

    def list_open(self, point_key: str) -> list[dict]:
        rows = []
        for event in self.store.open_for(point_key):
            if event["event_id"] in self.closed_ids:
                continue
            boxes = _load_boxes(event.get("boxes_json"))
            path = event.get("latest_path") or event.get("first_path") or ""
            name = "shot" + boxes_to_name_suffix(boxes)
            photos = [{"file_token": path, "name": name}] if path else []
            rows.append({
                "record_id": event["event_id"],
                "created_time": int(event.get("created_ms") or 0),
                "fields": {
                    FIELDS.F_REC_ALARM_STREAK: int(event.get("count") or 1),
                    FIELDS.F_REC_AI_REASON: event.get("ai_reason") or "",
                    FIELDS.F_REC_PHOTO: photos,
                    FIELDS.F_REC_REVIEW: REVIEW_TRACKING,
                },
            })
        return rows

    def still_tracking(self, event_id: str) -> bool:
        if event_id in self.closed_ids:
            return False
        row = self.store.get_event(event_id)
        return bool(row and row["status"] == "open")

    def read_image(self, token: str) -> bytes:
        path = Path(token)
        if path.is_file():
            return path.read_bytes()
        raise FileNotFoundError(token)

    def apply(self, action: Any, tracked: Any, ctx: Any) -> None:
        point = ctx.point
        point_id = point["record_id"]
        point_key = ctx.point_auto or ctx.point_name
        now_ms = int(time.time() * 1000)
        if action.kind == Kind.CREATE:
            event_id = str(uuid.uuid4())
            path = self._copy_image(event_id, "first", ctx.cap.file_path)
            boxes = list(action.boxes)
            self.store.upsert_event({
                "event_id": event_id, "point_record_id": point_id, "point_key": point_key,
                "count": 1, "boxes_json": _boxes_json(boxes), "first_boxes_json": _boxes_json(boxes),
                "ai_reason": ctx.ai_result.reason,
                "created_ms": now_ms, "seq": 1, "status": "open",
                "first_path": path, "latest_path": path, "recovery_path": "",
            })
            self._enqueue_event(event_id, 1, "create", ctx, boxes, 1, now_ms)
            self._enqueue_image(event_id, 1, "first", path, now_ms, boxes)
            self._remember(ctx, event_id, 1, boxes, path, now_ms, fresh=True, reason=ctx.ai_result.reason)
            return
        if tracked is None:
            raise RuntimeError(f"{action.kind} 缺少本地事件 {action.record_id}")
        event_id = action.record_id
        current = self.store.get_event(event_id) or {}
        seq = int(current.get("seq") or 0) + 1
        if action.kind == Kind.CLOSE:
            path = self._copy_image(event_id, "recovery", ctx.cap.file_path)
            self.store.upsert_event({
                **current, "event_id": event_id, "seq": seq, "status": "closed",
                "closed_at": current.get("closed_at") or time.time(), "recovery_path": path,
            })
            self._enqueue_event(event_id, seq, "close", ctx, [], int(current.get("count") or 1), now_ms)
            self._enqueue_image(event_id, seq, "recovery", path, now_ms, [])
            ctx._writer._forget(point_id, event_id)
            return
        # 位置 = 首次报警的框 ∪ 本轮的框。只留本轮的话，下一轮再框到首次那处会被当成新问题。
        first = _load_boxes(current.get("first_boxes_json")) or _load_boxes(current.get("boxes_json"))
        drawn = list(action.boxes)
        boxes = merge_boxes(first, drawn) if action.kind == Kind.BUMP else _load_boxes(current.get("boxes_json"))
        latest = current.get("latest_path") or ""
        if action.kind == Kind.BUMP:
            latest = self._copy_image(event_id, "latest", ctx.cap.file_path)
        # 比对确认旧问题仍在时，主分析可能正常或命中其他标签，沿用该事件的比对依据。
        reason = current.get("ai_reason", "") if action.compare_only else ctx.ai_result.reason
        self.store.upsert_event({
            **current, "event_id": event_id, "count": action.count, "seq": seq,
            "boxes_json": _boxes_json(boxes), "first_boxes_json": _boxes_json(first),
            "latest_path": latest, "status": "open", "ai_reason": reason,
        })
        # 事件先入队，图片后入队：同一轮推送时中台已经认识这个事件。
        # 上报的位置用合并后的框；画在这一张最新图上的仍只是本轮的框。
        self._enqueue_event(event_id, seq, "bump", ctx, boxes, action.count, now_ms,
                            compare_only=action.compare_only)
        if action.kind == Kind.BUMP:
            self._enqueue_image(event_id, seq, "latest", latest, now_ms, drawn)
        self._remember(ctx, event_id, action.count, boxes, latest or current.get("first_path") or "",
                       int(current.get("created_ms") or now_ms), fresh=bool(getattr(tracked, "fresh", False)),
                       reason=reason)

    def _remember(self, ctx: Any, event_id: str, count: int, boxes: list[Box], path: str,
                  created_ms: int, fresh: bool, reason: str) -> None:
        from src.event_tracker import OpenEvent
        from src.event_writer import _Tracked

        name = "shot" + boxes_to_name_suffix(boxes)
        photos = [{"file_token": path, "name": name}] if path else []
        ctx._writer._remember(ctx.point["record_id"], _Tracked(
            OpenEvent(event_id, count, boxes or None, created_ms), photos, reason, fresh=fresh,
        ))

    def _copy_image(self, event_id: str, kind: str, src: str) -> str:
        dest = self.store.images / event_id / f"{kind}.jpg"
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest)
        return str(dest)

    def _enqueue_event(self, event_id: str, seq: int, action: str, ctx: Any, boxes: list[Box],
                       count: int, at_ms: int, *, compare_only: bool = False) -> None:
        payload = {
            "event_id": event_id, "seq": seq, "action": action, "at": at_ms,
            "point_record_id": ctx.point["record_id"], "point_name": ctx.point_name,
            "unit_name": ctx.unit_name, "rule_code": ctx.rule_auto, "scene": ctx.scene,
            "count": count, "ai_status": ctx.ai_result.status, "ai_reason": ctx.ai_result.reason,
            "category": str(getattr(ctx.ai_result, "category", "") or ""),
            "boxes": [b.to_bbox() for b in boxes], "duration_ms": int(ctx.duration_ms or 0),
        }
        matches = getattr(ctx.ai_result, "matched_rule_codes", None)
        if compare_only:
            payload.update(ai_reason="", category="", rule_code="")
        elif matches and action != "close":
            payload["matched_rule_codes"] = matches
            # Freeze the assignment used for this frame. A queued event may arrive
            # after an operator has changed the live camera's tags.
            if ctx.point.get("rule_codes"):
                payload["analyzed_rule_codes"] = list(ctx.point["rule_codes"])
        self.store.enqueue("event", f"ev:{event_id}:{seq}", payload)

    def _enqueue_image(self, event_id: str, seq: int, kind: str, path: str, at_ms: int,
                       boxes: list[Box]) -> None:
        self.store.enqueue("image", f"img:{event_id}:{kind}:{seq}", {
            "event_id": event_id, "kind": kind, "taken_at": at_ms,
            "boxes": [b.to_bbox() for b in boxes],
        }, file_path=path)

    # ── 点位状态、心跳、发件箱 ──

    def report_point(self, record_id: str, status: str, reason: str = "", fail_count: int = 0,
                     when: float | None = None) -> bool:
        if status not in (POINT_STATUS_ACTIVE, POINT_STATUS_INACTIVE):
            return False
        when = when or time.time()
        err = ""
        if status == POINT_STATUS_INACTIVE:
            stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(when))
            err = f"[{stamp}] 连续{fail_count}次截图失败: {reason}"[:500]
        return self.store.set_point(record_id, status, err, int(when * 1000))

    def flush(self) -> None:
        if not self._flush_lock.acquire(blocking=False):
            return
        try:
            if not self._flush_points():
                return
            for job in self.store.due():
                payload = self.store.payload(job)
                event_id = str(payload.get("event_id") or "")
                if job["kind"] == "image" and event_id and self.store.event_still_queued(event_id):
                    continue
                try:
                    self._send(job, payload)
                except HubError as e:
                    self._fail_job(job, str(e), dead=not e.retryable and not self._durable(job))
                    if e.outage:
                        log.warning("中台暂不可用，本轮剩余任务下轮再推: %s", e)
                        return
                except Exception as e:  # noqa: BLE001 - 超时等未预期的失败也不能把事件丢掉
                    log.warning("发件箱 %s 失败: %s", job["dedup_key"], e)
                    self._fail_job(job, str(e), dead=False)
                    self.store.kv_set("last_push_error", str(e)[:200])
                    return
                else:
                    self.store.finish(job["id"])
                    self._note_closed(payload)
            self.store.kv_set("last_push_error", "")
            self._flush_runtime()
        finally:
            self._flush_lock.release()

    def record_runtime(self, record_id, run_status, error_code='', last_ai_at=None, heartbeat_at=None, error_detail=''):
        self.store.record_runtime(record_id,run_status,error_code,last_ai_at,heartbeat_at=heartbeat_at,error_detail=error_detail)

    def _flush_runtime(self):
        if time.monotonic() < getattr(self, '_runtime_retry_after', 0):
            return
        rows=self.store.runtime_pending()
        if not rows:
            return
        try:
            self.client.points_runtime([dict(record_id=r['record_id'],at=r['at_ms'],
                run_status=r['run_status'],error_code=r['error_code'],error_detail=r.get('error_detail') or '',last_ai_at=r['last_ai_at'],heartbeat_at=r['heartbeat_at']) for r in rows])
            self.store.runtime_ack(rows)
        except Exception:
            # New telemetry must not interrupt legacy event/point delivery; retain pending samples.
            log.warning('逐点运行结果未送达，保留待下轮上报')
            self._runtime_retry_after = time.monotonic() + 60

    @staticmethod
    def _durable(job: dict) -> bool:
        return job["kind"] in ("event", "image")

    def _fail_job(self, job: dict, error: str, dead: bool) -> None:
        attempts = int(job["attempts"]) + 1
        # 事件和图片永远不进 dead：令牌失效、读超时都只是推迟，不是这条报警没发生过。
        if self._durable(job):
            dead = False
        self.store.retry(job["id"], attempts, error, dead)
        self.store.kv_set("last_push_error", error[:200])
        if dead:
            log.error("发件箱 %s 不再重试: %s", job["dedup_key"], error)
        else:
            log.warning("发件箱 %s 第 %s 次失败，稍后重试: %s", job["dedup_key"], attempts, error)

    def _send(self, job: dict, payload: dict) -> None:
        if job["kind"] == "event":
            result = self.client.post_event(payload)
            if result.get("status") == "closed":
                self.closed_ids.add(payload["event_id"])
                self.store.mark_closed({payload["event_id"]})
            return
        if job["kind"] == "image":
            raw = Path(job["file_path"]).read_bytes()
            self.client.put_image(payload["event_id"], payload["kind"], raw,
                                  taken_at=int(payload.get("taken_at") or 0),
                                  boxes=payload.get("boxes") or None)
            return
        raise HubError(422, "bad_job", "未知的发件箱类型")

    def _note_closed(self, payload: dict) -> None:
        if payload.get("action") == "close":
            self.store.mark_closed({str(payload.get("event_id") or "")})

    def _flush_points(self) -> bool:
        try:
            last = float(self.store.kv_get("point_summary_at") or 0)
        except ValueError:
            last = 0.0
        summary = time.time() - last >= _POINT_SUMMARY_SEC
        rows = self.store.points(pending_only=not summary)
        if not rows:
            if summary:
                self.store.kv_set("point_summary_at", str(time.time()))
            return True
        try:
            self.client.points_status([
                {"record_id": row["record_id"], "status": row["status"], "err_log": row["err_log"],
                 "at": int(row["at_ms"])} for row in rows
            ])
        except HubError as e:
            log.warning("点位状态上报失败，留到下轮: %s", e)
            self.store.kv_set("last_push_error", str(e)[:200])
            return not e.outage
        self.store.clear_point_pending([row["record_id"] for row in rows])
        if summary:
            self.store.kv_set("point_summary_at", str(time.time()))
        return True

    def maybe_heartbeat(self, version: str, force: bool = False) -> bool:
        # 后台心跳线程、全局兜底任务、启动和升级回写都会调到这里：串行，免得同一刻发两次
        with self._heartbeat_lock:
            now = time.monotonic()
            if not force:
                if self._last_heartbeat and now - self._last_heartbeat < _HEARTBEAT_SEC:
                    return False
                if self._last_heartbeat_try and now - self._last_heartbeat_try < _HEARTBEAT_RETRY_SEC:
                    return False
            self._last_heartbeat_try = now
            return self._send_heartbeat(version, now)

    def _send_heartbeat(self, version: str, now: float) -> bool:
        from .central_capture import is_worker
        if is_worker():
            return True
        upgrade = None
        raw = self.store.kv_get("upgrade")
        if raw:
            try:
                upgrade = json.loads(raw)
            except ValueError:
                upgrade = None
        counts = self.store.counts()
        payload = {
            "version": version,
            "config_version": self.version,
            "config_stale": self.config_stale,
            "stats": {
                "relay_only": getattr(self, "relay_mode", False),
                "fleet_relay": getattr(self, "relay_mode", False),
                "outbox_pending": counts["outbox_pending"],
                "outbox_dead": counts["outbox_dead"],
                "last_push_error": self.store.kv_get("last_push_error"),
                # 毫秒；last_tick_at=0 表示重启后第一轮巡检还没跑完
                "started_at": int(self.started_at * 1000),
                "last_tick_at": int(self.last_tick_at * 1000),
            },
        }
        if isinstance(upgrade, dict) and upgrade.get("result"):
            payload["upgrade"] = upgrade
        try:
            self.client.heartbeat(payload)
        except HubError as e:
            log.warning("心跳失败，下轮再报: %s", e)
            return False
        self._last_heartbeat = now
        if upgrade:
            self.store.kv_set("upgrade", "")
        return True

    def note_upgrade(self, record_id: str, result: str, err_log: str) -> None:
        # 拿心跳锁：后台心跳发送成功后会清空 upgrade，不能把发送途中新记下的结果一起清掉
        with self._heartbeat_lock:
            self.store.kv_set("upgrade", json.dumps({
                "record_id": record_id, "result": result[:500], "err_log": err_log[:500],
            }, ensure_ascii=False))

    def self_check(self) -> list[str]:
        problems = []
        try:
            self.client.health()
            self.refresh(force=True)
        except HubError as e:
            return [f"连不上中台: {e}"]
        if not self.points():
            problems.append("中台没有下发可巡检点位，检查机器登记的标准地块 / 子地块")
        remote = self.model_override()
        if remote is None and not self.cfg.ai_provider.get_all_keys():
            problems.append("中台模型配置和本地都没有可用的 API KEY")
        return problems
