"""中台视觉大模型二次审核（支持关闭 off / 影子模式 shadow / 全量拦截模式 block）。

设计要点：
- 运行模式、全局审核模板、超时与冷却参数均可通过管理后台写入 ai_inspection_kv（runtime-config:audit），
  各进程 5~10 秒内热生效，无需重启；从 block 切回 shadow/off 时自动放行所有 pending 事件，实现秒级回退。
- 提示词单一真源：审核每条事件时按 rule_code 实时读取 ai_inspection_rule 的「业务判定标准」（方案 A），
  自动注入全局二审模板，同时去除客户端坐标/长篇示例，确保总上下文远低于 8192。
- 拦截模式由独立进程 ai-inspection-auditor 消费，与主 worker（天问建单/飞书通知）物理隔离；
  单次超时、解析失败、连续失败熔断、或审核进程心跳失联均自动降级放行（fail-open），绝不卡单漏报。
- 同点位 + 同规则 + 邻近框在冷却窗（默认 30 分钟）内已被判误判的，直接复用冷却拦截，防止静态误报循环刷 GPU。
- 已拦截事件支持管理后台查看图文详情与「人工捞回并派单」。
"""
from __future__ import annotations

import base64
import copy
import datetime as dt
import io
import json
import logging
import re
import threading
import time
from collections import Counter
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests
from PIL import Image, ImageEnhance

from . import cells, clock, configpkg, db, events, inspection_tags, outbox, parking_fixtures, rule_prompts, runtime
from .config import AuditConfig

log = logging.getLogger(__name__)

SINCE_KV = "ai_audit:since"
SETTINGS_KV = "runtime-config:audit"
HEARTBEAT_KV = "ai_audit:heartbeat"

VALID_MODES = ("off", "shadow", "block")
VALID_VERDICTS = ("确认", "误判", "存疑")
RECOVERY_VERDICTS = ("已恢复", "未恢复", "存疑")
VERDICT_PARSE_ERROR = "解析失败"
MAX_RAW_RESPONSE = 2000
MAX_TEMPLATE_LEN = 4000

INT_SETTING_BOUNDS = {
    "max_crops": ("局部放大图上限", 0, 2),
    "cooldown_sec": ("影子审核间隔", 1, 600),
    "max_attempts": ("影子审核尝试次数", 1, 5),
    "retry_delay_sec": ("影子审核重试间隔", 10, 3600),
    "daily_report_hour": ("日报发送小时", -1, 23),
    "timeout_sec": ("单次推理超时（秒）", 10, 180),
    "max_block_wait_sec": ("最长拦截等待（秒）", 30, 600),
    "auditor_stale_sec": ("审核进程失联兜底（秒）", 20, 600),
    "dedup_cooldown_min": ("同位置误判冷却（分钟）", 0, 1440),
    "breaker_threshold": ("连续失败熔断次数", 1, 20),
    "breaker_pause_sec": ("熔断冷却时长（秒）", 30, 3600),
}

FALLBACK_GENERIC_CRITERIA = """1. 乱扔垃圾/散落废弃物：地面/草坪上有清晰可辨的无主散落废弃物（塑料袋、包装纸、纸箱、果皮、饮料瓶、餐盒、散落垃圾袋）。以下不算违规：垃圾桶内、整齐堆放的物品、地面反光/光斑/阴影/污渍/车轮印、地锁/锥桶/工具车/固定设施、现场有保洁/快递/装卸作业、远景看不清的噪点。
2. 垃圾桶满溢：清晰可见垃圾桶且垃圾明显超出桶口外溢或桶旁地面成堆散落。桶盖盖着、未超出桶口、正在清运或看不清均不算。""" + "\n" + "\n".join(
    f"{n}. {inspection_tags.SPLIT_RULES[code][1]}"
    for n, code in enumerate((inspection_tags.PARK, inspection_tags.FLOOD, inspection_tags.FIRE), start=3)
)

DEFAULT_PROMPT_TMPL = """你是物业公区视频巡检的终审审核员。前序小模型刚报了一条疑似违规，但它容易把地面反光、阴影、污渍、车轮印、地锁/锥桶/固定设施、停在车位内的正常车辆、或保洁/装卸/清运等正常作业误判为违规。
请你独立仔细看图（{image_hint}），不要盲信或照抄前序结论，严格对照下方巡检规则与豁免条件，只保留画面证据充分、确需派单处置的真实违规。

【点位信息】{site} · {point_name}
【前序分类】{category}
【巡检规则】{rule_name}（{rule_code}）
【前序标注】{labels}
【前序报警】{ai_reason}

【本规则业务判定标准】
{rule_criteria}

【通用裁决原则】
1. 按场景分别核对豁免项与正常情形。豁免只排除对应场景，所有命中场景均被排除才判「误判」。
2. 画面模糊、目标过小、遮挡严重或正反证据均不充分时，判「存疑」（不要强行判误判，也不要编造画面中看不清的细节）。
3. 只有画面证据清晰确凿、不属于任何豁免情形、确需派单处置时，才判「确认」。

【输出要求】
严格输出单个 JSON，不要输出多余文字：
{{"verdict": "确认|误判|存疑", "what_seen": "实际看到的物体或画面情况（20字内）", "reason": "判定理由（50字内）"}}
"""

# 兼容旧引用名
PROMPT_TMPL = DEFAULT_PROMPT_TMPL

RECOVERY_PROMPT_TMPL = """你是物业公区视频巡检的恢复复核员。该点位此前已确认违规并派发天问工单，刚才前序小模型认为现场已恢复正常。
请你仔细对比整改前后的画面（{image_hint}），严格判断原违规问题是否确实已经清理或整改完毕；只有确认现场已恢复正常，才允许向物业群推送「现场已恢复，请到天问结单」提醒。

【点位信息】{site} · {point_name}
【巡检规则】{rule_name}（{rule_code}）
【原报警描述】{ai_reason}
【原二审所见】{orig_seen}

【本规则业务判定标准】
{rule_criteria}

【裁决原则】
1. 「已恢复」：对照整改前红框位置及周边区域，原违规物体或现象在恢复图中明确已清除、移走或恢复正常，且该位置未见新的同类违规。
2. 「未恢复」：原违规物体或现象在恢复图中依然存在、仅清理了部分、略微移位仍在违规区域内，或现场仍处于违规状态。
3. 「存疑」：恢复图严重模糊、过暗/逆光、大面积遮挡或视角偏移，无法确认原违规位置是否已清理干净。

【输出要求】
严格输出单个 JSON，不要输出多余文字：
{{"verdict": "已恢复|未恢复|存疑", "what_seen": "恢复图原位置当前实际看到的画面（20字内）", "reason": "判定理由（50字内）"}}
"""

GUARD_POST_RULE_CODES = frozenset({"20260911385"})
_GUARD_POST_KEYWORDS = ("站岗", "脱岗", "在岗", "岗亭", "值岗")
_STATIC_POST_BOX_LABELS = frozenset({"岗亭", "值守区", "门岗", "值班室", "立岗台"})
_GUARD_ZOOM_MIN_AREA = 0.002
_GUARD_ZOOM_MAX_AREA = 0.65
_SHADOW_LIFT_LUT = [min(255, int(((i / 255.0) ** 0.48) * 255.0)) for i in range(256)] * 3

GUARD_POST_LOCATE_SUFFIX = """
【安保站岗补充定位与裁决提醒】
1. 若画面中存在岗亭、值班室窗口或固定门岗值守区，请在 JSON 中额外输出它的归一化整数坐标 "post_box": [x1, y1, x2, y2]（0~1000，尽量紧贴岗亭本体或值守窗口）；若画面本身为值班室内部全景或无固定岗亭则填 []。
2. 注意裁决方向：看到有人在岗、或因深色玻璃/反光/暗影/遮挡/目标过小无法确认内部是否空岗，均说明前序「脱岗违规」报警不成立，"verdict" 必须填 "误判"（不要判 "存疑"）；仅当清晰确认整个值守区确实空无一人时才填 "确认"。
3. 请独立描述你实际看到的画面，禁止照抄【前序报警】中的词句。
输出 JSON 格式：{"verdict": "确认|误判|存疑", "what_seen": "实际所见（20字内）", "reason": "判定理由（50字内）", "post_box": [x1, y1, x2, y2]}
"""

GUARD_POST_ZOOM_PROMPT_TMPL = """你是物业公区视频巡检的终审审核员，正在对一条疑似「安保脱岗」报警做局部放大终核。
【点位信息】{site} · {point_name}
【巡检规则】{rule_name}（{rule_code}）

我为你提供了 3 张图：
- 第1张：全景监控图
- 第2张：岗亭/值守区原图局部放大
- 第3张：同一局部区域的暗部提亮增强图（用于穿透深色/反光玻璃查看岗亭内部）

请完全依据第2张和第3张放大图独立核查（不要依赖猜测）：
1. 仔细查看岗亭玻璃窗内、暗部角落及门口值守位，是否可见人员身影、头部、肩部、帽檐、衣物或肢体轮廓。只要岗亭内部或门口值守位有人（无论坐着、低头、是否看清制服细节），前序「脱岗」报警即不成立，必须判「误判」。
2. 若即使放大提亮后，仍因深色玻璃、强反光、遮挡或画质过低而无法看清岗亭内部暗处、不能确凿确认空岗，也必须判「误判」（不要判「存疑」）。
3. 只有当放大图清晰可见整个岗亭内部和值守区域确实空无一人时，才判「确认」。

严格输出单个 JSON，不要输出多余文字：
{{"verdict": "确认|误判", "what_seen": "放大图中岗亭/值守区实际所见（20字内）", "reason": "判定理由（50字内）"}}
"""

_REQUIRED_PLACEHOLDERS = ("{image_hint}", "{rule_criteria}")
_DUMMY_FMT = {
    "image_hint": "测试", "site": "测试地块", "point_name": "测试点位",
    "category": "保洁", "rule_name": "测试规则", "rule_code": "000",
    "labels": "垃圾", "ai_reason": "测试报警", "rule_criteria": "测试标准",
}

_settings_cache_lock = threading.Lock()
_settings_cache: Dict[int, Tuple[float, dict]] = {}
_SETTINGS_CACHE_TTL_SEC = 5.0


# ── 动态配置与心跳 ──

def clear_settings_cache() -> None:
    with _settings_cache_lock:
        _settings_cache.clear()


def validate_settings(values: Any) -> dict:
    """校验管理后台提交的 AI 二审动态配置，返回规范化字典。"""
    if not isinstance(values, dict):
        raise ValueError("审核配置必须为 JSON 对象")
    allowed = {"mode", "prompt_template", "recovery_template", *INT_SETTING_BOUNDS.keys()}
    unknown = set(values.keys()) - allowed
    if unknown:
        raise ValueError("含有未开放维护的审核配置项：" + "、".join(sorted(unknown)))
    cleaned: dict = {}
    if "mode" in values and values["mode"] is not None:
        mode = str(values["mode"]).strip().lower()
        if mode not in VALID_MODES:
            raise ValueError("审核模式仅支持 off / shadow / block")
        cleaned["mode"] = mode
    from string import Formatter
    for key, title in (("prompt_template", "告警审核"), ("recovery_template", "恢复审核")):
        tmpl = str(values.get(key) or "").strip()
        if not tmpl:
            continue
        if len(tmpl) > MAX_TEMPLATE_LEN:
            raise ValueError(f"{title}模板长度不能超过 {MAX_TEMPLATE_LEN} 字")
        fields = set(_DUMMY_FMT)
        if key == "recovery_template":
            fields = (fields - {"category", "labels"}) | {"orig_seen"}
        try:
            tokens = list(Formatter().parse(tmpl))
        except ValueError:
            raise ValueError(f"{title}模板格式无效，JSON 大括号请写成双括号") from None
        used = set()
        for _, name, spec, conversion in tokens:
            if name is None:
                continue
            if name not in fields or spec or conversion:
                raise ValueError(f"{title}模板含无效变量：{name}")
            used.add(name)
        missing = [p for p in _REQUIRED_PLACEHOLDERS if p[1:-1] not in used]
        if missing:
            raise ValueError(f"{title}模板必须包含占位符：" + "、".join(missing))
        cleaned[key] = tmpl
    for name, (label, lower, upper) in INT_SETTING_BOUNDS.items():
        if name in values and values[name] is not None:
            val = values[name]
            if type(val) is not int or not (lower <= val <= upper):
                raise ValueError(f"{label}须在 {lower} 至 {upper} 之间")
            cleaned[name] = val
    return cleaned


