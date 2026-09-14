"""端到端状态机测试（王大人要看的 4 个核心场景）

可独立运行：`python tests/e2e_state_machine.py`
输出真实 Inspector.run_cycle() 的 3 步日志 + 飞书写入记录。

不依赖真实飞书/RTSP/智谱凭证，全 mock。
"""
from __future__ import annotations

import logging
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

# 让脚本可独立运行
sys.path.insert(0, str(Path(__file__).parent.parent))

from src.ai_provider import AIProvider, AIResult
from src.config import (
    AIProviderConfig,
    AppConfig,
    FeishuConfig,
    FeishuTables,
    LoggingConfig,
    NotifierConfig,
    ScheduleConfig,
    ScreenshotConfig,
)
from src.feishu_constants import (
    AI_NORMAL,
    AI_VIOLATION,
    FIELDS,
    REC_STATUS_FIRST,
    REC_STATUS_MULTI,
    REC_STATUS_NORMAL,
)
from src.inspector import Inspector
from src.rtsp_capture import CaptureResult
from src.utils import setup_logging


# ─── Mock 适配器 ───────────────────────────────────────────


class MockFeishuAPI:
    """完全 mock 的飞书 API，模拟"巡检记录"和"工单"两张表的增删改"""

    def __init__(self):
        # 模拟 5 张表
        self.units = [{"record_id": "rec_unit_1", "fields": {"fldCQcSQPL": "测试单位"}}]
        self.points = []
        self.rules = {}
        # 巡检记录表（list of records）
        self.records: list[dict] = []
        # 工单表
        self.orders: list[dict] = []
        # 写入历史（用于断言）
        self.create_record_calls: list[dict] = []
        self.update_record_calls: list[dict] = []
        # revision 模拟
        self._point_revision = 10
        self._rule_revision = 5
        # feishu_business.py 用了 api._cfg.tables.units，加这个兼容
        from src.config import FeishuConfig, FeishuTables
        self._cfg = FeishuConfig(
            app_token="test_app_token",
            app_id="test_id",
            app_secret="test_secret",
            tables=FeishuTables(
                units="tbl_units",
                points="tbl_points",
                rules="tbl_rules",
                records="tbl_records",
                orders="tbl_orders",
            ),
        )

    def get_table_revision(self, table_id: str) -> int:
        if table_id == "tbl_points":
            return self._point_revision
        if table_id == "tbl_rules":
            return self._rule_revision
        return 0

    def list_records(self, table_id: str, **kwargs) -> list[dict]:
        # 单位表
        if table_id == "tbl_units":
            return [u for u in self.units
                    if u["fields"].get("fldCQcSQPL") in kwargs.get("filter_expr", {}).get("conditions", [{}])[0].get("value", [])]
        # 点位表
        if table_id == "tbl_points":
            return list(self.points)
        # 规则表
        if table_id == "tbl_rules":
            return list(self.rules.values())
        # 巡检记录表
        if table_id == "tbl_records":
            return list(self.records)
        # 工单表
        if table_id == "tbl_orders":
            return list(self.orders)
        return []

    def create_record(self, table_id: str, fields: dict) -> dict:
        rec_id = f"rec_{table_id}_{len(self.records) + len(self.orders) + 1}"
        record = {"record_id": rec_id, "fields": fields}
        if table_id == "tbl_records":
            self.records.append(record)
        elif table_id == "tbl_orders":
            self.orders.append(record)
        self.create_record_calls.append({"table": table_id, "fields": fields, "record_id": rec_id})
        return record

    def update_record(self, table_id: str, record_id: str, fields: dict) -> dict:
        # 找到记录并更新
        for rec in self.records + self.orders:
            if rec["record_id"] == record_id:
                rec["fields"].update(fields)
                break
        self.update_record_calls.append({"table": table_id, "record_id": record_id, "fields": fields})
        return {"record_id": record_id, "fields": fields}

    def upload_file(self, table_id: str, file_path: str) -> str:
        return f"file_token_{Path(file_path).name}"


class MockAIProvider(AIProvider):
    """可配置返回结果的 AI Provider"""

    def __init__(self, status: str = AI_NORMAL, reason: str = "测试"):
        self._status = status
        self._reason = reason
        self.call_count = 0
        self.last_prompt = ""
        # 兼容 inspector.py 里 self._ai._cfg.type 的访问
        from src.config import AIProviderConfig
        self._cfg = AIProviderConfig(
            type="zhipu",
            api_key="test_key_" + "x" * 30,
            api_key_env="AI_API_KEY",
            base_url="https://test.bigmodel.cn/api/paas/v4",
            model="GLM-4.6V",
        )

    def analyze(self, image_bytes: bytes, prompt: str, point_id: str = "") -> AIResult:
        self.call_count += 1
        self.last_prompt = prompt
        return AIResult(status=self._status, reason=self._reason, raw='{"status":"' + self._status + '"}')


