from __future__ import annotations

import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse


PLUGIN_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_ROOT / "src"))

from feishu_client import (  # noqa: E402
    ConfigurationError,
    FeishuAPIError,
    FeishuClient,
    Settings,
)
from server import TOOLS, MCPServer  # noqa: E402


class FakeFeishuHandler(BaseHTTPRequestHandler):
    auth_calls = 0
    requests: list[dict[str, object]] = []
    # 由测试注入的故障：连续返回 N 次该状态码后恢复正常。
    fail_status: int | None = None
    fail_times = 0

    def do_GET(self) -> None:  # noqa: N802
        self._handle()

    def do_POST(self) -> None:  # noqa: N802
        self._handle()

    def do_PUT(self) -> None:  # noqa: N802
        self._handle()

    def log_message(self, format: str, *args: object) -> None:
        return

    def _handle(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b""
        parsed = urlparse(self.path)
        path = parsed.path
        query = {key: value[0] for key, value in parse_qs(parsed.query).items()}
        content_type = self.headers.get("Content-Type", "")
        body: object = None
        if raw and content_type.startswith("application/json"):
            body = json.loads(raw.decode("utf-8"))

        type(self).requests.append(
            {
                "method": self.command,
                "path": path,
                "query": query,
                "body": body,
                "raw": raw,
                "content_type": content_type,
                "authorization": self.headers.get("Authorization"),
            }
        )

        if path == "/open-apis/auth/v3/tenant_access_token/internal":
            type(self).auth_calls += 1
            self._json(
                {
                    "code": 0,
                    "msg": "ok",
                    "tenant_access_token": f"test-tenant-token-{type(self).auth_calls}",
                    "expire": 7200,
                }
            )
            return

        cls = type(self)
        if cls.fail_status is not None and cls.fail_times > 0:
            cls.fail_times -= 1
            self._json(
                {"code": 99999, "msg": "injected failure"},
                status=cls.fail_status,
                headers={"Retry-After": "0.1"} if cls.fail_status == 429 else None,
            )
            return

        base = "/open-apis/bitable/v1/apps/app-test/tables"
        if path == base:
            self._json(
                {
                    "code": 0,
                    "data": {
                        "items": [{"table_id": "tbl-test", "name": "巡检结果"}],
                        "has_more": False,
                    },
                }
            )
            return
        if path == f"{base}/tbl-test/fields":
            self._json(
                {
                    "code": 0,
                    "data": {
                        "items": [
                            {"field_id": "fld-result", "field_name": "AI判定结果", "type": 3}
                        ],
                        "has_more": False,
                    },
                }
            )
            return
        if path == f"{base}/tbl-page/fields":
            # 永远还有下一页，用于验证上限截断。
            self._json(
                {
                    "code": 0,
                    "data": {
                        "items": [{"field_id": "fld-x", "field_name": "X", "type": 1}],
                        "has_more": True,
                        "page_token": "next",
                    },
                }
            )
            return
        if path == f"{base}/tbl-test/records/search":
            self._json(
                {
                    "code": 0,
                    "data": {
                        "items": [
                            {"record_id": "rec-1", "fields": {"AI判定结果": "违规"}}
                        ],
                        "has_more": False,
                    },
                }
            )
            return

        records = f"{base}/tbl-test/records"
        if path == records and self.command == "POST":
            self._json(
                {
                    "code": 0,
                    "data": {"record": {"record_id": "rec-new", "fields": body["fields"]}},
                }
            )
            return
        if path == f"{records}/batch_create" and self.command == "POST":
            self._json(
                {
                    "code": 0,
                    "data": {
                        "records": [
                            {"record_id": f"rec-b{index}", "fields": item["fields"]}
                            for index, item in enumerate(body["records"])
                        ]
                    },
                }
            )
            return
        if path == f"{records}/batch_update" and self.command == "POST":
            self._json(
                {
                    "code": 0,
                    "data": {
                        "records": [
                            {"record_id": item["record_id"], "fields": item["fields"]}
                            for item in body["records"]
                        ]
                    },
                }
            )
            return
        if path == f"{records}/rec-new" and self.command == "PUT":
            self._json(
                {
                    "code": 0,
                    "data": {"record": {"record_id": "rec-new", "fields": body["fields"]}},
                }
            )
            return
        if path == f"{records}/rec-new" and self.command == "GET":
            self._json(
                {
                    "code": 0,
                    "data": {
                        "record": {"record_id": "rec-new", "fields": {"AI判定结果": "违规"}}
                    },
                }
            )
            return
        if path == "/open-apis/drive/v1/medias/upload_all":
            self._json({"code": 0, "data": {"file_token": "tok-upload"}})
            return

        self._json({"code": 404, "msg": "not found"}, status=404)

    def _json(
        self,
        body: dict[str, object],
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        payload = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(payload)


class ServerBackedTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), FakeFeishuHandler)
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.api_base = f"http://127.0.0.1:{cls.httpd.server_port}/open-apis"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=2)

    def setUp(self) -> None:
        FakeFeishuHandler.auth_calls = 0
        FakeFeishuHandler.requests = []
        FakeFeishuHandler.fail_status = None
        FakeFeishuHandler.fail_times = 0
        self.client = self._make_client()

    def _make_client(self, *, max_retries: int = 0, **overrides: object) -> FeishuClient:
        base = {
            "app_id": "cli-test",
            "app_secret": "test-secret",
            "default_app_token": "app-test",
            "default_table_id": "tbl-test",
            "timeout_seconds": 2,
        }
        base.update(overrides)
        return FeishuClient(
            Settings(**base), api_base=self.api_base, max_retries=max_retries
        )

    def _requests_to(self, needle: str) -> list[dict[str, object]]:
        return [item for item in FakeFeishuHandler.requests if needle in item["path"]]