def read_settings(conn, *, use_cache: bool = False) -> dict:
    cid = id(conn)
    now_mono = time.monotonic()
    if use_cache:
        with _settings_cache_lock:
            hit = _settings_cache.get(cid)
            if hit and now_mono - hit[0] < _SETTINGS_CACHE_TTL_SEC:
                return dict(hit[1])
    raw = runtime.kv_get(conn, SETTINGS_KV)
    data = {}
    if raw:
        try:
            stored = json.loads(raw)
            target = stored.pop("_target", None) if isinstance(stored, dict) else None
            data = validate_settings(stored)
            if target:
                data["_target"] = target
        except (ValueError, TypeError):
            log.error("AI 二审动态配置格式无效，沿用启动配置")
            data = {}
    if use_cache:
        with _settings_cache_lock:
            if len(_settings_cache) > 64:
                _settings_cache.clear()
            _settings_cache[cid] = (now_mono, dict(data))
    return data


def save_settings(conn, values: dict) -> dict:
    cleaned = validate_settings(values)
    runtime.kv_set(conn, SETTINGS_KV, json.dumps(cleaned, ensure_ascii=False))
    clear_settings_cache()
    return cleaned


def effective_config(conn, base: AuditConfig, *, use_cache: bool = False) -> AuditConfig:
    """合并进程启动配置与数据库热配置，返回当前生效的 AuditConfig 副本。"""
    eff = copy.copy(base)
    ov = read_settings(conn, use_cache=use_cache)
    if "mode" in ov:
        eff.mode = ov["mode"]
        eff.enabled = ov["mode"] in ("shadow", "block")
    else:
        eff.mode = (eff.mode or "shadow").strip().lower()
        if eff.mode == "off":
            eff.enabled = False
    if "_target" in ov:
        target = ov["_target"]
        eff.provider, eff.model, eff.base_url = "openai", target["model"], target["base"]
        eff.api_key = ""
        if target.get("direct") is True:
            from .model_thinking import LOCAL_BASE
            eff.provider, eff.base_url = "ollama", LOCAL_BASE
            eff.audit_token, eff.think = "", False
            eff.direct_ollama = True
            if target.get("vllm"):
                from .model_thinking import VLLM_BASE
                eff.provider, eff.base_url = "openai", VLLM_BASE
        else:
            eff.audit_token = target["token"]
    if "recovery_template" in ov:
        eff.recovery_template = ov["recovery_template"]
    if "prompt_template" in ov:
        eff.prompt_template = ov["prompt_template"]
    for name in INT_SETTING_BOUNDS:
        if name in ov:
            setattr(eff, name, ov[name])
    return eff


def should_hold_new_event(conn, base: AuditConfig) -> bool:
    """新事件入库时是否应先挂起等待二审拦截（仅当生效模式为 block 时返回 True）。"""
    eff = effective_config(conn, base, use_cache=True)
    return bool(eff.enabled and eff.mode == "block")


def touch_heartbeat(conn) -> dt.datetime:
    now = clock.now()
    runtime.kv_set(conn, HEARTBEAT_KV, now.isoformat(" "))
    return now


def heartbeat_at(conn) -> Optional[dt.datetime]:
    raw = runtime.kv_get(conn, HEARTBEAT_KV)
    if not raw:
        return None
    try:
        return dt.datetime.fromisoformat(raw)
    except ValueError:
        return None


def auditor_alive(conn, stale_sec: int = 60) -> bool:
    hb = heartbeat_at(conn)
    if hb is None:
        return False
    return (clock.now() - hb).total_seconds() <= max(5, int(stale_sec))


# ── 客户端调用与熔断器 ──

@dataclass
class AuditResponse:
    content: str
    prompt_tokens: int = 0
    eval_tokens: int = 0
    cost_ms: int = 0


def _current_client(ctx, cfg):
    # Reuse the HTTP session, but bind each review to its own settings snapshot.
    client = ctx.auditor
    if client is not None and not hasattr(client, "_sess"):
        return client
    token = getattr(cfg, "audit_token", "")
    if token:
        cfg = copy.copy(cfg)
        auth = ctx.vault.open(token)
        if (auth["base"], auth["model"]) != (cfg.base_url, cfg.model):
            raise ValueError("审核模型凭据与接口不匹配")
        cfg.api_key = auth["secret"]
    if getattr(cfg, "direct_ollama", False):
        local = requests.Session()
        local.trust_env = False
        return AuditClient(cfg, on_call=ctx.log_call, session=local)
    return AuditClient(cfg, on_call=ctx.log_call, session=client._sess if client else None)


class AuditClient:
    """支持本地 Ollama（/api/chat）及 OpenAI 兼容视觉接口（/chat/completions）。"""

    def __init__(self, cfg: AuditConfig, on_call: Optional[Callable] = None, session=None):
        self.cfg = cfg
        self._on_call = on_call
        self._sess = session or requests.Session()

    def _log(self, ms: int, code: str, err: str = "") -> None:
        if self._on_call:
            self._on_call("ai_audit", self.cfg.model or self.cfg.provider, ms, code, err[:200])

    def ask(self, prompt: str, images_bytes: List[bytes], *, timeout_sec: Optional[int] = None) -> AuditResponse:
        provider = (self.cfg.provider or "ollama").strip().lower()
        timeout = int(timeout_sec or self.cfg.timeout_sec)
        if provider == "ollama":
            return self._ask_ollama(prompt, images_bytes, timeout)
        if provider == "openai":
            return self._ask_openai(prompt, images_bytes, timeout)
        raise ValueError("不支持的审核模型 provider：%s" % provider)

    def _ask_ollama(self, prompt: str, images_bytes: List[bytes], timeout_sec: int) -> AuditResponse:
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
            r = self._sess.post(url, json=payload, headers=headers, timeout=(5, timeout_sec), allow_redirects=False)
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

    def _ask_openai(self, prompt: str, images_bytes: List[bytes], timeout_sec: int) -> AuditResponse:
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
        if getattr(self.cfg, "direct_ollama", False):
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        headers = {"Content-Type": "application/json"}
        if self.cfg.api_key:
            headers["Authorization"] = "Bearer " + self.cfg.api_key
        t0 = time.monotonic()
        try:
            r = self._sess.post(url, json=payload, headers=headers, timeout=(5, timeout_sec), allow_redirects=False)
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
    """连续失败自动冷却，避免 Ollama 异常时持续拖慢审核或卡死队列。"""

    def __init__(self, fail_threshold: int = 3, pause_sec: int = 180):
        self.fail_threshold = fail_threshold
        self.pause_sec = pause_sec
        self.consecutive_failures = 0
        self.paused_until = 0.0

    def configure(self, fail_threshold: int, pause_sec: int) -> None:
        self.fail_threshold = max(1, int(fail_threshold))
        self.pause_sec = max(10, int(pause_sec))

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


# ── 图片裁切与坐标邻近判定 ──

def _parse_boxes(raw_json: Optional[str]) -> List[dict]:
    if not raw_json:
        return []
    try:
        items = json.loads(raw_json)
    except ValueError:
        return []
    return [b for b in items if isinstance(b, dict)] if isinstance(items, list) else []


def _norm_box(b: dict) -> Optional[Tuple[float, float, float, float]]:
    coords = b.get("box_2d")
    if not isinstance(coords, (list, tuple)) or len(coords) != 4:
        return None
    try:
        x1, y1, x2, y2 = [float(v) for v in coords]
    except (TypeError, ValueError):
        return None
    x1, x2 = sorted((x1, x2))
    y1, y2 = sorted((y1, y2))
    if x2 <= x1 or y2 <= y1:
        return None
    return x1, y1, x2, y2


def _box_is_near(cur: Tuple[float, float, float, float], prev: Tuple[float, float, float, float]) -> bool:
    """与客户端 event_tracker.Box.is_near 一致：本框中心落入上次框外扩一倍宽/高内视为同位置。"""
    cx = (cur[0] + cur[2]) / 2.0
    cy = (cur[1] + cur[3]) / 2.0
    pw = prev[2] - prev[0]
    ph = prev[3] - prev[1]
    return (prev[0] - pw <= cx <= prev[2] + pw) and (prev[1] - ph <= cy <= prev[3] + ph)


def _all_boxes_covered(cur_boxes: List[dict], prev_boxes: List[dict]) -> bool:
    cur_norm = [n for b in cur_boxes if (n := _norm_box(b)) is not None]
    prev_norm = [n for b in prev_boxes if (n := _norm_box(b)) is not None]
    if not cur_norm or not prev_norm:
        return False
    return all(any(_box_is_near(c, p) for p in prev_norm) for c in cur_norm)


def is_guard_post_event(ev: dict) -> bool:
    """判断是否为安保站岗/脱岗类事件（此类事件检查固定岗亭是否有人，非静态违章物）。"""
    code = str(ev.get("rule_code") or "").strip()
    if len(inspection_tags.decode_codes(ev.get("matched_rule_codes_json"))) > 1:
        return False  # 多场景按每个场景复核，不能只看岗亭
    if code in GUARD_POST_RULE_CODES:
        return True
    name = str(ev.get("rule_name") or "").strip()
    return any(kw in name for kw in _GUARD_POST_KEYWORDS)


def parse_post_box(text: str) -> Optional[Tuple[float, float, float, float]]:
    """从一阶段审核 JSON（或双阶段 raw_response）中提取岗亭/值守区坐标 post_box。"""
    cleaned = re.sub(r"<think>.*?(</think>|$)", "", text or "", flags=re.S)
    cleaned = cleaned.replace("<|begin_of_box|>", "").replace("<|end_of_box|>", "")
    for chunk in reversed(re.findall(r"\{[^{}]*\}", cleaned, flags=re.S)):
        try:
            obj = json.loads(chunk)
        except ValueError:
            continue
        if not isinstance(obj, dict) or "post_box" not in obj:
            continue
        box = _norm_box({"box_2d": obj.get("post_box")})
        if box is not None:
            return box
    return None