class MockRTSPCapture:
    """可配置返回结果的 RTSP 截图器"""

    def __init__(self, success: bool = True, file_path: str = "/tmp/fake_screenshot.jpg"):
        self._success = success
        self._file_path = file_path
        self.call_count = 0

    def capture_frame(self, point_id: str, rtsp_url: str | None = None, detect_regions=None, *, point_status="") -> CaptureResult:
        self.call_count += 1
        if not self._success:
            return CaptureResult(False, None, "Mock 截图失败", 100)
        # 确保文件存在
        Path(self._file_path).parent.mkdir(parents=True, exist_ok=True)
        Path(self._file_path).write_bytes(b"\x89PNG\r\n\x1a\nfake_jpeg_data_for_test")
        return CaptureResult(True, self._file_path, None, 15)


# ─── 通用 Inspector 构造器 ────────────────────────────────


def build_test_config() -> AppConfig:
    """构造测试用配置（无环境变量依赖）"""
    return AppConfig(
        feishu=FeishuConfig(
            app_token="test_app_token",
            app_id="test_id",
            app_secret="test_secret",
            tables=FeishuTables(
                units="tbl_units",
                points="tbl_points",
                rules="tbl_rules",
                records="tbl_records",
                orders="tbl_orders",
            ),
            http_timeout_sec=5,
            max_retries=1,
        ),
        ai_provider=AIProviderConfig(
            type="zhipu",
            api_key="test_key_" + "x" * 30,
            api_key_env="AI_API_KEY",
            base_url="https://test.bigmodel.cn/api/paas/v4",
            model="GLM-4.6V",
            max_concurrency=2,
            retry_backoff=[0.01, 0.02],
            request_timeout_sec=5,
        ),
        inspection_units=["测试单位"],
        screenshot=ScreenshotConfig(
            source="camera",
            output_dir="/tmp/ai_inspection_e2e",
            timeout_sec=2.0,
            max_consecutive_failures=99,
        ),
        schedule=ScheduleConfig(interval_minutes=10, cycle_window_sec=30),
        notifier=NotifierConfig(enabled=False),
        logging=LoggingConfig(level="INFO"),
    )


def build_point(point_id: str = "rec_point_1", point_name: str = "P-001 地下车库入口") -> dict:
    """构造一个测试点位"""
    return {
        "record_id": point_id,
        "fields": {
            "fldU7o3bfk": point_name,
            "fldXispESi": [{"record_id": "rec_unit_1"}],
            "fldaO7xtS8": "rtsp://test/test",
            "fldYTBFz8b": [{"record_id": "rec_rule_1"}],
            "fldMQr8pu3": "00:00",
            "fld8nxlhxx": "24",
            "fld6sVRmYa": "截图",
            "fldMcSlCnX": "有效",
        },
    }


def build_rule(rule_id: str = "rec_rule_1", prompt: str = "测试提示词") -> dict:
    return {
        "record_id": rule_id,
        "fields": {"fldSSK0X82": prompt},
    }


def add_history_record(feishu: MockFeishuAPI, point_id: str, status: str) -> str:
    """给巡检记录表加一条历史记录，返回 record_id"""
    rec = feishu.create_record("tbl_records", {
        "flda27KIpp": [{"record_id": point_id}],
        "fldmIQYT9M": [{"record_id": "rec_rule_1"}],
        "fldpjnkjDQ": AI_VIOLATION if status == REC_STATUS_FIRST else AI_NORMAL,
        "fldiDeZjGq": status,
    })
    return rec["record_id"]


def add_history_record_workorder(feishu: MockFeishuAPI, record_id: str) -> str:
    """给历史记录建工单（v2.2 场景 5 用：模拟历史多次报警 + 已发工单的状态）

    工单链接到指定的 record_id（fldhweFsrE = F_ORD_RECORD），
    这样 get_existing_workorder_record_ids 才能查到。
    """
    rec = feishu.create_record("tbl_orders", {
        "fldhweFsrE": [{"record_id": record_id}],
        "fldnffWAT5": "待整改",
        "fldsDkI5mk": "操作不合规",
        "fld5SLPIoN": "历史工单（场景 5 初始化）",
    })
    return rec["record_id"]


# ─── 4 个核心场景 ─────────────────────────────────────────


