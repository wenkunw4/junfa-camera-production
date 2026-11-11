"""飞书多维表格 API 客户端。

只依赖 Python 标准库，便于作为本地 MCP 插件直接运行（Codex / Claude Code 通用）。
"""

from __future__ import annotations

import json
import mimetypes
import os
import socket
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib import error, parse, request


# 应用标识的唯一来源；scripts/configure.py 与文档都从这里取值。
DEFAULT_APP_ID = "<REDACTED_SEE_GITHUB_SECRETS>"
DEFAULT_APP_NAME = "视频巡检测试"
DEFAULT_API_BASE = "https://open.feishu.cn/open-apis"
DEFAULT_CONFIG_PATH = Path.home() / ".config" / "feishu-video-inspection" / "config.json"

# drive/v1/medias/upload_all 的官方上限；更大的文件需要分片上传接口，本连接器不提供。
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
UPLOAD_PARENT_TYPES = ("bitable_file", "bitable_image")
USER_ID_TYPES = ("open_id", "union_id", "user_id")

# 飞书批量接口的单次上限。
BATCH_CHUNK_SIZE = 500
MAX_BATCH_RECORDS = 1000


class ConnectorError(RuntimeError):
    """连接器可安全返回给调用方的错误。"""


class ConfigurationError(ConnectorError):
    """运行配置不完整。"""


class FeishuAPIError(ConnectorError):
    """飞书接口返回错误。"""

    def __init__(self, message: str, *, code: int | None = None, status: int | None = None):
        super().__init__(message)
        self.code = code
        self.status = status


@dataclass(frozen=True)
class PagedResult:
    """分页读取结果；truncated 表示因 max_items 上限而截断。"""

    items: list[dict[str, Any]] = field(default_factory=list)
    truncated: bool = False


@dataclass(frozen=True)
class Settings:
    app_id: str
    app_secret: str
    default_app_token: str = ""
    default_table_id: str = ""
    timeout_seconds: float = 15.0
    default_user_id_type: str = "open_id"
    upload_root: str = ""

    @classmethod
    def from_env(cls) -> "Settings":
        file_values = _read_local_config()
        timeout_raw = os.environ.get(
            "FEISHU_API_TIMEOUT_SECONDS",
            str(file_values.get("timeout_seconds", 15)),
        )
        try:
            timeout = float(timeout_raw)
        except ValueError as exc:
            raise ConfigurationError("FEISHU_API_TIMEOUT_SECONDS 必须是数字。") from exc
        if not 1 <= timeout <= 120:
            raise ConfigurationError("FEISHU_API_TIMEOUT_SECONDS 必须在 1 到 120 秒之间。")

        user_id_type = os.environ.get(
            "FEISHU_USER_ID_TYPE", str(file_values.get("user_id_type", "open_id"))
        ).strip() or "open_id"
        if user_id_type not in USER_ID_TYPES:
            raise ConfigurationError(
                "FEISHU_USER_ID_TYPE 必须是 " + "、".join(USER_ID_TYPES) + " 之一。"
            )

        return cls(
            app_id=os.environ.get(
                "FEISHU_APP_ID", str(file_values.get("app_id", DEFAULT_APP_ID))
            ).strip(),
            app_secret=os.environ.get(
                "FEISHU_APP_SECRET", str(file_values.get("app_secret", ""))
            ).strip(),
            default_app_token=os.environ.get(
                "FEISHU_APP_TOKEN", str(file_values.get("app_token", ""))
            ).strip(),
            default_table_id=os.environ.get(
                "FEISHU_TABLE_ID", str(file_values.get("table_id", ""))
            ).strip(),
            timeout_seconds=timeout,
            default_user_id_type=user_id_type,
            upload_root=os.environ.get(
                "FEISHU_UPLOAD_ROOT", str(file_values.get("upload_root", ""))
            ).strip(),
        )

    def require_credentials(self) -> None:
        missing: list[str] = []
        if not self.app_id:
            missing.append("FEISHU_APP_ID")
        if not self.app_secret:
            missing.append("FEISHU_APP_SECRET")
        if missing:
            raise ConfigurationError(
                "缺少飞书凭据：" + ", ".join(missing) + "。请在启动客户端前设置环境变量。"
            )

    def resolve_app_token(self, override: str | None = None) -> str:
        value = (override or self.default_app_token).strip()
        if not value:
            raise ConfigurationError(
                "缺少 app_token；请传入 app_token 或设置 FEISHU_APP_TOKEN。"
            )
        return value

    def resolve_table_id(self, override: str | None = None) -> str:
        value = (override or self.default_table_id).strip()
        if not value:
            raise ConfigurationError(
                "缺少 table_id；请传入 table_id 或设置 FEISHU_TABLE_ID。"
            )
        return value

    def resolve_user_id_type(self, override: str | None = None) -> str:
        value = (override or self.default_user_id_type).strip()
        if value not in USER_ID_TYPES:
            raise ConfigurationError(
                "user_id_type 必须是 " + "、".join(USER_ID_TYPES) + " 之一。"
            )
        return value

    def resolve_upload_path(self, file_path: str) -> Path:
        """解析待上传文件；配置了 upload_root 时限制在该目录内。"""
        raw = _required_text(file_path, "file_path")
        path = Path(raw).expanduser()
        try:
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ConfigurationError(f"待上传文件不存在或不可访问：{raw}") from exc
        if not resolved.is_file():
            raise ConfigurationError(f"待上传路径不是普通文件：{resolved}")
        if self.upload_root:
            try:
                root = Path(self.upload_root).expanduser().resolve(strict=True)
            except (OSError, RuntimeError) as exc:
                raise ConfigurationError(
                    f"FEISHU_UPLOAD_ROOT 指向的目录不存在：{self.upload_root}"
                ) from exc
            if not resolved.is_relative_to(root):
                raise ConfigurationError(
                    f"待上传文件不在 FEISHU_UPLOAD_ROOT（{root}）范围内，已拒绝上传。"
                )
        return resolved


