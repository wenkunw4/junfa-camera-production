"""天问渠道：建单、查证、状态同步。

接口（2026-11 新系统）：先登录拿 roadflow-token（JWT，30 天），再 JSON 建单。
登录每次都要 4 位图片验证码：中台自己识别，认错就换一张再试；token 到期前几天自动重新登录。

天问没有幂等接口，防重复建单的规矩：
  1. 先把工单行落库（一个事件最多一行），再调用天问；
  2. 调用前把状态改成 sending 并提交；
  3. 超时、断连、响应解析不了 → 结果不明。天问有查询接口时按事件号去查，查到就关联、
     查不到隔 10 分钟再查一次，仍然没有才重发；没有查询接口（现在）就转人工，不自动重发。
"""
from __future__ import annotations

import base64
import datetime as dt
import json
import logging
import time
import uuid
from typing import Callable, List, Optional
from urllib.parse import urlsplit, parse_qs

import requests

from .. import cells, clock, configpkg, db, events, inspection_tags, outbox
from ..config import TianwenConfig
from ..runtime import Ctx

log = logging.getLogger(__name__)

OPEN_STATES = ("pending_config", "pending", "sending", "failed", "verifying", "manual")
HANDLED_STATUSES = (1, 2)  # StarRocks 回填状态：1=已完成结单，2=明确反馈AI误判
CATEGORIES = ("保洁", "绿化", "秩序")
TOKEN_KV = "tianwen:token"
PUBLIC_PLACE_NAME = "AI巡检摄像头"


class TianwenError(RuntimeError):
    """天问明确回了失败（业务 code 不是 200）：可以放心重发"""

    def __init__(self, code, msg: str):
        super().__init__(f"天问返回 {code} {msg}")
        self.code, self.msg = code, msg


class TianwenUncertain(RuntimeError):
    """不知道天问收没收到（超时、断连、响应读不懂）：不能直接重发，要先查证"""


class TooManyPages(TianwenUncertain):
    pass


class LoginError(TianwenError):
    """登录失败（密码错、验证码一直认不出、登录接口不通）：没有发出任何建单请求"""

    def __init__(self, msg: str):
        super().__init__("login", msg)


def event_tag(event_id: str) -> str:
    return "AIX-" + event_id


def token_expiry(token: str) -> Optional[dt.datetime]:
    """roadflow-token 是 JWT，过期时间在 exp 里（北京时间的 naive datetime，和 clock.now 一致）"""
    try:
        part = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        return clock.from_ms(int(claims["exp"]) * 1000)
    except Exception:  # noqa: BLE001 - 不是 JWT 就当不知道过期时间
        return None


#: 业务 code 不是 200 时，只有这些「请求本身不对」的报错能确定没落单，可以重发；
#: 其余（服务端异常等）可能单子已经存了、后面的步骤才出错，当结果不明处理
_REJECT_HINTS = ("不能为空", "不存在")
#: 响应体里表示 token 失效的写法（只认明确的失效说法，免得业务报错里带「登录」二字就重发）
_AUTH_HINTS = ("token失效", "token过期", "token无效", "token已失效", "token已过期", "未登录", "登录过期",
               "登录已过期", "请重新登录", "登录失效")
LOGIN_COOLDOWN_SEC = 600


def _not_sent(e: Exception) -> bool:
    """连接都没建立起来（连不上、DNS、连接超时、证书校验失败）：请求肯定没发出去。
    其他 SSLError 不算：回响应时 TLS 断开也会报 SSLError，那时天问可能已经收下了。"""
    if isinstance(e, requests.exceptions.ConnectTimeout):
        return True
    if isinstance(e, requests.exceptions.SSLError):
        return "certificate verify failed" in repr(e).lower()
    if isinstance(e, requests.exceptions.ConnectionError):
        text = repr(e)
        return any(k in text for k in ("NewConnectionError", "NameResolutionError", "Failed to resolve",
                                       "Connection refused"))
    return False


def _loads(raw):
    """天问的响应有时是包了一层的 JSON 字符串，要解析两次。按 UTF-8 解，不信响应头的编码。"""
    text = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else raw
    j = json.loads(text)
    if isinstance(j, str):
        j = json.loads(j)
    return j


class MemoryTokenStore:
    def __init__(self):
        self.token = ""

    def load(self) -> str:
        return self.token

    def save(self, token: str) -> None:
        self.token = token