class FeishuClientTests(ServerBackedTestCase):
    def test_authentication_is_cached_and_never_returned(self) -> None:
        status = self.client.check_connection()
        fields = self.client.list_fields()
        self.assertTrue(status["authentication_ok"])
        self.assertFalse(status["token_refreshed"])
        self.assertNotIn("test-tenant-token", json.dumps(status))
        self.assertEqual(fields.items[0]["field_name"], "AI判定结果")
        # 探活不再强刷 token，整轮只签发一次。
        self.assertEqual(FakeFeishuHandler.auth_calls, 1)
        authenticated = [
            item for item in FakeFeishuHandler.requests if item["authorization"]
        ]
        self.assertTrue(authenticated)
        self.assertTrue(
            all(
                item["authorization"] == "Bearer test-tenant-token-1"
                for item in authenticated
            )
        )

    def test_check_connection_force_refresh_is_opt_in(self) -> None:
        self.client.check_connection()
        self.client.check_connection(force_refresh=True)
        self.assertEqual(FakeFeishuHandler.auth_calls, 2)

    def test_search_uses_current_structured_search_api(self) -> None:
        filter_info = {
            "conjunction": "and",
            "conditions": [
                {"field_name": "AI判定结果", "operator": "is", "value": ["违规"]}
            ],
        }
        page = self.client.search_records(filter_info=filter_info, max_records=10)
        self.assertEqual(page.items[0]["record_id"], "rec-1")
        self.assertFalse(page.truncated)
        search = self._requests_to("/records/search")[0]
        self.assertEqual(search["method"], "POST")
        self.assertEqual(search["body"]["filter"], filter_info)
        self.assertEqual(search["query"]["user_id_type"], "open_id")

    def test_user_id_type_override_reaches_the_api(self) -> None:
        self.client.search_records(user_id_type="union_id", max_records=1)
        self.client.get_record("rec-new", user_id_type="user_id")
        self.assertEqual(
            self._requests_to("/records/search")[0]["query"]["user_id_type"], "union_id"
        )
        self.assertEqual(
            self._requests_to("/records/rec-new")[0]["query"]["user_id_type"], "user_id"
        )

    def test_invalid_user_id_type_is_rejected(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "user_id_type"):
            self.client.get_record("rec-new", user_id_type="nope")

    def test_create_get_and_update_records(self) -> None:
        created = self.client.create_record({"AI判定结果": "违规"})
        loaded = self.client.get_record("rec-new")
        updated = self.client.update_record("rec-new", {"复核状态": "已复核"})
        self.assertEqual(created["record_id"], "rec-new")
        self.assertEqual(loaded["record_id"], "rec-new")
        self.assertEqual(updated["fields"]["复核状态"], "已复核")

    def test_create_sends_client_token_so_retries_cannot_duplicate(self) -> None:
        self.client.create_record({"AI判定结果": "违规"})
        self.client.create_record({"AI判定结果": "正常"})
        creates = [
            item
            for item in self._requests_to("/records")
            if item["method"] == "POST" and item["path"].endswith("/records")
        ]
        tokens = [item["query"].get("client_token") for item in creates]
        self.assertEqual(len(tokens), 2)
        self.assertTrue(all(tokens))
        # 每次逻辑写入用各自的 token，两次调用不会互相去重。
        self.assertEqual(len(set(tokens)), 2)

    def test_pagination_reports_truncation(self) -> None:
        page = self.client.list_fields(table_id="tbl-page", max_fields=3)
        self.assertEqual(len(page.items), 3)
        self.assertTrue(page.truncated)
        self.assertEqual(len(self._requests_to("tbl-page")), 3)

    def test_persistent_401_reports_auth_error_not_network_error(self) -> None:
        """回归：401 落在最后一次尝试时曾被误报成网络错误。"""
        FakeFeishuHandler.fail_status = 401
        FakeFeishuHandler.fail_times = 99
        with self.assertRaises(FeishuAPIError) as caught:
            self.client.list_tables()
        message = str(caught.exception)
        self.assertIn("401", message)
        self.assertNotIn("连接飞书失败", message)
        # 换过一次票，但没有无限重试。
        self.assertEqual(FakeFeishuHandler.auth_calls, 2)

    def test_single_401_is_recovered_by_refreshing_the_token(self) -> None:
        FakeFeishuHandler.fail_status = 401
        FakeFeishuHandler.fail_times = 1
        page = self.client.list_tables()
        self.assertEqual(page.items[0]["table_id"], "tbl-test")
        self.assertEqual(FakeFeishuHandler.auth_calls, 2)

    def test_429_is_retried_using_retry_after(self) -> None:
        client = self._make_client(max_retries=2)
        FakeFeishuHandler.fail_status = 429
        FakeFeishuHandler.fail_times = 1
        page = client.list_tables()
        self.assertEqual(page.items[0]["table_id"], "tbl-test")

    def test_5xx_exhausts_retries_then_surfaces_the_status(self) -> None:
        client = self._make_client(max_retries=1)
        FakeFeishuHandler.fail_status = 503
        FakeFeishuHandler.fail_times = 99
        with self.assertRaises(FeishuAPIError) as caught:
            client.list_tables()
        self.assertIn("503", str(caught.exception))

    def test_batch_writes_are_chunked(self) -> None:
        records = [{"fields": {"AI判定结果": "违规"}} for _ in range(600)]
        created = self.client.batch_create_records(records)
        self.assertEqual(len(created), 600)
        self.assertEqual(len(self._requests_to("/records/batch_create")), 2)

    def test_batch_update_requires_record_ids(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "record_id"):
            self.client.batch_update_records([{"fields": {"复核状态": "已复核"}}])

    def test_batch_rejects_oversized_payloads(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "最多"):
            self.client.batch_create_records(
                [{"fields": {"a": 1}} for _ in range(1001)]
            )

    def test_upload_attachment_posts_multipart_and_returns_field_value(self) -> None:
        with TemporaryDirectory() as directory:
            target = Path(directory) / "巡检截图.png"
            target.write_bytes(b"\x89PNG\r\n\x1a\nfake")
            result = self.client.upload_attachment(str(target))
        self.assertEqual(result["file_token"], "tok-upload")
        self.assertEqual(result["field_value"], [{"file_token": "tok-upload"}])
        self.assertEqual(result["size"], 12)
        upload = self._requests_to("/medias/upload_all")[0]
        self.assertTrue(upload["content_type"].startswith("multipart/form-data; boundary="))
        raw = upload["raw"]
        self.assertIn(b'name="parent_type"', raw)
        self.assertIn(b"bitable_file", raw)
        self.assertIn(b"app-test", raw)
        self.assertIn("巡检截图.png".encode(), raw)
        self.assertIn(b"\x89PNG", raw)

    def test_upload_root_blocks_files_outside_the_allowlist(self) -> None:
        with TemporaryDirectory() as allowed, TemporaryDirectory() as elsewhere:
            client = self._make_client(upload_root=allowed)
            outside = Path(elsewhere) / "secret.txt"
            outside.write_text("nope", encoding="utf-8")
            with self.assertRaisesRegex(ConfigurationError, "FEISHU_UPLOAD_ROOT"):
                client.upload_attachment(str(outside))
            inside = Path(allowed) / "ok.txt"
            inside.write_text("fine", encoding="utf-8")
            self.assertEqual(
                client.upload_attachment(str(inside))["file_token"], "tok-upload"
            )

    def test_upload_rejects_missing_and_oversized_files(self) -> None:
        with self.assertRaisesRegex(ConfigurationError, "不存在"):
            self.client.upload_attachment("/definitely/not/here.png")
        with TemporaryDirectory() as directory:
            empty = Path(directory) / "empty.bin"
            empty.write_bytes(b"")
            with self.assertRaisesRegex(ConfigurationError, "为空"):
                self.client.upload_attachment(str(empty))

    def test_invalid_parent_type_is_rejected(self) -> None:
        with TemporaryDirectory() as directory:
            target = Path(directory) / "a.png"
            target.write_bytes(b"x")
            with self.assertRaisesRegex(ConfigurationError, "parent_type"):
                self.client.upload_attachment(str(target), parent_type="drive_file")

    def test_bounded_int_arguments_are_validated(self) -> None:
        for kwargs in ({"page_size": 0}, {"page_size": 101}, {"max_tables": 0}):
            with self.assertRaises(ConfigurationError):
                self.client.list_tables(**kwargs)
        with self.assertRaisesRegex(ConfigurationError, "整数"):
            self.client.list_tables(page_size=True)

    def test_missing_default_target_has_actionable_error(self) -> None:
        client = FeishuClient(
            Settings("cli-test", "test-secret"), api_base=self.api_base
        )
        with self.assertRaisesRegex(ConfigurationError, "app_token"):
            client.list_tables()