def find_recent_misjudge_dup(conn, ev: dict, boxes: List[dict], cooldown_min: int) -> Optional[dict]:
    """查找冷却窗内「同点位 + 同规则 + 所有框均落入历史误判框附近」的审核记录。

    无框事件及安保站岗/岗亭固定位置类事件不做位置冷却，确保不漏真脱岗；人工已捞回的记录不参与冷却匹配。
    """
    if len(inspection_tags.decode_codes(ev.get("matched_rule_codes_json"))) > 1:
        return None  # 同位置的其他命中项不能沿用单条历史误判结论
    if cooldown_min <= 0 or not boxes:
        return None
    if is_guard_post_event(ev) or any(str(b.get("label") or "").strip() in _STATIC_POST_BOX_LABELS for b in boxes):
        return None
    rule_code = str(ev.get("rule_code") or "").strip()
    point_rid = str(ev.get("point_record_id") or "").strip()
    point_key = str(ev.get("point_key") or "").strip()
    if not rule_code or (not point_rid and not point_key):
        return None
    cutoff = clock.now() - dt.timedelta(minutes=int(cooldown_min))
    if point_rid:
        point_sql, point_arg = "e.point_record_id=%s", point_rid
    else:
        point_sql, point_arg = "e.point_key=%s", point_key
    rows = db.query(
        conn,
        f"SELECT a.event_id, a.what_seen, a.reason, a.boxes_json, e.boxes_json AS ev_boxes_json "
        f"FROM ai_inspection_audit a "
        f"JOIN ai_inspection_event e ON e.event_id=a.event_id "
        f"WHERE e.plot=%s AND e.sub_plot=%s AND {point_sql} AND e.rule_code=%s "
        f"AND a.event_id<>%s AND a.created_at>=%s "
        f"AND (e.matched_rule_codes_json IS NULL OR e.matched_rule_codes_json=%s) "
        f"AND a.status='done' AND a.verdict='误判' AND COALESCE(a.manual_override,'')='' "
        f"ORDER BY a.id DESC LIMIT 20",
        (ev["plot"], ev.get("sub_plot") or "", point_arg, rule_code, ev["event_id"], cutoff, json.dumps([rule_code], ensure_ascii=False)),
    )
    for r in rows:
        prev_boxes = _parse_boxes(r.get("boxes_json")) or _parse_boxes(r.get("ev_boxes_json"))
        if rule_code == inspection_tags.ENVIRONMENT_CODE and re.search(
                "车位锁|地锁|挡车器|限位器|固定设施", (r.get("what_seen") or "") + (r.get("reason") or "")):
            # 设施附近可能出现新垃圾，不能仅凭框接近跳过复核。
            continue
        if _all_boxes_covered(boxes, prev_boxes):
            return r
    return None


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


def build_guard_post_crops(raw_original: bytes, post_box: Tuple[float, float, float, float]
                           ) -> Optional[Tuple[bytes, bytes, float]]:
    """按 post_box 裁出紧贴岗亭的局部放大图与暗部提亮增强图，返回 (crop_jpg, bright_jpg, area_ratio)。

    - 若 post_box 占比超出 (_GUARD_ZOOM_MIN_AREA, _GUARD_ZOOM_MAX_AREA) 范围（噪点或室内全景）则返回 None。
    - 暗部提亮采用无黑场裁切的 Gamma 0.48 阴影抬升曲线，避免深色玻璃内部被反差拉伸压黑。
    """
    if not raw_original or not post_box:
        return None
    try:
        im = Image.open(io.BytesIO(raw_original)).convert("RGB")
    except Exception:  # noqa: BLE001
        return None
    w, h = im.size
    if w <= 0 or h <= 0:
        return None
    x1, y1, x2, y2 = post_box
    if max(x1, y1, x2, y2) <= 1000:
        x1, x2 = x1 * w / 1000.0, x2 * w / 1000.0
        y1, y2 = y1 * h / 1000.0, y2 * h / 1000.0
    x1, x2 = sorted((max(0.0, min(float(w), x1)), max(0.0, min(float(w), x2))))
    y1, y2 = sorted((max(0.0, min(float(h), y1)), max(0.0, min(float(h), y2))))
    bw, bh = x2 - x1, y2 - y1
    if bw <= 1 or bh <= 1:
        return None
    area_ratio = (bw * bh) / float(w * h)
    if not (_GUARD_ZOOM_MIN_AREA <= area_ratio <= _GUARD_ZOOM_MAX_AREA):
        return None
    pad_x = max(bw * 0.25, 36.0)
    pad_y = max(bh * 0.25, 36.0)
    rect = (
        int(max(0, x1 - pad_x)),
        int(max(0, y1 - pad_y)),
        int(min(w, x2 + pad_x)),
        int(min(h, y2 + pad_y)),
    )
    if rect[2] <= rect[0] or rect[3] <= rect[1]:
        return None
    piece = im.crop(rect)
    pw, ph = piece.size
    long_side = max(pw, ph)
    if long_side < 560:
        scale = min(560.0 / long_side, 4.0)
        piece = piece.resize((max(1, int(pw * scale)), max(1, int(ph * scale))), Image.LANCZOS)
    elif long_side > 768:
        piece.thumbnail((768, 768), Image.LANCZOS)
    b1 = io.BytesIO()
    piece.save(b1, "JPEG", quality=92)

    bright = piece.point(_SHADOW_LIFT_LUT)
    bright = ImageEnhance.Sharpness(bright).enhance(1.3)
    b2 = io.BytesIO()
    bright.save(b2, "JPEG", quality=92)
    return b1.getvalue(), b2.getvalue(), area_ratio


def build_guard_post_zoom_prompt(ev: dict) -> str:
    site = cells.site_label(ev["plot"], ev.get("sub_plot") or "")
    return GUARD_POST_ZOOM_PROMPT_TMPL.format(
        site=site,
        point_name=ev.get("point_name") or ev.get("point_key") or "-",
        rule_name=ev.get("rule_name") or ev.get("rule_code") or "-",
        rule_code=ev.get("rule_code") or "-",
    )


def build_images(store, first_img: dict, boxes: List[dict], max_crops: int = 2) -> List[bytes]:
    """返回送审图片列表：[全景带框图, 局部放大原图1, ...]。"""
    full_marked = store.read(first_img, marked=True)
    if not boxes or max_crops <= 0:
        return [full_marked]
    raw_original = store.read(first_img, marked=False)
    return [full_marked] + crop_boxes(raw_original, boxes, max_crops=max_crops)


def build_recovery_images(store, orig_img: Optional[dict], rec_img: dict,
                          boxes: List[dict], *,
                          guard_post_box: Optional[Tuple[float, float, float, float]] = None
                          ) -> Tuple[List[bytes], bool, bool]:
    """构造恢复复核对比图：[整改前全景带框图, 恢复全景图, 整改前局部放大, 整改后同位置放大]。

    返回 (images, has_orig, has_crops)。若原图已缺失则仅送恢复全景图。
    """
    rec_full = store.read(rec_img, marked=False)
    if orig_img is None:
        return [rec_full], False, False
    try:
        orig_marked = store.read(orig_img, marked=True)
    except FileNotFoundError:
        return [rec_full], False, False
    imgs = [orig_marked, rec_full]
    has_crops = False
    if boxes:
        try:
            orig_raw = store.read(orig_img, marked=False)
            orig_crops = crop_boxes(orig_raw, boxes, max_crops=1)
            rec_crops = crop_boxes(rec_full, boxes, max_crops=1)
            if orig_crops and rec_crops:
                imgs.extend([orig_crops[0], rec_crops[0]])
                has_crops = True
        except FileNotFoundError:
            pass
    elif guard_post_box is not None:
        try:
            orig_raw = store.read(orig_img, marked=False)
            oc = build_guard_post_crops(orig_raw, guard_post_box)
            rc = build_guard_post_crops(rec_full, guard_post_box)
            if oc and rc:
                imgs.extend([oc[1], rc[1]])
                has_crops = True
        except FileNotFoundError:
            pass
    return imgs, True, has_crops