class KVTokenStore:
    """token 加密存在 ai_inspection_kv：接口进程和后台进程共用，重启也不用重新登录"""

    def __init__(self, cfg, vault):
        self._db, self._vault = cfg.db, vault

    def load(self) -> str:
        from .. import runtime
        with db.session(self._db, autocommit=True) as conn:
            raw = runtime.kv_get(conn, TOKEN_KV)
        try:
            return str(self._vault.open(raw)) if raw else ""
        except Exception:  # noqa: BLE001 - 数据密钥换过：当作没有，重新登录
            return ""

    def save(self, token: str) -> None:
        from .. import runtime
        with db.session(self._db, autocommit=True) as conn:
            runtime.kv_set(conn, TOKEN_KV, self._vault.seal(token))


def _default_ocr(png: bytes) -> str:
    import ddddocr  # 只在登录时用；没装就登录失败、告警
    global _OCR
    if _OCR is None:
        # 不要 set_ranges：1.6.1 设了以后 classification 一律返回空串（2026-11-12 线上实测）。
        # 识别结果在 login() 里只留字母数字。
        _OCR = ddddocr.DdddOcr(show_ad=False)
    return str(_OCR.classification(png) or "")


_OCR = None


class TianwenClient:
    def __init__(self, cfg: TianwenConfig, on_call: Optional[Callable] = None, token_store=None,
                 ocr: Optional[Callable[[bytes], str]] = None):
        self.cfg = cfg
        self._on_call = on_call
        self._sess = requests.Session()
        self.tokens = token_store or MemoryTokenStore()
        self._ocr = ocr or _default_ocr
        self._login_failed_at = 0.0     # 登录失败后冷却一段时间，免得每张单都去试、堵住任务队列

    # ── 登录 ──

    def _log(self, action: str, started: float, code: str, err: str = "") -> None:
        if self._on_call:          # 只记动作和结果，不记密码和 token
            self._on_call("tianwen", action, int((time.monotonic() - started) * 1000), code, err[:200])

    def login(self) -> str:
        """取验证码 → 识别 → 登录。验证码认错就换一张，最多 login_attempts 次。"""
        try:
            token = self._login()
        except LoginError:
            self._login_failed_at = time.monotonic()
            raise
        self._login_failed_at = 0.0
        return token

    def _login(self) -> str:
        if not self.cfg.password:
            raise LoginError("未配置 AI_INSPECTION_TW_PASSWORD")
        base = self.cfg.base_url.rstrip("/")
        last = ""
        for _ in range(max(1, self.cfg.login_attempts)):
            started = time.monotonic()
            guid = str(uuid.uuid4())
            try:
                img = self._sess.get(f"{base}/RoadFlowWeb/Files/ValidCode", params={"guid": guid},
                                     timeout=self.cfg.timeout_sec)
                img.raise_for_status()
                code = "".join(ch for ch in self._ocr(img.content) if ch.isalnum()).upper()
                if len(code) != 4:
                    last = "验证码没认出来"
                    self._log("login", started, "captcha", last)
                    continue
                r = self._sess.post(f"{base}/RoadFlowApi/Home/ValidLogin", timeout=self.cfg.timeout_sec, json={
                    "account": self.cfg.account, "password": self.cfg.password,
                    "validcode": code, "validCodeGuid": guid})
                r.raise_for_status()
                j = _loads(r.content)
            except LoginError:
                raise
            except Exception as e:  # noqa: BLE001 - 网络不通、识别库没装
                last = "%s: %s" % (type(e).__name__, e)
                self._log("login", started, "error", last)
                continue
            d = j.get("data") if isinstance(j, dict) else None
            d = d if isinstance(d, dict) else {}
            inner = d.get("data") if isinstance(d.get("data"), dict) else {}
            if d.get("success") and inner.get("token"):
                token = str(inner["token"])
                self.tokens.save(token)
                self._log("login", started, "ok")
                return token
            last = str(d.get("msg") or "登录失败")
            self._log("login", started, "fail", last)
            if "验证码" not in last:
                raise LoginError(last)          # 密码错、账号停用：重试没用
        raise LoginError("登录 %d 次都没成功，最后一次：%s" % (self.cfg.login_attempts, last))

    def token(self, *, force: bool = False) -> str:
        tok = "" if force else self.tokens.load()
        exp = token_expiry(tok) if tok else None
        if tok and (exp is None or exp - clock.now() > dt.timedelta(days=self.cfg.refresh_days)):
            return tok
        if self._login_failed_at and time.monotonic() - self._login_failed_at < LOGIN_COOLDOWN_SEC:
            if tok and exp is not None and exp > clock.now():
                return tok
            raise LoginError("最近登录失败过，%d 分钟内不再试" % (LOGIN_COOLDOWN_SEC // 60))
        try:
            return self.login()
        except LoginError:
            if tok and not force and exp is not None and exp > clock.now():
                log.warning("天问 token %s 到期，提前续期失败，先用旧的", exp)
                return tok
            raise

    def refresh_if_due(self) -> Optional[dt.datetime]:
        """后台定时调：快到期就续期。返回当前 token 的过期时间。"""
        tok = self.tokens.load()
        exp = token_expiry(tok) if tok else None
        if tok and (exp is None or exp - clock.now() > dt.timedelta(days=self.cfg.refresh_days)):
            return exp              # 看不出过期时间的 token 用到 401 为止，不每小时重新登录
        return token_expiry(self.login())

    # ── 调用 ──

    def _request(self, method: str, path: str, action: str, **kw) -> dict:
        url = self.cfg.base_url.rstrip("/") + self.cfg.crm_prefix + path
        for attempt in (1, 2):
            try:
                token = self.token(force=attempt == 2)
            except LoginError:
                raise
            except Exception as e:  # noqa: BLE001 - 读写 token 时数据库出错：建单请求还没发
                raise LoginError("取天问 token 出错：%s: %s" % (type(e).__name__, e)) from e
            started = time.monotonic()
            code, err = "network", ""
            try:
                r = self._sess.request(method, url, timeout=self.cfg.timeout_sec, headers={
                    "roadflow-token": token, "Accept": "application/json"}, **kw)
                status = int(getattr(r, "status_code", 200) or 200)
                if status == 401 and attempt == 1:
                    code = "http401"              # token 失效（被别处登录顶掉等）：重新登录再来一次
                    continue
                if 400 <= status < 500:
                    code = "http%d" % status      # 请求被明确拒绝，天问没有收下
                    raise TianwenError(code, "HTTP %d" % status)
                r.raise_for_status()
                j = _loads(r.content)
                if not isinstance(j, dict):
                    raise ValueError("响应不是 JSON 对象")
                code = str(j.get("code"))
                if code != "200":
                    err = str(j.get("msg") or "")[:200]
                    auth = code in ("401", "403") or any(k in err.lower().replace(" ", "") for k in _AUTH_HINTS)
                    if auth and attempt == 1:
                        continue                  # 响应体里说 token 失效：重新登录再来一次
                    if auth:
                        raise TianwenError(j.get("code"), err)    # 重新登录后仍被拒：确定没收下
                    if any(k in err for k in _REJECT_HINTS):
                        raise TianwenError(j.get("code"), err)
                    raise TianwenUncertain(f"{action}: 天问返回 {code} {err}")
                return j
            except (TianwenError, TianwenUncertain) as e:
                err = err or str(e)
                raise
            except Exception as e:  # noqa: BLE001
                err = type(e).__name__
                if _not_sent(e):
                    code = "connect"
                    raise TianwenError(code, f"{action}: 连不上天问（{err}）") from e
                # 读超时、断连、5xx、响应读不懂：不知道天问收没收到
                raise TianwenUncertain(f"{action}: {err}") from e
            finally:
                self._log(action, started, code, err)
        raise TianwenError("http401", "重新登录后仍然 401")

    def valid_image_url(self, url: str) -> bool:
        if not isinstance(url, str):
            return False
        target = urlsplit(url)
        base = urlsplit(self.cfg.base_url)
        query = parse_qs(target.query)
        return (target.scheme == base.scheme and target.netloc == base.netloc
                and target.path == self.cfg.crm_prefix.rstrip("/") + "/common/download"
                and bool(query.get("fileName", [""])[0])
                and query.get("delete") == ["false"])

    def upload_image(self, raw: bytes, filename: str) -> str:
        """只上传附件；失败时尚未发出建单请求，可以安全重试。"""
        if not raw:
            raise TianwenError("image", "图片内容为空")
        result = self._request("POST", "/common/upload/domain", "image/upload",
                               files={"file": (filename, raw, "image/jpeg")})
        url = result.get("data") or result.get("url")
        if not self.valid_image_url(url):
            raise TianwenError("image", "上传未返回有效的天问图片地址")
        return url

    def create_order(self, *, comm_id: str, type_id: str, place_name: str, content: str,
                     reserve: dt.datetime, image_urls: List[str]) -> str:
        if not image_urls or not all(self.valid_image_url(url) for url in image_urls):
            raise TianwenError("image", "必须先成功上传图片到天问，禁止空附件建单")
        body = {
            "commId": comm_id, "bigtypeId": type_id, "incidentPlace": 1, "regionPlaceName": place_name,
            "incidentContent": content, "incidentman": self.cfg.reporter, "linktel": self.cfg.phone,
            "incidentMethod": str(self.cfg.incident_method),
            "reservedate": reserve.strftime("%Y-%m-%d %H:%M:%S"),
        }
        if image_urls:
            body["file"] = json.dumps(list(image_urls), ensure_ascii=False)
        j = self._request("POST", "/IncidentRecordController/thirdparty/incident/add", "incident/add", json=body)
        order_id = j.get("data")
        if not isinstance(order_id, str) or not order_id.strip():
            raise TianwenUncertain("建单返回成功但没有工单号")
        return order_id.strip()

    def query(self, *a, **k) -> List[dict]:
        # 天问还没有查询接口（预计查数据库）。接上之前 query_enabled 必须保持 False；
        # 接上时注意 verify/poll 里用的还是旧接口的字段名 workOrderID / workOrderContent / workOrderState。
        raise TianwenUncertain("天问还没有查询接口")

    def type_tree(self) -> list:
        return self._request("GET", "/IncidentRecordController/thirdparty/incident/types", "incident/types"
                             ).get("data") or []


# ── 事件进来时 ──

def _rule(conn, code: str) -> Optional[dict]:
    return db.one(conn, "SELECT * FROM ai_inspection_rule WHERE rule_code=%s AND is_deleted=0 ORDER BY id LIMIT 1",
                  (code,))


def get_order(conn, event_id: str) -> Optional[dict]:
    return db.one(conn, "SELECT * FROM ai_inspection_order WHERE event_id=%s", (event_id,))


def is_order_handled(order: Optional[dict]) -> bool:
    """天问工单是否已由 StarRocks 回填为已完成（1）或明确误判（2）。"""
    return bool(order and order.get("state") == "created"
                and int(order.get("handling_status") or 0) in HANDLED_STATUSES)


def notify(conn, ev: dict, kind: str, extra: str = "") -> None:
    outbox.enqueue(conn, "notify", f"notify:{ev['event_id']}:{kind}:{extra}", {"kind": kind, "extra": extra},
                   event_id=ev["event_id"])


def unsafe_point_reason(conn, ev: dict, rule: dict) -> str:
    """只允许档案明确、规则有效且与事件一致的点位建单；不靠现场传参补猜。"""
    point = db.one(conn, "SELECT * FROM ai_inspection_point WHERE record_id=%s AND is_deleted=0",
                   (ev.get("point_record_id") or "",))
    if not point:
        return "点位档案不存在或已删除"
    if (point["plot"], point["sub_plot"]) != (ev["plot"], ev["sub_plot"]):
        return "点位所属地块不一致"
    # 现场刚恢复有效、正等待 60 秒定时任务回写飞书（status='有效' 且 writeback_pending=1）时，
    # 不因尚未回写的旧 fs_status 误拦截真实告警。
    pending_recovery = point["status"] == "有效" and bool(point.get("writeback_pending"))
    if point["status"] == "无效" or (point["fs_status"] != "有效" and not pending_recovery):
        return "点位未确认有效"
    if not str(point["name"] or "").strip() or not str(ev.get("point_name") or "").strip():
        return "摄像头名称缺失"
    allowed = inspection_tags.effective_codes(point)
    # 兼容灰度升级前已经产生的组合规则事件，明确覆盖后不再接受旧编码。
    if point["rule_code"] == inspection_tags.LEGACY_CODE and point.get("rule_codes_json") is None:
        allowed.append(inspection_tags.LEGACY_CODE)
    if ev["rule_code"] not in allowed:
        return "点位规则缺失或与事件不一致"
    if not rule or rule["fs_status"] != "有效" or not rule["tw_enabled"]:
        return "规则不存在、无效或未启用天问建单"
    return ""


def skip_order(conn, ev: dict, order: dict, reason: str) -> None:
    from .. import runtime
    # 取消记录保留事件唯一键：修好配置后也不追补这一条旧事件。
    _set(conn, order, state="cancelled", is_closed=1, closed_at=clock.now(),
         last_error="未建单：" + reason)
    runtime.kv_delete(conn, "tianwen:image:" + ev["event_id"])
    notify(conn, ev, "first")  # 未建单也保留业务提醒；同事件 first 已排过时自动去重
    outbox.ops_alert(conn, f"tw-skip:{ev['event_id']}",
                     "天问未建单（不确定点位）：%s·%s，%s。补齐配置后仅新事件建单。事件号 %s"
                     % (cells.site_label(ev["plot"], ev["sub_plot"]), ev["point_name"], reason, event_tag(ev["event_id"])))


def on_event(conn, ctx: Ctx, site: dict, ev: dict, action: str) -> None:
    """事件新建 / 累加 / 恢复之后：该不该建单、该发哪条提醒"""
    order = get_order(conn, ev["event_id"])
    if action == "close":
        if order and not order["is_closed"] and order["state"] == "created" and not is_order_handled(order):
            notify(conn, ev, "recovered")           # 天问接口不支持关单，提醒人去结
        return
    rule = _rule(conn, ev["rule_code"]) or {}
    reason = unsafe_point_reason(conn, ev, rule) if order is None else ""
    if reason:
        now = clock.now()
        if db.insert(conn, "ai_inspection_order", {
                "event_id": ev["event_id"], "channel": "tianwen", "state": "cancelled", "is_closed": 1,
                "closed_at": now, "last_error": "未建单：" + reason,
                "tw_owner_id": site["tw_owner_id"], "created_at": now, "updated_at": now}, ignore=True):
            skip_order(conn, ev, get_order(conn, ev["event_id"]), reason)
        return
    threshold = int(rule.get("order_threshold") or 1)
    count = int(ev["alarm_count"])
    if order is None and count >= threshold and rule.get("tw_enabled", 1):
        now = clock.now()
        if db.insert(conn, "ai_inspection_order", {
                "event_id": ev["event_id"], "channel": "tianwen", "state": "pending",
                "tw_owner_id": site["tw_owner_id"], "created_at": now, "updated_at": now}, ignore=True):
            outbox.enqueue(conn, "tw_create", f"tw_create:{ev['event_id']}", event_id=ev["event_id"])
    elif order is None and action == "create":
        notify(conn, ev, "first")                   # 没到建单阈值的规则：事件新建时就提醒


# ── 建单 ──

def _set(conn, order: dict, **values) -> None:
    values["updated_at"] = clock.now()
    db.update(conn, "ai_inspection_order", values, "id=%s", (order["id"],))


def category_of(ev: dict) -> str:
    """现场 AI 给的类别；没给（老版本、模型没按格式答）时按摄像头场景兜底：环境类算保洁，其余算秩序"""
    cat = str(ev.get("category") or "").strip()
    if cat in CATEGORIES:
        return cat
    return "保洁" if "环境" in str(ev.get("scene") or "") else "秩序"


def place_of(ev: dict) -> str:
    """统一公区档案；具体摄像头名称仍保留在报事内容中。"""
    return PUBLIC_PLACE_NAME


def content_for(ev: dict) -> str:
    place = "%s·%s" % (cells.site_label(ev["plot"], ev["sub_plot"]), ev["point_name"] or ev["point_key"])
    reason = (ev["ai_reason"] or "").strip().replace("\n", " ")[:120]
    # 事件号放在最前面：查证靠它在天问里找单，内容被截断也不会丢
    return "【AI巡检 %s】%s·%s：%s。首次发现 %s。AI 视频巡检自动报事，如有疑问请联系信息部。" % (
        event_tag(ev["event_id"]), place, category_of(ev), reason,
        ev["first_alarm_at"].strftime("%Y-%m-%d %H:%M"))


def create(conn, ctx: Ctx, store, job: dict) -> None:
    from .feishu_biz import Wait
    ev = events.get(conn, job["event_id"])
    order = get_order(conn, job["event_id"])
    if ev is None or order is None or order["state"] not in ("pending", "pending_config", "failed"):
        return                                      # 已建单、在查证或转人工的，这里不碰
    if ev["status"] != "open":
        from .. import runtime
        # 排队期间事件已经关了（现场恢复、判了误报、运维关闭）：不再建单
        _set(conn, order, state="cancelled", is_closed=1, closed_at=clock.now(),
             last_error="建单前事件已关闭：" + ev["close_reason"])
        runtime.kv_delete(conn, "tianwen:image:" + ev["event_id"])
        return
    cfg = ctx.cfg.tianwen
    if order["attempts"] >= cfg.max_attempts:
        # 不管是明确失败还是结果不明，发够次数就停，交给人
        _set(conn, order, state="manual", last_error=("已发送 %d 次仍未成功；" % order["attempts"]) + order["last_error"][:400])
        notify(conn, ev, "order_failed")
        return
    site = configpkg.site_row(conn, ev["plot"], ev["sub_plot"])
    rule = _rule(conn, ev["rule_code"]) or {}
    reason = unsafe_point_reason(conn, ev, rule)
    if reason:
        skip_order(conn, ev, order, reason)
        return
    category = category_of(ev)
    type_id = (cfg.type_ids or {}).get(category, "")
    missing = [name for name, val in (("天问项目", site["tw_owner_id"]), ("天问分类（%s）" % category, type_id),
                                      ("摄像头名称", ev["point_name"])) if not val]
    if missing:
        # 映射缺项不建单，不发不完整的请求；运维补齐映射后会重新排队
        if order["state"] != "pending_config":
            label = cells.site_label(ev["plot"], ev["sub_plot"])
            _set(conn, order, state="pending_config", last_error="缺：" + "、".join(missing))
            outbox.ops_alert(conn, f"tw-config:{label}:{ev['rule_code']}:{clock.now():%Y%m%d}",
                             "天问建单缺映射，事件进入「待配置」：%s 规则 %s，缺 %s"
                             % (label, ev["rule_name"] or ev["rule_code"], "、".join(missing)))
        return
    since = clock.now().replace(hour=0, minute=0, second=0)
    sent_today = db.scalar(conn, "SELECT COUNT(*) FROM ai_inspection_order WHERE sent_at>=%s", (since,)) or 0
    if sent_today >= cfg.daily_limit:
        outbox.ops_alert(conn, f"tw-limit:{clock.now():%Y%m%d}", f"天问今日建单已到上限 {cfg.daily_limit}，后续事件排队等待")
        raise Wait("今日建单已到上限", 600)
    imgs = store.ready(conn, ev["event_id"])
    age = (clock.now() - ev["created_at"]).total_seconds()
    if "first" not in imgs:
        _set(conn, order, last_error="等待首次报警图：禁止无图建单")
        if age >= cfg.first_image_wait_sec:
            outbox.ops_alert(conn, f"tw-image-missing:{ev['event_id']}",
                             f"天问建单等待图片超过 {cfg.first_image_wait_sec} 秒，继续等待，不建空附件单：{event_tag(ev['event_id'])}")
        raise Wait("首次报警图还没到，继续等待", 60)
    due = ev["first_alarm_at"] + dt.timedelta(minutes=int(rule.get("sla_minutes") or 120))
    try:
        ctx.tianwen.token()                         # 先登录：登不上不算一次建单，也不进「发送中」
    except Exception as e:  # noqa: BLE001
        outbox.ops_alert(conn, f"tw-login:{clock.now():%Y%m%d}",
                         "天问登录失败，建单暂停、10 分钟后再试：%s。可在服务器上执行 run.sh tw-login" % e)
        raise Wait("天问登录失败：%s" % e, 600)
    # 上传在 sending 之前：即使上传超时，重试也不会重复建工单。
    from .. import runtime
    image_key = "tianwen:image:" + ev["event_id"]
    try:
        url = runtime.kv_get(conn, image_key)
        if not url or not ctx.tianwen.valid_image_url(url):
            raw = store.read(imgs["first"], marked=True)
            url = ctx.tianwen.upload_image(raw, ev["event_id"] + ".jpg")
            runtime.kv_set(conn, image_key, url)
        urls = [url]
    except Exception as e:  # 上传失败不消耗建单次数；始终禁止降级成无图建单
        _set(conn, order, last_error=("图片上传失败：" + type(e).__name__)[:512])
        outbox.ops_alert(conn, f"tw-image-upload:{clock.now():%Y%m%d%H}",
                         f"天问图片上传失败，建单暂停并重试：{event_tag(ev['event_id'])}，{type(e).__name__}")
        raise Wait("图片上传失败，尚未建单：" + type(e).__name__, 60)
    _set(conn, order, state="sending", attempts=order["attempts"] + 1, sent_at=clock.now(),
         tw_owner_id=site["tw_owner_id"], due_at=due, dispatch_category=category)
    try:
        order_id = ctx.tianwen.create_order(
            comm_id=site["tw_owner_id"], type_id=type_id, place_name=place_of(ev),
            content=content_for(ev), reserve=due, image_urls=urls)
    except TianwenUncertain as e:
        if not cfg.query_enabled:
            # 没法查天问收没收到：不自动重发（会重复建单），交给人去天问里看
            _set(conn, order, state="manual", last_error=("建单结果不明，请到天问里确认有没有这张单：%s" % e)[:512])
            notify(conn, ev, "order_unknown")
            return
        with db.transaction(conn):                  # 改状态和排查证任务一起成功或一起失败
            _set(conn, order, state="verifying", verify_count=0, last_error=str(e)[:512])
            outbox.enqueue(conn, "tw_verify", f"tw_verify:{ev['event_id']}:{order['attempts'] + 1}:0",
                           event_id=ev["event_id"], delay_sec=30)
        return
    except TianwenError as e:
        _set(conn, order, state="failed", last_error=str(e)[:512])
        raise                                       # 明确失败：按退避重试，次数到了转人工（见上）
    _linked(conn, ev, order, order_id)


def _linked(conn, ev: dict, order: dict, order_id: str, detail_url: str = "", status: str = "") -> None:
    from .. import runtime
    _set(conn, order, state="created", tw_order_id=order_id, last_error="", tw_detail_url=detail_url or None,
         tw_status=status, synced_at=clock.now())
    runtime.kv_delete(conn, "tianwen:image:" + ev["event_id"])
    notify(conn, ev, "first", "order")              # 首次报警提醒在建单成功后发，带工单号


def verify(conn, ctx: Ctx, store, job: dict) -> None:
    ev = events.get(conn, job["event_id"])
    order = get_order(conn, job["event_id"])
    if ev is None or order is None or order["state"] != "verifying":
        return
    if not ctx.cfg.tianwen.query_enabled:
        _set(conn, order, state="manual",
             last_error=("建单结果不明，请到天问里确认有没有这张单：%s" % order["last_error"])[:512])
        notify(conn, ev, "order_unknown")
        return
    start = ev["first_alarm_at"] - dt.timedelta(days=1)
    found = ctx.tianwen.query(order["tw_owner_id"], start, clock.now() + dt.timedelta(days=1),
                              content_like=event_tag(ev["event_id"]))
    found = [f for f in found if event_tag(ev["event_id"]) in str(f.get("workOrderContent") or "")]
    if len(found) == 1:
        _linked(conn, ev, order, str(found[0].get("workOrderID")), str(found[0].get("detailUrl") or ""),
                str(found[0].get("workOrderState") or ""))
        return
    if len(found) > 1:
        _set(conn, order, state="manual", last_error="天问里查到 %d 张同事件号的工单" % len(found))
        notify(conn, ev, "order_failed")
        return
    with db.transaction(conn):
        if order["verify_count"] == 0:
            _set(conn, order, verify_count=1)
            outbox.enqueue(conn, "tw_verify", f"tw_verify:{ev['event_id']}:{order['attempts']}:1",
                           event_id=ev["event_id"], delay_sec=600)
            return
        # 查了两次都没有：天问确实没收到，可以重发
        _set(conn, order, state="pending", verify_count=0)
        outbox.enqueue(conn, "tw_create", f"tw_create:{ev['event_id']}:r{order['attempts']}",
                       event_id=ev["event_id"])


def recover_sending(conn) -> int:
    """进程启动时：上次停在「发送中」的不知道发没发出去，一律转查证"""
    rows = db.query(conn, "SELECT * FROM ai_inspection_order WHERE state='sending'")
    for o in rows:
        _set(conn, o, state="verifying", verify_count=0, last_error="进程重启，发送结果未知")
        outbox.enqueue(conn, "tw_verify", f"tw_verify:{o['event_id']}:{o['attempts']}:restart:{clock.now():%H%M%S}",
                       event_id=o["event_id"])
    return len(rows) + recover_orphans(conn)


def recover_orphans(conn) -> int:
    """没有任务在跟进的工单（进程在「改状态」和「排任务」之间被杀）：补排一个任务"""
    rows = db.query(conn, "SELECT o.event_id, o.state FROM ai_inspection_order o "
                          "WHERE o.state IN ('pending','failed','verifying') AND NOT EXISTS ("
                          "SELECT 1 FROM ai_inspection_outbox j WHERE j.event_id=o.event_id "
                          "AND j.kind IN ('tw_create','tw_verify') AND j.state IN ('pending','running'))")
    stamp = clock.now().strftime("%Y%m%d%H%M%S")
    for o in rows:
        kind = "tw_verify" if o["state"] == "verifying" else "tw_create"
        outbox.enqueue(conn, kind, f"{kind}:{o['event_id']}:orphan{stamp}", event_id=o["event_id"])
    return len(rows)


def requeue_pending_config(conn, plot: str = "", rule_code: str = "") -> int:
    """运维补齐映射后调用：把「待配置」的重新排队"""
    sql = ("SELECT o.event_id FROM ai_inspection_order o JOIN ai_inspection_event e ON e.event_id=o.event_id "
           "WHERE o.state='pending_config' AND e.status='open'")
    args: list = []
    if plot:
        sql += " AND e.plot=%s"
        args.append(plot)
    if rule_code:
        sql += " AND e.rule_code=%s"
        args.append(rule_code)
    rows = db.query(conn, sql, args)
    stamp = clock.now().strftime("%Y%m%d%H%M%S")
    for r in rows:
        outbox.enqueue(conn, "tw_create", f"tw_create:{r['event_id']}:cfg{stamp}", event_id=r["event_id"])
    return len(rows)


# ── 状态同步 ──

def poll(conn, ctx: Ctx, store) -> dict:
    """每个有未结工单的项目查一次天问，按工单号匹配状态"""
    cfg = ctx.cfg.tianwen
    rows = db.query(conn, "SELECT o.*, e.first_alarm_at FROM ai_inspection_order o "
                          "JOIN ai_inspection_event e ON e.event_id=o.event_id "
                          "WHERE o.state='created' AND o.is_closed=0 ORDER BY o.tw_owner_id")
    by_owner: dict = {}
    for o in rows:
        by_owner.setdefault(o["tw_owner_id"], []).append(o)
    result = {"projects": len(by_owner), "closed": 0}
    now = clock.now()
    for owner, orders in by_owner.items():
        start = min(o["first_alarm_at"] for o in orders) - dt.timedelta(hours=1)
        try:
            try:
                found = ctx.tianwen.query(owner, start, now + dt.timedelta(days=1), phone=cfg.phone)
            except TooManyPages:
                # 有老单长期不结，时间窗太大翻不完：改成按事件号一张一张查，每轮最多 50 张
                found = []
                for o in orders[:50]:
                    found += ctx.tianwen.query(owner, o["first_alarm_at"] - dt.timedelta(days=1),
                                               o["first_alarm_at"] + dt.timedelta(days=2),
                                               content_like=event_tag(o["event_id"]))
            remote = {str(r.get("workOrderID")): r for r in found}
        except Exception as e:  # noqa: BLE001 - 一个项目查不到不影响别的
            log.warning("同步天问项目 %s 的工单状态失败：%s", owner, e)
            continue
        for o in orders:
            r = remote.get(o["tw_order_id"])
            ev = events.get(conn, o["event_id"])
            if r is not None:
                state = str(r.get("workOrderState") or "")
                values = {"tw_status": state[:64], "synced_at": now}
                if r.get("detailUrl"):
                    values["tw_detail_url"] = r["detailUrl"]
                void = state in cfg.void_states
                if state in cfg.closed_states or void:
                    values.update({"is_closed": 1, "closed_at": now})
                    _set(conn, o, **values)
                    # 结单就停止跟踪：结单后问题还在，现场下一轮会新建事件，也就会开新单
                    events.close(conn, store, ev, "tianwen_void" if void else "tianwen_closed", misjudge=void)
                    result["closed"] += 1
                    continue
                _set(conn, o, **values)
    return result


def close_handled_orders(conn, store) -> int:
    """StarRocks 反馈监控已将天问工单回填为已完成(1)或误判(2)时，关闭仍 open 的巡检事件，
    停止现场跟踪与恢复二审，不再向物业群补发「现场已恢复，请到天问结单」卡片。"""
    rows = db.query(
        conn,
        "SELECT o.*, e.status AS ev_status FROM ai_inspection_order o "
        "JOIN ai_inspection_event e ON e.event_id=o.event_id "
        "WHERE o.channel='tianwen' AND o.state='created' AND o.handling_status IN (1, 2) "
        "AND (e.status='open' OR o.is_closed=0)",
    )
    if not rows:
        return 0
    now = clock.now()
    closed = 0
    for o in rows:
        void = int(o.get("handling_status") or 0) == 2
        if not o["is_closed"]:
            _set(conn, o, is_closed=1, closed_at=now)
        if o["ev_status"] == "open":
            ev = events.get(conn, o["event_id"])
            if ev and events.close(conn, store, ev, "tianwen_void" if void else "tianwen_closed", misjudge=void):
                closed += 1
    return closed


def untrack_closed(conn) -> int:
    """没有查询接口时：事件关了（现场恢复、飞书改判、运维关），工单就不再跟踪，图片按期清理。
    天问那边的单由人去结（恢复时已经提醒过）。事件关了还在「待配置」的单不会再建，直接取消。"""
    now = clock.now()
    cancel_stale_pending_config(conn)
    return db.execute(conn, "UPDATE ai_inspection_order SET is_closed=1, closed_at=%s, updated_at=%s "
                            "WHERE is_closed=0 AND state IN ('created','manual') AND event_id IN ("
                            "SELECT event_id FROM ai_inspection_event WHERE status='closed')", (now, now))


def cancel_stale_pending_config(conn) -> int:
    """事件已经关了、还在「待配置」的单：补齐映射也不会再建，取消掉，图片按期清理"""
    now = clock.now()
    return db.execute(conn, "UPDATE ai_inspection_order SET state='cancelled', is_closed=1, closed_at=%s, "
                            "updated_at=%s, last_error='事件已关闭，未建单' WHERE is_closed=0 AND state='pending_config' "
                            "AND event_id IN (SELECT event_id FROM ai_inspection_event WHERE status='closed')", (now, now))


def link_manual(conn, event_id: str, order_id: str) -> bool:
    """运维在天问里查到了这张单：把工单号关联上，按已建单继续"""
    order = get_order(conn, event_id)
    if order is None or order["state"] not in ("manual", "verifying"):
        return False
    _set(conn, order, state="created", tw_order_id=order_id.strip()[:64], last_error="")
    return True


def resend_manual(conn, event_id: str) -> bool:
    """运维确认天问里没有这张单：清掉次数重新建"""
    order = get_order(conn, event_id)
    ev = events.get(conn, event_id)
    if order is None or ev is None or order["state"] != "manual" or ev["status"] != "open":
        return False
    _set(conn, order, state="pending", attempts=0, verify_count=0, last_error="")
    outbox.enqueue(conn, "tw_create", f"tw_create:{event_id}:resend{clock.now():%Y%m%d%H%M%S}", event_id=event_id)
    return True
