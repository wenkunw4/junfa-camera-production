"""飞书客户端。整个系统只有中台的同步进程和后台任务进程会用到它。

读多维表格一律走 search 接口：主 base 的 GET 列表接口 2026-11 实测会卡 12～15 秒后
回 1254607，search 正常。
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Iterator, List, Optional

import requests

from .config import FeishuConfig

log = logging.getLogger(__name__)

RETRYABLE = {1254607, 1254036, 1254290, 1254291, 99991400, 1254045, 1255001, 1255002, 1255003, 1255040}
FATAL_ALERT = {1254005, 99991663, 99991661, 99991664, 1254302, 1254303}

CallHook = Callable[[str, str, int, str, str], None]   # target, action, ms, code, error


class FeishuError(RuntimeError):
    def __init__(self, code: int, msg: str, path: str):
        super().__init__(f"{path} -> {code} {msg}")
        self.code, self.msg, self.path = code, msg, path

    @property
    def retryable(self) -> bool:
        return self.code in RETRYABLE


class _Bucket:
    def __init__(self, qps: float):
        self.interval = 1.0 / max(qps, 0.1)
        self._lock = threading.Lock()
        self._next = 0.0

    def take(self) -> None:
        with self._lock:
            now = time.monotonic()
            wait = self._next - now
            if wait > 0:
                time.sleep(wait)
                now = time.monotonic()
            self._next = max(now, self._next) + self.interval


def _action(method: str, path: str) -> str:
    """调用记录里的动作名：去掉 token / 表 ID / 记录 ID"""
    parts = []
    for seg in path.strip("/").split("/"):
        parts.append("*" if (len(seg) >= 12 and not seg.isalpha()) or seg.startswith(("tbl", "rec", "oc_")) else seg)
    return f"{method} /" + "/".join(parts)


class Feishu:
    def __init__(self, cfg: FeishuConfig, on_call: Optional[CallHook] = None):
        self.cfg = cfg
        self._token = ""
        self._token_exp = 0.0
        self._lock = threading.Lock()
        self._bucket = _Bucket(cfg.qps)
        self._sess = requests.Session()
        self._on_call = on_call
        self.sleep = time.sleep

    def token(self) -> str:
        with self._lock:
            if self._token and time.time() < self._token_exp:
                return self._token
            r = self._sess.post(
                f"{self.cfg.base_url}/auth/v3/tenant_access_token/internal",
                json={"app_id": self.cfg.app_id, "app_secret": self.cfg.app_secret},
                timeout=self.cfg.timeout_sec)
            j = r.json()
            if j.get("code") != 0:
                raise FeishuError(j.get("code", -1), j.get("msg", ""), "tenant_access_token")
            self._token = j["tenant_access_token"]
            self._token_exp = time.time() + int(j.get("expire", 7200)) - 600
            return self._token

    def _record(self, action: str, started: float, code: Any, error: str = "") -> None:
        if self._on_call:
            try:
                self._on_call("feishu", action, int((time.monotonic() - started) * 1000),
                              str(code), error[:255])
            except Exception:  # noqa: BLE001 - 记账失败不能影响业务
                log.debug("调用记录写入失败", exc_info=True)

    def call(self, method: str, path: str, *, params: Optional[dict] = None,
             json_body: Optional[dict] = None, files: Optional[dict] = None,
             data: Optional[dict] = None, max_retry: Optional[int] = None) -> dict:
        last: Optional[Exception] = None
        action = _action(method, path)
        tries = max_retry or self.cfg.max_retry
        for attempt in range(tries):
            self._bucket.take()
            started = time.monotonic()
            try:
                headers = {"Authorization": f"Bearer {self.token()}"}
                if files is None:
                    headers["Content-Type"] = "application/json; charset=utf-8"
                r = self._sess.request(method, f"{self.cfg.base_url}{path}", headers=headers,
                                       params=params, json=json_body, files=files, data=data,
                                       timeout=self.cfg.timeout_sec)
                if r.status_code == 429:
                    self._record(action, started, 429, "HTTP 429")
                    raise FeishuError(1254290, "HTTP 429 频控", path)
                j = r.json()
                code = j.get("code")
                if code == 0:
                    self._record(action, started, 0)
                    return j.get("data", {}) or {}
                err = FeishuError(code, j.get("msg", ""), path)
                self._record(action, started, code, err.msg)
                if code in FATAL_ALERT:
                    log.error("飞书凭证/权限异常，需人工处理：%s", err)
                if not err.retryable:
                    raise err
                last = err
            except FeishuError as e:
                if not e.retryable:
                    raise
                last = e
            except (requests.RequestException, ValueError) as e:
                self._record(action, started, "network", type(e).__name__)
                last = e
            if attempt + 1 < tries:
                wait = min(2 ** attempt, 15)
                log.warning("飞书调用失败，%ss 后重试 %s/%s：%s", wait, attempt + 1, tries, last)
                self.sleep(wait)
        assert last is not None
        raise last

    # ── 多维表格：读 ──
    def table_revisions(self, app_token: str) -> dict:
        out, page = {}, None
        while True:
            p: dict = {"page_size": 100}
            if page:
                p["page_token"] = page
            d = self.call("GET", f"/bitable/v1/apps/{app_token}/tables", params=p, max_retry=2)
            for t in d.get("items", []):
                out[t["table_id"]] = int(t.get("revision", -1))
            if not d.get("has_more"):
                return out
            page = d.get("page_token")

    def search_records(self, app_token: str, table_id: str, *, body: Optional[dict] = None,
                       page_size: int = 500) -> Iterator[dict]:
        """分页读记录；分页不完整就抛错，调用方保留上一版数据。"""
        page, pages, seen, expected = None, set(), set(), None
        while True:
            p: dict = {"page_size": page_size}
            if page:
                p["page_token"] = page
            d = self.call("POST", f"/bitable/v1/apps/{app_token}/tables/{table_id}/records/search",
                          params=p, json_body=dict(body or {}))
            items = d.get("items")
            if items is None and d.get("total") == 0 and not d.get("has_more"):
                items = []
            if not isinstance(items, list):
                raise RuntimeError("飞书分页响应缺少 items")
            if expected is None and "total" in d:
                expected = int(d["total"])
            for it in items:
                if not it.get("record_id") or not isinstance(it.get("fields"), dict):
                    raise RuntimeError("飞书记录缺少 record_id/fields")
                seen.add(it["record_id"])
                yield it
            if not d.get("has_more"):
                if expected is not None and len(seen) != expected:
                    raise RuntimeError(f"飞书分页数量 {len(seen)} 与 total {expected} 不符")
                return
            page = d.get("page_token")
            if not page or page in pages:
                raise RuntimeError("飞书分页游标缺失或重复")
            pages.add(page)

    def batch_get(self, app_token: str, table_id: str, record_ids: List[str]):
        """按 record_id 取记录 → ({record_id: fields}, 确认已不存在的 record_id 集合)。

        没权限读的记录两边都不在：调用方不能把「读不到」当成「删了」。
        """
        out: dict = {}
        absent: set = set()
        for i in range(0, len(record_ids), 100):
            chunk = record_ids[i:i + 100]
            d = self.call("POST", f"/bitable/v1/apps/{app_token}/tables/{table_id}/records/batch_get",
                          json_body={"record_ids": chunk})
            for r in d.get("records") or []:
                out[r["record_id"]] = r.get("fields") or {}
            absent.update(d.get("absent_record_ids") or [])
        return out, absent

    # ── 多维表格：写 ──
    def create_record(self, app_token: str, table_id: str, fields: dict, client_token: str = "") -> str:
        params = {"client_token": client_token} if client_token else None
        d = self.call("POST", f"/bitable/v1/apps/{app_token}/tables/{table_id}/records",
                      params=params, json_body={"fields": fields})
        rid = (d.get("record") or {}).get("record_id", "")
        if not rid:
            raise RuntimeError("飞书新建记录没有返回 record_id")
        return rid

    def update_record(self, app_token: str, table_id: str, record_id: str, fields: dict) -> None:
        self.call("PUT", f"/bitable/v1/apps/{app_token}/tables/{table_id}/records/{record_id}",
                  json_body={"fields": fields})

    def batch_update(self, app_token: str, table_id: str, rows: List[dict]) -> None:
        """rows: [{"record_id":..., "fields": {...}}]，一次最多 500 行"""
        for i in range(0, len(rows), 500):
            self.call("POST", f"/bitable/v1/apps/{app_token}/tables/{table_id}/records/batch_update",
                      json_body={"records": rows[i:i + 500]})

    # ── 文件 ──
    def upload_bitable_file(self, app_token: str, name: str, content: bytes) -> str:
        d = self.call("POST", "/drive/v1/medias/upload_all",
                      files={"file": (name, content, "application/octet-stream")},
                      data={"file_name": name, "parent_type": "bitable_file",
                            "parent_node": app_token, "size": str(len(content))})
        token = d.get("file_token", "")
        if not token:
            raise RuntimeError("飞书上传附件没有返回 file_token")
        return token

    def download_media(self, file_token: str, *, max_bytes: int | None = None, extra: str = "") -> bytes:
        """下载多维表格附件。这个接口返回的是文件本身，不是 JSON。"""
        path = f"/drive/v1/medias/{file_token}/download"
        started = time.monotonic()
        self._bucket.take()
        try:
            with self._sess.get(f"{self.cfg.base_url}{path}",
                                headers={"Authorization": f"Bearer {self.token()}"},
                                params={"extra": extra} if extra else None,
                                timeout=self.cfg.timeout_sec, stream=max_bytes is not None) as r:
                if r.status_code != 200 or r.headers.get("Content-Type", "").startswith("application/json"):
                    self._record("download_media", started, r.status_code, "download failed")
                    raise RuntimeError("下载飞书附件失败 HTTP %s" % r.status_code)
                if max_bytes is None:
                    content = r.content
                else:
                    data = bytearray()
                    for chunk in r.iter_content(chunk_size=65536):
                        data.extend(chunk)
                        if len(data) > max_bytes:
                            self._record("download_media", started, "size_limit")
                            raise ValueError("飞书附件体积过大")
                    content = bytes(data)
        except requests.RequestException as e:
            self._record("download_media", started, "network", type(e).__name__)
            raise
        self._record("download_media", started, 0)
        return content

    def upload_image(self, content: bytes) -> str:
        d = self.call("POST", "/im/v1/images", files={"image": ("image.jpg", content, "image/jpeg")},
                      data={"image_type": "message"})
        key = d.get("image_key", "")
        if not key:
            raise RuntimeError("飞书上传图片没有返回 image_key")
        return key

    # ── 消息 ──
    def send_card(self, chat_id: str, card: dict, uuid: str = "") -> str:
        import json
        body: dict[str, Any] = {"receive_id": chat_id, "msg_type": "interactive",
                                "content": json.dumps(card, ensure_ascii=False)}
        if uuid:
            body["uuid"] = uuid[:50]     # 飞书按它去重，1 小时内同一个 uuid 只发一次
        d = self.call("POST", "/im/v1/messages", params={"receive_id_type": "chat_id"}, json_body=body)
        return d.get("message_id", "")

    def send_text(self, chat_id: str, text: str, uuid: str = "") -> str:
        import json
        body: dict[str, Any] = {"receive_id": chat_id, "msg_type": "text",
                                "content": json.dumps({"text": text}, ensure_ascii=False)}
        if uuid:
            body["uuid"] = uuid[:50]
        d = self.call("POST", "/im/v1/messages", params={"receive_id_type": "chat_id"}, json_body=body)
        return d.get("message_id", "")
