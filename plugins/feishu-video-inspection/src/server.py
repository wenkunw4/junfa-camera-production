#!/usr/bin/env python3
"""视频巡检测试 MCP stdio 服务。"""

from __future__ import annotations

import json
import os
import sys
from typing import Any, Callable

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from feishu_client import (  # noqa: E402
    MAX_BATCH_RECORDS,
    MAX_UPLOAD_BYTES,
    UPLOAD_PARENT_TYPES,
    USER_ID_TYPES,
    ConnectorError,
    FeishuClient,
    Settings,
)


SERVER_NAME = "feishu-video-inspection"
SERVER_VERSION = "0.2.0"
DEFAULT_PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")

TARGET_PROPERTIES = {
    "app_token": {
        "type": "string",
        "description": "飞书多维表格 app_token；省略时使用 FEISHU_APP_TOKEN。",
    },
    "table_id": {
        "type": "string",
        "description": "数据表 table_id；省略时使用 FEISHU_TABLE_ID。",
    },
}

USER_ID_TYPE_PROPERTY = {
    "type": "string",
    "enum": list(USER_ID_TYPES),
    "description": "人员字段返回的 ID 类型；省略时使用 FEISHU_USER_ID_TYPE（默认 open_id）。",
}


def _object_schema(
    properties: dict[str, Any] | None = None,
    required: list[str] | None = None,
) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties or {},
        "additionalProperties": False,
    }
    if required:
        schema["required"] = required
    return schema


RECORD_SCHEMA = {
    "type": "object",
    "properties": {
        "record_id": {"type": "string"},
        "fields": {"type": "object", "additionalProperties": True},
    },
    "additionalProperties": True,
}

FIELD_SCHEMA = {
    "type": "object",
    "properties": {
        "field_id": {"type": "string"},
        "field_name": {"type": "string"},
        "type": {"type": "integer"},
        "property": {"type": ["object", "null"], "additionalProperties": True},
    },
    "additionalProperties": True,
}

TABLE_SCHEMA = {
    "type": "object",
    "properties": {
        "table_id": {"type": "string"},
        "name": {"type": "string"},
        "revision": {"type": "integer"},
    },
    "additionalProperties": True,
}


def _collection_schema(key: str, item_schema: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "count": {"type": "integer"},
            "truncated": {
                "type": "boolean",
                "description": "为 true 表示还有更多数据未返回，请提高上限或收窄筛选。",
            },
            key: {"type": "array", "items": item_schema},
        },
        "required": ["count", "truncated", key],
        "additionalProperties": False,
    }


CONNECTION_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "app_name": {"type": "string"},
        "app_id": {"type": "string"},
        "credentials_configured": {"type": "boolean"},
        "default_app_token_configured": {"type": "boolean"},
        "default_table_id_configured": {"type": "boolean"},
        "upload_root": {"type": "string"},
        "authentication_ok": {"type": "boolean"},
        "token_refreshed": {"type": "boolean"},
        "bitable_access_ok": {"type": ["boolean", "null"]},
        "visible_table_count": {"type": "integer"},
        "tables_preview": {"type": "array", "items": TABLE_SCHEMA},
        "note": {"type": "string"},
    },
    "required": ["app_id", "authentication_ok", "bitable_access_ok"],
    "additionalProperties": False,
}

SINGLE_RECORD_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {"record": RECORD_SCHEMA},
    "required": ["record"],
    "additionalProperties": False,
}

WRITE_RECORD_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "written": {"type": "boolean"},
        "operation": {"type": "string", "enum": ["create", "update"]},
        "record": RECORD_SCHEMA,
    },
    "required": ["written", "operation", "record"],
    "additionalProperties": False,
}

BATCH_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "written": {"type": "boolean"},
        "operation": {"type": "string", "enum": ["batch_create", "batch_update"]},
        "count": {"type": "integer"},
        "records": {"type": "array", "items": RECORD_SCHEMA},
    },
    "required": ["written", "operation", "count", "records"],
    "additionalProperties": False,
}

UPLOAD_OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "file_token": {"type": "string"},
        "file_name": {"type": "string"},
        "size": {"type": "integer"},
        "parent_type": {"type": "string"},
        "field_value": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"file_token": {"type": "string"}},
                "required": ["file_token"],
                "additionalProperties": False,
            },
            "description": "可直接写入附件字段的值。",
        },
    },
    "required": ["file_token", "file_name", "size", "parent_type", "field_value"],
    "additionalProperties": False,
}


