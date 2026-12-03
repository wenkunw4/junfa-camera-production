"""中台视觉大模型二次审核（现阶段为影子模式：仅异步审核落库，不阻塞/不拦截建单与通知）。

设计要点：
- 仅在后台 worker 空闲（所有到期发件箱任务已处理完）时每次最多审核 1 条新事件，避免影响天问建单与飞书通知。
- 默认只审核「启用审核之后」产生且在 max_age_hours 内、首图已就绪的新事件，防止上线瞬间回扫历史千余张图挤爆本机 A10。
- 送审图片采用「全景带红框图 + 框内局部放大原图（最多 max_crops 张）」组合，默认关闭思考（think=False），
  兼顾小目标召回率与单槽（-np 1）共享 GPU 的低耗时（约 5s/单）。
- 连续失败达到阈值自动熔断冷却，绝不拖死后台进程。
- 每日上午（默认 09:00）自动生成昨日误判识别与影子审核日报卡片，推送到运维群（AI_INSPECTION_OPS_CHAT_ID）。
"""
from __future__ import annotations

import base64
import datetime as dt
import io
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests
from PIL import Image

from . import cells, clock, db, outbox, runtime
from .config import AuditConfig

log = logging.getLogger(__name__)

SINCE_KV = "ai_audit:since"
VALID_VERDICTS = ("确认", "误判", "存疑")
VERDICT_PARSE_ERROR = "解析失败"
MAX_RAW_RESPONSE = 2000

PROMPT_TMPL = """你是物业公区视频巡检的终审审核员。前序小模型刚报了一条疑似违规，但它容易把地面反光、阴影、污渍、车轮印、地锁/锥桶/固定设施、停在车位内的正常车辆、或保洁/装卸/清运等正常作业误判为违规。
请你独立仔细看图（{image_hint}），只保留画面证据充分、确需派单处置的真实违规。

【点位信息】{site} · {point_name}
【前序分类】{category}
【巡检规则】{rule_name}
【前序标注】{labels}
【前序报警】{ai_reason}

【审核标准】
1. 乱扔垃圾/散落废弃物：地面/草坪上有清晰可辨的无主散落废弃物（塑料袋、包装纸、纸箱、果皮、饮料瓶、餐盒、散落垃圾袋）。以下不算违规：垃圾桶内、整齐堆放的物品、地面反光/光斑/阴影/污渍/车轮印、地锁/锥桶/工具车/固定设施、现场有保洁/快递/装卸作业、远景看不清的噪点。
2. 垃圾桶满溢：清晰可见垃圾桶且垃圾明显超出桶口外溢或桶旁地面成堆散落。桶盖盖着、未超出桶口、正在清运或看不清均不算。
3. 违停车：仅四轮汽车，车身主体明显停在行车道/过道/消防通道并阻挡通行，且车门全关、车灯全灭、车旁无人。停在车位线内（含靠墙/靠柱车位）、看不清车位线无法确认占道、有人/开门/亮灯的均不算。
4. 淹水/积水：可见明显的真实液态积水层（清晰水洼边界、水面波纹或扭曲倒影，且成片面积>0.5㎡）。环氧地坪反光、灯光光斑、打磨亮痕、陈旧深色污渍、潮湿印记或保洁洗地均不算。
5. 火灾/浓烟：清晰可见明火或真实浓烟；光斑、灰尘、水汽不算。

【输出要求】
严格输出单个 JSON，不要输出多余文字：
{{"verdict": "确认|误判|存疑", "what_seen": "实际看到的物体或画面情况（20字内）", "reason": "判定理由（50字内）"}}
"""


@dataclass
class AuditResponse:
    content: str
    prompt_tokens: int = 0
    eval_tokens: int = 0
    cost_ms: int = 0


