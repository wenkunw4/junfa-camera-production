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
#: 飞书「Data not ready, please try again later」：表正被大量写入时读会碰上，等几秒再读就好。
#: 点位表被几十台机器不停回写状态，启动 / 升级自检时经常撞到（2026-10-09 观云海自检就因此失败）
_DATA_NOT_READY = 1254607


def _body_code(resp: requests.Response) -> int | None:
    try:
        return resp.json().get("code")
    except (ValueError, AttributeError):
        return None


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

    业务封装方法（get_active_points_for_site、list_open_records 等）见 feishu_business.py。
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
        data: dict | None = None,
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
            # 重试时上传的文件要从头再读，否则第二次发出去的是空文件
            for v in (files or {}).values():
                fo = v[1] if isinstance(v, tuple) and len(v) > 1 else v
                if hasattr(fo, "seek"):
                    fo.seek(0)
            try:
                if files or data:
                    # multipart 上传（files + data 同用）
                    resp = self._session.request(
                        method, url, headers=headers, files=files, data=data,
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
                if _body_code(resp) == _DATA_NOT_READY and attempt < max_retries:
                    delay = compute_backoff(attempt, base=2.0)
                    log.warning("飞书 Data not ready，%.1fs 后重试（第 %d/%d 次）: %s",
                                delay, attempt + 1, max_retries, url)
                    time.sleep(delay)
                    continue
                raise FeishuClientError(
                    f"飞书 {resp.status_code}: {resp.text[:300]}"
                )

            try:
                body = resp.json()
            except json.JSONDecodeError as e:
                raise FeishuError(f"飞书返回非 JSON: {resp.text[:200]}") from e

            code = body.get("code", -1)
            if code == _DATA_NOT_READY and attempt < max_retries:
                time.sleep(compute_backoff(attempt, base=2.0))
                continue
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
        with_automatic: bool = False,
    ) -> list[dict]:
        """列出记录（自动分页）

        飞书 API：
        - GET /bitable/v1/apps/{app_token}/tables/{table_id}/records 查记录列表
          （filter/sort/field_names/page_token/automatic_fields 走 query params）
        - POST .../records 是创建记录

        filter 语法：公式字符串，例 `CurrentValue.[单位名称]="俊发城"`
        sort 语法：JSON 字符串，例 `[{field_name, desc}]`

        with_automatic: 是否在响应中返回自动字段
          - created_time, last_modified_time, created_by, last_modified_by
          - 飞书默认不返回，v2.4.32 调用 get_table_revision 必须传 True
            才能拿到 last_modified_time 用于 record 变化检测
        """
        url = f"{_BASE}/bitable/v1/apps/{self._cfg.get_app_token(table_id)}/tables/{table_id}/records"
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
            if with_automatic:
                params["automatic_fields"] = "true"
            data = self._request("GET", url, params=params)
            # 筛选结果为空时飞书回的是 "items": null，不是空列表
            results.extend(data.get("items") or [])
            if not data.get("has_more"):
                break
            page_token = data.get("page_token")
            if not page_token:
                break
        return results

    def get_record(self, table_id: str, record_id: str) -> dict:
        """获取单条记录"""
        url = (
            f"{_BASE}/bitable/v1/apps/{self._cfg.get_app_token(table_id)}"
            f"/tables/{table_id}/records/{record_id}"
        )
        data = self._request("GET", url, params={"with_shared_url": "false"})
        return data.get("record", {})

    def create_record(self, table_id: str, fields: dict, client_token: str | None = None) -> str:
        """创建单条记录

        :param client_token: 幂等标识（uuid4）。超时、5xx 后重试时飞书其实可能已经建好了，
            带同一个 client_token 重发不会再建第二条 —— 报警事件化里多建一条就是多派一张单。
        """
        with self._write_lock:
            url = (
                f"{_BASE}/bitable/v1/apps/{self._cfg.get_app_token(table_id)}"
                f"/tables/{table_id}/records"
            )
            params = {"client_token": client_token} if client_token else None
            data = self._request("POST", url, json_body={"fields": fields}, params=params)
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
                f"{_BASE}/bitable/v1/apps/{self._cfg.get_app_token(table_id)}"
                f"/tables/{table_id}/records/{record_id}"
            )
            self._request("PUT", url, json_body={"fields": fields})
            log.debug("飞书更新记录 %s/%s 成功", table_id, record_id)

    def batch_create_records(self, table_id: str, records: list[dict]) -> list[str]:
        """批量创建（最多 1000 条/次）"""
        with self._write_lock:
            url = (
                f"{_BASE}/bitable/v1/apps/{self._cfg.get_app_token(table_id)}"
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
                f"{_BASE}/bitable/v1/apps/{self._cfg.get_app_token(table_id)}"
                f"/tables/{table_id}/records/batch_update"
            )
            for i in range(0, len(records), 1000):
                chunk = records[i:i + 1000]
                self._request("POST", url, json_body={"records": chunk})

    # ─── 附件操作 ─────────────────────────────────────────

    def list_fields(self, table_id: str) -> list[dict]:
        """列字段（v1 API 验证过：get_table_revision 用 fields 代替）

        WHY: 飞书 v1 API 没有“单表 GET”接口（/tables/{id} 返回 404），
             改用 fields 列表的 revision 变体指示表 schema 变化。
        """
        url = (
            f"{_BASE}/bitable/v1/apps/{self._cfg.get_app_token(table_id)}"
            f"/tables/{table_id}/fields"
        )
        data = self._request("GET", url)
        return data.get("items") or []

    def get_table_revision(self, table_id: str) -> int:
        """查表的 revision (schema + record 联合 fingerprint)

        WHY: 飞书 v1 官方不存在"GET single table"接口。
             用 字段数 + field_id hash + record count + max modified_time 联合 fingerprint：
             - 字段增删改 → fields hash 变 → revision 变
             - 记录增删改 → count 变 → revision 变
             - 记录字段值变化（如改"开始时间"）→ max_mtime 变 → revision 变
             这样能检测所有变化, 触发热重载。
        """
        # 1) schema fingerprint
        fields = self.list_fields(table_id)
        ids = sorted(f.get("field_id", "") for f in fields)
        schema_fp = f"{len(ids)}|{'-'.join(ids)}"
        # 2) record fingerprint (count + max modified_time)
        # 飞书 list API 默认不返回 last_modified_time, 必须传 with_automatic=True
        try:
            records = self.list_records(table_id, page_size=500, with_automatic=True)
            count = len(records)
            max_mtime = max(
                (int(r.get("last_modified_time", 0) or 0) for r in records),
                default=0,
            )
        except Exception:
            count = 0
            max_mtime = 0
        record_fp = f"{count}|{max_mtime}"
        return hash(f"{schema_fp}::{record_fp}")

    def upload_file(self, table_id: str, file_path: str, file_name: str | None = None) -> str:
        """上传文件到多维表附件字段

        WHY: 飞书官方“附件上传”接口是 `drive/v1/medias/upload_all`，
             不是 `bitable/v1/apps/.../tables/.../attachments/upload`（后者 404）。
             参敶：parent_type=bitable_file, parent_node=app_token。

        :param file_name: 附件在飞书里的文件名，默认用本地文件名。v2.9 照片文件名里带框坐标，
            比本地路径长得多，本地文件用短名、上传时再给长名（Windows 路径有 260 字符上限）。
        """
        from pathlib import Path
        p = Path(file_path)
        if not p.exists():
            raise FeishuClientError(f"附件文件不存在: {file_path}")
        size_mb = p.stat().st_size / (1024 * 1024)
        if size_mb > 100:
            raise FeishuClientError(f"附件过大 (>100MB): {file_path}")
        with self._write_lock:
            # 飞书官方 API：上传素材到多维表
            url = "https://open.feishu.cn/open-apis/drive/v1/medias/upload_all"
            name = file_name or p.name
            with p.open("rb") as f:
                data = self._request(
                    "POST", url,
                    files={"file": (name, f, "application/octet-stream")},
                    data={
                        "file_name": name,
                        "parent_type": "bitable_file",
                        "parent_node": self._cfg.get_app_token(table_id),
                        "size": str(p.stat().st_size),
                    },
                )
            token = data.get("file_token", "")
            if not token:
                raise FeishuError(f"飞书上传附件未返回 file_token: {data}")
            log.debug("飞书上传附件成功: %s -> %s", name, token)
            return token

    def download_media(self, file_token: str) -> bytes:
        """下载多维表附件原文件（v2.9 比对上次的照片用）

        附件是本应用自己上传的，tenant token 就有权限。成功时返回的是文件本身；
        返回 JSON 说明出错了（权限、token 失效），按失败处理。
        """
        url = f"{_BASE}/drive/v1/medias/{file_token}/download"
        last_err: Exception | None = None
        for attempt in range(self._cfg.max_retries + 1):
            try:
                resp = self._session.get(
                    url, headers={"Authorization": f"Bearer {self._get_token()}"},
                    timeout=max(self._cfg.http_timeout_sec, 30),
                )
            except requests.RequestException as e:
                last_err = FeishuServerError(f"下载附件网络错误: {e}")
            else:
                ctype = resp.headers.get("Content-Type", "")
                if resp.status_code == 200 and resp.content and not ctype.startswith("application/json"):
                    return resp.content
                if resp.status_code == 401:
                    with self._token_state.lock:
                        self._token_state.token = ""
                        self._token_state.expires_at = 0.0
                last_err = FeishuError(
                    f"下载附件失败 HTTP {resp.status_code}: {resp.text[:200]}"
                )
            if attempt < self._cfg.max_retries:
                time.sleep(compute_backoff(attempt))
        raise last_err or FeishuError("下载附件失败：未知原因")