READ_ONLY_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": True,
}

CREATE_ANNOTATIONS = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": True,
}

UPDATE_ANNOTATIONS = {
    "readOnlyHint": False,
    "destructiveHint": True,
    "idempotentHint": True,
    "openWorldHint": True,
}


TOOLS: list[dict[str, Any]] = [
    {
        "name": "check_feishu_connection",
        "title": "检查飞书连接",
        "description": (
            "验证“视频巡检测试”应用的 tenant_access_token 鉴权；如提供 app_token，"
            "同时验证该应用是否能读取对应多维表格。不会返回任何密钥或 access token。"
            "默认复用缓存 token；排查凭据问题时才传 force_refresh。"
        ),
        "inputSchema": _object_schema(
            {
                "app_token": TARGET_PROPERTIES["app_token"],
                "force_refresh": {
                    "type": "boolean",
                    "default": False,
                    "description": "强制重新签发 tenant_access_token（会消耗飞书频控额度）。",
                },
            }
        ),
        "outputSchema": CONNECTION_OUTPUT_SCHEMA,
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "list_inspection_tables",
        "title": "列出巡检数据表",
        "description": "列出指定飞书多维表格中的数据表，用于发现 table_id。",
        "inputSchema": _object_schema(
            {
                "app_token": TARGET_PROPERTIES["app_token"],
                "page_size": {"type": "integer", "minimum": 1, "maximum": 100, "default": 100},
                "max_tables": {"type": "integer", "minimum": 1, "maximum": 2000, "default": 500},
            }
        ),
        "outputSchema": _collection_schema("tables", TABLE_SCHEMA),
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "list_inspection_fields",
        "title": "列出巡检字段",
        "description": (
            "列出巡检结果表的字段名、字段 ID、类型和选项。首次读写陌生表格前先调用本工具，"
            "不要猜测字段名称或单选值。"
        ),
        "inputSchema": _object_schema(
            {
                **TARGET_PROPERTIES,
                "page_size": {"type": "integer", "minimum": 1, "maximum": 100, "default": 100},
                "max_fields": {"type": "integer", "minimum": 1, "maximum": 2000, "default": 500},
            }
        ),
        "outputSchema": _collection_schema("fields", FIELD_SCHEMA),
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "search_inspection_records",
        "title": "查询巡检记录",
        "description": (
            "使用飞书“查询记录”接口读取视频巡检结果，支持结构化 filter、sort、字段裁剪和自动分页。"
            "filter 示例：{\"conjunction\":\"and\",\"conditions\":[{\"field_name\":"
            "\"AI判定结果\",\"operator\":\"is\",\"value\":[\"违规\"]}]}。"
            "结果中 truncated 为 true 表示还有更多记录未返回。"
        ),
        "inputSchema": _object_schema(
            {
                **TARGET_PROPERTIES,
                "field_names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": 200,
                    "description": "仅返回这些字段；省略则返回全部可见字段。",
                },
                "filter": {
                    "type": "object",
                    "additionalProperties": True,
                    "description": "飞书查询记录 API 的 filter 对象。",
                },
                "sort": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "field_name": {"type": "string"},
                            "desc": {"type": "boolean"},
                        },
                        "required": ["field_name"],
                        "additionalProperties": False,
                    },
                    "maxItems": 100,
                },
                "automatic_fields": {"type": "boolean", "default": True},
                "user_id_type": USER_ID_TYPE_PROPERTY,
                "page_size": {"type": "integer", "minimum": 1, "maximum": 500, "default": 100},
                "max_records": {"type": "integer", "minimum": 1, "maximum": 5000, "default": 500},
            }
        ),
        "outputSchema": _collection_schema("records", RECORD_SCHEMA),
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "get_inspection_record",
        "title": "获取巡检记录",
        "description": "按 record_id 获取一条完整的视频巡检结果记录。更新前应先读取当前记录。",
        "inputSchema": _object_schema(
            {
                **TARGET_PROPERTIES,
                "record_id": {"type": "string", "minLength": 1},
                "user_id_type": USER_ID_TYPE_PROPERTY,
            },
            ["record_id"],
        ),
        "outputSchema": SINGLE_RECORD_OUTPUT_SCHEMA,
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "upload_inspection_attachment",
        "title": "上传巡检附件",
        "description": (
            "把本地截图或文件上传为多维表格素材，返回 file_token 和可直接写入附件字段的 field_value。"
            f"上限 {MAX_UPLOAD_BYTES} 字节。先上传再把 field_value 放进 create/update 的 fields。"
        ),
        "inputSchema": _object_schema(
            {
                "app_token": TARGET_PROPERTIES["app_token"],
                "file_path": {
                    "type": "string",
                    "minLength": 1,
                    "description": "本地文件绝对路径；配置 FEISHU_UPLOAD_ROOT 后仅允许该目录内的文件。",
                },
                "parent_type": {
                    "type": "string",
                    "enum": list(UPLOAD_PARENT_TYPES),
                    "default": "bitable_file",
                    "description": "附件字段用 bitable_file，图片字段用 bitable_image。",
                },
                "file_name": {
                    "type": "string",
                    "maxLength": 250,
                    "description": "上传后显示的文件名；省略则用原文件名。",
                },
            },
            ["file_path"],
        ),
        "outputSchema": UPLOAD_OUTPUT_SCHEMA,
        "annotations": CREATE_ANNOTATIONS,
    },
    {
        "name": "create_inspection_table",
        "title": "新建数据表",
        "description": (
            "在指定多维表格中新建一张数据表并一次性建好字段。"
            "字段 type：1=文本 2=数字 3=单选 4=多选 5=日期 11=人员 17=附件。"
            "单选/多选可在 property.options 里给出初始选项。"
        ),
        "inputSchema": _object_schema(
            {
                "app_token": TARGET_PROPERTIES["app_token"],
                "name": {"type": "string", "minLength": 1, "description": "数据表名称。"},
                "fields": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 200,
                    "items": {
                        "type": "object",
                        "properties": {
                            "field_name": {"type": "string", "minLength": 1},
                            "type": {"type": "integer"},
                            "property": {"type": "object", "additionalProperties": True},
                        },
                        "required": ["field_name", "type"],
                        "additionalProperties": True,
                    },
                },
            },
            ["name", "fields"],
        ),
        "outputSchema": _object_schema(
            {"table_id": {"type": "string"}, "field_count": {"type": "integer"}},
            ["table_id", "field_count"],
        ),
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": True,
        },
    },
    {
        "name": "create_inspection_record",
        "title": "新增巡检记录",
        "description": (
            "在视频巡检结果表新增一条记录。fields 的键必须使用 list_inspection_fields 返回的字段名，"
            "值必须符合字段类型。附件字段先用 upload_inspection_attachment 拿 field_value。"
            "写入带 client_token，重试不会产生重复记录。"
        ),
        "inputSchema": _object_schema(
            {
                **TARGET_PROPERTIES,
                "fields": {"type": "object", "minProperties": 1, "additionalProperties": True},
                "user_id_type": USER_ID_TYPE_PROPERTY,
            },
            ["fields"],
        ),
        "outputSchema": WRITE_RECORD_OUTPUT_SCHEMA,
        "annotations": CREATE_ANNOTATIONS,
    },
    {
        "name": "update_inspection_record",
        "title": "更新巡检记录",
        "description": (
            "按 record_id 部分更新视频巡检结果，仅修改 fields 中给出的字段。调用前先读取记录并确认目标。"
        ),
        "inputSchema": _object_schema(
            {
                **TARGET_PROPERTIES,
                "record_id": {"type": "string", "minLength": 1},
                "fields": {"type": "object", "minProperties": 1, "additionalProperties": True},
                "user_id_type": USER_ID_TYPE_PROPERTY,
            },
            ["record_id", "fields"],
        ),
        "outputSchema": WRITE_RECORD_OUTPUT_SCHEMA,
        "annotations": UPDATE_ANNOTATIONS,
    },
    {
        "name": "batch_create_inspection_records",
        "title": "批量新增巡检记录",
        "description": (
            f"一次写入多条巡检结果，单次最多 {MAX_BATCH_RECORDS} 条，内部按 500 条分批。"
            "仅在确实需要批量回填时使用；单条写入请用 create_inspection_record。"
        ),
        "inputSchema": _object_schema(
            {
                **TARGET_PROPERTIES,
                "records": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": MAX_BATCH_RECORDS,
                    "items": {
                        "type": "object",
                        "properties": {
                            "fields": {
                                "type": "object",
                                "minProperties": 1,
                                "additionalProperties": True,
                            }
                        },
                        "required": ["fields"],
                        "additionalProperties": False,
                    },
                },
                "user_id_type": USER_ID_TYPE_PROPERTY,
            },
            ["records"],
        ),
        "outputSchema": BATCH_OUTPUT_SCHEMA,
        "annotations": CREATE_ANNOTATIONS,
    },
    {
        "name": "batch_update_inspection_records",
        "title": "批量更新巡检记录",
        "description": (
            f"按 record_id 批量部分更新，单次最多 {MAX_BATCH_RECORDS} 条。"
            "每条都必须带明确的 record_id；调用前先查询确认这些记录确实是目标。"
        ),
        "inputSchema": _object_schema(
            {
                **TARGET_PROPERTIES,
                "records": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": MAX_BATCH_RECORDS,
                    "items": {
                        "type": "object",
                        "properties": {
                            "record_id": {"type": "string", "minLength": 1},
                            "fields": {
                                "type": "object",
                                "minProperties": 1,
                                "additionalProperties": True,
                            },
                        },
                        "required": ["record_id", "fields"],
                        "additionalProperties": False,
                    },
                },
                "user_id_type": USER_ID_TYPE_PROPERTY,
            },
            ["records"],
        ),
        "outputSchema": BATCH_OUTPUT_SCHEMA,
        "annotations": UPDATE_ANNOTATIONS,
    },
]