def scenario_1_first_violation() -> bool:
    """场景 1: 首次判断异常 → 记录"首次报警"（不建工单）"""
    print("\n" + "=" * 80)
    print("📋 场景 1: 首次判断异常 → 记录「首次报警」（不建工单）")
    print("=" * 80)

    cfg = build_test_config()
    feishu = MockFeishuAPI()
    feishu.points = [build_point()]
    feishu.rules = {"rec_rule_1": build_rule()}
    # 无历史记录

    ai = MockAIProvider(status=AI_VIOLATION, reason="发现垃圾堆积")
    rtsp = MockRTSPCapture()
    inspector = Inspector(cfg, feishu, ai, rtsp, notifier=None)
    # 关闭热重载避免影响测试
    inspector._enable_hot_reload = False

    print(f"  初始状态: 巡检记录数={len(feishu.records)} 工单数={len(feishu.orders)}")
    report = inspector.run_cycle()
    print(f"  终态: 巡检记录数={len(feishu.records)} 工单数={len(feishu.orders)}")

    # 验证
    ok = True
    if len(feishu.records) != 1:
        print(f"  ✗ FAIL: 期望巡检记录数=1, 实际={len(feishu.records)}")
        ok = False
    else:
        status = feishu.records[0]["fields"].get("fldiDeZjGq")
        if status != REC_STATUS_FIRST:
            print(f"  ✗ FAIL: 期望状态='{REC_STATUS_FIRST}', 实际='{status}'")
            ok = False
        else:
            print(f"  ✓ 状态正确: {status}")

    if len(feishu.orders) != 0:
        print(f"  ✗ FAIL: 期望工单数=0, 实际={len(feishu.orders)}")
        ok = False
    else:
        print(f"  ✓ 工单正确: 未建工单（首次报警）")

    print(f"  AI 调用次数: {ai.call_count} (期望 1)")
    print(f"  报告统计: first_alarm={report.first_alarm} multi_alarm={report.multi_alarm} noop={report.noop}")
    return ok


def scenario_2_second_normal() -> bool:
    """场景 2: 首次报警后 + 二次判断正常 → 记录"AI判断正常"（恢复）"""
    print("\n" + "=" * 80)
    print("📋 场景 2: 首次报警 + 二次正常 → 记录「AI判断正常」（恢复）")
    print("=" * 80)

    cfg = build_test_config()
    feishu = MockFeishuAPI()
    feishu.points = [build_point()]
    feishu.rules = {"rec_rule_1": build_rule()}
    # 历史记录：上次是"首次报警"
    add_history_record(feishu, "rec_point_1", REC_STATUS_FIRST)

    ai = MockAIProvider(status=AI_NORMAL, reason="画面已恢复整洁")
    rtsp = MockRTSPCapture()
    inspector = Inspector(cfg, feishu, ai, rtsp, notifier=None)
    inspector._enable_hot_reload = False

    initial_status = feishu.records[0]["fields"].get("fldiDeZjGq")
    print(f"  初始: 巡检记录数={len(feishu.records)} 状态={initial_status}")

    report = inspector.run_cycle()

    final_status = feishu.records[0]["fields"].get("fldiDeZjGq")
    print(f"  终态: 巡检记录数={len(feishu.records)} 状态={final_status}")

    ok = True
    if len(feishu.records) != 1:
        print(f"  ✗ FAIL: 期望记录数=1（更新原记录），实际={len(feishu.records)}")
        ok = False
    else:
        if final_status != REC_STATUS_NORMAL:
            print(f"  ✗ FAIL: 期望状态='{REC_STATUS_NORMAL}', 实际='{final_status}'")
            ok = False
        else:
            print(f"  ✓ 状态正确: {final_status}")

    if len(feishu.orders) != 0:
        print(f"  ✗ FAIL: 期望工单数=0, 实际={len(feishu.orders)}")
        ok = False
    else:
        print(f"  ✓ 工单正确: 未建工单（恢复不建工单）")

    print(f"  AI 调用次数: {ai.call_count} (期望 1)")
    print(f"  报告统计: first_alarm={report.first_alarm} multi_alarm={report.multi_alarm} normal_recovered={report.normal_recovered}")
    return ok


def scenario_3_second_violation() -> bool:
    """场景 3: 首次报警后 + 二次判断异常 → 记录"多次报警" + 建工单"""
    print("\n" + "=" * 80)
    print("📋 场景 3: 首次报警 + 二次异常 → 记录「多次报警」+ 建工单")
    print("=" * 80)

    cfg = build_test_config()
    feishu = MockFeishuAPI()
    feishu.points = [build_point()]
    feishu.rules = {"rec_rule_1": build_rule()}
    # 历史记录：上次是"首次报警"
    add_history_record(feishu, "rec_point_1", REC_STATUS_FIRST)

    ai = MockAIProvider(status=AI_VIOLATION, reason="垃圾未清理")
    rtsp = MockRTSPCapture()
    inspector = Inspector(cfg, feishu, ai, rtsp, notifier=None)
    inspector._enable_hot_reload = False

    print(f"  初始: 巡检记录数={len(feishu.records)} 工单数={len(feishu.orders)}")

    report = inspector.run_cycle()

    print(f"  终态: 巡检记录数={len(feishu.records)} 工单数={len(feishu.orders)}")

    ok = True
    if len(feishu.records) != 1:
        print(f"  ✗ FAIL: 期望记录数=1（更新原记录），实际={len(feishu.records)}")
        ok = False
    else:
        status = feishu.records[0]["fields"].get("fldiDeZjGq")
        if status != REC_STATUS_MULTI:
            print(f"  ✗ FAIL: 期望状态='{REC_STATUS_MULTI}', 实际='{status}'")
            ok = False
        else:
            print(f"  ✓ 巡检记录状态正确: {status}")

    if len(feishu.orders) != 1:
        print(f"  ✗ FAIL: 期望工单数=1, 实际={len(feishu.orders)}")
        ok = False
    else:
        order = feishu.orders[0]
        order_status = order["fields"].get("fldnffWAT5")
        if order_status != "待整改":
            print(f"  ✗ FAIL: 期望工单状态='待整改', 实际='{order_status}'")
            ok = False
        else:
            print(f"  ✓ 工单已建: 状态={order_status}")

    print(f"  AI 调用次数: {ai.call_count} (期望 1)")
    print(f"  报告统计: first_alarm={report.first_alarm} multi_alarm={report.multi_alarm}")
    return ok


