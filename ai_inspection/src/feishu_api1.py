"""飞书多维表 API 封装（核心 CRUD + 鉴权 + 重试）

WHY: 用 field_id 而非 field_name 读写（王大人可能改字段名，field_id 不变）。
     写操作加锁（架构 §7.6）保证状态机一致性。
     Field ID 与业务常量见 feishu_constants.py，
     业务封装方法见 feishu_business.py。
"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import requests

from src.config import FeishuConfig
from src.utils import (
    FeishuAuthError,
    FeishuClientError,
    FeishuError,
    FeishuRateLimitError,
    FeishuServerError,
    compute_backoff,
    get_logger,
)

log = get_logger("feishu")

# 飞书 API 基础端点
_BASE = "https://open.feishu.cn/open-apis"
_TOKEN_URL = f"{_BASE}/auth/v3/tenant_access_token/internal"
# token 提前 5 分钟刷新
_TOKEN_REFRESH_MARGIN_SEC = 300


# ─── Token 缓存（架构 §2.2）────────────────────────────────


@dataclass
class _TokenState:
    """token 缓存状态（线程安全）"""

    token: str = ""
    expires_at: float = 0.0
    lock: threading.Lock = field(default_factory=threading.Lock)


# ─── FeishuAPI 核心类 ─────────────────────────────────────


class FeishuAPI:
    """飞书多维表 API 适配器（核心 CRUD + 鉴权 + 重试）

    业务封装方法（get_latest_record_for_point_rule 等）见 feishu_business.py。
    """

    def __init__(self, cfg: FeishuConfig):
        self._cfg = cfg
        self._session = requests.Session()
        self._token_state = _TokenState()
        # 写操作共享一把锁（架构 §7.6）：状态机一致性 + 飞书写入量小
        self._write_lock = threading.Lock()

    # ─── 鉴权 ──────────────────────────────────────────────

    def _get_token(self) -> str:
        """获取 tenant_access_token（带缓存 + 提前 5 分钟刷新）"""
        ts = self._token_state
        with ts.lock:
            now = time.time()
            if ts.token and ts.expires_at - now > _TOKEN_REFRESH_MARGIN_SEC:
                return ts.token
            try:
                resp = self._session.post(
                    _TOKEN_URL,
                    json={"app_id": self._cfg.app_id, "app_secret": self._cfg.app_secret},
                    timeout=self._cfg.http_timeout_sec,
                )
            except requests.RequestException as e:
                raise FeishuAuthError(f"获取 token 网络错误: {e}") from e
            if resp.status_code != 200:
                raise FeishuAuthError(f"获取 token HTTP {resp.status_code}: {resp.text[:200]}")
            data = resp.json()
            if data.get("code") != 0:
                raise FeishuAuthError(f"获取 token 业务失败: {data}")
            ts.token = data["tenant_access_token"]
            ts.expires_at = now + int(data.get("expire", 7200))
            log.debug("飞书 token 刷新成功，过期时间 %.0fs 后", ts.expires_at - now)
            return ts.token

    # ─── 通用 HTTP 封装 ────────────────────────────────────

    def _request(
        self,
        method: str,
        url: str,
        json_body: dict | None = None,
        params: dict | None = None,
        files: dict | None = None,
        max_retries: int | None = None,
    ) -> dict:
        """统一 HTTP 调用：401 刷 token / 429 退避 / 5xx 重试"""
        if max_retries is None:
            max_retries = self._cfg.max_retries
        token_refreshed = False
        last_err: Exception | None = None

        for attempt in range(max_retries + 1):
            headers = {"Authorization": f"Bearer {self._get_token()}"}
            try:
                if files:
                    resp = self._session.request(
                        method, url, headers=headers, files=files,
                        timeout=self._cfg.http_timeout_sec,
                    )
                else:
                    headers["Content-Type"] = "application/json; charset=utf-8"
                    resp = self._session.request(
                        method, url, headers=headers,
                        json=json_body, params=params,
                        timeout=self._cfg.http_timeout_sec,
                    )
            except requests.RequestException as e:
                last_err = FeishuServerError(f"网络错误: {e}")
                if attempt < max_retries:
                    time.sleep(compute_backoff(attempt))
                    continue
                raise last_err from e

            if resp.status_code == 401 and not token_refreshed:
                token_refreshed = True
                with self._token_state.lock:
                    self._token_state.token = ""
                    self._token_state.expires_at = 0.0
                continue

            if resp.status_code == 429:
                if attempt < max_retries:
                    retry_after = float(resp.headers.get("Retry-After", 1))
                    log.warning("飞书 429，退避 %.1fs 后重试", retry_after)
                    time.sleep(retry_after)
                    continue
                raise FeishuRateLimitError(f"飞书 429 重试 {max_retries} 次仍失败: {url}")

            if 500 <= resp.status_code < 600:
                if attempt < max_retries:
                    time.sleep(compute_backoff(attempt))
                    continue
                raise FeishuServerError(f"飞书 {resp.status_code}: {resp.text[:200]}")

            if 400 <= resp.status_code < 500:
                raise FeishuClientError(
                    f"飞书 {resp.status_code}: {resp.text[:300]}"
                )

            try:
                body = resp.json()
            except json.JSONDecodeError as e:
                raise FeishuError(f"飞书返回非 JSON: {resp.text[:200]}") from e

            code = body.get("code", -1)
            if code != 0:
                msg = body.get("msg", "")
                if code in (99991663, 99991668, 99991664):
                    raise FeishuAuthError(f"飞书业务码 {code}: {msg}")
                if 1254000 <= code < 1255000:
                    raise FeishuClientError(f"飞书字段错误 {code}: {msg} | {body}")
                if 230000 <= code < 231000:
                    raise FeishuRateLimitError(f"飞书限流 {code}: {msg}")
                if 500000 <= code < 600000:
                    if attempt < max_retries:
                        time.sleep(compute_backoff(attempt))
                        continue
                    raise FeishuServerError(f"飞书服务错误 {code}: {msg}")
                raise FeishuError(f"飞书业务码 {code}: {msg} | {body}")
            return body.get("data", {})

        if last_err:
            raise last_err
        raise FeishuError("飞书请求失败：未知原因")

    # ─── 记录操作（CRUD）────────────────────────────────

    def list_records(  # noqa: PLR0913
        self,
        table_id: str,
        filter_expr: str | None = None,
        sort: str | None = None,
        field_names: list[str] | None = None,
        page_size: int = 100,
    ) -> list[dict]:
        """列出记录（自动分页）

        飞书 API：
        - GET /bitable/v1/apps/{app_token}/tables/{table_id}/records 查记录列表
          （filter/sort/field_names/page_token 走 query params）
        - POST .../records 是创建记录

        filter 语法：公式字符串，例 `CurrentValue.[单位名称]="俊发城"`
        sort 语法：JSON 字符串，例 `[{field_name, desc}]`
        """
        url = f"{_BASE}/bitable/v1/apps/{self._cfg.app_token}/tables/{table_id}/records"
        results: list[dict] = []
        page_token: str | None = None
        page_size = min(page_size, 500)
        while True:
            params: dict[str, Any] = {"page_size": page_size}
            if page_token:
                params["page_token"] = page_token
            if field_names:
                params["field_names"] = ",".join(field_names)
            if filter_expr:
                params["filter"] = filter_expr
            if sort:
                params["sort"] = sort
            data = self._request("GET", url, params=params)
            items = data.get("items", [])
            results.extend(items)
            if not data.get("has_more"):
                break
            page_token = data.get("page_token")
            if not page_token:
                break
        return results

    def get_record(self, table_id: str, record_id: str) -> dict:
        """获取单条记录"""
        url = (
            f"{_BASE}/bitable/v1/apps/{self._cfg.app_token}"
            f"/tables/{table_id}/records/{record_id}"
        )
        data = self._request("GET", url, params={"with_shared_url": "false"})
        return data.get("record", {})

    def create_record(self, table_id: str, fields: dict) -> str:
        """创建单条记录"""
        with self._write_lock:
            url = (
                f"{_BASE}/bitable/v1/apps/{self._cfg.app_token}"
                f"/tables/{table_id}/records"
            )
            data = self._request("POST", url, json_body={"fields": fields})
            rec = data.get("record", {})
            rec_id = rec.get("record_id", "")
            if not rec_id:
                raise FeishuError(f"飞书创建记录未返回 record_id: {data}")
            log.debug("飞书创建记录 %s 成功: %s", table_id, rec_id)
            return rec_id

    def update_record(self, table_id: str, record_id: str, fields: dict) -> None:
        """更新记录（部分更新）"""
        with self._write_lock:
            url = (
                f"{_BASE}/bitable/v1/apps/{self._cfg.app_token}"
                f"/tables/{table_id}/records/{record_id}"
            )
            self._request("PUT", url, json_body={"fields": fields})
            log.debug("飞书更新记录 %s/%s 成功", table_id, record_id)

    def batch_create_records(self, table_id: str, records: list[dict]) -> list[str]:
        """批量创建（最多 1000 条/次）"""
        with self._write_lock:
            url = (
                f"{_BASE}/bitable/v1/apps/{self._cfg.app_token}"
                f"/tables/{table_id}/records/batch_create"
            )
            results: list[str] = []
            for i in range(0, len(records), 1000):
                chunk = records[i:i + 1000]
                data = self._request("POST", url, json_body={"records": chunk})
                for rec in data.get("records", []):
                    rid = rec.get("record_id", "")
                    if rid:
                        results.append(rid)
            return results

    def batch_update_records(self, table_id: str, records: list[dict]) -> None:
        """批量更新"""
        with self._write_lock:
            url = (
                f"{_BASE}/bitable/v1/apps/{self._cfg.app_token}"
                f"/tables/{table_id}/records/batch_update"
            )
            for i in range(0, len(records), 1000):
                chunk = records[i:i + 1000]
                self._request("POST", url, json_body={"records": chunk})

    # ─── 附件操作 ─────────────────────────────────────────

    def get_table_revision(self, table_id: str) -> int:
        """查表的 revision 字段（多维表版本号）

        WHY: 飞书表每次有变更（新增/删除/修改记录），revision 单调递增。
             监控这个字段可在数据变更时不重启进程地热重载。
        """
        url = (
            f"{_BASE}/bitable/v1/apps/{self._cfg.app_token}"
            f"/tables/{table_id}"
        )
        data = self._request("GET", url)
        return int(data["table"]["revision"])

    def upload_file(self, table_id: str, file_path: str) -> str:
        """上传文件到多维表附件字段"""
        from pathlib import Path
        p = Path(file_path)
        if not p.exists():
            raise FeishuClientError(f"附件文件不存在: {file_path}")
        if p.stat().st_size / (1024 * 1024) > 100:
            raise FeishuClientError(f"附件过大 (>100MB): {file_path}")
        with self._write_lock:
            url = f"{_BASE}/bitable/v1/apps/{self._cfg.app_token}/tables/{table_id}/attachments/upload"
            with p.open("rb") as f:
                data = self._request("POST", url, files={"file": (p.name, f, "application/octet-stream")})
            token = data.get("file_token", "")
            if not token:
                raise FeishuError(f"飞书上传附件未返回 file_token: {data}")
            log.debug("飞书上传附件成功: %s -> %s", p.name, token)
            return token