class AuditClient:
    """支持本地 Ollama（/api/chat）及 OpenAI 兼容视觉接口（/chat/completions）。"""

    def __init__(self, cfg: AuditConfig, on_call: Optional[Callable] = None, session=None):
        self.cfg = cfg
        self._on_call = on_call
        self._sess = session or requests.Session()

    def _log(self, ms: int, code: str, err: str = "") -> None:
        if self._on_call:
            self._on_call("ai_audit", self.cfg.model or self.cfg.provider, ms, code, err[:200])

    def ask(self, prompt: str, images_bytes: List[bytes]) -> AuditResponse:
        provider = (self.cfg.provider or "ollama").strip().lower()
        if provider == "ollama":
            return self._ask_ollama(prompt, images_bytes)
        if provider == "openai":
            return self._ask_openai(prompt, images_bytes)
        raise ValueError("不支持的审核模型 provider：%s" % provider)

    def _ask_ollama(self, prompt: str, images_bytes: List[bytes]) -> AuditResponse:
        url = self.cfg.base_url.rstrip("/") + "/api/chat"
        b64_imgs = [base64.b64encode(raw).decode("ascii") for raw in images_bytes]
        payload = {
            "model": self.cfg.model,
            "stream": False,
            "think": bool(self.cfg.think),
            "options": {"temperature": 0, "num_predict": 1024 if self.cfg.think else 256},
            "messages": [{"role": "user", "content": prompt, "images": b64_imgs}],
        }
        headers = {"Content-Type": "application/json"}
        if self.cfg.api_key:
            headers["Authorization"] = "Bearer " + self.cfg.api_key
        t0 = time.monotonic()
        try:
            r = self._sess.post(url, json=payload, headers=headers, timeout=(5, self.cfg.timeout_sec))
            r.raise_for_status()
            data = r.json()
            ms = int((time.monotonic() - t0) * 1000)
            msg = data.get("message") if isinstance(data, dict) else {}
            content = str((msg or {}).get("content") or "")
            self._log(ms, "0")
            return AuditResponse(
                content=content,
                prompt_tokens=int(data.get("prompt_eval_count") or 0),
                eval_tokens=int(data.get("eval_count") or 0),
                cost_ms=ms,
            )
        except Exception as e:  # noqa: BLE001
            ms = int((time.monotonic() - t0) * 1000)
            self._log(ms, type(e).__name__, str(e))
            raise

    def _ask_openai(self, prompt: str, images_bytes: List[bytes]) -> AuditResponse:
        base = self.cfg.base_url.rstrip("/")
        url = base if base.endswith("/chat/completions") else base + "/chat/completions"
        parts: List[dict] = [{"type": "text", "text": prompt}]
        for raw in images_bytes:
            b64 = base64.b64encode(raw).decode("ascii")
            parts.append({"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + b64}})
        payload = {
            "model": self.cfg.model,
            "temperature": 0,
            "max_tokens": 1024 if self.cfg.think else 256,
            "messages": [{"role": "user", "content": parts}],
        }
        headers = {"Content-Type": "application/json"}
        if self.cfg.api_key:
            headers["Authorization"] = "Bearer " + self.cfg.api_key
        t0 = time.monotonic()
        try:
            r = self._sess.post(url, json=payload, headers=headers, timeout=(5, self.cfg.timeout_sec))
            r.raise_for_status()
            data = r.json()
            ms = int((time.monotonic() - t0) * 1000)
            choices = data.get("choices") or []
            msg = (choices[0].get("message") or {}) if choices else {}
            content = msg.get("content") or ""
            if isinstance(content, list):
                content = "".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
            usage = data.get("usage") or {}
            self._log(ms, "0")
            return AuditResponse(
                content=str(content),
                prompt_tokens=int(usage.get("prompt_tokens") or 0),
                eval_tokens=int(usage.get("completion_tokens") or 0),
                cost_ms=ms,
            )
        except Exception as e:  # noqa: BLE001
            ms = int((time.monotonic() - t0) * 1000)
            self._log(ms, type(e).__name__, str(e))
            raise


class CircuitBreaker:
    """连续失败自动冷却，避免 Ollama 异常时持续拖慢 worker 轮询。"""

    def __init__(self, fail_threshold: int = 3, pause_sec: int = 300):
        self.fail_threshold = fail_threshold
        self.pause_sec = pause_sec
        self.consecutive_failures = 0
        self.paused_until = 0.0

    def allow(self, now_mono: Optional[float] = None) -> bool:
        t = time.monotonic() if now_mono is None else now_mono
        return t >= self.paused_until

    def record_ok(self) -> None:
        self.consecutive_failures = 0
        self.paused_until = 0.0

    def record_fail(self, now_mono: Optional[float] = None) -> bool:
        """记录一次失败；触发冷却返回 True。"""
        self.consecutive_failures += 1
        if self.consecutive_failures >= self.fail_threshold:
            t = time.monotonic() if now_mono is None else now_mono
            self.paused_until = t + self.pause_sec
            return True
        return False


def _parse_boxes(raw_json: Optional[str]) -> List[dict]:
    if not raw_json:
        return []
    try:
        items = json.loads(raw_json)
    except ValueError:
        return []
    return [b for b in items if isinstance(b, dict)] if isinstance(items, list) else []


def crop_boxes(raw_original: bytes, boxes: List[dict], max_crops: int = 2) -> List[bytes]:
    """按 0~1000 归一化框坐标从无框原图裁出局部放大图（640x480 JPEG）。"""
    if not raw_original or not boxes or max_crops <= 0:
        return []
    try:
        im = Image.open(io.BytesIO(raw_original)).convert("RGB")
    except Exception:  # noqa: BLE001
        return []
    w, h = im.size
    crops: List[bytes] = []
    for b in boxes:
        if len(crops) >= max_crops:
            break
        coords = b.get("box_2d")
        if not isinstance(coords, (list, tuple)) or len(coords) != 4:
            continue
        try:
            x1, y1, x2, y2 = [float(v) for v in coords]
        except (TypeError, ValueError):
            continue
        if max(x1, y1, x2, y2) <= 1000:
            x1, x2 = x1 * w / 1000.0, x2 * w / 1000.0
            y1, y2 = y1 * h / 1000.0, y2 * h / 1000.0
        x1, x2 = sorted((x1, x2))
        y1, y2 = sorted((y1, y2))
        if x2 <= x1 or y2 <= y1:
            continue
        pad_x = max((x2 - x1) * 1.5, 120.0)
        pad_y = max((y2 - y1) * 1.5, 90.0)
        rect = (
            int(max(0, x1 - pad_x)),
            int(max(0, y1 - pad_y)),
            int(min(w, x2 + pad_x)),
            int(min(h, y2 + pad_y)),
        )
        if rect[2] <= rect[0] or rect[3] <= rect[1]:
            continue
        piece = im.crop(rect)
        piece.thumbnail((640, 480), Image.LANCZOS)
        buf = io.BytesIO()
        piece.save(buf, "JPEG", quality=88)
        crops.append(buf.getvalue())
    return crops


def build_images(store, first_img: dict, boxes: List[dict], max_crops: int = 2) -> List[bytes]:
    """返回送审图片列表：[全景带框图, 局部放大原图1, ...]。"""
    full_marked = store.read(first_img, marked=True)
    if not boxes or max_crops <= 0:
        return [full_marked]
    raw_original = store.read(first_img, marked=False)
    return [full_marked] + crop_boxes(raw_original, boxes, max_crops=max_crops)


def build_prompt(ev: dict, boxes: List[dict], image_count: int) -> str:
    site = cells.site_label(ev["plot"], ev.get("sub_plot") or "")
    labels = "、".join(dict.fromkeys(str(b.get("label") or "").strip() for b in boxes if str(b.get("label") or "").strip()))
    if image_count > 1:
        image_hint = f"第1张为全景监控图，红色方框为前序模型标出的疑似位置；后{image_count - 1}张为对应红框周围的局部放大原图"
    elif boxes:
        image_hint = "图中的红色方框为前序模型标出的疑似位置"
    else:
        image_hint = "未画框，请审视整张监控画面"
    return PROMPT_TMPL.format(
        image_hint=image_hint,
        site=site,
        point_name=ev.get("point_name") or ev.get("point_key") or "-",
        category=ev.get("category") or ev.get("scene") or "-",
        rule_name=ev.get("rule_name") or ev.get("rule_code") or "-",
        labels=labels or "无坐标标注",
        ai_reason=(ev.get("ai_reason") or "").strip()[:400] or "无文字描述",
    )


def _normalize_verdict(val: Any) -> str:
    s = str(val or "").strip()
    if not s or "|" in s:
        return ""
    if s in VALID_VERDICTS:
        return s
    if s.startswith(("确认", "是", "违规", "真实")):
        return "确认"
    if s.startswith(("误判", "误报", "否", "正常", "不是")):
        return "误判"
    if s.startswith(("存疑", "不确定", "疑似", "无法")):
        return "存疑"
    return ""


def parse_verdict(text: str) -> Tuple[str, str, str]:
    """解析模型返回 → (verdict, what_seen, reason)。解析失败返回 ('解析失败', '', 截断原文)。"""
    cleaned = re.sub(r"<think>.*?(</think>|$)", "", text or "", flags=re.S)
    cleaned = cleaned.replace("<|begin_of_box|>", "").replace("<|end_of_box|>", "")
    for chunk in reversed(re.findall(r"\{[^{}]*\}", cleaned, flags=re.S)):
        try:
            obj = json.loads(chunk)
        except ValueError:
            continue
        if not isinstance(obj, dict) or "verdict" not in obj:
            continue
        verdict = _normalize_verdict(obj.get("verdict"))
        if verdict:
            what_seen = str(obj.get("what_seen") or "").strip()[:255]
            reason = str(obj.get("reason") or "").strip()[:512]
            return verdict, what_seen, reason
    return VERDICT_PARSE_ERROR, "", (cleaned.strip() or (text or "").strip())[:200]


def ensure_since(conn) -> dt.datetime:
    """首次启用影子审核时记下当前时间水位，避免上线后把历史旧事件全量回扫挤爆本机 GPU。"""
    raw = runtime.kv_get(conn, SINCE_KV)
    if raw:
        try:
            return dt.datetime.fromisoformat(raw)
        except ValueError:
            pass
    now = clock.now()
    runtime.kv_set(conn, SINCE_KV, now.isoformat(" "))
    return now


def pick_next(conn, cfg: AuditConfig) -> Optional[str]:
    """挑出一条待审核事件（首图已就绪，且在水位与 max_age_hours 内），没有返回 None。"""
    now = clock.now()
    since = ensure_since(conn)
    floor = max(since, now - dt.timedelta(hours=max(1, int(cfg.max_age_hours))))
    retry_before = now - dt.timedelta(seconds=max(10, int(cfg.retry_delay_sec)))
    row = db.one(
        conn,
        "SELECT e.event_id FROM ai_inspection_event e "
        "JOIN ai_inspection_event_image i ON i.event_id=e.event_id AND i.kind='first' AND i.state='ready' "
        "LEFT JOIN ai_inspection_audit a ON a.event_id=e.event_id "
        "WHERE e.created_at>=%s AND ("
        "  a.id IS NULL OR (a.status='retry' AND a.attempts<%s AND a.updated_at<=%s)"
        ") ORDER BY e.id ASC LIMIT 1",
        (floor, max(1, int(cfg.max_attempts)), retry_before),
    )
    return row["event_id"] if row else None


def _upsert_audit(conn, event_id: str, values: dict, now: dt.datetime) -> dict:
    existing = db.one(conn, "SELECT id, attempts FROM ai_inspection_audit WHERE event_id=%s", (event_id,))
    if existing:
        upd = dict(values, updated_at=now)
        db.update(conn, "ai_inspection_audit", upd, "id=%s", (existing["id"],))
    else:
        ins = dict(values, event_id=event_id, created_at=now, updated_at=now)
        db.insert(conn, "ai_inspection_audit", ins, ignore=True)
    return db.one(conn, "SELECT * FROM ai_inspection_audit WHERE event_id=%s", (event_id,))


def audit_event(conn, ctx: runtime.Ctx, store, event_id: str, *, force: bool = False) -> Optional[dict]:
    """对单条事件执行审核并落库（影子模式不改动事件/工单状态）。"""
    cfg = ctx.cfg.audit
    ev = db.one(conn, "SELECT * FROM ai_inspection_event WHERE event_id=%s", (event_id,))
    if ev is None:
        return None
    existing = db.one(conn, "SELECT * FROM ai_inspection_audit WHERE event_id=%s", (event_id,))
    if existing and not force and existing["status"] in ("done", "skipped", "error"):
        return existing
    now = clock.now()
    attempts = (int(existing["attempts"]) + 1) if existing else 1
    first_img = store.get_row(conn, event_id, "first")
    mode = (cfg.mode or "shadow").strip().lower()
    if first_img is None:
        return _upsert_audit(conn, event_id, {
            "mode": mode, "status": "skipped", "provider": cfg.provider, "model": cfg.model,
            "verdict": "", "what_seen": "", "reason": "缺少首图", "image_count": 0,
            "prompt_tokens": 0, "eval_tokens": 0, "cost_ms": 0, "attempts": attempts,
            "last_error": "缺少首图", "event_ai_reason": ev.get("ai_reason") or "", "raw_response": "",
        }, now)
    boxes = _parse_boxes(first_img.get("boxes_json")) or _parse_boxes(ev.get("boxes_json"))
    try:
        imgs = build_images(store, first_img, boxes, max_crops=cfg.max_crops)
    except FileNotFoundError:
        return _upsert_audit(conn, event_id, {
            "mode": mode, "status": "skipped", "provider": cfg.provider, "model": cfg.model,
            "verdict": "", "what_seen": "", "reason": "首图文件不存在", "image_count": 0,
            "prompt_tokens": 0, "eval_tokens": 0, "cost_ms": 0, "attempts": attempts,
            "last_error": "首图文件不存在", "event_ai_reason": ev.get("ai_reason") or "", "raw_response": "",
        }, now)
    prompt = build_prompt(ev, boxes, len(imgs))
    auditor = ctx.auditor or AuditClient(cfg, on_call=ctx.log_call)
    try:
        res = auditor.ask(prompt, imgs)
    except Exception as e:  # noqa: BLE001
        status = "retry" if attempts < max(1, int(cfg.max_attempts)) else "error"
        err = ("%s: %s" % (type(e).__name__, e))[:512]
        log.warning("影子审核失败 event=%s attempt=%d/%d status=%s: %s",
                    event_id, attempts, cfg.max_attempts, status, err)
        return _upsert_audit(conn, event_id, {
            "mode": mode, "status": status, "provider": cfg.provider, "model": cfg.model,
            "verdict": "", "what_seen": "", "reason": "", "image_count": len(imgs),
            "prompt_tokens": 0, "eval_tokens": 0, "cost_ms": 0, "attempts": attempts,
            "last_error": err, "event_ai_reason": ev.get("ai_reason") or "", "raw_response": "",
        }, now)
    verdict, what_seen, reason = parse_verdict(res.content)
    row = _upsert_audit(conn, event_id, {
        "mode": mode, "status": "done", "provider": cfg.provider, "model": cfg.model,
        "verdict": verdict, "what_seen": what_seen, "reason": reason, "image_count": len(imgs),
        "prompt_tokens": res.prompt_tokens, "eval_tokens": res.eval_tokens, "cost_ms": res.cost_ms,
        "attempts": attempts, "last_error": "", "event_ai_reason": ev.get("ai_reason") or "",
        "raw_response": (res.content or "")[:MAX_RAW_RESPONSE],
    }, now)
    log.info("影子审核完成 event=%s plot=%s point=%s imgs=%d verdict=%s cost=%dms seen=%s",
             event_id[:8], ev["plot"], ev["point_name"], len(imgs), verdict, res.cost_ms, what_seen[:30])
    return row


def run_shadow_step(conn, ctx: runtime.Ctx, store, breaker: Optional[CircuitBreaker] = None) -> Optional[str]:
    """后台 worker 每次空闲轮调用：最多审 1 条事件。返回简短日志或 None。"""
    cfg = ctx.cfg.audit
    if not cfg.enabled:
        return None
    if breaker and not breaker.allow():
        return None
    event_id = pick_next(conn, cfg)
    if not event_id:
        return None
    row = audit_event(conn, ctx, store, event_id)
    if row is None:
        return None
    if row["status"] in ("retry", "error"):
        if breaker and breaker.record_fail():
            log.warning("影子审核连续失败 %d 次，冷却 %d 秒（不影响正常派单）",
                        breaker.consecutive_failures, breaker.pause_sec)
        return f"{event_id[:8]} {row['status']}"
    if breaker:
        breaker.record_ok()
    return f"{event_id[:8]} {row['verdict']} ({row['cost_ms']}ms)"


def purge_old(conn, keep_days: int = 180, batch: int = 5000, max_batches: int = 20) -> int:
    cutoff = clock.now() - dt.timedelta(days=max(1, int(keep_days)))
    total = 0
    for _ in range(max_batches):
        n = db.execute(conn, "DELETE FROM ai_inspection_audit WHERE created_at<%s LIMIT %s", (cutoff, batch))
        total += n
        if n < batch:
            break
    return total


# ── 查询、对账统计与昨日日报 ──

def _event_category(row: dict) -> str:
    cat = (row.get("category") or "").strip()
    if cat:
        return cat
    return "保洁" if "环境" in str(row.get("scene") or "") else "秩序"


def list_audits(conn, *, verdict: str = "", status: str = "", plot: str = "",
                days: int = 7, limit: int = 200) -> list:
    cutoff = clock.now() - dt.timedelta(days=max(1, min(int(days), 365)))
    sql = (
        "SELECT a.id, a.event_id, a.mode, a.status, a.provider, a.model, a.verdict, "
        "a.what_seen, a.reason, a.image_count, a.prompt_tokens, a.eval_tokens, "
        "a.cost_ms, a.attempts, a.last_error, a.event_ai_reason, a.created_at, a.updated_at, "
        "e.plot, e.sub_plot, e.point_name, e.rule_code, e.rule_name, e.category, e.scene, "
        "e.alarm_count, e.is_misjudge, e.first_alarm_at, "
        "o.tw_order_id, o.state AS order_state, o.handling_status, o.ai_misjudge_note "
        "FROM ai_inspection_audit a "
        "LEFT JOIN ai_inspection_event e ON e.event_id=a.event_id "
        "LEFT JOIN ai_inspection_order o ON o.event_id=a.event_id "
        "WHERE a.created_at>=%s"
    )
    args: list = [cutoff]
    if verdict:
        sql += " AND a.verdict=%s"
        args.append(verdict)
    if status:
        sql += " AND a.status=%s"
        args.append(status)
    if plot:
        sql += " AND e.plot=%s"
        args.append(plot)
    sql += " ORDER BY a.id DESC LIMIT %s"
    args.append(max(1, min(int(limit), 1000)))
    return db.query(conn, sql, args)


def summary(conn, *, days: int = 7) -> dict:
    """汇总近 N 天影子审核效果，并自动与天问工单反馈（handling_status / is_misjudge）交叉对账。"""
    days = max(1, min(int(days), 365))
    cutoff = clock.now() - dt.timedelta(days=days)
    rows = db.query(
        conn,
        "SELECT a.status, a.verdict, a.cost_ms, a.prompt_tokens, a.eval_tokens, "
        "e.category, e.scene, e.is_misjudge, o.handling_status "
        "FROM ai_inspection_audit a "
        "LEFT JOIN ai_inspection_event e ON e.event_id=a.event_id "
        "LEFT JOIN ai_inspection_order o ON o.event_id=a.event_id "
        "WHERE a.created_at>=%s",
        (cutoff,),
    )
    status_counts: Dict[str, int] = {}
    verdict_counts: Dict[str, int] = {}
    by_category: Dict[str, Dict[str, int]] = {}
    done_ms: List[int] = []
    done_in: List[int] = []
    done_out: List[int] = []
    vs_feedback = {
        "confirmed_misjudge": {"total": 0, "reject": 0, "uncertain": 0, "confirm": 0, "other": 0},
        "completed_order": {"total": 0, "confirm": 0, "reject": 0, "uncertain": 0, "other": 0},
        "no_feedback_yet": {"total": 0, "confirm": 0, "reject": 0, "uncertain": 0, "other": 0},
    }
    verdict_key = {"确认": "confirm", "误判": "reject", "存疑": "uncertain"}

    for r in rows:
        st = r["status"] or ""
        status_counts[st] = status_counts.get(st, 0) + 1
        if st != "done":
            continue
        v = r["verdict"] or VERDICT_PARSE_ERROR
        verdict_counts[v] = verdict_counts.get(v, 0) + 1
        done_ms.append(int(r["cost_ms"] or 0))
        done_in.append(int(r["prompt_tokens"] or 0))
        done_out.append(int(r["eval_tokens"] or 0))
        cat = _event_category(r)
        bucket = by_category.setdefault(cat, {})
        bucket[v] = bucket.get(v, 0) + 1

        hs = int(r["handling_status"] or 0)
        is_mj = bool(r.get("is_misjudge")) or hs == 2
        if is_mj:
            group = vs_feedback["confirmed_misjudge"]
        elif hs == 1:
            group = vs_feedback["completed_order"]
        else:
            group = vs_feedback["no_feedback_yet"]
        group["total"] += 1
        group[verdict_key.get(v, "other")] += 1

    done_n = len(done_ms)
    return {
        "days": days,
        "since": runtime.kv_get(conn, SINCE_KV) or "",
        "total": len(rows),
        "by_status": status_counts,
        "by_verdict": verdict_counts,
        "reject_rate": round(verdict_counts.get("误判", 0) / done_n, 4) if done_n else 0.0,
        "avg_cost_ms": round(sum(done_ms) / done_n) if done_n else 0,
        "max_cost_ms": max(done_ms) if done_ms else 0,
        "avg_prompt_tokens": round(sum(done_in) / done_n) if done_n else 0,
        "avg_eval_tokens": round(sum(done_out) / done_n) if done_n else 0,
        "by_category": by_category,
        "vs_feedback": vs_feedback,
    }


def daily_stats(conn, target_date: Optional[dt.date] = None) -> dict:
    """按单个自然日（默认昨天，北京时间）统计巡检事件、影子审核与天问反馈对账明细。"""
    day = target_date or (clock.now() - dt.timedelta(days=1)).date()
    start = dt.datetime.combine(day, dt.time.min)
    end = start + dt.timedelta(days=1)
    rows = db.query(
        conn,
        "SELECT e.event_id, e.plot, e.sub_plot, e.point_name, e.category, e.scene, "
        "e.ai_reason AS cur_ai_reason, e.is_misjudge, e.created_at, "
        "a.status AS audit_status, a.verdict, a.what_seen, a.reason AS audit_reason, "
        "a.cost_ms, a.event_ai_reason, "
        "o.state AS order_state, o.handling_status, o.ai_misjudge_note "
        "FROM ai_inspection_event e "
        "LEFT JOIN ai_inspection_audit a ON a.event_id=e.event_id "
        "LEFT JOIN ai_inspection_order o ON o.event_id=e.event_id "
        "WHERE e.created_at>=%s AND e.created_at<%s "
        "ORDER BY e.id DESC",
        (start, end),
    )
    verdicts: Dict[str, int] = {}
    by_category: Dict[str, Dict[str, int]] = {}
    done_ms: List[int] = []
    done = failed = skipped = unaudited = 0
    vs_feedback = {
        "confirmed_misjudge": {"total": 0, "audited": 0, "reject": 0, "uncertain": 0, "confirm": 0, "other": 0},
        "completed_order": {"total": 0, "audited": 0, "confirm": 0, "reject": 0, "uncertain": 0, "other": 0},
        "in_progress": 0,
    }
    verdict_key = {"确认": "confirm", "误判": "reject", "存疑": "uncertain"}
    reject_samples: List[dict] = []
    potential_false_kills: List[dict] = []
    missed_misjudges: List[dict] = []

    def _sample(r: dict) -> dict:
        return {
            "event_id": r["event_id"],
            "site": cells.site_label(r["plot"], r.get("sub_plot") or ""),
            "point_name": r.get("point_name") or "-",
            "category": _event_category(r),
            "ai_reason": (r.get("event_ai_reason") or r.get("cur_ai_reason") or "").strip()[:60],
            "what_seen": (r.get("what_seen") or "").strip()[:40],
            "audit_reason": (r.get("audit_reason") or "").strip()[:80],
            "feedback": (r.get("ai_misjudge_note") or "").strip()[:60],
        }

    for r in rows:
        st = r.get("audit_status") or ""
        hs = int(r.get("handling_status") or 0)
        is_mj = bool(r.get("is_misjudge")) or hs == 2
        if is_mj:
            vs_feedback["confirmed_misjudge"]["total"] += 1
        elif hs == 1:
            vs_feedback["completed_order"]["total"] += 1
        elif r.get("order_state") == "created":
            vs_feedback["in_progress"] += 1

        if not st:
            unaudited += 1
            continue
        if st == "skipped":
            skipped += 1
            continue
        if st != "done":
            failed += 1
            continue

        done += 1
        v = r.get("verdict") or VERDICT_PARSE_ERROR
        verdicts[v] = verdicts.get(v, 0) + 1
        done_ms.append(int(r.get("cost_ms") or 0))

        cat = _event_category(r)
        cb = by_category.setdefault(cat, {"total": 0, "confirm": 0, "reject": 0, "uncertain": 0})
        cb["total"] += 1
        vk = verdict_key.get(v, "")
        if vk in cb:
            cb[vk] += 1

        if is_mj:
            vs_feedback["confirmed_misjudge"]["audited"] += 1
            vs_feedback["confirmed_misjudge"][verdict_key.get(v, "other")] += 1
            if v == "确认" and len(missed_misjudges) < 3:
                missed_misjudges.append(_sample(r))
        elif hs == 1:
            vs_feedback["completed_order"]["audited"] += 1
            vs_feedback["completed_order"][verdict_key.get(v, "other")] += 1
            if v == "误判" and len(potential_false_kills) < 3:
                potential_false_kills.append(_sample(r))

        if v == "误判" and len(reject_samples) < 5:
            reject_samples.append(_sample(r))

    return {
        "date": day.isoformat(),
        "events_total": len(rows),
        "audited_done": done,
        "audited_failed": failed,
        "audited_skipped": skipped,
        "unaudited": unaudited,
        "by_verdict": verdicts,
        "reject_rate": round(verdicts.get("误判", 0) / done, 4) if done else 0.0,
        "avg_cost_ms": round(sum(done_ms) / done) if done else 0,
        "max_cost_ms": max(done_ms) if done_ms else 0,
        "by_category": by_category,
        "vs_feedback": vs_feedback,
        "rolling_7d": summary(conn, days=7)["vs_feedback"],
        "reject_samples": reject_samples,
        "potential_false_kills": potential_false_kills,
        "missed_misjudges": missed_misjudges,
    }


def _pct(num: int, den: int) -> str:
    return ("%.1f%%" % (num / den * 100.0)) if den > 0 else "-"


def format_daily_lines(stats: dict) -> List[str]:
    v = stats["by_verdict"]
    confirm_n = v.get("确认", 0)
    reject_n = v.get("误判", 0)
    uncertain_n = v.get("存疑", 0)
    parse_err = v.get(VERDICT_PARSE_ERROR, 0)
    done = stats["audited_done"]
    lines = [
        "**一、昨日审核概况**",
        "• 新增事件 **%d** 条，完成审核 **%d** 条（未审 %d / 跳过 %d / 失败 %d），均耗时 **%.1fs**" % (
            stats["events_total"], done, stats["unaudited"], stats["audited_skipped"],
            stats["audited_failed"], stats["avg_cost_ms"] / 1000.0),
        "• 审核结论：确认违规 **%d** ｜ 拟拦截误判 **%d（%s）** ｜ 存疑 **%d**%s" % (
            confirm_n, reject_n, _pct(reject_n, done), uncertain_n,
            (" ｜ 解析失败 %d" % parse_err) if parse_err else ""),
    ]
    if stats["by_category"]:
        parts = []
        for cat in ("保洁", "秩序", "绿化"):
            b = stats["by_category"].get(cat)
            if b:
                parts.append("%s 拟拦 %d/%d" % (cat, b["reject"], b["total"]))
        for cat, b in stats["by_category"].items():
            if cat not in ("保洁", "秩序", "绿化"):
                parts.append("%s 拟拦 %d/%d" % (cat, b["reject"], b["total"]))
        if parts:
            lines.append("• 分大类：" + " · ".join(parts))

    vf = stats["vs_feedback"]
    mj = vf["confirmed_misjudge"]
    cp = vf["completed_order"]
    r7 = stats["rolling_7d"]
    mj7 = r7["confirmed_misjudge"]
    cp7 = r7["completed_order"]
    lines.extend([
        "",
        "**二、一线天问反馈交叉对账**",
        "• 昨日事件：一线反馈误判 **%d** 条（已审 %d：命中误判 %d / 存疑 %d / 漏过 %d）；正常办结 **%d** 条（已审 %d：确认 %d / 潜在误杀 %d）" % (
            mj["total"], mj["audited"], mj["reject"], mj["uncertain"], mj["confirm"],
            cp["total"], cp["audited"], cp["confirm"], cp["reject"]),
        "• 近 7 天已审累计：一线反馈误判 **%d** 条，审核拦住 **%d（%s）**；正常办结 **%d** 条，审核保留 **%d（%s，潜在误杀 %d）**" % (
            mj7["total"], mj7["reject"], _pct(mj7["reject"], mj7["total"]),
            cp7["total"], cp7["confirm"], _pct(cp7["confirm"], cp7["total"]), cp7["reject"]),
    ])

    if stats["potential_false_kills"]:
        lines.extend(["", "**⚠ 昨日潜在误杀抽查（审核判误判但天问正常办结）**"])
        for s in stats["potential_false_kills"]:
            lines.append("• `%s` %s·%s [%s]：见「%s」— %s" % (
                s["event_id"][:8], s["site"], s["point_name"], s["category"], s["what_seen"] or "-", s["audit_reason"]))

    if stats["missed_misjudges"]:
        lines.extend(["", "**⚠ 昨日漏过误判抽查（审核确认但一线反馈误判）**"])
        for s in stats["missed_misjudges"]:
            fb = ("｜反馈：%s" % s["feedback"]) if s["feedback"] else ""
            lines.append("• `%s` %s·%s [%s]：见「%s」%s" % (
                s["event_id"][:8], s["site"], s["point_name"], s["category"], s["what_seen"] or "-", fb))

    if stats["reject_samples"]:
        lines.extend(["", "**三、昨日拟拦截误判样本（抽查前 %d 条）**" % len(stats["reject_samples"])])
        for s in stats["reject_samples"]:
            lines.append("• `%s` %s·%s [%s]：原报「%s」→ 见「%s」（%s）" % (
                s["event_id"][:8], s["site"], s["point_name"], s["category"],
                s["ai_reason"][:24] or "-", s["what_seen"] or "-", s["audit_reason"][:36]))
    return lines


def build_daily_card(stats: dict, cfg: AuditConfig) -> dict:
    warn = bool(stats["audited_failed"] > 0 or stats["potential_false_kills"])
    color = "orange" if warn else "blue"
    title = "昨日误判识别与影子审核日报（%s）" % stats["date"]
    lines = format_daily_lines(stats)
    footer = "模式：%s（仅审核记录，不拦截派单）· 模型：%s · 每日 %02d:00 自动推送" % (
        cfg.mode, cfg.model, max(0, int(cfg.daily_report_hour)))
    return {
        "config": {"wide_screen_mode": True},
        "header": {"template": color, "title": {"tag": "plain_text", "content": title}},
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}},
            {"tag": "note", "elements": [{"tag": "plain_text", "content": footer}]},
        ],
    }


