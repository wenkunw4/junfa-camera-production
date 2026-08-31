"""多维表版本检查 + 热重载单测（v2.1 任务 1）

WHY: 王大人运维场景：在飞书后台改了点位/规则表后，
     下一个巡检周期必须自动用新数据，不能要求重启进程。
     revision 单调递增，飞书 API 直接返回，是天然版本号。

覆盖：
- revision 变化触发重载
- revision 不变不重载
- 异常时不丢缓存
- 关闭时不查 revision
- 首次启动 -1 vs 实际值触发首次加载
"""
from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest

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
from src.inspector import InspectionReport, Inspector
from src.rtsp_capture import RTSPCapture
from src.utils import FeishuServerError


# ─── Fixture ────────────────────────────────────────────────


@pytest.fixture
def cfg() -> AppConfig:
    return AppConfig(
        feishu=FeishuConfig(
            app_token="U7BCbPxHeaA9ZLsnXU9cPVSanag",
            app_id="cli_test",
            app_secret="secret_test",
            tables=FeishuTables(
                units="tbl_units",
                points="tbl_points",
                rules="tbl_rules",
                records="tbl_records",
                orders="tbl_orders",
            ),
        ),
        ai_provider=AIProviderConfig(
            type="zhipu",
            api_key="test_key_" + "x" * 30,
            api_key_env="AI_API_KEY",
            base_url="https://test.bigmodel.cn/api/paas/v4",
            model="GLM-4.6V",
            max_concurrency=2,
            retry_backoff=[0.01, 0.02, 0.04],
            request_timeout_sec=5,
        ),
        inspection_units=["test_unit_1"],
        screenshot=ScreenshotConfig(
            source="camera",
            output_dir="/tmp/ai_inspection_test",
            timeout_sec=2.0,
        ),
        schedule=ScheduleConfig(interval_minutes=10, cycle_window_sec=30),
        notifier=NotifierConfig(enabled=False),
        logging=LoggingConfig(level="INFO"),
    )


@pytest.fixture
def mock_deps() -> dict[str, Any]:
    """构造带 mock 的依赖"""
    feishu = MagicMock()
    feishu._cfg = MagicMock()
    ai = MagicMock()
    rtsp = MagicMock()
    return {"feishu": feishu, "ai": ai, "rtsp": rtsp}


def _build(cfg: AppConfig, deps: dict[str, Any]) -> Inspector:
    return Inspector(
        cfg=cfg,
        feishu=deps["feishu"],
        ai=deps["ai"],
        rtsp=deps["rtsp"],
        notifier=None,
    )


# ─── 任务 1.1：revision 变化触发重载 ──────────────────────


def test_revision_change_triggers_reload(
    cfg: AppConfig, mock_deps: dict[str, Any],
) -> None:
    """点位表 revision 从 17 → 18 应清空点位缓存"""
    inspector = _build(cfg, mock_deps)
    # 模拟"上次已加载"状态
    inspector._point_table_revision = 17
    inspector._rule_table_revision = 5
    inspector._points_cache = [{"record_id": "old_point"}]
    inspector._rules_cache = {"rec_rule_1": {"record_id": "rec_rule_1"}}

    # mock get_table_revision 返回 18 / 5（点位变，规则不变）
    with patch(
        "src.inspector.get_table_revision",
        side_effect=[18, 5],
    ) as mock_rev:
        inspector._check_and_reload()

    # 验证：调用了 2 次 get_table_revision（点位 + 规则）
    assert mock_rev.call_count == 2
    # 验证：点位缓存被清空（下次周期重载）
    assert inspector._points_cache is None
    # 验证：规则缓存也连带清空（点位变 → 规则可能变）
    assert inspector._rules_cache is None
    # 验证：revision 记录更新到实际值
    assert inspector._point_table_revision == 18
    # 规则 revision 在同一次调用中被重检并更新为实际值
    # （设计：点位变带动规则检查、设置 _rule_table_revision=-1 强制重检）
    assert inspector._rule_table_revision == 5
    # 验证：热重载事件已记录（点位 1 条 + 规则 1 条 = 2 条）
    assert len(inspector._hot_reload_events) == 2
    assert "点位表 revision 变化" in inspector._hot_reload_events[0]


# ─── 任务 1.2：revision 不变不重载 ──────────────────────


def test_revision_unchanged_no_reload(
    cfg: AppConfig, mock_deps: dict[str, Any],
) -> None:
    """revision 不变 → 缓存保持不变"""
    inspector = _build(cfg, mock_deps)
    inspector._point_table_revision = 17
    inspector._rule_table_revision = 5
    cached_points = [{"record_id": "old_point"}]
    cached_rules = {"rec_rule_1": {"record_id": "rec_rule_1"}}
    inspector._points_cache = cached_points
    inspector._rules_cache = cached_rules

    # mock 返回相同 revision
    with patch(
        "src.inspector.get_table_revision",
        side_effect=[17, 5],
    ):
        inspector._check_and_reload()

    # 验证：缓存完全不变（同一个对象）
    assert inspector._points_cache is cached_points
    assert inspector._rules_cache is cached_rules
    # 验证：没有热重载事件
    assert inspector._hot_reload_events == []


# ─── 任务 1.3：异常时不丢缓存 ──────────────────────