def _rule_criteria_for_event(conn, ev: dict) -> str:
    code = str(ev.get("rule_code") or "").strip()
    matches = inspection_tags.decode_codes(ev.get("matched_rule_codes_json"))
    keys = matches or ([code] if code else [])
    # 仅历史无标签事件沿用通用兜底。已指定标签时不能凭空引入其他场景。
    fallback = "缺少判定标准，证据不足时判存疑。" if matches else FALLBACK_GENERIC_CRITERIA
    if conn is None or not keys:
        return fallback
    rows = db.query(conn, "SELECT rule_code, tag, scene, fields_json FROM ai_inspection_rule WHERE is_deleted=0 "
                          "AND rule_code IN (%s) ORDER BY id" % db.placeholders(len(keys)), keys)
    by_code = {r["rule_code"]: r for r in reversed(rows)}
    parts = []
    if len(keys) > 1:
        parts.append("分别核对以下命中场景。各自豁免项仅适用于本场景。任一违规成立即确认；全部排除才算误判。"
                     "恢复时必须所有场景均恢复。")
    limit = max(80, rule_prompts.DEFAULT_AUDIT_CRITERIA_MAX_CHARS // len(keys))
    for key in keys:
        row = by_code.get(key, {})
        try:
            fields = json.loads(row.get("fields_json") or "{}")
        except ValueError:
            fields = {}
        criteria = rule_prompts.audit_criteria_for_rule(fields, limit) or fallback
        if len(keys) == 1:
            return criteria
        parts.append(f"【{row.get('tag') or row.get('scene') or key}】{criteria}")
    return "\n".join(parts)


def build_prompt(ev: dict, boxes: List[dict], image_count: int, *,
                 conn=None, prompt_template: str = "") -> str:
    site = cells.site_label(ev["plot"], ev.get("sub_plot") or "")
    labels = "、".join(dict.fromkeys(str(b.get("label") or "").strip() for b in boxes if str(b.get("label") or "").strip()))
    if image_count > 1:
        image_hint = f"第1张为全景监控图，红色方框为前序模型标出的疑似位置；后{image_count - 1}张为对应红框周围的局部放大原图"
    elif boxes:
        image_hint = "图中的红色方框为前序模型标出的疑似位置"
    else:
        image_hint = "未画框，请审视整张监控画面"
    rule_criteria = _rule_criteria_for_event(conn, ev)
    codes = inspection_tags.decode_codes(ev.get("matched_rule_codes_json")) or [ev.get("rule_code")]
    if inspection_tags.ENVIRONMENT_CODE in codes:
        rule_criteria = parking_fixtures.AUDIT + "\n" + rule_criteria
    params = dict(
        image_hint=image_hint,
        site=site,
        point_name=ev.get("point_name") or ev.get("point_key") or "-",
        category=ev.get("category") or ev.get("scene") or "-",
        rule_name=ev.get("rule_name") or ev.get("rule_code") or "-",
        rule_code=ev.get("rule_code") or "-",
        labels=labels or "无坐标标注",
        ai_reason=(ev.get("ai_reason") or "").strip()[:400] or "无文字描述",
        rule_criteria=rule_criteria,
    )
    tmpl = (prompt_template or "").strip() or DEFAULT_PROMPT_TMPL
    try:
        return tmpl.format(**params)
    except Exception:  # noqa: BLE001
        log.warning("自定义二审模板格式化失败，回退内置默认模板")
        return DEFAULT_PROMPT_TMPL.format(**params)


def build_recovery_prompt(ev: dict, *, has_orig: bool, has_crops: bool,
                          orig_seen: str = "", conn=None, guard_zoom: bool = False, template: str = "") -> str:
    site = cells.site_label(ev["plot"], ev.get("sub_plot") or "")
    if has_orig and has_crops and guard_zoom:
        image_hint = "第1张为整改前全景报警图，第2张为最新恢复全景图，第3张为整改前岗亭/值守区提亮放大图，第4张为恢复图同一位置提亮放大图"
    elif has_orig and has_crops:
        image_hint = "第1张为整改前全景报警图（红框标出原违规位置），第2张为最新恢复全景图，第3张为整改前红框局部放大图，第4张为恢复图同一位置局部放大图"
    elif has_orig:
        image_hint = "第1张为整改前全景报警图（红框标出原违规位置），第2张为最新恢复全景图"
    else:
        image_hint = "仅提供最新恢复全景图，请审视画面确认原违规问题是否已不存在"
    rule_criteria = _rule_criteria_for_event(conn, ev)
    return (template or RECOVERY_PROMPT_TMPL).format(
        image_hint=image_hint,
        site=site,
        point_name=ev.get("point_name") or ev.get("point_key") or "-",
        rule_name=ev.get("rule_name") or ev.get("rule_code") or "-",
        rule_code=ev.get("rule_code") or "-",
        ai_reason=(ev.get("ai_reason") or "").strip()[:400] or "无文字描述",
        orig_seen=(orig_seen or "").strip()[:200] or "无",
        rule_criteria=rule_criteria,
    )


def _normalize_recovery_verdict(val: Any) -> str:
    s = str(val or "").strip()
    if not s or "|" in s:
        return ""
    if s in RECOVERY_VERDICTS:
        return s
    if s.startswith(("未恢复", "未清理", "未整改", "仍", "存在", "违规", "否", "没有恢复", "没恢复")):
        return "未恢复"
    if s.startswith(("已恢复", "恢复", "已清理", "已整改", "正常", "是", "清理完毕")):
        return "已恢复"
    if s.startswith(("存疑", "不确定", "疑似", "无法", "模糊")):
        return "存疑"
    return ""


def parse_recovery_verdict(text: str) -> Tuple[str, str, str]:
    """解析恢复二审模型返回 → (verdict, what_seen, reason)。"""
    cleaned = re.sub(r"<think>.*?(</think>|$)", "", text or "", flags=re.S)
    cleaned = cleaned.replace("<|begin_of_box|>", "").replace("<|end_of_box|>", "")
    for chunk in reversed(re.findall(r"\{[^{}]*\}", cleaned, flags=re.S)):
        try:
            obj = json.loads(chunk)
        except ValueError:
            continue
        if not isinstance(obj, dict) or "verdict" not in obj:
            continue
        verdict = _normalize_recovery_verdict(obj.get("verdict"))
        if verdict:
            what_seen = str(obj.get("what_seen") or "").strip()[:255]
            reason = str(obj.get("reason") or "").strip()[:512]
            return verdict, what_seen, reason
    return VERDICT_PARSE_ERROR, "", (cleaned.strip() or (text or "").strip())[:200]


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
    """首次启用审核时记下当前时间水位，避免上线后把历史旧事件全量回扫挤爆本机 GPU。"""
    raw = runtime.kv_get(conn, SINCE_KV)
    if raw:
        try:
            return dt.datetime.fromisoformat(raw)
        except ValueError:
            pass
    now = clock.now()
    runtime.kv_set(conn, SINCE_KV, now.isoformat(" "))
    return now


# ── 任务拾取与单事件审核 ──

def pick_next(conn, cfg: AuditConfig) -> Optional[str]:
    """影子模式：挑出一条待审核事件（首图已就绪，且在水位与 max_age_hours 内）。"""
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


def pick_next_block(conn) -> Optional[str]:
    """拦截模式：挑出最早一条挂起待审且首图已就绪的未关闭事件。"""
    now = clock.now()
    # 挂起期间已被客户端报恢复/关闭的事件直接标记跳过，不再浪费 GPU 也不建单
    db.update(
        conn,
        "ai_inspection_event",
        {"audit_state": events.AUDIT_SKIPPED_CLOSED, "updated_at": now},
        "audit_state=%s AND status<>'open'",
        (events.AUDIT_PENDING,),
    )
    row = db.one(
        conn,
        "SELECT e.event_id FROM ai_inspection_event e "
        "JOIN ai_inspection_event_image i ON i.event_id=e.event_id AND i.kind='first' AND i.state='ready' "
        "WHERE e.audit_state=%s AND e.status='open' "
        "ORDER BY e.id ASC LIMIT 1",
        (events.AUDIT_PENDING,),
    )
    return row["event_id"] if row else None


def pick_next_recovery_block(conn) -> Optional[str]:
    """拦截模式：挑出最早一条恢复待审且恢复图已就绪的未关闭事件。"""
    now = clock.now()
    # 事件或对应天问单已提前关闭（含天问回填为已完成/误判）的直接跳过，不再浪费模型也不发恢复卡片
    db.execute(
        conn,
        "UPDATE ai_inspection_event SET recovery_audit_state=%s, updated_at=%s "
        "WHERE recovery_audit_state=%s AND ("
        "  status<>'open' OR NOT EXISTS ("
        "    SELECT 1 FROM ai_inspection_order o "
        "    WHERE o.event_id=ai_inspection_event.event_id AND o.state='created' AND o.is_closed=0 "
        "      AND COALESCE(o.handling_status, 0) NOT IN (1, 2)"
        "  )"
        ")",
        (events.AUDIT_SKIPPED_CLOSED, now, events.AUDIT_PENDING),
    )
    row = db.one(
        conn,
        "SELECT e.event_id FROM ai_inspection_event e "
        "JOIN ai_inspection_event_image i ON i.event_id=e.event_id AND i.kind='recovery' AND i.state='ready' "
        "JOIN ai_inspection_order o ON o.event_id=e.event_id AND o.state='created' AND o.is_closed=0 "
        "  AND COALESCE(o.handling_status, 0) NOT IN (1, 2) "
        "WHERE e.recovery_audit_state=%s AND e.status='open' "
        "ORDER BY e.updated_at ASC, e.id ASC LIMIT 1",
        (events.AUDIT_PENDING,),
    )
    return row["event_id"] if row else None


def _upsert_recovery_audit(conn, event_id: str, values: dict, now: dt.datetime) -> dict:
    existing = db.one(conn, "SELECT id FROM ai_inspection_recovery_audit WHERE event_id=%s", (event_id,))
    if existing:
        db.update(conn, "ai_inspection_recovery_audit", dict(values, updated_at=now), "id=%s", (existing["id"],))
    else:
        db.insert(conn, "ai_inspection_recovery_audit",
                  dict(values, event_id=event_id, created_at=now, updated_at=now), ignore=True)
    return db.one(conn, "SELECT * FROM ai_inspection_recovery_audit WHERE event_id=%s", (event_id,))


def audit_recovery_event(conn, ctx: runtime.Ctx, store, event_id: str, *,
                         cfg_override: Optional[AuditConfig] = None) -> Optional[dict]:
    """对单条恢复事件执行整改前后对比二审并落库（不直接推群，由调用方按结果处置）。"""
    cfg = cfg_override or effective_config(conn, ctx.cfg.audit)
    ev = db.one(conn, "SELECT * FROM ai_inspection_event WHERE event_id=%s", (event_id,))
    if ev is None:
        return None
    existing = db.one(conn, "SELECT attempts FROM ai_inspection_recovery_audit WHERE event_id=%s", (event_id,))
    attempts = (int(existing["attempts"]) + 1) if existing else 1
    now = clock.now()
    rec_img = store.get_row(conn, event_id, "recovery")
    if rec_img is None:
        return _upsert_recovery_audit(conn, event_id, {
            "mode": "block", "status": "skipped", "provider": cfg.provider, "model": cfg.model,
            "verdict": "", "what_seen": "", "reason": "缺少恢复图", "image_count": 0,
            "prompt_tokens": 0, "eval_tokens": 0, "cost_ms": 0, "attempts": attempts,
            "last_error": "缺少恢复图", "raw_response": "",
        }, now)
    orig_img = store.get_row(conn, event_id, "latest") or store.get_row(conn, event_id, "first")
    boxes = _parse_boxes((orig_img or {}).get("boxes_json")) or _parse_boxes(ev.get("boxes_json"))
    orig_audit = db.one(conn, "SELECT what_seen, raw_response FROM ai_inspection_audit WHERE event_id=%s", (event_id,))
    guard_post_box = (
        parse_post_box((orig_audit or {}).get("raw_response") or "")
        if is_guard_post_event(ev) and not boxes else None
    )
    try:
        imgs, has_orig, has_crops = build_recovery_images(
            store, orig_img, rec_img, boxes, guard_post_box=guard_post_box,
        )
    except FileNotFoundError:
        return _upsert_recovery_audit(conn, event_id, {
            "mode": "block", "status": "skipped", "provider": cfg.provider, "model": cfg.model,
            "verdict": "", "what_seen": "", "reason": "恢复图文件不存在", "image_count": 0,
            "prompt_tokens": 0, "eval_tokens": 0, "cost_ms": 0, "attempts": attempts,
            "last_error": "恢复图文件不存在", "raw_response": "",
        }, now)
    prompt = build_recovery_prompt(
        ev, has_orig=has_orig, has_crops=has_crops,
        orig_seen=(orig_audit or {}).get("what_seen") or "", conn=conn,
        guard_zoom=bool(guard_post_box and has_crops), template=cfg.recovery_template,
    )
    try:
        auditor = _current_client(ctx, cfg)
        res = _ask_auditor(auditor, prompt, imgs, cfg.timeout_sec)
    except Exception as e:  # noqa: BLE001
        err = ("%s: %s" % (type(e).__name__, e))[:512]
        log.warning("恢复二审失败 event=%s attempt=%d: %s", event_id, attempts, err)
        return _upsert_recovery_audit(conn, event_id, {
            "mode": "block", "status": "error", "provider": cfg.provider, "model": cfg.model,
            "verdict": "", "what_seen": "", "reason": "", "image_count": len(imgs),
            "prompt_tokens": 0, "eval_tokens": 0, "cost_ms": 0, "attempts": attempts,
            "last_error": err, "raw_response": "",
        }, now)
    verdict, what_seen, reason = parse_recovery_verdict(res.content)
    row = _upsert_recovery_audit(conn, event_id, {
        "mode": "block", "status": "done", "provider": cfg.provider, "model": cfg.model,
        "verdict": verdict, "what_seen": what_seen, "reason": reason, "image_count": len(imgs),
        "prompt_tokens": res.prompt_tokens, "eval_tokens": res.eval_tokens, "cost_ms": res.cost_ms,
        "attempts": attempts, "last_error": "", "raw_response": (res.content or "")[:MAX_RAW_RESPONSE],
    }, now)
    log.info("恢复二审完成 event=%s plot=%s point=%s imgs=%d verdict=%s cost=%dms seen=%s",
             event_id[:8], ev["plot"], ev["point_name"], len(imgs), verdict, res.cost_ms, what_seen[:30])
    return row


def run_recovery_block_step(conn, ctx: runtime.Ctx, store,
                            breaker: Optional[CircuitBreaker] = None,
                            cfg_override: Optional[AuditConfig] = None) -> Optional[str]:
    """拦截模式恢复单步：仅当模型明确判「已恢复」时推送群恢复提醒；「未恢复/存疑」均拦截。"""
    cfg = cfg_override or effective_config(conn, ctx.cfg.audit)
    event_id = pick_next_recovery_block(conn)
    if not event_id:
        return None
    ev = events.get(conn, event_id)
    if ev is None or ev["status"] != "open" or ev.get("recovery_audit_state") != events.AUDIT_PENDING:
        return None
    now = clock.now()

    if breaker and not breaker.allow():
        _upsert_recovery_audit(conn, event_id, {
            "mode": "block", "status": "circuit_open", "provider": cfg.provider, "model": cfg.model,
            "verdict": "", "what_seen": "", "reason": "审核模型熔断冷却中，恢复提醒降级放行",
            "image_count": 0, "prompt_tokens": 0, "eval_tokens": 0, "cost_ms": 0,
            "attempts": 0, "last_error": "circuit_open", "raw_response": "",
        }, now)
        events.release_recovery_after_audit(conn, ctx, event_id, events.AUDIT_FALLBACK_PASSED, store=store)
        return f"rec:{event_id[:8]} circuit_open->fallback"

    row = audit_recovery_event(conn, ctx, store, event_id, cfg_override=cfg)
    if row is None:
        return None
    if row["status"] == "done" and row["verdict"] == "已恢复":
        if breaker:
            breaker.record_ok()
        events.release_recovery_after_audit(conn, ctx, event_id, events.AUDIT_PASSED, store=store)
        return f"rec:{event_id[:8]} 已恢复->放行 ({row['cost_ms']}ms)"
    if row["status"] == "done" and row["verdict"] == "未恢复":
        if breaker:
            breaker.record_ok()
        events.reject_recovery_after_audit(conn, event_id, events.AUDIT_BLOCKED)
        return f"rec:{event_id[:8]} 未恢复->拦截 ({row['cost_ms']}ms)"
    if row["status"] == "done" and row["verdict"] == "存疑":
        if breaker:
            breaker.record_ok()
        events.reject_recovery_after_audit(conn, event_id, events.AUDIT_BLOCKED_UNCERTAIN)
        return f"rec:{event_id[:8]} 存疑->拦截 ({row['cost_ms']}ms)"

    if row["status"] == "error" and breaker and breaker.record_fail():
        log.warning("恢复二审触发熔断连续失败 %d 次，冷却 %d 秒",
                    breaker.consecutive_failures, breaker.pause_sec)
        outbox.ops_alert(
            conn,
            f"audit-breaker:{now:%Y%m%d%H}",
            f"AI 二审连续失败 {breaker.consecutive_failures} 次，已触发熔断冷却 {breaker.pause_sec} 秒，"
            f"期间自动降级放行，请检查审核模型（{cfg.model}）。最近报错：{row.get('last_error', '')[:120]}",
        )
    events.release_recovery_after_audit(conn, ctx, event_id, events.AUDIT_FALLBACK_PASSED, store=store)
    return f"rec:{event_id[:8]} {row['status']}/{row['verdict']}->fallback"


def _upsert_audit(conn, event_id: str, values: dict, now: dt.datetime) -> dict:
    existing = db.one(conn, "SELECT id, attempts FROM ai_inspection_audit WHERE event_id=%s", (event_id,))
    if existing:
        upd = dict(values, updated_at=now)
        db.update(conn, "ai_inspection_audit", upd, "id=%s", (existing["id"],))
    else:
        ins = dict(values, event_id=event_id, created_at=now, updated_at=now)
        db.insert(conn, "ai_inspection_audit", ins, ignore=True)
    return db.one(conn, "SELECT * FROM ai_inspection_audit WHERE event_id=%s", (event_id,))


def _ask_auditor(auditor, prompt: str, imgs: List[bytes], timeout_sec: int) -> AuditResponse:
    try:
        return auditor.ask(prompt, imgs, timeout_sec=timeout_sec)
    except TypeError:
        # 兼容单测中的 FakeAuditClient.ask(prompt, images_bytes)
        return auditor.ask(prompt, imgs)


def audit_event(conn, ctx: runtime.Ctx, store, event_id: str, *,
                force: bool = False, cfg_override: Optional[AuditConfig] = None,
                mode_override: Optional[str] = None, single_attempt: bool = False) -> Optional[dict]:
    """对单条事件执行视觉二审并落库（不直接改变事件派单状态，由调用方按模式处置）。"""
    cfg = cfg_override or effective_config(conn, ctx.cfg.audit)
    ev = db.one(conn, "SELECT * FROM ai_inspection_event WHERE event_id=%s", (event_id,))
    if ev is None:
        return None
    existing = db.one(conn, "SELECT * FROM ai_inspection_audit WHERE event_id=%s", (event_id,))
    if existing and not force and existing["status"] in ("done", "skipped", "error", "dedup_blocked"):
        return existing
    now = clock.now()
    attempts = (int(existing["attempts"]) + 1) if existing else 1
    first_img = store.get_row(conn, event_id, "first")
    mode = (mode_override or cfg.mode or "shadow").strip().lower()
    rule_code = str(ev.get("rule_code") or "")[:64]
    if first_img is None:
        return _upsert_audit(conn, event_id, {
            "mode": mode, "status": "skipped", "provider": cfg.provider, "model": cfg.model,
            "rule_code": rule_code, "boxes_json": ev.get("boxes_json"),
            "verdict": "", "what_seen": "", "reason": "缺少首图", "image_count": 0,
            "prompt_tokens": 0, "eval_tokens": 0, "cost_ms": 0, "attempts": attempts,
            "last_error": "缺少首图", "event_ai_reason": ev.get("ai_reason") or "", "raw_response": "",
        }, now)
    boxes = _parse_boxes(first_img.get("boxes_json")) or _parse_boxes(ev.get("boxes_json"))
    boxes_raw = json.dumps(boxes, ensure_ascii=False) if boxes else None
    try:
        imgs = build_images(store, first_img, boxes, max_crops=cfg.max_crops)
    except FileNotFoundError:
        return _upsert_audit(conn, event_id, {
            "mode": mode, "status": "skipped", "provider": cfg.provider, "model": cfg.model,
            "rule_code": rule_code, "boxes_json": boxes_raw,
            "verdict": "", "what_seen": "", "reason": "首图文件不存在", "image_count": 0,
            "prompt_tokens": 0, "eval_tokens": 0, "cost_ms": 0, "attempts": attempts,
            "last_error": "首图文件不存在", "event_ai_reason": ev.get("ai_reason") or "", "raw_response": "",
        }, now)
    guard_unboxed = is_guard_post_event(ev) and not boxes
    prompt = build_prompt(ev, boxes, len(imgs), conn=conn, prompt_template=cfg.prompt_template)
    if guard_unboxed:
        prompt += GUARD_POST_LOCATE_SUFFIX
    try:
        auditor = _current_client(ctx, cfg)
        res = _ask_auditor(auditor, prompt, imgs, cfg.timeout_sec)
    except Exception as e:  # noqa: BLE001
        status = "error" if (single_attempt or attempts >= max(1, int(cfg.max_attempts))) else "retry"
        err = ("%s: %s" % (type(e).__name__, e))[:512]
        log.warning("二审失败 mode=%s event=%s attempt=%d/%d status=%s: %s",
                    mode, event_id, attempts, cfg.max_attempts, status, err)
        return _upsert_audit(conn, event_id, {
            "mode": mode, "status": status, "provider": cfg.provider, "model": cfg.model,
            "rule_code": rule_code, "boxes_json": boxes_raw,
            "verdict": "", "what_seen": "", "reason": "", "image_count": len(imgs),
            "prompt_tokens": 0, "eval_tokens": 0, "cost_ms": 0, "attempts": attempts,
            "last_error": err, "event_ai_reason": ev.get("ai_reason") or "", "raw_response": "",
        }, now)
    verdict, what_seen, reason = parse_verdict(res.content)
    total_in = res.prompt_tokens
    total_out = res.eval_tokens
    total_ms = res.cost_ms
    img_count = len(imgs)
    raw_content = res.content or ""

    # 安保站岗无框事件的二阶段自动局部放大 + 暗部提亮终核：
    # 解决远景电子围栏/广角摄像头中岗亭占比过小、深色玻璃反光导致全图看不清值守人员的问题。
    if guard_unboxed and verdict in ("确认", "存疑"):
        post_box = parse_post_box(raw_content)
        if post_box is not None:
            try:
                raw_original = store.read(first_img, marked=False)
                zoom_pack = build_guard_post_crops(raw_original, post_box)
            except FileNotFoundError:
                zoom_pack = None
            if zoom_pack is not None:
                crop_jpg, bright_jpg, area_ratio = zoom_pack
                zoom_prompt = build_guard_post_zoom_prompt(ev)
                try:
                    res2 = _ask_auditor(auditor, zoom_prompt, [raw_original, crop_jpg, bright_jpg], cfg.timeout_sec)
                    v2, s2, r2 = parse_verdict(res2.content)
                    total_in += res2.prompt_tokens
                    total_out += res2.eval_tokens
                    total_ms += res2.cost_ms
                    if v2 != VERDICT_PARSE_ERROR:
                        verdict, what_seen, reason = v2, s2, r2
                        img_count = 3
                        raw_content = f"[pass1]{raw_content}\n[pass2]{res2.content or ''}"
                        log.info("站岗二阶段放大复核 event=%s area=%.3f verdict=%s cost=%dms seen=%s",
                                 event_id[:8], area_ratio, v2, res2.cost_ms, s2[:30])
                    else:
                        log.warning("站岗二阶段放大复核解析失败，沿用一阶段结论 event=%s raw=%r",
                                    event_id[:8], (res2.content or "")[:120])
                except Exception as e2:  # noqa: BLE001
                    log.warning("站岗二阶段放大复核调用失败，沿用一阶段结论 event=%s err=%s", event_id[:8], e2)

    row = _upsert_audit(conn, event_id, {
        "mode": mode, "status": "done", "provider": cfg.provider, "model": cfg.model,
        "rule_code": rule_code, "boxes_json": boxes_raw,
        "verdict": verdict, "what_seen": what_seen, "reason": reason, "image_count": img_count,
        "prompt_tokens": total_in, "eval_tokens": total_out, "cost_ms": total_ms,
        "attempts": attempts, "last_error": "", "event_ai_reason": ev.get("ai_reason") or "",
        "raw_response": raw_content[:MAX_RAW_RESPONSE],
    }, now)
    log.info("二审完成 mode=%s event=%s plot=%s point=%s rule=%s imgs=%d verdict=%s cost=%dms seen=%s",
             mode, event_id[:8], ev["plot"], ev["point_name"], rule_code, img_count,
             verdict, total_ms, what_seen[:30])
    return row


def _sync_breaker(conn, breaker: Optional[CircuitBreaker], cfg: AuditConfig) -> None:
    if breaker is None:
        return
    ov = read_settings(conn)
    if "breaker_threshold" in ov or "breaker_pause_sec" in ov:
        breaker.configure(cfg.breaker_threshold, cfg.breaker_pause_sec)


def run_shadow_step(conn, ctx: runtime.Ctx, store, breaker: Optional[CircuitBreaker] = None) -> Optional[str]:
    """影子模式单步：最多审 1 条事件，只落库不拦截派单。"""
    cfg = effective_config(conn, ctx.cfg.audit)
    if not cfg.enabled or cfg.mode != "shadow":
        return None
    _sync_breaker(conn, breaker, cfg)
    if breaker and not breaker.allow():
        return None
    event_id = pick_next(conn, cfg)
    if not event_id:
        return None
    row = audit_event(conn, ctx, store, event_id, cfg_override=cfg, mode_override="shadow")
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


def run_block_step(conn, ctx: runtime.Ctx, store, breaker: Optional[CircuitBreaker] = None) -> Optional[str]:
    """拦截模式单步：取最早一条 pending 且首图就绪的事件审核并执行放行/拦截/降级放行。"""
    cfg = effective_config(conn, ctx.cfg.audit)
    if not (cfg.enabled and cfg.mode == "block"):
        released = release_all_pending(conn, ctx, reason="非拦截模式自动放行", store=store)
        return f"released_pending={released}" if released else None
    _sync_breaker(conn, breaker, cfg)
    event_id = pick_next_block(conn)
    if not event_id:
        return run_recovery_block_step(conn, ctx, store, breaker, cfg_override=cfg)
    ev = events.get(conn, event_id)
    if ev is None or ev["status"] != "open":
        return None
    now = clock.now()
    first_img = store.get_row(conn, event_id, "first")
    boxes = _parse_boxes((first_img or {}).get("boxes_json")) or _parse_boxes(ev.get("boxes_json"))
    boxes_raw = json.dumps(boxes, ensure_ascii=False) if boxes else None
    rule_code = str(ev.get("rule_code") or "")[:64]

    # 1. 熔断冷却期间直接 fail-open 放行，绝不阻塞派单
    if breaker and not breaker.allow():
        _upsert_audit(conn, event_id, {
            "mode": "block", "status": "circuit_open", "provider": cfg.provider, "model": cfg.model,
            "rule_code": rule_code, "boxes_json": boxes_raw,
            "verdict": "", "what_seen": "", "reason": "审核模型熔断冷却中，自动降级放行",
            "image_count": 0, "prompt_tokens": 0, "eval_tokens": 0, "cost_ms": 0,
            "attempts": 0, "last_error": "circuit_open",
            "event_ai_reason": ev.get("ai_reason") or "", "raw_response": "",
        }, now)
        events.release_after_audit(conn, ctx, event_id, events.AUDIT_FALLBACK_PASSED)
        return f"{event_id[:8]} circuit_open->fallback"

    # 2. 同点位 + 同规则 + 邻近框误判冷却去重（零 GPU 消耗）
    dup = find_recent_misjudge_dup(conn, ev, boxes, cfg.dedup_cooldown_min)
    if dup is None and cfg.dedup_cooldown_min > 0:
        dup = parking_fixtures.feedback_match(conn, store, ev, boxes, first_img)
    if dup is not None:
        _upsert_audit(conn, event_id, {
            "mode": "block", "status": "dedup_blocked", "provider": cfg.provider, "model": cfg.model,
            "rule_code": rule_code, "boxes_json": boxes_raw,
            "verdict": "误判",
            "what_seen": str(dup.get("what_seen") or "")[:255],
            "reason": ("同位置误判冷却拦截（复用 %s 结论：%s）" % (
                dup["event_id"][:8], str(dup.get("reason") or "")[:120]))[:512],
            "image_count": 0, "prompt_tokens": 0, "eval_tokens": 0, "cost_ms": 0,
            "attempts": 0, "last_error": "",
            "event_ai_reason": ev.get("ai_reason") or "", "raw_response": "",
        }, now)
        events.block_after_audit(conn, store, event_id)
        log.info("二审冷却拦截 event=%s dup=%s plot=%s point=%s rule=%s",
                 event_id[:8], dup["event_id"][:8], ev["plot"], ev["point_name"], rule_code)
        return f"{event_id[:8]} dedup_blocked"

    # 3. 正式调用视觉大模型二审（拦截模式单次尝试，超时/失败立即降级放行）
    row = audit_event(conn, ctx, store, event_id, cfg_override=cfg, mode_override="block", single_attempt=True)
    if row is None:
        return None
    if row["status"] == "done" and row["verdict"] == "确认":
        if breaker:
            breaker.record_ok()
        events.release_after_audit(conn, ctx, event_id, events.AUDIT_PASSED)
        return f"{event_id[:8]} 确认->放行 ({row['cost_ms']}ms)"
    if row["status"] == "done" and row["verdict"] == "存疑":
        if breaker:
            breaker.record_ok()
        events.release_after_audit(conn, ctx, event_id, events.AUDIT_PASSED_UNCERTAIN)
        return f"{event_id[:8]} 存疑->放行 ({row['cost_ms']}ms)"
    if row["status"] == "done" and row["verdict"] == "误判":
        if breaker:
            breaker.record_ok()
        events.block_after_audit(conn, store, event_id)
        return f"{event_id[:8]} 误判->拦截 ({row['cost_ms']}ms)"

    # 解析失败 / 模型异常 / 缺图 → 降级放行
    if row["status"] == "error" and breaker and breaker.record_fail():
        log.warning("拦截二审连续失败 %d 次，进入熔断冷却 %d 秒（期间自动降级放行）",
                    breaker.consecutive_failures, breaker.pause_sec)
        outbox.ops_alert(
            conn,
            f"audit-breaker:{now:%Y%m%d%H}",
            f"AI 二审连续失败 {breaker.consecutive_failures} 次，已触发熔断冷却 {breaker.pause_sec} 秒，"
            f"期间新告警自动降级放行派单，请检查审核模型（{cfg.model}）。最近报错：{row.get('last_error', '')[:120]}",
        )
    events.release_after_audit(conn, ctx, event_id, events.AUDIT_FALLBACK_PASSED)
    return f"{event_id[:8]} {row['status']}/{row['verdict']}->fallback"


def release_all_pending(conn, ctx: Optional[runtime.Ctx] = None, *,
                        reason: str = "切换模式自动放行", in_tx: bool = False,
                        store=None) -> int:
    """将当前所有首报 pending 及恢复 pending 的事件安全放行（切换模式回退时调用）。"""
    now = clock.now()
    rows = db.query(conn, "SELECT event_id, status, rule_code, boxes_json, ai_reason FROM ai_inspection_event "
                          "WHERE audit_state=%s ORDER BY id ASC", (events.AUDIT_PENDING,))
    released = 0
    for ev in rows:
        if ev["status"] != "open":
            db.update(conn, "ai_inspection_event",
                      {"audit_state": events.AUDIT_SKIPPED_CLOSED, "updated_at": now},
                      "event_id=%s AND audit_state=%s", (ev["event_id"], events.AUDIT_PENDING))
            continue
        existing = db.one(conn, "SELECT id FROM ai_inspection_audit WHERE event_id=%s", (ev["event_id"],))
        if not existing:
            _upsert_audit(conn, ev["event_id"], {
                "mode": "block", "status": "fallback", "provider": "", "model": "",
                "rule_code": str(ev.get("rule_code") or "")[:64], "boxes_json": ev.get("boxes_json"),
                "verdict": "", "what_seen": "", "reason": reason[:512],
                "image_count": 0, "prompt_tokens": 0, "eval_tokens": 0, "cost_ms": 0,
                "attempts": 0, "last_error": reason[:512],
                "event_ai_reason": ev.get("ai_reason") or "", "raw_response": "",
            }, now)
        if events.release_after_audit(conn, ctx, ev["event_id"], events.AUDIT_FALLBACK_PASSED, in_tx=in_tx):
            released += 1

    rec_rows = db.query(
        conn,
        "SELECT e.event_id, e.status, o.state AS order_state, o.handling_status "
        "FROM ai_inspection_event e "
        "LEFT JOIN ai_inspection_order o ON o.event_id=e.event_id "
        "WHERE e.recovery_audit_state=%s ORDER BY e.id ASC",
        (events.AUDIT_PENDING,),
    )
    for ev in rec_rows:
        if ev["status"] != "open":
            db.update(conn, "ai_inspection_event",
                      {"recovery_audit_state": events.AUDIT_SKIPPED_CLOSED, "updated_at": now},
                      "event_id=%s AND recovery_audit_state=%s", (ev["event_id"], events.AUDIT_PENDING))
            continue
        if ev.get("order_state") == "created" and int(ev.get("handling_status") or 0) in (1, 2):
            events.release_recovery_after_audit(conn, ctx, ev["event_id"], events.AUDIT_SKIPPED_CLOSED,
                                                store=store, in_tx=in_tx)
            continue
        existing = db.one(conn, "SELECT id FROM ai_inspection_recovery_audit WHERE event_id=%s", (ev["event_id"],))
        if not existing:
            _upsert_recovery_audit(conn, ev["event_id"], {
                "mode": "block", "status": "fallback", "provider": "", "model": "",
                "verdict": "", "what_seen": "", "reason": reason[:512],
                "image_count": 0, "prompt_tokens": 0, "eval_tokens": 0, "cost_ms": 0,
                "attempts": 0, "last_error": reason[:512], "raw_response": "",
            }, now)
        if events.release_recovery_after_audit(conn, ctx, ev["event_id"], events.AUDIT_FALLBACK_PASSED,
                                               store=store, in_tx=in_tx):
            released += 1
    return released


def release_stale_pending(conn, ctx: runtime.Ctx, store) -> int:
    """主 worker 防卡单兜底巡检：审核超时、审核进程失联或已切出拦截模式时强制放行 pending（含恢复二审）。"""
    rows = db.query(
        conn,
        "SELECT e.event_id, e.status, e.rule_code, e.boxes_json, e.ai_reason, e.created_at, "
        "i.created_at AS img_at "
        "FROM ai_inspection_event e "
        "LEFT JOIN ai_inspection_event_image i ON i.event_id=e.event_id AND i.kind='first' AND i.state='ready' "
        "WHERE e.audit_state=%s ORDER BY e.id ASC LIMIT 100",
        (events.AUDIT_PENDING,),
    )
    rec_rows = db.query(
        conn,
        "SELECT e.event_id, e.status, e.updated_at, e.recovered_at, "
        "i.created_at AS img_at, o.state AS order_state, o.handling_status "
        "FROM ai_inspection_event e "
        "LEFT JOIN ai_inspection_event_image i ON i.event_id=e.event_id AND i.kind='recovery' AND i.state='ready' "
        "LEFT JOIN ai_inspection_order o ON o.event_id=e.event_id "
        "WHERE e.recovery_audit_state=%s ORDER BY e.id ASC LIMIT 100",
        (events.AUDIT_PENDING,),
    )
    if not rows and not rec_rows:
        return 0
    cfg = effective_config(conn, ctx.cfg.audit)
    now = clock.now()
    if not (cfg.enabled and cfg.mode == "block"):
        return release_all_pending(conn, ctx, reason="当前非拦截模式，自动放行", store=store)
    alive = auditor_alive(conn, cfg.auditor_stale_sec)
    released = 0
    no_img_limit = max(cfg.max_block_wait_sec * 2, int(ctx.cfg.tianwen.first_image_wait_sec))
    for r in rows:
        eid = r["event_id"]
        if r["status"] != "open":
            db.update(conn, "ai_inspection_event",
                      {"audit_state": events.AUDIT_SKIPPED_CLOSED, "updated_at": now},
                      "event_id=%s AND audit_state=%s", (eid, events.AUDIT_PENDING))
            continue
        reason = ""
        if r["img_at"] is not None:
            wait_sec = (now - r["img_at"]).total_seconds()
            if wait_sec >= cfg.max_block_wait_sec:
                reason = f"二审等待超过 {cfg.max_block_wait_sec} 秒，自动降级放行"
            elif not alive and wait_sec >= cfg.auditor_stale_sec:
                reason = f"独立审核进程失联超过 {cfg.auditor_stale_sec} 秒，自动降级放行"
        else:
            age_sec = (now - r["created_at"]).total_seconds()
            if age_sec >= no_img_limit:
                reason = f"超过 {no_img_limit} 秒未收到首图，交由原派单链路兜底处理"
        if not reason:
            continue
        _upsert_audit(conn, eid, {
            "mode": "block", "status": "timeout", "provider": cfg.provider, "model": cfg.model,
            "rule_code": str(r.get("rule_code") or "")[:64], "boxes_json": r.get("boxes_json"),
            "verdict": "", "what_seen": "", "reason": reason[:512],
            "image_count": 0, "prompt_tokens": 0, "eval_tokens": 0, "cost_ms": 0,
            "attempts": 0, "last_error": reason[:512],
            "event_ai_reason": r.get("ai_reason") or "", "raw_response": "",
        }, now)
        if events.release_after_audit(conn, ctx, eid, events.AUDIT_FALLBACK_PASSED):
            released += 1
            log.warning("二审超时/失联兜底放行 event=%s reason=%s", eid[:8], reason)

    for r in rec_rows:
        eid = r["event_id"]
        if r["status"] != "open":
            db.update(conn, "ai_inspection_event",
                      {"recovery_audit_state": events.AUDIT_SKIPPED_CLOSED, "updated_at": now},
                      "event_id=%s AND recovery_audit_state=%s", (eid, events.AUDIT_PENDING))
            continue
        if r.get("order_state") == "created" and int(r.get("handling_status") or 0) in (1, 2):
            events.release_recovery_after_audit(conn, ctx, eid, events.AUDIT_SKIPPED_CLOSED, store=store)
            continue
        reason = ""
        if r["img_at"] is not None:
            # 重复上报恢复时，以事件进入待审时间（updated_at）与恢复图入库时间（img_at）的较晚者起算，
            # 防止历史恢复图残留旧 created_at 导致刚提交几秒就被误判超时降级放行。
            ref_at = max(r["img_at"], r["updated_at"]) if r.get("updated_at") is not None else r["img_at"]
            wait_sec = (now - ref_at).total_seconds()
            if wait_sec >= cfg.max_block_wait_sec:
                reason = f"恢复二审等待超过 {cfg.max_block_wait_sec} 秒，自动降级放行"
            elif not alive and wait_sec >= cfg.auditor_stale_sec:
                reason = f"独立审核进程失联超过 {cfg.auditor_stale_sec} 秒，恢复提醒自动降级放行"
        else:
            # recovered_at 来自现场客户端时钟，可能滞后；等待无图兜底应以中台入库时间 updated_at 为准
            ref_at = r.get("updated_at") or r.get("recovered_at") or now
            age_sec = (now - ref_at).total_seconds()
            if age_sec >= no_img_limit:
                reason = f"超过 {no_img_limit} 秒未收到恢复图，自动降级放行"
        if not reason:
            continue
        _upsert_recovery_audit(conn, eid, {
            "mode": "block", "status": "timeout", "provider": cfg.provider, "model": cfg.model,
            "verdict": "", "what_seen": "", "reason": reason[:512],
            "image_count": 0, "prompt_tokens": 0, "eval_tokens": 0, "cost_ms": 0,
            "attempts": 0, "last_error": reason[:512], "raw_response": "",
        }, now)
        if events.release_recovery_after_audit(conn, ctx, eid, events.AUDIT_FALLBACK_PASSED, store=store):
            released += 1
            log.warning("恢复二审超时/失联兜底放行 event=%s reason=%s", eid[:8], reason)

    if released:
        outbox.ops_alert(
            conn,
            f"audit-stale:{now:%Y%m%d%H}",
            f"AI 二审本小时触发 {released} 条超时/进程失联兜底放行（未丢提醒）。"
            f"请检查 ai-inspection-auditor 服务与本机 Ollama 状态。",
        )
    return released


def purge_old(conn, keep_days: int = 180, batch: int = 5000, max_batches: int = 20) -> int:
    cutoff = clock.now() - dt.timedelta(days=max(1, int(keep_days)))
    total = 0
    for table in ("ai_inspection_audit", "ai_inspection_recovery_audit"):
        for _ in range(max_batches):
            n = db.execute(conn, f"DELETE FROM {table} WHERE created_at<%s LIMIT %s", (cutoff, batch))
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


RELEASED_STATES = ("passed", "passed_uncertain", "fallback_passed", "rescued")
RELEASED_SQL = "e.audit_state IN (" + ",".join("'" + state + "'" for state in RELEASED_STATES) + ")"
ORDER_CONFIRMED = "o.state='created' AND COALESCE(o.tw_order_id,'')<>'' AND o.sent_at IS NOT NULL"
AUDIT_PASSED_AND_SENT = f"e.audit_state='passed' AND {ORDER_CONFIRMED}"


def audit_scope(allowed_plots, plot="", rule_code=""):
    conditions, args = [], []
    if allowed_plots is not None:
        names = sorted(allowed_plots)
        conditions.append("e.plot IN (" + ",".join(["%s"] * len(names)) + ")" if names else "1=0")
        args.extend(names)
    for column, value in (("plot", plot), ("rule_code", rule_code)):
        if value:
            conditions.append(f"e.{column}=%s")
            args.append(value)
    return "".join(" AND " + condition for condition in conditions), args


def list_audits(conn, *, verdict: str = "", status: str = "", audit_state: str = "",
                plot: str = "", rule_code: str = "", days: int = 7, limit: int = 200,
                allowed_plots=None, outcome: str = "") -> list:
    cutoff = clock.now() - dt.timedelta(days=max(1, min(int(days), 365)))
    sql = (
        "SELECT a.id, a.event_id, a.mode, a.status, a.provider, a.model, a.verdict, "
        "a.what_seen, a.reason, a.image_count, a.prompt_tokens, a.eval_tokens, "
        "a.cost_ms, a.attempts, a.last_error, a.event_ai_reason, "
        "a.rule_code AS audit_rule_code, a.boxes_json, "
        "a.manual_override, a.override_by, a.override_at, a.override_note, "
        "a.created_at, a.updated_at, "
        "e.plot, e.sub_plot, e.point_name, e.rule_code, e.rule_name, e.category, e.scene, "
        "e.alarm_count, e.is_misjudge, e.first_alarm_at, e.status AS event_status, "
        "e.close_reason, e.audit_state, "
        "o.tw_order_id, o.state AS order_state, o.handling_status, o.ai_misjudge_note, "
        "EXISTS(SELECT 1 FROM ai_inspection_event_image i "
        "       WHERE i.event_id=a.event_id AND i.kind='first' AND i.state='ready') AS has_image "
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
    if audit_state:
        sql += " AND e.audit_state=%s"
        args.append(audit_state)
    scope, scope_args = audit_scope(allowed_plots, plot, rule_code)
    sql += scope
    args.extend(scope_args)
    if outcome == "sent":
        sql += " AND " + AUDIT_PASSED_AND_SENT
    elif outcome == "released":
        sql += " AND " + RELEASED_SQL
    elif outcome in ("blocked", "blocked_model", "blocked_dedup"):
        sql += " AND e.audit_state='blocked'"
        if outcome == "blocked_model":
            sql += " AND a.status<>'dedup_blocked'"
        elif outcome == "blocked_dedup":
            sql += " AND a.status='dedup_blocked'"
    elif outcome == "shadow":
        sql += " AND a.mode='shadow'"
    sql += " ORDER BY a.id DESC LIMIT %s"
    args.append(max(1, min(int(limit), 1000)))
    return db.query(conn, sql, args)


def list_recovery_audits(conn, *, verdict: str = "", status: str = "", plot: str = "",
                         days: int = 7, limit: int = 200, allowed_plots=None) -> list:
    cutoff = clock.now() - dt.timedelta(days=max(1, min(int(days), 365)))
    sql = (
        "SELECT r.id, r.event_id, r.mode, r.status, r.provider, r.model, r.verdict, "
        "r.what_seen, r.reason, r.image_count, r.prompt_tokens, r.eval_tokens, "
        "r.cost_ms, r.attempts, r.last_error, r.created_at, r.updated_at, "
        "e.plot, e.sub_plot, e.point_name, e.rule_code, e.rule_name, e.status AS event_status, "
        "e.close_reason, e.recovery_audit_state, o.tw_order_id, o.state AS order_state "
        "FROM ai_inspection_recovery_audit r "
        "LEFT JOIN ai_inspection_event e ON e.event_id=r.event_id "
        "LEFT JOIN ai_inspection_order o ON o.event_id=r.event_id "
        "WHERE r.created_at>=%s"
    )
    args: list = [cutoff]
    if verdict:
        sql += " AND r.verdict=%s"
        args.append(verdict)
    if status:
        sql += " AND r.status=%s"
        args.append(status)
    scope, scope_args = audit_scope(allowed_plots, plot)
    sql += scope
    args.extend(scope_args)
    sql += " ORDER BY r.id DESC LIMIT %s"
    args.append(max(1, min(int(limit), 1000)))
    return db.query(conn, sql, args)


def summary(conn, *, days: int = 7, allowed_plots=None, plot="", rule_code="") -> dict:
    """汇总近 N 天二审效果（同时覆盖影子对账与拦截统计）。"""
    days = max(1, min(int(days), 365))
    cutoff = clock.now() - dt.timedelta(days=days)
    scope, args = audit_scope(allowed_plots, plot, rule_code)
    rows = db.query(
        conn,
        "SELECT a.mode, a.status, a.verdict, a.cost_ms, a.prompt_tokens, a.eval_tokens, "
        "a.manual_override, e.category, e.scene, e.is_misjudge, e.audit_state, o.handling_status, "
        f"CASE WHEN {AUDIT_PASSED_AND_SENT} THEN 1 ELSE 0 END AS audit_sent "
        "FROM ai_inspection_audit a "
        "LEFT JOIN ai_inspection_event e ON e.event_id=a.event_id "
        "LEFT JOIN ai_inspection_order o ON o.event_id=a.event_id "
        "WHERE a.created_at>=%s" + scope,
        (cutoff, *args),
    )
    status_counts: Dict[str, int] = {}
    verdict_counts: Dict[str, int] = {}
    by_category: Dict[str, Dict[str, int]] = {}
    done_ms: List[int] = []
    done_in: List[int] = []
    done_out: List[int] = []
    current_dedup_blocked = shadow_records = 0
    blocked = dedup_blocked = passed_confirm = passed_uncertain = fallback_passed = rescued = 0
    vs_feedback = {
        "confirmed_misjudge": {"total": 0, "reject": 0, "uncertain": 0, "confirm": 0, "other": 0},
        "completed_order": {"total": 0, "confirm": 0, "reject": 0, "uncertain": 0, "other": 0},
        "no_feedback_yet": {"total": 0, "confirm": 0, "reject": 0, "uncertain": 0, "other": 0},
    }
    verdict_key = {"确认": "confirm", "误判": "reject", "存疑": "uncertain"}

    for r in rows:
        st = r["status"] or ""
        status_counts[st] = status_counts.get(st, 0) + 1
        ast = r.get("audit_state") or ""
        if r["mode"] == "shadow":
            shadow_records += 1
        if ast == events.AUDIT_BLOCKED:
            blocked += 1
            current_dedup_blocked += int(st == "dedup_blocked")
        elif ast == events.AUDIT_PASSED:
            passed_confirm += 1
        elif ast == events.AUDIT_PASSED_UNCERTAIN:
            passed_uncertain += 1
        elif ast == events.AUDIT_FALLBACK_PASSED:
            fallback_passed += 1
        elif ast == events.AUDIT_RESCUED or r.get("manual_override") == "rescued":
            rescued += 1
        if st == "dedup_blocked":
            dedup_blocked += 1
            verdict_counts["误判"] = verdict_counts.get("误判", 0) + 1
            cat = _event_category(r)
            bucket = by_category.setdefault(cat, {})
            bucket["误判"] = bucket.get("误判", 0) + 1
            continue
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
    decided_n = done_n + dedup_blocked
    pending_n = int(db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_event WHERE audit_state=%s AND status='open'",
                              (events.AUDIT_PENDING,)) or 0)
    rec_pending_n = int(db.scalar(
        conn, "SELECT COUNT(*) FROM ai_inspection_event WHERE recovery_audit_state=%s AND status='open'",
        (events.AUDIT_PENDING,)) or 0)
    rec_rows = db.query(
        conn,
        "SELECT r.status, r.verdict, r.cost_ms, e.recovery_audit_state "
        "FROM ai_inspection_recovery_audit r "
        "LEFT JOIN ai_inspection_event e ON e.event_id=r.event_id "
        "WHERE r.created_at>=%s" + scope,
        (cutoff, *args),
    )
    rec_verdicts: Dict[str, int] = {}
    for rr in rec_rows:
        if rr["status"] == "done":
            rv = rr["verdict"] or VERDICT_PARSE_ERROR
            rec_verdicts[rv] = rec_verdicts.get(rv, 0) + 1
    hb = heartbeat_at(conn)
    return {
        "days": days,
        "since": runtime.kv_get(conn, SINCE_KV) or "",
        "total": len(rows),
        "audit_completed": done_n,
        "released": passed_confirm + passed_uncertain + fallback_passed + rescued,
        "blocked_model": blocked - current_dedup_blocked,
        "blocked_dedup": current_dedup_blocked,
        "shadow_records": shadow_records,
        "audit_passed_and_sent": sum(row["audit_sent"] for row in rows),
        "by_status": status_counts,
        "by_verdict": verdict_counts,
        "reject_rate": round(verdict_counts.get("误判", 0) / decided_n, 4) if decided_n else 0.0,
        "avg_cost_ms": round(sum(done_ms) / done_n) if done_n else 0,
        "max_cost_ms": max(done_ms) if done_ms else 0,
        "avg_prompt_tokens": round(sum(done_in) / done_n) if done_n else 0,
        "avg_eval_tokens": round(sum(done_out) / done_n) if done_n else 0,
        "by_category": by_category,
        "vs_feedback": vs_feedback,
        "blocked": blocked,
        "dedup_blocked": dedup_blocked,
        "passed_confirm": passed_confirm,
        "passed_uncertain": passed_uncertain,
        "fallback_passed": fallback_passed,
        "rescued": rescued,
        "pending": pending_n,
        "recovery": {
            "total": len(rec_rows),
            "pending": rec_pending_n,
            "by_verdict": rec_verdicts,
            "passed": sum(1 for rr in rec_rows if rr.get("recovery_audit_state") == events.AUDIT_PASSED),
            "blocked": sum(1 for rr in rec_rows if rr.get("recovery_audit_state") in (
                events.AUDIT_BLOCKED, events.AUDIT_BLOCKED_UNCERTAIN)),
            "fallback_passed": sum(1 for rr in rec_rows if rr.get("recovery_audit_state") == events.AUDIT_FALLBACK_PASSED),
        },
        "auditor_heartbeat": hb.isoformat(" ") if hb else "",
        "auditor_alive": auditor_alive(conn),
    }


def daily_stats(conn, target_date: Optional[dt.date] = None) -> dict:
    """按单个自然日（默认昨天，北京时间）统计巡检事件、二审拦截/放行与天问反馈对账明细。"""
    day = target_date or (clock.now() - dt.timedelta(days=1)).date()
    start = dt.datetime.combine(day, dt.time.min)
    end = start + dt.timedelta(days=1)
    rows = db.query(
        conn,
        "SELECT e.event_id, e.plot, e.sub_plot, e.point_name, e.rule_code, e.rule_name, "
        "e.category, e.scene, e.ai_reason AS cur_ai_reason, e.is_misjudge, e.audit_state, e.created_at, "
        "a.mode AS audit_mode, a.status AS audit_status, a.verdict, a.what_seen, a.reason AS audit_reason, "
        "a.cost_ms, a.event_ai_reason, a.manual_override, "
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
    done = dedup_blocked = failed = skipped = unaudited = 0
    blocked_n = fallback_n = rescued_n = 0
    repeat_counter: Counter = Counter()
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
        ast = r.get("audit_state") or ""
        if ast == events.AUDIT_BLOCKED:
            blocked_n += 1
        elif ast == events.AUDIT_FALLBACK_PASSED:
            fallback_n += 1
        elif ast == events.AUDIT_RESCUED or r.get("manual_override") == "rescued":
            rescued_n += 1

        hs = int(r.get("handling_status") or 0)
        # 拦截模式已关闭事件不计入天问一线误判反馈，避免把拦截误判和一线漏过混为一谈
        is_mj = (bool(r.get("is_misjudge")) and ast != events.AUDIT_BLOCKED) or hs == 2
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
        if st == "dedup_blocked":
            dedup_blocked += 1
            verdicts["误判"] = verdicts.get("误判", 0) + 1
            cat = _event_category(r)
            cb = by_category.setdefault(cat, {"total": 0, "confirm": 0, "reject": 0, "uncertain": 0})
            cb["total"] += 1
            cb["reject"] += 1
            repeat_counter[(cells.site_label(r["plot"], r.get("sub_plot") or ""), r.get("point_name") or "-")] += 1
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

        if v == "误判":
            repeat_counter[(cells.site_label(r["plot"], r.get("sub_plot") or ""), r.get("point_name") or "-")] += 1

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

    decided = done + dedup_blocked
    top_repeat_points = [
        {"site": site, "point_name": pt, "count": cnt}
        for (site, pt), cnt in repeat_counter.most_common(5) if cnt >= 2
    ]
    return {
        "date": day.isoformat(),
        "events_total": len(rows),
        "audited_done": done,
        "dedup_blocked": dedup_blocked,
        "blocked": blocked_n,
        "fallback_passed": fallback_n,
        "rescued": rescued_n,
        "audited_failed": failed,
        "audited_skipped": skipped,
        "unaudited": unaudited,
        "by_verdict": verdicts,
        "reject_rate": round(verdicts.get("误判", 0) / decided, 4) if decided else 0.0,
        "avg_cost_ms": round(sum(done_ms) / done) if done else 0,
        "max_cost_ms": max(done_ms) if done else 0,
        "by_category": by_category,
        "vs_feedback": vs_feedback,
        "rolling_7d": summary(conn, days=7)["vs_feedback"],
        "reject_samples": reject_samples,
        "potential_false_kills": potential_false_kills,
        "missed_misjudges": missed_misjudges,
        "top_repeat_points": top_repeat_points,
    }


def _pct(num: int, den: int) -> str:
    return ("%.1f%%" % (num / den * 100.0)) if den > 0 else "-"


def format_daily_lines(stats: dict, *, block_mode: bool = False) -> List[str]:
    v = stats["by_verdict"]
    confirm_n = v.get("确认", 0)
    reject_n = v.get("误判", 0)
    uncertain_n = v.get("存疑", 0)
    parse_err = v.get(VERDICT_PARSE_ERROR, 0)
    done = stats["audited_done"]
    dedup = int(stats.get("dedup_blocked") or 0)
    decided = done + dedup
    action_word = "拦截误判" if block_mode else "拟拦截误判"
    lines = [
        "**一、昨日审核概况**",
        "• 新增事件 **%d** 条，完成审核 **%d** 条%s（未审 %d / 跳过 %d / 失败 %d），均耗时 **%.1fs**" % (
            stats["events_total"], done,
            (" + 冷却拦截 **%d** 条" % dedup) if dedup else "",
            stats["unaudited"], stats["audited_skipped"], stats["audited_failed"],
            stats["avg_cost_ms"] / 1000.0),
        "• 审核结论：确认违规 **%d** ｜ %s **%d（%s）** ｜ 存疑放行 **%d**%s" % (
            confirm_n, action_word, reject_n, _pct(reject_n, decided), uncertain_n,
            (" ｜ 解析失败 %d" % parse_err) if parse_err else ""),
    ]
    if block_mode or stats.get("blocked") or stats.get("fallback_passed") or stats.get("rescued"):
        lines.append("• 拦截处置：实际拦截 **%d** ｜ 降级放行 **%d** ｜ 人工捞回 **%d**" % (
            int(stats.get("blocked") or 0),
            int(stats.get("fallback_passed") or 0),
            int(stats.get("rescued") or 0),
        ))
    if stats["by_category"]:
        parts = []
        verb = "拦" if block_mode else "拟拦"
        for cat in ("保洁", "秩序", "绿化"):
            b = stats["by_category"].get(cat)
            if b:
                parts.append("%s %s %d/%d" % (cat, verb, b["reject"], b["total"]))
        for cat, b in stats["by_category"].items():
            if cat not in ("保洁", "秩序", "绿化"):
                parts.append("%s %s %d/%d" % (cat, verb, b["reject"], b["total"]))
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

    if stats.get("top_repeat_points"):
        lines.extend(["", "**⚠ 高频重复误判点位（建议优先优化点位/提示词）**"])
        for p in stats["top_repeat_points"]:
            lines.append("• %s·%s：昨日触发误判 **%d** 次" % (p["site"], p["point_name"], p["count"]))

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
        title_s = "三、昨日拦截误判样本" if block_mode else "三、昨日拟拦截误判样本"
        lines.extend(["", "**%s（抽查前 %d 条）**" % (title_s, len(stats["reject_samples"]))])
        for s in stats["reject_samples"]:
            lines.append("• `%s` %s·%s [%s]：原报「%s」→ 见「%s」（%s）" % (
                s["event_id"][:8], s["site"], s["point_name"], s["category"],
                s["ai_reason"][:24] or "-", s["what_seen"] or "-", s["audit_reason"][:36]))
    return lines


def build_daily_card(stats: dict, cfg: AuditConfig) -> dict:
    block_mode = (cfg.mode or "").strip().lower() == "block"
    warn = bool(stats["audited_failed"] > 0 or stats["potential_false_kills"] or stats.get("fallback_passed", 0) > 0)
    color = "orange" if warn else "blue"
    title = ("昨日 AI 二审拦截日报（%s）" if block_mode else "昨日误判识别与影子审核日报（%s）") % stats["date"]
    lines = format_daily_lines(stats, block_mode=block_mode)
    mode_desc = "拦截模式（误判拦截，存疑/异常放行）" if block_mode else "影子模式（仅审核记录，不拦截派单）"
    footer = "模式：%s · 模型：%s · 每日 %02d:00 自动推送" % (
        mode_desc, cfg.model, max(0, int(cfg.daily_report_hour)))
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
    """将昨日二审日报卡片入队到发件箱（自动重试+去重，发往运维群）。"""
    if not ctx.cfg.feishu.ops_chat_id:
        return "skip:未配置运维群"
    cfg = effective_config(conn, ctx.cfg.audit)
    day = target_date or (clock.now() - dt.timedelta(days=1)).date()
    if not force:
        raw_since = runtime.kv_get(conn, SINCE_KV)
        if raw_since:
            try:
                since = dt.datetime.fromisoformat(raw_since)
                day_end = dt.datetime.combine(day + dt.timedelta(days=1), dt.time.min)
                if day_end <= since:
                    return "skip:昨日未启用二审"
            except ValueError:
                pass
    stats = daily_stats(conn, day)
    card = build_daily_card(stats, cfg)
    dedup = ("audit-daily:%s:%s" % (day.isoformat(), clock.now().strftime("%H%M%S"))
             if force else "audit-daily:%s" % day.isoformat())
    queued = outbox.enqueue(conn, "ops_card", dedup, {"card": card})
    if not queued:
        return "skip:当日日报已入队"
    return "已入队 %s 日报（审核 %d/%d，误判 %d）" % (
        day.isoformat(), stats["audited_done"], stats["events_total"], stats["by_verdict"].get("误判", 0))