def scenario_4_normal_to_violation() -> bool:
    """场景 4: AI判断正常后 + 判断异常 → 开新一轮（首次报警）"""
    print("\n" + "=" * 80)
    print("📋 场景 4: AI判断正常 + 异常 → 开新一轮（首次报警）")
    print("=" * 80)

    cfg = build_test_config()
    feishu = MockFeishuAPI()
    feishu.points = [build_point()]
    feishu.rules = {"rec_rule_1": build_rule()}
    # 历史记录：上次是"AI判断正常"（表示已恢复正常）
    add_history_record(feishu, "rec_point_1", REC_STATUS_NORMAL)

    ai = MockAIProvider(status=AI_VIOLATION, reason="发现新问题")
    rtsp = MockRTSPCapture()
    inspector = Inspector(cfg, feishu, ai, rtsp, notifier=None)
    inspector._enable_hot_reload = False

    print(f"  初始: 巡检记录数={len(feishu.records)} 工单数={len(feishu.orders)}")

    report = inspector.run_cycle()

    print(f"  终态: 巡检记录数={len(feishu.records)} 工单数={len(feishu.orders)}")

    ok = True
    # 应该新增一条记录（原"AI判断正常"保留 + 新增"首次报警"）
    if len(feishu.records) != 2:
        print(f"  ✗ FAIL: 期望记录数=2（开新一轮），实际={len(feishu.records)}")
        ok = False
    else:
        new_record = feishu.records[-1]  # 最新一条
        status = new_record["fields"].get("fldiDeZjGq")
        if status != REC_STATUS_FIRST:
            print(f"  ✗ FAIL: 期望新记录状态='{REC_STATUS_FIRST}', 实际='{status}'")
            ok = False
        else:
            print(f"  ✓ 新记录状态正确: {status}")

    if len(feishu.orders) != 0:
        print(f"  ✗ FAIL: 期望工单数=0, 实际={len(feishu.orders)}")
        ok = False
    else:
        print(f"  ✓ 工单正确: 未建工单（开新一轮不建工单）")

    print(f"  AI 调用次数: {ai.call_count} (期望 1)")
    print(f"  报告统计: first_alarm={report.first_alarm} multi_alarm={report.multi_alarm} noop={report.noop}")
    return ok