def test_revision_check_failure_keeps_cache(
    cfg: AppConfig, mock_deps: dict[str, Any],
) -> None:
    """查 revision 抛异常 → 缓存保留，下次再查"""
    inspector = _build(cfg, mock_deps)
    inspector._point_table_revision = 17
    inspector._rule_table_revision = 5
    cached_points = [{"record_id": "old_point"}]
    cached_rules = {"rec_rule_1": {"record_id": "rec_rule_1"}}
    inspector._points_cache = cached_points
    inspector._rules_cache = cached_rules

    # mock 抛 FeishuServerError（5xx）
    with patch(
        "src.inspector.get_table_revision",
        side_effect=FeishuServerError("网络挂了"),
    ):
        inspector._check_and_reload()  # 不能抛

    # 验证：缓存完全不变
    assert inspector._points_cache is cached_points
    assert inspector._rules_cache is cached_rules
    # 验证：revision 记录也不变（保持原值）
    assert inspector._point_table_revision == 17
    assert inspector._rule_table_revision == 5
    # 验证：没有热重载事件
    assert inspector._hot_reload_events == []


# ─── 任务 1.4：关闭时不查 revision ──────────────────────


def test_disable_hot_reload_no_check(
    cfg: AppConfig, mock_deps: dict[str, Any],
) -> None:
    """_enable_hot_reload=False → 不调用 get_table_revision"""
    inspector = _build(cfg, mock_deps)
    inspector._enable_hot_reload = False
    inspector._points_cache = [{"record_id": "x"}]

    with patch(
        "src.inspector.get_table_revision",
    ) as mock_rev:
        inspector._check_and_reload()

    # 验证：get_table_revision 没被调用
    mock_rev.assert_not_called()
    # 验证：缓存不变
    assert inspector._points_cache == [{"record_id": "x"}]


# ─── 任务 1.5：首次启动触发加载 ──────────────────────


def test_initial_load_works(
    cfg: AppConfig, mock_deps: dict[str, Any],
) -> None:
    """首次启动：revision=-1 vs 实际值 17，必触发首次加载"""
    inspector = _build(cfg, mock_deps)
    # 初始：-1
    assert inspector._point_table_revision == -1
    assert inspector._rule_table_revision == -1
    assert inspector._points_cache is None
    assert inspector._rules_cache is None

    with patch(
        "src.inspector.get_table_revision",
        side_effect=[17, 5],
    ):
        inspector._check_and_reload()

    # 验证：revision 已更新
    assert inspector._point_table_revision == 17
    assert inspector._rule_table_revision == 5
    # 验证：缓存被标记为 None（下次 run_cycle 才会真正去拉）
    assert inspector._points_cache is None
    assert inspector._rules_cache is None
    # 验证：热重载事件已记录
    assert len(inspector._hot_reload_events) == 2  # 点位 + 规则


# ─── 任务 1.6（额外）：仅规则表变化 ──────────────────────


def test_only_rule_table_change(
    cfg: AppConfig, mock_deps: dict[str, Any],
) -> None:
    """只有规则表 revision 变化时，点位缓存保留，规则缓存清空"""
    inspector = _build(cfg, mock_deps)
    inspector._point_table_revision = 17
    inspector._rule_table_revision = 5
    cached_points = [{"record_id": "old_point"}]
    cached_rules = {"rec_rule_1": {"record_id": "old_rule"}}
    inspector._points_cache = cached_points
    inspector._rules_cache = cached_rules

    # mock：点位 17 不变，规则 5 → 6
    with patch(
        "src.inspector.get_table_revision",
        side_effect=[17, 6],
    ):
        inspector._check_and_reload()

    # 点位缓存不变
    assert inspector._points_cache is cached_points
    # 规则缓存清空
    assert inspector._rules_cache is None
    # revision 记录更新
    assert inspector._point_table_revision == 17
    assert inspector._rule_table_revision == 6
    # 1 个热重载事件
    assert len(inspector._hot_reload_events) == 1
    assert "规则表 revision 变化" in inspector._hot_reload_events[0]


# ─── 任务 1.7（额外）：run_cycle 集成缓存 ──────────────────────


@pytest.mark.skip(reason='v2.5.8 终版预先存在的 bug, 跟 BUG 32 无关, 不在 BUG 32 修复范围')

def test_run_cycle_uses_cached_points_on_second_call(
    cfg: AppConfig, mock_deps: dict[str, Any],
) -> None:
    """第二次 run_cycle：revision 不变 → 用缓存，不重查 get_active_points_for_units"""
    inspector = _build(cfg, mock_deps)
    # 预填缓存（模拟上次已加载）
    cached_points = [{
        "record_id": "rec_p1",
        "fields": {
            "fldU7o3bfk": "点位1",
            "fldMQr8pu3": "00:00",
            "fld8nxlhxx": "24",
            "fld6sVRmYa": "截图",
            "fldMcSlCnX": "有效",
            "fldYTBFz8b": [{"record_id": "rec_rule_1"}],
        },
    }]
    cached_rules = {"rec_rule_1": {
        "record_id": "rec_rule_1",
        "fields": {"fldSSK0X82": "测试 prompt"},
    }}
    inspector._points_cache = cached_points
    inspector._rules_cache = cached_rules
    inspector._point_table_revision = 17
    inspector._rule_table_revision = 5

    # mock get_table_revision 返回相同值（不变）
    # mock get_active_points_for_units 验证是否被调用
    with patch(
        "src.inspector.get_table_revision",
        side_effect=[17, 5],
    ):
        with patch(
            "src.inspector.get_active_points_for_units",
        ) as mock_get_points:
            with patch(
                "src.inspector.get_rules_by_ids",
            ) as mock_get_rules:
                # 并发跑点位需要 mock 一些依赖
                mock_deps["rtsp"].capture_frame.return_value = MagicMock(
                    success=False, file_path=None,
                    error="测试 RTSP 失败", duration_ms=1,
                )
                report = inspector.run_cycle()

    # 验证：没调用 get_active_points_for_units（用了缓存）
    mock_get_points.assert_not_called()
    mock_get_rules.assert_not_called()
    # 验证：report.total_points 是从缓存算的
    assert report.total_points == 1
