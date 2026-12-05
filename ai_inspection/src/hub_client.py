"""现场程序访问巡检中台。只认本机令牌，不保存飞书凭证。"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any


class HubError(Exception):
    """中台返回了错误，或根本连不上。status=0 表示网络层失败，可以再试。"""

    def __init__(self, status: int, code: str, message: str):
        self.status = status
        self.code = code
        super().__init__(message)

    @property
    def retryable(self) -> bool:
        # 401/403 是令牌或权限，换回令牌就能继续，不能把已经发生的事件丢掉。
        if self.status in (0, 401, 403, 408, 409, 429, 500, 502, 503, 504, 507):
            return True
        return self.code in ("retry", "unknown_event", "storage_full")

    @property
    def outage(self) -> bool:
        """中台这会儿整体不可用。同一次推送不必把积压逐条都等满超时。"""
        return self.status in (0, 401, 403, 408, 429, 500, 502, 503, 504) or self.code in (
            "network", "retry", "storage_full")


class HubClient:
    def __init__(self, base_url: str, token: str, timeout: float = 20):
        self.base = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _request(self, method: str, path: str, *, params: dict | None = None,
                 payload: dict | None = None, raw: bytes | None = None,
                 content_type: str | None = None, accept_bytes: bool = False) -> Any:
        query = ("?" + urllib.parse.urlencode(params)) if params else ""
        req = urllib.request.Request(self.base + path + query, method=method)
        req.add_header("Authorization", "Bearer " + self.token)
        data = raw
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            req.add_header("Content-Type", "application/json; charset=utf-8")
        elif content_type:
            req.add_header("Content-Type", content_type)
        if data is not None:
            req.data = data
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = resp.read()
        except urllib.error.HTTPError as e:
            text = e.read().decode("utf-8", "replace")
            try:
                parsed = json.loads(text) if text else {}
            except ValueError:
                parsed = {}
            if not isinstance(parsed, dict):
                parsed = {}
            raise HubError(e.code, str(parsed.get("code") or e.code),
                           str(parsed.get("message") or parsed.get("detail") or e.reason)) from e
        except urllib.error.URLError as e:
            raise HubError(0, "network", str(getattr(e, "reason", e))) from e
        except (TimeoutError, OSError) as e:
            # urlopen 读超时抛的是 TimeoutError，不是 URLError。不转成 HubError 的话，
            # 发件箱会把它当成坏数据，失败十几次后把事件丢掉。
            raise HubError(0, "network", str(e)) from e
        if accept_bytes:
            return body
        if not body:
            return {}
        parsed = json.loads(body.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else {"data": parsed}

    def enrollment_site(self, code: str) -> dict:
        return self._request("POST", "/enroll/site", payload={"code": code})

    def enroll(self, code: str, plot: str, sub_plot: str, version: str,
               recent_records: list | None = None, timeout: float = 600) -> dict:
        """用接入码换机器令牌。中台要先导入该地块飞书里跟踪中的记录，可能要一两分钟。"""
        saved = self.timeout
        self.timeout = timeout
        try:
            return self._request("POST", "/enroll", payload={
                "code": code, "plot": plot, "sub_plot": sub_plot, "version": version,
                "recent_records": list(recent_records or [])})
        finally:
            self.timeout = saved

    def health(self) -> dict:
        return self._request("GET", "/healthz")

    def config(self, version: str) -> dict:
        return self._request("GET", "/config", params={"version": version} if version else None)

    def heartbeat(self, payload: dict) -> dict:
        return self._request("POST", "/heartbeat", payload=payload)

    def points_status(self, items: list[dict]) -> dict:
        return self._request("POST", "/points/status", payload={"items": items})

    def points_runtime(self, items: list[dict]) -> dict:
        return self._request('POST', '/points/runtime', payload={'items': items})

    def post_event(self, payload: dict) -> dict:
        return self._request("POST", "/events", payload=payload)

    def put_image(self, event_id: str, kind: str, raw: bytes, *, taken_at: int,
                  boxes: list | None) -> dict:
        params = {"taken_at": str(taken_at)}
        if boxes:
            params["boxes"] = json.dumps(boxes, ensure_ascii=False, separators=(",", ":"))
        return self._request("PUT", f"/events/{event_id}/images/{kind}", params=params,
                             raw=raw, content_type="image/jpeg")

    def open_events(self) -> list[dict]:
        data = self._request("GET", "/events/open")
        events = data.get("events") if isinstance(data, dict) else None
        return events if isinstance(events, list) else []

    def get_image(self, event_id: str, kind: str) -> bytes:
        return self._request("GET", f"/events/{event_id}/images/{kind}", accept_bytes=True)