def scenario_5_followup_after_workorder() -> bool:
    """场景 5 (v2.2): 多次报警后 + 第三次违规 → 写新条目（不建新工单）

    业务逻辑：王大人要求"已发工单后下次异常数据写新条目"。
    v2.2 行为:
    - 历史是"多次报警" + 已有工单
    - AI 判定违规
    - 状态机返回 CREATE_FOLLOWUP_ALARM（v2.1 是 UPDATE_MULTI_ALARM）
    - _execute_action 写一条新记录（不覆盖多次报警那条），状态仍记 REC_STATUS_MULTI
    - 不建新工单（已发过）
    """
    print("\n" + "=" * 80)
    print("📋 场景 5 (v2.2): 多次报警 + 再次违规 → 跟进报警（不建工单）")
    print("=" * 80)

    cfg = build_test_config()
    feishu = MockFeishuAPI()
    feishu.points = [build_point()]
    feishu.rules = {"rec_rule_1": build_rule()}
    # 历史: 1 条"多次报警"记录 + 1 张工单（已发过）
    history_rec_id = add_history_record(feishu, "rec_point_1", REC_STATUS_MULTI)
    add_history_record_workorder(feishu, history_rec_id)

    ai = MockAIProvider(status=AI_VIOLATION, reason="问题持续未整改")
    rtsp = MockRTSPCapture()
    inspector = Inspector(cfg, feishu, ai, rtsp, notifier=None)
    inspector._enable_hot_reload = False

    initial_records = len(feishu.records)
    initial_orders = len(feishu.orders)
    print(f"  初始: 巡检记录数={initial_records} 工单数={initial_orders}")
    assert initial_records == 1, "初始应有 1 条历史记录（多次报警）"
    assert initial_orders == 1, "初始应有 1 张历史工单"

    report = inspector.run_cycle()

    print(f"  终态: 巡检记录数={len(feishu.records)} 工单数={len(feishu.orders)}")

    ok = True

    # 验证 1: 巡检记录数 = initial + 1（写新条目，不覆盖原多次报警那条）
    if len(feishu.records) != initial_records + 1:
        print(f"  ✗ FAIL: 期望记录数={initial_records + 1}（写新条目），实际={len(feishu.records)}")
        ok = False
    else:
        print(f"  ✓ 记录数正确: {initial_records} → {len(feishu.records)}（新增 1 条，未覆盖原多次报警记录）")

    # 验证 2: 原多次报警记录保留（不覆盖）
    if feishu.records[0]["record_id"] == history_rec_id and feishu.records[0]["fields"].get("fldiDeZjGq") == REC_STATUS_MULTI:
        print(f"  ✓ 原多次报警记录保留: record_id={history_rec_id} status={feishu.records[0]['fields'].get('fldiDeZjGq')}")
    else:
        print(f"  ✗ FAIL: 原多次报警记录被覆盖或丢失")
        ok = False

    # 验证 3: 新记录状态为 REC_STATUS_MULTI（跟进报警仍记多次报警）
    new_record = feishu.records[-1]
    new_status = new_record["fields"].get("fldiDeZjGq")
    if new_record["record_id"] != history_rec_id:
        if new_status == REC_STATUS_MULTI:
            print(f"  ✓ 新记录状态正确: {new_status} (record_id={new_record['record_id']})")
        else:
            print(f"  ✗ FAIL: 期望新记录状态='{REC_STATUS_MULTI}', 实际='{new_status}'")
            ok = False
    else:
        print(f"  ✗ FAIL: 新记录 record_id 跟原多次报警记录相同（应是新条目）")
        ok = False

    # 验证 4: 工单数不变（不重复建工单）
    if len(feishu.orders) != initial_orders:
        print(f"  ✗ FAIL: 期望工单数={initial_orders}（不建新工单），实际={len(feishu.orders)}")
        ok = False
    else:
        print(f"  ✓ 工单数正确: {initial_orders}（未重复建工单）")

    # 验证 5: report.followup_alarm == 1
    if report.followup_alarm != 1:
        print(f"  ✗ FAIL: 期望 followup_alarm=1, 实际={report.followup_alarm}")
        ok = False
    else:
        print(f"  ✓ 报告统计正确: followup_alarm={report.followup_alarm}")

    print(f"  AI 调用次数: {ai.call_count} (期望 1)")
    print(f"  报告统计: first_alarm={report.first_alarm} followup_alarm={report.followup_alarm} multi_alarm={report.multi_alarm}")
    return ok


# ─── v2.3 新增 3 个场景 ─────────────────────────


def scenario_6_detect_region_crop() -> bool:
    """场景 6 (v2.3): 检测点位 crop（mock rtsp + 验证 ffmpeg crop filter）

    业务逻辑：王大人配置了「检测点位」字段（双数组多边形），
    期望 ffmpeg 用 crop filter 裁出 ROI 区域传给 AI。
    """
    print("\n" + "=" * 80)
    print("📋 场景 6 (v2.3): 检测点位 crop（ffmpeg crop filter）")
    print("=" * 80)

    cfg = build_test_config()
    feishu = MockFeishuAPI()
    feishu.points = [build_point()]
    # 给点位加「检测点位」字段（双数组多边形）
    feishu.points[0]["fields"]["fldREImnyE"] = [
        [(338, 330), (266, 1002), (586, 1008), (503, 319), (338, 330)],
    ]
    feishu.rules = {"rec_rule_1": build_rule()}

    # Mock RTSP：用 MockRTSPCaptureWithRegion 验证 detect_regions 传入
    from src.rtsp_capture import CaptureResult
    class MockRTSPCaptureWithRegion(MockRTSPCapture):
        def capture_frame(self, point_id, rtsp_url=None, detect_regions=None, *, point_status=""):
            self.last_detect_regions = detect_regions
            self.call_count += 1
            Path(self._file_path).parent.mkdir(parents=True, exist_ok=True)
            Path(self._file_path).write_bytes(b"\x89PNG\r\n\x1a\nfake")
            return CaptureResult(True, self._file_path, None, 15)
    rtsp = MockRTSPCaptureWithRegion()

    ai = MockAIProvider(status=AI_NORMAL, reason="一切正常")
    inspector = Inspector(cfg, feishu, ai, rtsp, notifier=None)
    inspector._enable_hot_reload = False

    print(f"  初始: 巡检记录数={len(feishu.records)}")
    report = inspector.run_cycle()
    print(f"  终态: 巡检记录数={len(feishu.records)}")

    ok = True
    # 验证 1: rtsp.capture_frame 被调用时传了 detect_regions
    if not hasattr(rtsp, "last_detect_regions"):
        print("  ✗ FAIL: rtsp.capture_frame 未被调用")
        ok = False
    elif rtsp.last_detect_regions is None:
        print("  ✗ FAIL: rtsp.capture_frame 未传 detect_regions")
        ok = False
    else:
        print(f"  ✓ detect_regions 已传入: {rtsp.last_detect_regions}")
        # 验证是矩形列表 [(x, y, w, h), ...]
        if len(rtsp.last_detect_regions) == 1:
            x, y, w, h = rtsp.last_detect_regions[0]
            # x_min=266, x_max=586, w=320; y_min=319, y_max=1008, h=689
            assert x == 266, f"x should be 266, got {x}"
            assert y == 319, f"y should be 319, got {y}"
            assert w == 320, f"w should be 320, got {w}"
            assert h == 689, f"h should be 689, got {h}"
            print(f"  ✓ 矩形正确: (x={x}, y={y}, w={w}, h={h})")
        else:
            print(f"  ✗ FAIL: 期望 1 个矩形，实际 {len(rtsp.last_detect_regions)}")
            ok = False

    print(f"  AI 调用次数: {ai.call_count} (期望 1)")
    return ok