def enqueue_daily_report(conn, ctx: runtime.Ctx, *, target_date: Optional[dt.date] = None,
                         force: bool = False) -> str:
    """将昨日误判识别日报卡片入队到发件箱（自动重试+去重，发往运维群）。"""
    if not ctx.cfg.feishu.ops_chat_id:
        return "skip:未配置运维群"
    day = target_date or (clock.now() - dt.timedelta(days=1)).date()
    if not force:
        raw_since = runtime.kv_get(conn, SINCE_KV)
        if raw_since:
            try:
                since = dt.datetime.fromisoformat(raw_since)
                day_end = dt.datetime.combine(day + dt.timedelta(days=1), dt.time.min)
                if day_end <= since:
                    return "skip:昨日未启用影子审核"
            except ValueError:
                pass
    stats = daily_stats(conn, day)
    card = build_daily_card(stats, ctx.cfg.audit)
    dedup = ("audit-daily:%s:%s" % (day.isoformat(), clock.now().strftime("%H%M%S"))
             if force else "audit-daily:%s" % day.isoformat())
    queued = outbox.enqueue(conn, "ops_card", dedup, {"card": card})
    if not queued:
        return "skip:当日日报已入队"
    return "已入队 %s 日报（审核 %d/%d，拟拦 %d）" % (
        day.isoformat(), stats["audited_done"], stats["events_total"], stats["by_verdict"].get("误判", 0))