class FeishuClient:
    """带 token 缓存、分页、幂等写入和有限重试的飞书 API 客户端。"""

    def __init__(
        self,
        settings: Settings,
        *,
        api_base: str = DEFAULT_API_BASE,
        max_retries: int = 2,
    ) -> None:
        self.settings = settings
        self.api_base = api_base.rstrip("/")
        self.max_retries = max_retries
        self._tenant_token = ""
        self._token_expires_at = 0.0

    # ---------- 连接与元数据 ----------

    def public_status(self) -> dict[str, Any]:
        return {
            "app_name": DEFAULT_APP_NAME,
            "app_id": self.settings.app_id,
            "credentials_configured": bool(
                self.settings.app_id and self.settings.app_secret
            ),
            "default_app_token_configured": bool(self.settings.default_app_token),
            "default_table_id_configured": bool(self.settings.default_table_id),
            "upload_root": self.settings.upload_root,
        }

    def check_connection(
        self, app_token: str | None = None, *, force_refresh: bool = False
    ) -> dict[str, Any]:
        # 默认复用缓存的 token：飞书对 tenant_access_token 的签发有频控，
        # 每次探活都强刷会白白消耗额度。需要排查凭据时再显式 force_refresh。
        self._get_tenant_token(force_refresh=force_refresh)
        result = self.public_status()
        result["authentication_ok"] = True
        result["token_refreshed"] = force_refresh
        resolved = (app_token or self.settings.default_app_token).strip()
        if resolved:
            page = self.list_tables(app_token=resolved, max_tables=20)
            result["bitable_access_ok"] = True
            result["visible_table_count"] = len(page.items)
            result["tables_preview"] = page.items[:5]
        else:
            result["bitable_access_ok"] = None
            result["note"] = "鉴权成功；配置 app_token 后可继续验证多维表格权限。"
        return result

    def list_tables(
        self,
        *,
        app_token: str | None = None,
        page_size: int = 100,
        max_tables: int = 500,
    ) -> PagedResult:
        app = self.settings.resolve_app_token(app_token)
        page_size = _bounded_int(page_size, "page_size", 1, 100)
        max_tables = _bounded_int(max_tables, "max_tables", 1, 2000)
        path = f"/bitable/v1/apps/{_segment(app)}/tables"
        return self._collect_pages("GET", path, page_size=page_size, max_items=max_tables)

    def list_fields(
        self,
        *,
        app_token: str | None = None,
        table_id: str | None = None,
        page_size: int = 100,
        max_fields: int = 500,
    ) -> PagedResult:
        app = self.settings.resolve_app_token(app_token)
        table = self.settings.resolve_table_id(table_id)
        page_size = _bounded_int(page_size, "page_size", 1, 100)
        max_fields = _bounded_int(max_fields, "max_fields", 1, 2000)
        path = f"/bitable/v1/apps/{_segment(app)}/tables/{_segment(table)}/fields"
        return self._collect_pages("GET", path, page_size=page_size, max_items=max_fields)

    # ---------- 读取记录 ----------

    def search_records(
        self,
        *,
        app_token: str | None = None,
        table_id: str | None = None,
        field_names: list[str] | None = None,
        filter_info: dict[str, Any] | None = None,
        sort: list[dict[str, Any]] | None = None,
        automatic_fields: bool = True,
        user_id_type: str | None = None,
        page_size: int = 100,
        max_records: int = 500,
    ) -> PagedResult:
        app = self.settings.resolve_app_token(app_token)
        table = self.settings.resolve_table_id(table_id)
        page_size = _bounded_int(page_size, "page_size", 1, 500)
        max_records = _bounded_int(max_records, "max_records", 1, 5000)
        if field_names is not None and not all(
            isinstance(name, str) and name.strip() for name in field_names
        ):
            raise ConfigurationError("field_names 必须是非空字段名组成的数组。")
        if filter_info is not None and not isinstance(filter_info, dict):
            raise ConfigurationError("filter 必须是飞书查询记录接口的筛选对象。")
        if sort is not None and not isinstance(sort, list):
            raise ConfigurationError("sort 必须是排序对象数组。")

        path = (
            f"/bitable/v1/apps/{_segment(app)}/tables/{_segment(table)}/records/search"
        )
        body: dict[str, Any] = {"automatic_fields": bool(automatic_fields)}
        if field_names:
            body["field_names"] = field_names
        if filter_info:
            body["filter"] = filter_info
        if sort:
            body["sort"] = sort
        return self._collect_pages(
            "POST",
            path,
            page_size=page_size,
            max_items=max_records,
            body=body,
            query={"user_id_type": self.settings.resolve_user_id_type(user_id_type)},
        )

    def create_table(
        self,
        name: str,
        fields: list,
        *,
        app_token: str | None = None,
    ) -> dict[str, Any]:
        """新建数据表并一次性建好字段。返回 {table_id, field_count}。"""
        app = self.settings.resolve_app_token(app_token)
        name = _required_text(name, "name")
        if not isinstance(fields, list) or not fields:
            raise ConfigurationError("fields 必须是至少含一个字段定义的数组。")
        for item in fields:
            if not isinstance(item, dict) or not str(item.get("field_name", "")).strip():
                raise ConfigurationError("每个字段定义都需要非空 field_name。")
            if not isinstance(item.get("type"), int):
                raise ConfigurationError(
                    f"字段 {item.get('field_name')!r} 缺少整数 type（1=文本 2=数字 3=单选 4=多选 11=人员）。"
                )
        path = f"/bitable/v1/apps/{_segment(app)}/tables"
        data = self._request(
            "POST", path, body={"table": {"name": name, "fields": fields}}
        )
        return {"table_id": data.get("table_id", ""), "field_count": len(fields)}

    def get_record(
        self,
        record_id: str,
        *,
        app_token: str | None = None,
        table_id: str | None = None,
        user_id_type: str | None = None,
    ) -> dict[str, Any]:
        app, table = self._resolve_target(app_token, table_id)
        record_id = _required_text(record_id, "record_id")
        path = (
            f"/bitable/v1/apps/{_segment(app)}/tables/{_segment(table)}"
            f"/records/{_segment(record_id)}"
        )
        data = self._request(
            "GET",
            path,
            query={"user_id_type": self.settings.resolve_user_id_type(user_id_type)},
        )
        return data.get("record", {})

    # ---------- 写入记录 ----------

    def create_record(
        self,
        fields: dict[str, Any],
        *,
        app_token: str | None = None,
        table_id: str | None = None,
        user_id_type: str | None = None,
    ) -> dict[str, Any]:
        app, table = self._resolve_target(app_token, table_id)
        fields = _required_fields(fields)
        path = f"/bitable/v1/apps/{_segment(app)}/tables/{_segment(table)}/records"
        # client_token 让飞书对同一次逻辑写入去重：网络超时或 5xx 触发重试时，
        # 服务端已经落库的记录不会被重复创建。
        data = self._request(
            "POST",
            path,
            query={
                "client_token": str(uuid.uuid4()),
                "user_id_type": self.settings.resolve_user_id_type(user_id_type),
            },
            body={"fields": fields},
        )
        return data.get("record", {})

    def update_record(
        self,
        record_id: str,
        fields: dict[str, Any],
        *,
        app_token: str | None = None,
        table_id: str | None = None,
        user_id_type: str | None = None,
    ) -> dict[str, Any]:
        app, table = self._resolve_target(app_token, table_id)
        record_id = _required_text(record_id, "record_id")
        fields = _required_fields(fields)
        path = (
            f"/bitable/v1/apps/{_segment(app)}/tables/{_segment(table)}"
            f"/records/{_segment(record_id)}"
        )
        data = self._request(
            "PUT",
            path,
            query={"user_id_type": self.settings.resolve_user_id_type(user_id_type)},
            body={"fields": fields},
        )
        return data.get("record", {})

    def batch_create_records(
        self,
        records: list[dict[str, Any]],
        *,
        app_token: str | None = None,
        table_id: str | None = None,
        user_id_type: str | None = None,
    ) -> list[dict[str, Any]]:
        app, table = self._resolve_target(app_token, table_id)
        payloads = [
            {"fields": _required_fields(_record_entry(item, index).get("fields"))}
            for index, item in enumerate(_batch_list(records))
        ]
        path = (
            f"/bitable/v1/apps/{_segment(app)}/tables/{_segment(table)}"
            "/records/batch_create"
        )
        resolved_user_id_type = self.settings.resolve_user_id_type(user_id_type)
        created: list[dict[str, Any]] = []
        for chunk in _chunks(payloads, BATCH_CHUNK_SIZE):
            data = self._request(
                "POST",
                path,
                query={
                    "client_token": str(uuid.uuid4()),
                    "user_id_type": resolved_user_id_type,
                },
                body={"records": chunk},
            )
            created.extend(_dict_items(data.get("records")))
        return created

    def batch_update_records(
        self,
        records: list[dict[str, Any]],
        *,
        app_token: str | None = None,
        table_id: str | None = None,
        user_id_type: str | None = None,
    ) -> list[dict[str, Any]]:
        app, table = self._resolve_target(app_token, table_id)
        payloads = []
        for index, item in enumerate(_batch_list(records)):
            entry = _record_entry(item, index)
            payloads.append(
                {
                    "record_id": _required_text(
                        entry.get("record_id"), f"records[{index}].record_id"
                    ),
                    "fields": _required_fields(entry.get("fields")),
                }
            )
        path = (
            f"/bitable/v1/apps/{_segment(app)}/tables/{_segment(table)}"
            "/records/batch_update"
        )
        resolved_user_id_type = self.settings.resolve_user_id_type(user_id_type)
        updated: list[dict[str, Any]] = []
        for chunk in _chunks(payloads, BATCH_CHUNK_SIZE):
            data = self._request(
                "POST",
                path,
                query={"user_id_type": resolved_user_id_type},
                body={"records": chunk},
            )
            updated.extend(_dict_items(data.get("records")))
        return updated

    # ---------- 附件 ----------

    def upload_attachment(
        self,
        file_path: str,
        *,
        app_token: str | None = None,
        parent_type: str = "bitable_file",
        file_name: str | None = None,
    ) -> dict[str, Any]:
        """把本地文件上传为多维表格素材，返回可写入附件字段的 file_token。"""
        app = self.settings.resolve_app_token(app_token)
        if parent_type not in UPLOAD_PARENT_TYPES:
            raise ConfigurationError(
                "parent_type 必须是 " + "、".join(UPLOAD_PARENT_TYPES) + " 之一。"
            )
        resolved = self.settings.resolve_upload_path(file_path)
        size = resolved.stat().st_size
        if size == 0:
            raise ConfigurationError(f"待上传文件为空：{resolved}")
        if size > MAX_UPLOAD_BYTES:
            raise ConfigurationError(
                f"文件 {resolved.name} 为 {size} 字节，超过 upload_all 接口 "
                f"{MAX_UPLOAD_BYTES} 字节上限；本连接器不支持分片上传。"
            )
        name = (file_name or resolved.name).strip() or resolved.name
        if len(name) > 250:
            raise ConfigurationError("file_name 不能超过 250 个字符。")

        content = resolved.read_bytes()
        body, content_type = _encode_multipart(
            {
                "file_name": name,
                "parent_type": parent_type,
                "parent_node": app,
                "size": str(size),
            },
            file_field="file",
            filename=name,
            content=content,
        )
        data = self._raw_request(
            "POST",
            "/drive/v1/medias/upload_all",
            raw_body=body,
            content_type=content_type,
            authenticated=True,
        )
        token = data.get("file_token")
        if not isinstance(token, str) or not token:
            raise FeishuAPIError("飞书上传成功响应中没有 file_token。")
        return {
            "file_token": token,
            "file_name": name,
            "size": size,
            "parent_type": parent_type,
            # 直接可用作附件字段的值，避免调用方再猜结构。
            "field_value": [{"file_token": token}],
        }

    # ---------- 内部 ----------

    def _resolve_target(
        self, app_token: str | None, table_id: str | None
    ) -> tuple[str, str]:
        return (
            self.settings.resolve_app_token(app_token),
            self.settings.resolve_table_id(table_id),
        )

    def _collect_pages(
        self,
        method: str,
        path: str,
        *,
        page_size: int,
        max_items: int,
        body: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
    ) -> PagedResult:
        items: list[dict[str, Any]] = []
        page_token = ""
        truncated = False
        while len(items) < max_items:
            remaining = max_items - len(items)
            page_query: dict[str, Any] = dict(query or {})
            page_query["page_size"] = min(page_size, remaining)
            if page_token:
                page_query["page_token"] = page_token
            data = self._request(method, path, query=page_query, body=body)
            page_items = data.get("items", [])
            if not isinstance(page_items, list):
                raise FeishuAPIError("飞书分页响应中的 items 不是数组。")
            items.extend(_dict_items(page_items))
            if not data.get("has_more"):
                break
            page_token = str(data.get("page_token", ""))
            if not page_token:
                break
            if len(items) >= max_items:
                truncated = True
        return PagedResult(items=items[:max_items], truncated=truncated)

    def _get_tenant_token(self, *, force_refresh: bool = False) -> str:
        self.settings.require_credentials()
        now = time.time()
        if (
            not force_refresh
            and self._tenant_token
            and self._token_expires_at - now > 300
        ):
            return self._tenant_token

        data = self._raw_request(
            "POST",
            "/auth/v3/tenant_access_token/internal",
            body={
                "app_id": self.settings.app_id,
                "app_secret": self.settings.app_secret,
            },
            authenticated=False,
        )
        token = data.get("tenant_access_token")
        if not isinstance(token, str) or not token:
            raise FeishuAPIError("飞书鉴权成功响应中没有 tenant_access_token。")
        expires_in = data.get("expire", 7200)
        try:
            expires_seconds = int(expires_in)
        except (TypeError, ValueError):
            expires_seconds = 7200
        self._tenant_token = token
        self._token_expires_at = now + max(expires_seconds, 60)
        return token

    def _invalidate_token(self) -> None:
        self._tenant_token = ""
        self._token_expires_at = 0.0

    def _request(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._raw_request(method, path, query=query, body=body, authenticated=True)

    def _raw_request(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        raw_body: bytes | None = None,
        content_type: str | None = None,
        authenticated: bool,
    ) -> dict[str, Any]:
        url = self.api_base + path
        if query:
            url += "?" + parse.urlencode(query)
        if raw_body is not None:
            payload: bytes | None = raw_body
            header_content_type = content_type or "application/octet-stream"
        else:
            payload = (
                json.dumps(body, ensure_ascii=False).encode("utf-8")
                if body is not None
                else None
            )
            header_content_type = "application/json; charset=utf-8"

        attempt = 0
        token_refreshed = False
        while True:
            headers = {"Content-Type": header_content_type}
            if authenticated:
                headers["Authorization"] = f"Bearer {self._get_tenant_token()}"
            req = request.Request(url, data=payload, headers=headers, method=method)
            try:
                with request.urlopen(req, timeout=self.settings.timeout_seconds) as response:
                    raw = response.read()
                    status = response.status
            except error.HTTPError as exc:
                raw = exc.read()
                status = exc.code
                # token 过期只换一次票，且不占用重试预算——否则最后一次尝试撞上 401
                # 时会掉出循环，把鉴权问题误报成网络错误。
                if status == 401 and authenticated and not token_refreshed:
                    self._invalidate_token()
                    token_refreshed = True
                    continue
                if status == 429 and attempt < self.max_retries:
                    attempt += 1
                    time.sleep(_retry_after_seconds(exc.headers.get("Retry-After")))
                    continue
                if status >= 500 and attempt < self.max_retries:
                    time.sleep(_backoff_seconds(attempt))
                    attempt += 1
                    continue
                raise self._http_error(status, raw) from exc
            except (error.URLError, TimeoutError, socket.timeout) as exc:
                if attempt < self.max_retries:
                    time.sleep(_backoff_seconds(attempt))
                    attempt += 1
                    continue
                raise FeishuAPIError(
                    f"连接飞书失败：{_network_error_message(exc)}"
                ) from exc

            try:
                response_body = json.loads(raw.decode("utf-8")) if raw else {}
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise FeishuAPIError(
                    f"飞书返回了无法解析的响应（HTTP {status}）。", status=status
                ) from exc
            if not isinstance(response_body, dict):
                raise FeishuAPIError("飞书返回的 JSON 不是对象。", status=status)
            code = response_body.get("code", 0)
            if code != 0:
                msg = str(response_body.get("msg", "未知错误"))
                raise FeishuAPIError(
                    f"飞书 API 错误 {code}：{msg}",
                    code=code if isinstance(code, int) else None,
                    status=status,
                )
            data = response_body.get("data")
            if isinstance(data, dict):
                return data
            # 鉴权接口把 token 放在顶层。
            return response_body

    @staticmethod
    def _http_error(status: int, raw: bytes) -> FeishuAPIError:
        code: int | None = None
        message = ""
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
            if isinstance(body, dict):
                raw_code = body.get("code")
                code = raw_code if isinstance(raw_code, int) else None
                message = str(body.get("msg", ""))
        except (UnicodeDecodeError, json.JSONDecodeError):
            pass
        detail = f"：{message}" if message else ""
        return FeishuAPIError(f"飞书 HTTP {status}{detail}", code=code, status=status)


def _segment(value: str) -> str:
    return parse.quote(value, safe="")


def _chunks(items: list[Any], size: int) -> list[list[Any]]:
    return [items[index : index + size] for index in range(0, len(items), size)]


def _dict_items(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _batch_list(records: Any) -> list[Any]:
    if not isinstance(records, list) or not records:
        raise ConfigurationError("records 必须是至少包含一条记录的数组。")
    if len(records) > MAX_BATCH_RECORDS:
        raise ConfigurationError(
            f"records 单次最多 {MAX_BATCH_RECORDS} 条，收到 {len(records)} 条。"
        )
    return records


def _record_entry(item: Any, index: int) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise ConfigurationError(f"records[{index}] 必须是对象。")
    return item


def _bounded_int(value: Any, name: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool):
        raise ConfigurationError(f"{name} 必须是整数。")
    try:
        result = int(value)
    except (TypeError, ValueError) as exc:
        raise ConfigurationError(f"{name} 必须是整数。") from exc
    if not minimum <= result <= maximum:
        raise ConfigurationError(f"{name} 必须在 {minimum} 到 {maximum} 之间。")
    return result


def _required_text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigurationError(f"{name} 必须是非空字符串。")
    return value.strip()


def _required_fields(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or not value:
        raise ConfigurationError("fields 必须是包含至少一个字段的对象。")
    if not all(isinstance(key, str) and key.strip() for key in value):
        raise ConfigurationError("fields 的键必须是非空字段名。")
    return value


def _retry_after_seconds(header_value: str | None) -> float:
    try:
        return min(max(float(header_value or "1"), 0.1), 10.0)
    except ValueError:
        return 1.0


def _backoff_seconds(attempt: int) -> float:
    return min(0.5 * (2**attempt), 8.0)


def _network_error_message(exc: Exception | None) -> str:
    if exc is None:
        return "未知网络错误"
    reason = getattr(exc, "reason", exc)
    return str(reason)[:200]


def _encode_multipart(
    fields: dict[str, str],
    *,
    file_field: str,
    filename: str,
    content: bytes,
) -> tuple[bytes, str]:
    """构造 multipart/form-data 请求体；标量字段在前，文件在最后。"""
    boundary = uuid.uuid4().hex
    marker = f"--{boundary}".encode()
    parts: list[bytes] = []
    for key, value in fields.items():
        parts.append(marker)
        parts.append(
            f'Content-Disposition: form-data; name="{_quote_header(key)}"'.encode()
        )
        parts.append(b"")
        parts.append(str(value).encode("utf-8"))
    mime_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    parts.append(marker)
    parts.append(
        (
            f'Content-Disposition: form-data; name="{_quote_header(file_field)}"; '
            f'filename="{_quote_header(filename)}"'
        ).encode("utf-8")
    )
    parts.append(f"Content-Type: {mime_type}".encode())
    parts.append(b"")
    parts.append(content)
    parts.append(f"--{boundary}--".encode())
    parts.append(b"")
    return b"\r\n".join(parts), f"multipart/form-data; boundary={boundary}"


def _quote_header(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\r", "").replace("\n", "")


def _read_local_config() -> dict[str, Any]:
    configured_path = os.environ.get("FEISHU_CONNECTOR_CONFIG", "").strip()
    path = Path(configured_path).expanduser() if configured_path else DEFAULT_CONFIG_PATH
    if not path.exists():
        return {}
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigurationError(f"无法读取连接器配置文件 {path}：{exc}") from exc
    if not isinstance(data, dict):
        raise ConfigurationError(f"连接器配置文件 {path} 的根节点必须是对象。")
    allowed = {
        "app_id",
        "app_secret",
        "app_token",
        "table_id",
        "timeout_seconds",
        "user_id_type",
        "upload_root",
    }
    return {key: value for key, value in data.items() if key in allowed}