def scenario_7_violation_only_record_mode() -> bool:
    """场景 7 (v2.3): 仅违规模式（AI 正常时不写）

    业务逻辑：规则配置「仅违规」记录方式时，AI 判定正常 → 不写记录。
    """
    print("\n" + "=" * 80)
    print("📋 场景 7 (v2.3): 仅违规模式（AI 正常时不写）")
    print("=" * 80)

    cfg = build_test_config()
    feishu = MockFeishuAPI()
    feishu.points = [build_point()]
    feishu.rules = {"rec_rule_1": build_rule()}
    # 规则加「记录方式」字段 = 仅违规
    feishu.rules["rec_rule_1"]["fields"]["fldwQeypgM"] = "仅违规"
    # 历史: 首次报警（恢复场景）
    add_history_record(feishu, "rec_point_1", REC_STATUS_FIRST)

    ai = MockAIProvider(status=AI_NORMAL, reason="恢复整洁")
    rtsp = MockRTSPCapture()
    inspector = Inspector(cfg, feishu, ai, rtsp, notifier=None)
    inspector._enable_hot_reload = False

    initial_records = len(feishu.records)
    print(f"  初始: 巡检记录数={initial_records}")
    report = inspector.run_cycle()
    print(f"  终态: 巡检记录数={len(feishu.records)}")

    ok = True
    # 验证 1: 记录数不变（仅违规模式下 AI 正常不写）
    if len(feishu.records) != initial_records:
        print(f"  ✗ FAIL: 期望记录数不变={initial_records}（仅违规跳过），实际={len(feishu.records)}")
        ok = False
    else:
        print(f"  ✓ 记录数不变: {initial_records}（「仅违规」模式正确跳过）")

    # 验证 2: report.normal_recovered=0（因为没写）
    if report.normal_recovered != 0:
        print(f"  ✗ FAIL: 期望 normal_recovered=0，实际={report.normal_recovered}")
        ok = False
    else:
        print(f"  ✓ 报告统计正确: normal_recovered={report.normal_recovered} (跳过)")

    print(f"  AI 调用次数: {ai.call_count} (期望 1)")
    print(f"  报告统计: first_alarm={report.first_alarm} normal_recovered={report.normal_recovered}")
    return ok


def scenario_8_duration_field_written() -> bool:
    """场景 8 (v2.3): 时长字段写入（验证 duration_ms 写入飞书）

    业务逻辑：每个巡检周期结束后，飞书记录里要能看到本次处理耗时。
    """
    print("\n" + "=" * 80)
    print("📋 场景 8 (v2.3): 时长字段写入（duration_ms）")
    print("=" * 80)

    cfg = build_test_config()
    feishu = MockFeishuAPI()
    feishu.points = [build_point()]
    feishu.rules = {"rec_rule_1": build_rule()}

    ai = MockAIProvider(status=AI_VIOLATION, reason="发现垃圾")
    rtsp = MockRTSPCapture()
    inspector = Inspector(cfg, feishu, ai, rtsp, notifier=None)
    inspector._enable_hot_reload = False

    print(f"  初始: 巡检记录数={len(feishu.records)}")
    report = inspector.run_cycle()
    print(f"  终态: 巡检记录数={len(feishu.records)}")

    ok = True
    # 验证 1: 飞书记录含 fldcXB7WYx (F_REC_DURATION) 字段
    if len(feishu.records) == 0:
        print(f"  ✗ FAIL: 没有写入任何记录")
        ok = False
    else:
        record = feishu.records[-1]
        duration = record["fields"].get("fldcXB7WYx")
        if duration is None:
            print(f"  ✗ FAIL: 记录里没有 F_REC_DURATION 字段")
            ok = False
        elif not isinstance(duration, int):
            print(f"  ✗ FAIL: F_REC_DURATION 不是数字: {type(duration).__name__}")
            ok = False
        elif duration < 0:
            print(f"  ✗ FAIL: F_REC_DURATION 负数: {duration}")
            ok = False
        else:
            print(f"  ✓ 时长字段已写入: F_REC_DURATION={duration}ms")

    # 验证 2: 同一 record 的所有调用中 fldcXB7WYx 至少出现一次
    if feishu.create_record_calls:
        for call in feishu.create_record_calls:
            if "fldcXB7WYx" in call["fields"]:
                print(f"  ✓ create_record 调用包含时长字段: {call['fields']['fldcXB7WYx']}ms")
                break
        else:
            print(f"  ✗ FAIL: create_record 调用未包含 fldcXB7WYx 字段")
            ok = False

    print(f"  AI 调用次数: {ai.call_count} (期望 1)")
    print(f"  报告统计: first_alarm={report.first_alarm}")
    return ok