class SettingsTests(unittest.TestCase):
    def test_env_overrides_secure_local_config(self) -> None:
        with TemporaryDirectory() as directory:
            config = Path(directory) / "config.json"
            config.write_text(
                json.dumps(
                    {
                        "app_id": "file-id",
                        "app_secret": "file-secret",
                        "app_token": "file-app",
                        "table_id": "file-table",
                        "user_id_type": "union_id",
                        "upload_root": "/tmp",
                    }
                ),
                encoding="utf-8",
            )
            environment = {
                "FEISHU_CONNECTOR_CONFIG": str(config),
                "FEISHU_APP_ID": "env-id",
                "FEISHU_APP_SECRET": "env-secret",
            }
            with patch.dict(os.environ, environment, clear=True):
                settings = Settings.from_env()
            self.assertEqual(settings.app_id, "env-id")
            self.assertEqual(settings.app_secret, "env-secret")
            self.assertEqual(settings.default_app_token, "file-app")
            self.assertEqual(settings.default_user_id_type, "union_id")
            self.assertEqual(settings.upload_root, "/tmp")

    def test_invalid_user_id_type_in_env_is_rejected(self) -> None:
        with patch.dict(os.environ, {"FEISHU_USER_ID_TYPE": "bogus"}, clear=True):
            with self.assertRaisesRegex(ConfigurationError, "FEISHU_USER_ID_TYPE"):
                Settings.from_env()

    def test_invalid_timeout_is_rejected(self) -> None:
        with patch.dict(os.environ, {"FEISHU_API_TIMEOUT_SECONDS": "999"}, clear=True):
            with self.assertRaisesRegex(ConfigurationError, "1 到 120"):
                Settings.from_env()


class ToolCatalogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = MCPServer(FeishuClient(Settings("cli-test", "")))

    def test_every_tool_has_a_handler_and_schemas(self) -> None:
        names = {tool["name"] for tool in TOOLS}
        self.assertEqual(len(names), len(TOOLS), "工具名必须唯一")
        self.assertEqual(names, set(self.server._handlers))
        for tool in TOOLS:
            with self.subTest(tool=tool["name"]):
                self.assertEqual(tool["inputSchema"]["type"], "object")
                self.assertIn("properties", tool["outputSchema"])
                self.assertIn("annotations", tool)
                self.assertTrue(tool["description"].strip())

    def test_create_table_rejects_bad_field_definitions(self) -> None:
        client = FeishuClient(Settings("cli-test", "s", default_app_token="app-test"))
        with self.assertRaisesRegex(ConfigurationError, "field_name"):
            client.create_table("t", [{"type": 1}])
        with self.assertRaisesRegex(ConfigurationError, "type"):
            client.create_table("t", [{"field_name": "a"}])
        with self.assertRaisesRegex(ConfigurationError, "fields"):
            client.create_table("t", [])

    def test_no_delete_tool_is_exposed(self) -> None:
        self.assertFalse([tool for tool in TOOLS if "delete" in tool["name"]])

    def test_write_tools_are_not_marked_read_only(self) -> None:
        writers = {
            "create_inspection_record",
            "update_inspection_record",
            "batch_create_inspection_records",
            "batch_update_inspection_records",
            "upload_inspection_attachment",
            "create_inspection_table",
        }
        for tool in TOOLS:
            expected = tool["name"] not in writers
            self.assertEqual(tool["annotations"]["readOnlyHint"], expected, tool["name"])


class MCPProtocolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = MCPServer(FeishuClient(Settings("cli-test", "")))

    def _handle(self, method: str, params: dict | None = None, request_id: int = 1):
        return self.server.handle(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}}
        )

    def test_initialize_echoes_only_supported_protocol_versions(self) -> None:
        supported = self._handle("initialize", {"protocolVersion": "2024-11-05"})
        unsupported = self._handle("initialize", {"protocolVersion": "1999-01-01"})
        self.assertEqual(supported["result"]["protocolVersion"], "2024-11-05")
        self.assertEqual(unsupported["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(
            supported["result"]["serverInfo"]["name"], "feishu-video-inspection"
        )

    def test_tool_catalog_is_served(self) -> None:
        listed = self._handle("tools/list")
        self.assertEqual(len(listed["result"]["tools"]), len(TOOLS))

    def test_notifications_get_no_response(self) -> None:
        self.assertIsNone(
            self.server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
        )

    def test_unknown_method_is_a_jsonrpc_error(self) -> None:
        response = self._handle("does/not/exist")
        self.assertEqual(response["error"]["code"], -32601)

    def test_unknown_tool_is_a_tool_error(self) -> None:
        response = self._handle("tools/call", {"name": "nope", "arguments": {}})
        self.assertTrue(response["result"]["isError"])

    def test_non_object_arguments_are_rejected(self) -> None:
        response = self._handle(
            "tools/call", {"name": "check_feishu_connection", "arguments": []}
        )
        self.assertTrue(response["result"]["isError"])

    def test_missing_secret_is_a_tool_error_not_a_protocol_crash(self) -> None:
        response = self._handle(
            "tools/call", {"name": "check_feishu_connection", "arguments": {}}
        )
        result = response["result"]
        self.assertTrue(result["isError"])
        self.assertIn("FEISHU_APP_SECRET", result["content"][0]["text"])

    def test_every_tool_fails_safely_without_credentials(self) -> None:
        """任何工具在缺凭据时都必须返回 isError，而不是抛出协议级异常。"""
        samples = {
            "get_inspection_record": {"record_id": "rec-1"},
            "create_inspection_record": {"fields": {"a": 1}},
            "update_inspection_record": {"record_id": "rec-1", "fields": {"a": 1}},
            "batch_create_inspection_records": {"records": [{"fields": {"a": 1}}]},
            "batch_update_inspection_records": {
                "records": [{"record_id": "r", "fields": {"a": 1}}]
            },
            "upload_inspection_attachment": {"file_path": "/no/such/file"},
        }
        for tool in TOOLS:
            with self.subTest(tool=tool["name"]):
                response = self._handle(
                    "tools/call",
                    {"name": tool["name"], "arguments": samples.get(tool["name"], {})},
                )
                self.assertTrue(response["result"]["isError"])
                self.assertIn("error", response["result"]["structuredContent"])


class MCPResultShapeTests(ServerBackedTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.server = MCPServer(self.client)

    def _call(self, name: str, arguments: dict) -> dict:
        response = self.server.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
        )
        result = response["result"]
        self.assertFalse(result["isError"], result["content"][0]["text"])
        return result["structuredContent"]

    def test_structured_content_matches_declared_output_schemas(self) -> None:
        schemas = {tool["name"]: tool["outputSchema"] for tool in TOOLS}
        cases = {
            "check_feishu_connection": {},
            "list_inspection_tables": {},
            "list_inspection_fields": {},
            "search_inspection_records": {"max_records": 5},
            "get_inspection_record": {"record_id": "rec-new"},
            "create_inspection_record": {"fields": {"AI判定结果": "违规"}},
            "update_inspection_record": {
                "record_id": "rec-new",
                "fields": {"复核状态": "已复核"},
            },
            "batch_create_inspection_records": {"records": [{"fields": {"a": 1}}]},
            "batch_update_inspection_records": {
                "records": [{"record_id": "rec-new", "fields": {"a": 1}}]
            },
        }
        for name, arguments in cases.items():
            with self.subTest(tool=name):
                payload = self._call(name, arguments)
                schema = schemas[name]
                for key in schema.get("required", []):
                    self.assertIn(key, payload)
                if schema.get("additionalProperties") is False:
                    self.assertLessEqual(
                        set(payload), set(schema["properties"]), f"{name} 返回了未声明的键"
                    )

    def test_upload_tool_result_matches_its_schema(self) -> None:
        schema = next(
            tool["outputSchema"]
            for tool in TOOLS
            if tool["name"] == "upload_inspection_attachment"
        )
        with TemporaryDirectory() as directory:
            target = Path(directory) / "shot.png"
            target.write_bytes(b"x" * 32)
            payload = self._call("upload_inspection_attachment", {"file_path": str(target)})
        for key in schema["required"]:
            self.assertIn(key, payload)
        self.assertLessEqual(set(payload), set(schema["properties"]))


if __name__ == "__main__":
    unittest.main()
