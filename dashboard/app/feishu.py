"""飞书客户端。

与报表脚本不同的地方：
  - token 按过期时间缓存，不每次重取
  - 令牌桶限流，避免撞到 20 次/分钟这类接口频控
  - 错误码分类：可重试 / 需告警 / 直接失败，不一刀切重试
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Iterator

import requests

from .config import FeishuConfig

log = logging.getLogger(__name__)

# 可重试：数据未就绪、频控、服务端抖动
RETRYABLE = {1254607, 1254036, 99991400, 1254045, 1255001, 1255002, 1255003}
# 需要告警的：凭证或权限出问题，重试无用
FATAL_ALERT = {1254005, 99991663, 99991661, 99991664, 1254302, 1254303}


class FeishuError(RuntimeError):
    def __init__(self, code: int, msg: str, path: str):
        super().__init__(f"{path} -> {code} {msg}")
        self.code = code
        self.msg = msg
        self.path = path

    @property
    def retryable(self) -> bool:
        return self.code in RETRYABLE

    @property
    def needs_alert(self) -> bool:
        return self.code in FATAL_ALERT


class _Bucket:
    """简单令牌桶，线程安全。"""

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


class Feishu:
    def __init__(self, cfg: FeishuConfig):
        self.cfg = cfg
        self._token = ""
        self._token_exp = 0.0
        self._lock = threading.Lock()
        self._bucket = _Bucket(cfg.qps)
        self._sess = requests.Session()
        self.call_count = 0

    # ── token ──
    def token(self) -> str:
        with self._lock:
            if self._token and time.time() < self._token_exp:
                return self._token
            r = self._sess.post(
                f"{self.cfg.base_url}/auth/v3/tenant_access_token/internal",
                json={"app_id": self.cfg.app_id, "app_secret": self.cfg.app_secret},
                timeout=30,
            )
            j = r.json()
            if j.get("code") != 0:
                raise FeishuError(j.get("code", -1), j.get("msg", ""), "tenant_access_token")
            self._token = j["tenant_access_token"]
            # 官方 7200s，提前 10 分钟换
            self._token_exp = time.time() + int(j.get("expire", 7200)) - 600
            return self._token

    # ── 通用请求 ──
    def call(self, method: str, path: str, *, params: dict | None = None,
             json_body: dict | None = None) -> dict:
        last: Exception | None = None
        for attempt in range(self.cfg.max_retry):
            self._bucket.take()
            self.call_count += 1
            try:
                r = self._sess.request(
                    method, f"{self.cfg.base_url}{path}",
                    headers={"Authorization": f"Bearer {self.token()}",
                             "Content-Type": "application/json; charset=utf-8"},
                    params=params, json=json_body, timeout=60,
                )
                if r.status_code == 429:
                    raise FeishuError(1254045, "HTTP 429 频控", path)
                j = r.json()
                code = j.get("code")
                if code == 0:
                    return j.get("data", {}) or {}
                err = FeishuError(code, j.get("msg", ""), path)
                if err.needs_alert:
                    log.error("飞书凭证/权限异常，需人工处理：%s", err)
                    raise err
                if not err.retryable:
                    raise err
                last = err
            except requests.RequestException as e:
                last = e
            except ValueError as e:  # 非 JSON 响应
                last = e
            sleep = min(2 ** attempt, 20)
            log.warning("飞书调用失败，%ss 后重试 %s/%s：%s",
                        sleep, attempt + 1, self.cfg.max_retry, last)
            time.sleep(sleep)
        if isinstance(last, Exception):
            raise last
        raise RuntimeError(f"{path} 重试耗尽")

    def chat_members(self, chat_id: str) -> list[dict]:
        """完整读取群内人员。分页异常时不发布管理员快照。"""
        members, seen, tokens = [], set(), set()
        page, expected = None, None
        while True:
            params = {"member_id_type": "open_id", "page_size": 100}
            if page:
                params["page_token"] = page
            data = self.call("GET", f"/im/v1/chats/{chat_id}/members", params=params)
            if not isinstance(data.get("items"), list) or not isinstance(data.get("has_more"), bool):
                raise RuntimeError("群成员分页响应不完整，保留原管理员快照")
            if "member_total" in data:
                total = int(data["member_total"])
                if expected is not None and expected != total:
                    raise RuntimeError("读取过程中群人数变化，保留原管理员快照")
                expected = total
            for member in data["items"]:
                oid = member.get("member_id", "")
                if member.get("member_id_type") != "open_id" or not oid.startswith("ou_") or oid in seen:
                    raise RuntimeError("群成员身份缺失、重复或类型不符，保留原管理员快照")
                seen.add(oid)
                members.append(member)
            if not data["has_more"]:
                if expected is not None and len(members) != expected:
                    raise RuntimeError("群成员分页数量不完整，保留原管理员快照")
                return members
            page = data.get("page_token")
            if not page or page in tokens:
                raise RuntimeError("群成员分页游标缺失或重复，保留原管理员快照")
            tokens.add(page)

    # ── 多维表格 ──
    def list_tables(self, app_token: str) -> list[dict]:
        """返回每张表的 name / table_id / revision。一次调用覆盖整个 base。"""
        out, page = [], None
        while True:
            p = {"page_size": 100}
            if page:
                p["page_token"] = page
            d = self.call("GET", f"/bitable/v1/apps/{app_token}/tables", params=p)
            out.extend(d.get("items", []))
            if not d.get("has_more"):
                return out
            page = d.get("page_token")

    def table_revisions(self, app_token: str) -> dict[str, int]:
        return {t["table_id"]: int(t.get("revision", -1))
                for t in self.list_tables(app_token)}

    def search_records(self, app_token: str, table_id: str, *,
                       filter_body: dict | None = None,
                       page_size: int = 500) -> Iterator[dict]:
        """分页拉记录。filter_body 为空则全量。"""
        page = None
        pages, seen = set(), set()
        expected = None
        body: dict[str, Any] = dict(filter_body or {})
        while True:
            p = {"page_size": page_size}
            if page:
                p["page_token"] = page
            d = self.call("POST",
                          f"/bitable/v1/apps/{app_token}/tables/{table_id}/records/search",
                          params=p, json_body=body)
            items = d.get("items")
            if items is None and d.get("total") == 0 and not d.get("has_more"):
                items = []
            if not isinstance(items, list):
                raise RuntimeError("飞书分页响应缺少 items，拒绝发布不完整快照")
            if expected is None and "total" in d:
                expected = int(d["total"])
            for it in items:
                if not it.get("record_id") or not isinstance(it.get("fields"), dict):
                    raise RuntimeError("飞书记录缺少 record_id/fields，拒绝发布快照")
                seen.add(it["record_id"])
                yield it
            if not d.get("has_more"):
                if expected is not None and len(seen) != expected:
                    raise RuntimeError("飞书完整分页数量与 total 不符，保留上次快照")
                return
            page = d.get("page_token")
            if not page or page in pages:
                raise RuntimeError("飞书分页游标缺失或重复，保留上次快照")
            pages.add(page)

    def count_records(self, app_token: str, table_id: str) -> int:
        """只取总数，1 次调用。用于每日总数对账。"""
        d = self.call("POST",
                      f"/bitable/v1/apps/{app_token}/tables/{table_id}/records/search",
                      params={"page_size": 1}, json_body={})
        return int(d.get("total", 0))

    def media_download_url(self, file_token: str) -> str:
        """截图临时链接，由后端代理取，不把 token 暴露给前端。"""
        d = self.call("GET", "/drive/v1/medias/batch_get_tmp_download_url",
                      params={"file_tokens": file_token})
        urls = d.get("tmp_download_urls") or []
        return urls[0].get("tmp_download_url", "") if urls else ""


def updated_after_filter(field_name: str, since_ms: int) -> dict:
    """构造「字段 >= 时间」的过滤条件。

    飞书 records/search 的 filter 用 isGreater + ExactDate，值是毫秒字符串数组。

    ⚠ 实测：比较粒度是「天」，不是秒。水位设成今天 12:00，今天 09:03 的记录
    照样返回。所以实际效果是「水位所在那天 00:00 起的全部记录」。
    这对 T+1 没有影响（本来就要拉整天），但意味着：
      - 小于一天的重叠窗口不起作用，不要指望它去覆盖时钟漂移
      - 拉回的是超集，必须靠 content_hash 跳过无变化的行
    """
    return {
        "filter": {
            "conjunction": "and",
            "conditions": [{
                "field_name": field_name,
                "operator": "isGreater",
                "value": ["ExactDate", str(int(since_ms))],
            }],
        }
    }