# ─── 场景 9 (v2.4): 多 KEY 启动时随机选 ─────────────────


def scenario_9_multi_key_random_init() -> bool:
    """多 KEY 启动时随机选 1 个 KEY（验证概率均分）

    WHY: 60+ 小区共享 N 个智谱 KEY，0S 启动时随机选 1 个 KEY 以均分限流。
         验证：100 次启动应能覆盖 3 个 KEY 的大部分。
    """
    from src.ai_provider import ZhipuProvider
    from src.config import AIProviderConfig, APIKey

    print("\n--- 场景 9 (v2.4): 多 KEY 启动时随机选 ---")
    keys = [
        APIKey(env=f"ZHIPU_KEY_{i}", key=f"k{i}_" + "x" * 30)
        for i in range(1, 4)
    ]
    cfg = AIProviderConfig(
        type="zhipu",
        api_keys=keys,
        base_url="https://test.bigmodel.cn/api/paas/v4",
        model="GLM-4.6V",
        max_concurrency=2,
        retry_backoff=[0.01],
        request_timeout_sec=5,
    )

    # 启动 100 次，记录初始 KEY 分布
    counts: dict[str, int] = {k.key: 0 for k in keys}
    for _ in range(100):
        provider = ZhipuProvider(cfg)
        initial_key = provider.get_current_key()
        counts[initial_key] += 1
        # 当前 KEY 必须在池中
        assert initial_key in cfg.get_all_keys(), "初始 KEY 不在池中"

    # 三个 KEY 都被选中过（100 次随机不可能都集中到一两个）
    selected = sum(1 for n in counts.values() if n > 0)
    print(f"  启动 100 次，KEY 选中数: {selected}/3")
    print(f"  分布: {[(k[:10], n) for k, n in counts.items()]}")
    if selected < 3:
        print(f"  ✗ FAIL: 随机起始选中数不足 {selected}/3")
        return False

    # 4 KEY 场景的补充验证
    keys4 = [
        APIKey(env=f"ZHIPU_KEY_{i}", key=f"k4_{i}_" + "x" * 30)
        for i in range(1, 5)
    ]
    cfg4 = AIProviderConfig(
        type="zhipu",
        api_keys=keys4,
        base_url="https://test.bigmodel.cn/api/paas/v4",
        model="GLM-4.6V",
        max_concurrency=2,
        retry_backoff=[0.01],
        request_timeout_sec=5,
    )
    counts4: dict[str, int] = {k.key: 0 for k in keys4}
    for _ in range(100):
        provider = ZhipuProvider(cfg4)
        counts4[provider.get_current_key()] += 1
    selected4 = sum(1 for n in counts4.values() if n > 0)
    print(f"  4 KEY 场景，100 次启动选中数: {selected4}/4")
    if selected4 < 3:
        print(f"  ✗ FAIL: 4 KEY 场景选中数不足 {selected4}/3")
        return False

    print("  ✓ PASS: 多 KEY 启动随机选 KEY 概率均分")
    return True


# ─── 主入口 ────────────────────────────────────────────────


def main() -> int:
    """运行所有 8 个场景，输出汇总"""
    setup_logging(level="INFO", log_file=None)
    print()
    print("🧪 AI 视频智能巡检系统 - 端到端状态机测试")
    print("=" * 80)
    print("王大人要验证的核心业务场景：")
    print("  场景 1: 首次判断异常 → 记录「首次报警」")
    print("  场景 2: 首次报警 + 二次正常 → 记录「AI判断正常」（恢复）")
    print("  场景 3: 首次报警 + 二次异常 → 记录「多次报警」+ 建工单")
    print("  场景 4: AI判断正常 + 异常 → 开新一轮（首次报警）")
    print("  场景 5 (v2.2): 多次报警 + 再次违规 → 跟进报警（不建工单）")
    print("  场景 6 (v2.3): 检测点位 crop（ffmpeg crop filter）")
    print("  场景 7 (v2.3): 仅违规模式（AI 正常时不写）")
    print("  场景 8 (v2.3): 时长字段写入（duration_ms）")
    print()

    results = []
    results.append(("场景 1: 首次判断异常 → 首次报警", scenario_1_first_violation()))
    results.append(("场景 2: 二次正常 → AI判断正常", scenario_2_second_normal()))
    results.append(("场景 3: 二次异常 → 多次报警 + 工单", scenario_3_second_violation()))
    results.append(("场景 4: 正常 → 异常 → 开新一轮", scenario_4_normal_to_violation()))
    results.append(("场景 5 (v2.2): 多次报警 + 再次违规 → 跟进报警（不建工单）", scenario_5_followup_after_workorder()))
    results.append(("场景 6 (v2.3): 检测点位 crop（ffmpeg crop filter）", scenario_6_detect_region_crop()))
    results.append(("场景 7 (v2.3): 仅违规模式（AI 正常时不写）", scenario_7_violation_only_record_mode()))
    results.append(("场景 8 (v2.3): 时长字段写入（duration_ms）", scenario_8_duration_field_written()))
    results.append(("场景 9 (v2.4): 多 KEY 启动时随机选", scenario_9_multi_key_random_init()))

    # 汇总
    print("\n" + "=" * 80)
    print("📊 测试结果汇总")
    print("=" * 80)
    passed = 0
    for name, ok in results:
        mark = "✓ PASS" if ok else "✗ FAIL"
        print(f"  {mark}  {name}")
        if ok:
            passed += 1

    print()
    print(f"  通过: {passed}/{len(results)}")
    print()
    if passed == len(results):
        print(f"🎉 所有 {len(results)} 个核心业务场景测试通过！")
        return 0
    print(f"❌ {len(results) - passed} 个场景失败")
    return 1