class MCPServer:
    def __init__(self, client: FeishuClient) -> None:
        self.client = client
        self._handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
            "check_feishu_connection": self._check_connection,
            "list_inspection_tables": self._list_tables,
            "list_inspection_fields": self._list_fields,
            "search_inspection_records": self._search_records,
            "get_inspection_record": self._get_record,
            "upload_inspection_attachment": self._upload_attachment,
            "create_inspection_table": self._create_table,
            "create_inspection_record": self._create_record,
            "update_inspection_record": self._update_record,
            "batch_create_inspection_records": self._batch_create_records,
            "batch_update_inspection_records": self._batch_update_records,
        }

    def handle(self, message: dict[str, Any]) -> dict[str, Any] | None:
        method = message.get("method")
        request_id = message.get("id")
        if request_id is None:
            return None
        try:
            if method == "initialize":
                return _success(request_id, self._initialize(message.get("params") or {}))
            if method == "ping":
                return _success(request_id, {})
            if method == "tools/list":
                return _success(request_id, {"tools": TOOLS})
            if method == "tools/call":
                return _success(request_id, self._call_tool(message.get("params") or {}))
            return _failure(request_id, -32601, f"不支持的方法：{method}")
        except Exception as exc:  # 保证协议层始终返回 JSON-RPC 错误
            print(f"MCP request error: {type(exc).__name__}: {exc}", file=sys.stderr)
            return _failure(request_id, -32603, "连接器内部错误。")

    def _initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        # 只回自己真正支持的版本，让客户端决定是否继续，而不是原样回显。
        requested = params.get("protocolVersion")
        version = (
            requested
            if requested in SUPPORTED_PROTOCOL_VERSIONS
            else DEFAULT_PROTOCOL_VERSION
        )
        return {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": (
                "维护视频巡检结果。首次操作陌生表格时先列出字段；更新前先读取目标记录。"
                "附件先用 upload_inspection_attachment 上传再写入字段。"
                "不得猜测字段名、选项或 record_id。"
            ),
        }

    def _call_tool(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            return _tool_error("工具参数必须是对象。")
        handler = self._handlers.get(str(name))
        if handler is None:
            return _tool_error(f"未知工具：{name}")
        try:
            result = handler(arguments)
            return {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(result, ensure_ascii=False, indent=2),
                    }
                ],
                "structuredContent": result,
                "isError": False,
            }
        except ConnectorError as exc:
            return _tool_error(str(exc))
        except (TypeError, ValueError, KeyError) as exc:
            return _tool_error(f"参数错误：{exc}")
        except Exception as exc:
            print(f"Tool error: {type(exc).__name__}: {exc}", file=sys.stderr)
            return _tool_error("调用飞书时发生未预期错误；请查看连接器日志。")

    def _check_connection(self, args: dict[str, Any]) -> dict[str, Any]:
        return self.client.check_connection(
            args.get("app_token"), force_refresh=bool(args.get("force_refresh", False))
        )

    def _list_tables(self, args: dict[str, Any]) -> dict[str, Any]:
        page = self.client.list_tables(
            app_token=args.get("app_token"),
            page_size=args.get("page_size", 100),
            max_tables=args.get("max_tables", 500),
        )
        return _paged(page, "tables")

    def _list_fields(self, args: dict[str, Any]) -> dict[str, Any]:
        page = self.client.list_fields(
            app_token=args.get("app_token"),
            table_id=args.get("table_id"),
            page_size=args.get("page_size", 100),
            max_fields=args.get("max_fields", 500),
        )
        return _paged(page, "fields")

    def _search_records(self, args: dict[str, Any]) -> dict[str, Any]:
        page = self.client.search_records(
            app_token=args.get("app_token"),
            table_id=args.get("table_id"),
            field_names=args.get("field_names"),
            filter_info=args.get("filter"),
            sort=args.get("sort"),
            automatic_fields=args.get("automatic_fields", True),
            user_id_type=args.get("user_id_type"),
            page_size=args.get("page_size", 100),
            max_records=args.get("max_records", 500),
        )
        return _paged(page, "records")

    def _get_record(self, args: dict[str, Any]) -> dict[str, Any]:
        record = self.client.get_record(
            args["record_id"],
            app_token=args.get("app_token"),
            table_id=args.get("table_id"),
            user_id_type=args.get("user_id_type"),
        )
        return {"record": record}

    def _upload_attachment(self, args: dict[str, Any]) -> dict[str, Any]:
        return self.client.upload_attachment(
            args["file_path"],
            app_token=args.get("app_token"),
            parent_type=args.get("parent_type", "bitable_file"),
            file_name=args.get("file_name"),
        )

    def _create_table(self, args: dict[str, Any]) -> dict[str, Any]:
        return self.client.create_table(
            args["name"], args["fields"], app_token=args.get("app_token")
        )

    def _create_record(self, args: dict[str, Any]) -> dict[str, Any]:
        record = self.client.create_record(
            args["fields"],
            app_token=args.get("app_token"),
            table_id=args.get("table_id"),
            user_id_type=args.get("user_id_type"),
        )
        return {"written": True, "operation": "create", "record": record}

    def _update_record(self, args: dict[str, Any]) -> dict[str, Any]:
        record = self.client.update_record(
            args["record_id"],
            args["fields"],
            app_token=args.get("app_token"),
            table_id=args.get("table_id"),
            user_id_type=args.get("user_id_type"),
        )
        return {"written": True, "operation": "update", "record": record}

    def _batch_create_records(self, args: dict[str, Any]) -> dict[str, Any]:
        records = self.client.batch_create_records(
            args["records"],
            app_token=args.get("app_token"),
            table_id=args.get("table_id"),
            user_id_type=args.get("user_id_type"),
        )
        return {
            "written": True,
            "operation": "batch_create",
            "count": len(records),
            "records": records,
        }

    def _batch_update_records(self, args: dict[str, Any]) -> dict[str, Any]:
        records = self.client.batch_update_records(
            args["records"],
            app_token=args.get("app_token"),
            table_id=args.get("table_id"),
            user_id_type=args.get("user_id_type"),
        )
        return {
            "written": True,
            "operation": "batch_update",
            "count": len(records),
            "records": records,
        }


def _paged(page: Any, key: str) -> dict[str, Any]:
    return {"count": len(page.items), "truncated": page.truncated, key: page.items}


def _success(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _failure(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message},
    }


def _tool_error(message: str) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": f"飞书连接器错误：{message}"}],
        "structuredContent": {"error": message},
        "isError": True,
    }


def main() -> None:
    try:
        settings = Settings.from_env()
    except ConnectorError as exc:
        print(f"Invalid connector configuration: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    server = MCPServer(FeishuClient(settings))
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
            if not isinstance(message, dict):
                raise ValueError("JSON-RPC 消息必须是对象")
            response = server.handle(message)
        except (json.JSONDecodeError, ValueError) as exc:
            response = _failure(None, -32700, f"JSON 解析失败：{exc}")
        if response is not None:
            print(json.dumps(response, ensure_ascii=False, separators=(",", ":")), flush=True)


if __name__ == "__main__":
    main()