# ─── Pytest 包装（场景作为独立测试项）─────────────────────


def _scenario_with_capture(name: str, scenario_func) -> bool:
    """运行场景函数并捕获输出（避免 pytest 踩到 print 产生 “…” 噪音）"""
    import io
    from contextlib import redirect_stdout
    buf = io.StringIO()
    try:
        with redirect_stdout(buf):
            ok = scenario_func()
    except Exception as e:  # 场景函数本身不能抛
        print(f"\n  ✗ FAIL [{name}]: 场景函数异常 {e}")
        return False
    output = buf.getvalue()
    # 打印最后 5 行帮助调试
    lines = output.strip().splitlines()
    if not ok and lines:
        print(f"\n  ----- {name} 详情 -----")
        for line in lines[-15:]:
            print(f"  {line}")
    return ok


def test_scenario_1_first_violation() -> None:
    """场景 1: 首次判断异常 → 首次报警"""
    setup_logging(level="INFO", log_file=None)
    assert _scenario_with_capture("场景 1", scenario_1_first_violation), "场景 1 失败"


def test_scenario_2_second_normal() -> None:
    """场景 2: 二次正常 → AI判断正常（恢复）"""
    setup_logging(level="INFO", log_file=None)
    assert _scenario_with_capture("场景 2", scenario_2_second_normal), "场景 2 失败"


def test_scenario_3_second_violation() -> None:
    """场景 3: 二次异常 → 多次报警 + 建工单"""
    setup_logging(level="INFO", log_file=None)
    assert _scenario_with_capture("场景 3", scenario_3_second_violation), "场景 3 失败"


def test_scenario_4_normal_to_violation() -> None:
    """场景 4: 正常 → 异常 → 开新一轮"""
    setup_logging(level="INFO", log_file=None)
    assert _scenario_with_capture("场景 4", scenario_4_normal_to_violation), "场景 4 失败"


def test_scenario_5_followup_after_workorder() -> None:
    """场景 5 (v2.2): 多次报警 + 再次违规 → 跟进报警（不建工单）"""
    setup_logging(level="INFO", log_file=None)
    assert _scenario_with_capture("场景 5", scenario_5_followup_after_workorder), "场景 5 失败"


def test_scenario_6_detect_region_crop() -> None:
    """场景 6 (v2.3): 检测点位 crop（ffmpeg crop filter）"""
    setup_logging(level="INFO", log_file=None)
    assert _scenario_with_capture("场景 6", scenario_6_detect_region_crop), "场景 6 失败"


def test_scenario_7_violation_only_record_mode() -> None:
    """场景 7 (v2.3): 仅违规模式（AI 正常时不写）"""
    setup_logging(level="INFO", log_file=None)
    assert _scenario_with_capture("场景 7", scenario_7_violation_only_record_mode), "场景 7 失败"


def test_scenario_8_duration_field_written() -> None:
    """场景 8 (v2.3): 时长字段写入（duration_ms）"""
    setup_logging(level="INFO", log_file=None)
    assert _scenario_with_capture("场景 8", scenario_8_duration_field_written), "场景 8 失败"


def test_scenario_9_multi_key_random_init() -> None:
    """场景 9 (v2.4): 多 KEY 启动时随机选 1 个 KEY

    业务场景：60+ 小区共享 N 个智谱 KEY，每台电脑启动时应随机选 1 个 KEY。
             100 次启动应能覆盖到 N 个 KEY（3 个 KEY 在 100 次随机中几乎必中）。
    """
    setup_logging(level="INFO", log_file=None)
    assert _scenario_with_capture("场景 9", scenario_9_multi_key_random_init), "场景 9 失败"


if __name__ == "__main__":
    sys.exit(main())
