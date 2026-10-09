"""BUG 35 修复验证测试 - 后续周期统一走 BUG 32+34 pipeline 模式

王大人 2026-07-08 11:25 拍板铁律:
- BUG 34 已部署 (v2.5.25-simplify-write), 阶段 3 走简化覆盖写入
  (不查 get_latest / 不调 decide / 不调 _execute_action, 直接 inline
   decide_simple + atomic create_record)
- 首次启动 (build_per_point_scheduler 里的手动触发) 走 _inspect_point_phased,
  14 个点位 47s 完成, 第 1 工单 8s 到飞书 ✓
- 后续周期 (per-point 调度器回调 _inspect_single_point) 仍走旧 _inspect_point:
    日志: step=1/3 截图 / step=2/3 AI / step=3/3 写入 (旧)
    仍查 get_latest + 调 decide + 调 _execute_action
    NOOP 时显示"step=3/3 写入失败" (旧措辞)
- 行为不一致: 首次走新代码, 后续走旧代码 → 需统一

BUG 35 修法 (王大人 7/8 11:25 拍板):
- main.py _inspect_single_point 函数 (line 217 附近)
- 把 `inspector._inspect_point(point, inspector._rules_cache)`
  改成 `inspector._inspect_point_phased([point], inspector._rules_cache)`
- 后续周期也走 BUG 32 pipeline (3 阶段: capture → AI → write) +
  BUG 34 简化覆盖 (阶段 3 不查 get_latest / 不调 decide / 不调 _execute_action)
- 不动 src/inspector.py / 其他 src 模块
- 不动 _inspect_point / _inspect_point_locked / _execute_action (完整保留)
- 不动 _inspect_point_phased (BUG 34 完整保留)
- 不动 6 Action 状态机类 Action
- 不动 BUG 18-34 修法

核心验证 (4 项, 缺一不可):
  1) _inspect_single_point 调 _inspect_point_phased 不是 _inspect_point
  2) per-point 调度回调走 pipeline 模式 (调用 _inspect_point_phased)
  3) 首次 (build_per_point_scheduler) + 后续 (_inspect_single_point) 行为一致
     (都调 _inspect_point_phased, 都传 list 类型 points)
  4) 现有 331 个测试全过 (回归保护)

铁律 (王大人 7/8 拍板, 绝对不能动):
  - ❌ 不动 src/inspector.py (BUG 34 已修, 不再动)
  - ❌ 不动 _inspect_point / _inspect_point_locked / _execute_action
  - ❌ 不动 _inspect_point_phased (BUG 34 完整保留)
  - ❌ 不动 feishu_business.py / feishu_api.py / feishu_constants.py
  - ❌ 不动 _sm.decide / get_latest_record_for_point_rule (保留不调)
  - ❌ 不动 6 Action 状态机类 Action
  - ❌ 不动 BUG 18-34 修法

部署 D:\\ai_inspection\\ 后:
  cd D:\\ai_inspection
  python -m pytest tests/test_bug35_cycle_unify.py -v
"""
from __future__ import annotations

import os
import sys
import threading
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from apscheduler.schedulers.blocking import BlockingScheduler

# 把项目根目录加到 sys.path (独立运行时不依赖 conftest)
_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.abspath(os.path.join(_HERE, ".."))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from src.config import (  # noqa: E402
    AIProviderConfig,
    AppConfig,
    FeishuConfig,
    FeishuTables,
    LoggingConfig,
    NotifierConfig,
    ScheduleConfig,
    ScreenshotConfig,
)
from src.feishu_constants import FIELDS as _F  # noqa: E402
from src.inspector import Inspector  # noqa: E402


# ─── Fixtures ──────────────────────────────────────────────


@pytest.fixture
def cfg() -> AppConfig:
    """最小可运行 AppConfig (与 test_bug27 / test_bug34 一致)"""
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
        site_name="测试地块",
        screenshot=ScreenshotConfig(
            source="camera",
            output_dir="/tmp/ai_inspection_test",
            timeout_sec=2.0,
        ),
        schedule=ScheduleConfig(
            interval_minutes=10,
            cycle_window_sec=30,
            default_point_freq_sec=300,
            min_point_freq_sec=10,
        ),
        notifier=NotifierConfig(enabled=False),
        logging=LoggingConfig(level="INFO"),
    )


@pytest.fixture
def inspector(cfg: AppConfig) -> Inspector:
    """预填 _rules_cache + _points_cache_by_id (供 _inspect_single_point 直接走 pipeline)"""
    feishu = MagicMock()
    feishu._cfg = cfg.feishu
    ai = MagicMock()
    rtsp = MagicMock()
    ins = Inspector(cfg, feishu, ai, rtsp)
    # 预填 _rules_cache
    ins._rules_cache = {
        "20260624003": {
            "record_id": "rec_rule",
            "fields": {
                _F.F_RULES_PROMPT: "test prompt",
                _F.F_RULES_RECORD_MODE: "仅违规",
                _F.F_RULES_AUTO: "",
            },
        },
    }
    # 预填 3 个点位 (供 _inspect_single_point 从 _points_cache_by_id 查得到)
    ins._points_cache = [
        {
            "record_id": f"pt_{i:03d}",
            "fields": {"频率": "60", "巡检规则": [{"number": "20260624003", "sequence": "1"}]},
        }
        for i in range(3)
    ]
    ins._points_cache_by_id = {p["record_id"]: p for p in ins._points_cache}
    return ins


@pytest.fixture
def scheduler() -> BlockingScheduler:
    sch = BlockingScheduler(timezone="Asia/Shanghai")
    yield sch
    try:
        sch.shutdown(wait=False)
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _reset_global_tick_first_run() -> None:
    """每个测试前后重置 _global_tick_first_run 标志, 避免跨测试污染。"""
    import main
    main._global_tick_first_run = True
    yield
    main._global_tick_first_run = True


# ─── 测试 1: _inspect_single_point 调 _inspect_point_phased (不是 _inspect_point) ───


def test_inspect_single_point_calls_phased_not_legacy(
    cfg: AppConfig, inspector: Inspector,
) -> None:
    """BUG 35 核心验证 1: _inspect_single_point 调 _inspect_point_phased 不是 _inspect_point

    验证:
    1) 调 _inspect_single_point 一次
    2) _inspect_point_phased 被调 1 次, 收到 list 类型 points (1 个元素)
    3) _inspect_point (旧方法) 完全不被调
    """
    from main import _inspect_single_point

    with patch.object(inspector, "_inspect_point_phased", return_value=1) as mock_phased:
        with patch.object(inspector, "_inspect_point", create=True) as mock_legacy:
            # 触发 per-point 调度器回调: 跑 1 个点位
            _inspect_single_point(inspector, "pt_000")

            # 1) _inspect_point_phased 被调 1 次
            assert mock_phased.call_count == 1, (
                f"BUG 35 复现: _inspect_point_phased 应被调 1 次, "
                f"实际 {mock_phased.call_count} 次 (后续周期仍走旧 _inspect_point)"
            )
            # 2) _inspect_point (旧) 完全不被调
            assert mock_legacy.call_count == 0, (
                f"BUG 35 复现: _inspect_point (旧) 应不被调, "
                f"实际调了 {mock_legacy.call_count} 次"
            )
            # 3) 调用参数验证: points 是 list, 长度 = 1, 内容是 pt_000
            call_args = mock_phased.call_args
            points_arg = call_args.args[0]  # 第一个位置参数
            rules_arg = call_args.args[1]  # 第二个位置参数
            assert isinstance(points_arg, list), (
                f"BUG 35: _inspect_point_phased 第一个参数应是 list, 实际 {type(points_arg)}"
            )
            assert len(points_arg) == 1, (
                f"BUG 35: _inspect_single_point 传 1 个点位, 实际 {len(points_arg)} 个"
            )
            assert points_arg[0]["record_id"] == "pt_000", (
                f"BUG 35: 应传 pt_000, 实际 {points_arg[0].get('record_id')}"
            )
            # 4) rules 是 inspector._rules_cache
            assert rules_arg is inspector._rules_cache, (
                f"BUG 35: 应传 inspector._rules_cache, 实际 {type(rules_arg)}"
            )


def test_inspect_single_point_passes_existing_rules_cache(
    cfg: AppConfig, inspector: Inspector,
) -> None:
    """BUG 35 验证: 规则缓存已存在时 (inspector._rules_cache 非空), 不会重新加载

    验证 _inspect_single_point 走 _inspect_point_phased 路径时
    直接复用 _rules_cache, 不调用 get_rules_by_codes。
    """
    from main import _inspect_single_point

    # _rules_cache 已存在, 不需要重新加载
    assert inspector._rules_cache is not None

    with patch.object(inspector, "_inspect_point_phased", return_value=1) as mock_phased:
        with patch("src.feishu_business.get_rules_by_codes") as mock_get_rules:
            _inspect_single_point(inspector, "pt_001")

            # 1) _inspect_point_phased 被调 1 次
            assert mock_phased.call_count == 1
            # 2) 规则缓存已存在 → 不调 get_rules_by_codes
            assert mock_get_rules.call_count == 0, (
                f"BUG 35 复现: 规则缓存已存在时, 不应调 get_rules_by_codes, "
                f"实际调了 {mock_get_rules.call_count} 次"
            )
            # 3) 传的 rules 仍是 inspector._rules_cache (同一个对象)
            assert mock_phased.call_args.args[1] is inspector._rules_cache


# ─── 测试 2: per-point 调度回调走 pipeline 模式 ───


def test_per_point_callback_uses_pipeline_path(
    cfg: AppConfig, inspector: Inspector,
) -> None:
    """BUG 35 验证 2: per-point 调度回调 (_inspect_single_point) 走 pipeline 模式

    验证当 _inspect_single_point 被 apscheduler 触发时,
    实际调用链是 _inspect_single_point → _inspect_point_phased
    而不是 _inspect_single_point → _inspect_point → _inspect_point_locked
    """
    from main import _inspect_single_point

    with patch.object(inspector, "_inspect_point_phased", return_value=1) as mock_phased:
        with patch.object(inspector, "_inspect_point", create=True) as mock_legacy:
            with patch.object(inspector, "_inspect_point_locked", create=True) as mock_locked:
                # 模拟 per-point 调度器触发
                _inspect_single_point(inspector, "pt_000")
                _inspect_single_point(inspector, "pt_001")
                _inspect_single_point(inspector, "pt_002")

                # 1) _inspect_point_phased 被调 3 次 (3 个点位)
                assert mock_phased.call_count == 3, (
                    f"BUG 35 复现: 3 个 per-point 回调应调 3 次 _inspect_point_phased, "
                    f"实际 {mock_phased.call_count} 次"
                )
                # 2) 旧 _inspect_point 一次也不调
                assert mock_legacy.call_count == 0
                # 3) 旧 _inspect_point_locked 一次也不调 (它的入口已绕过)
                assert mock_locked.call_count == 0, (
                    f"BUG 35 复现: _inspect_point_locked 不应被调, "
                    f"实际 {mock_locked.call_count} 次 (旧路径泄漏)"
                )


# ─── 测试 3: 首次 + 后续周期行为一致 (都用 _inspect_point_phased) ───


def test_first_and_subsequent_cycles_use_same_code_path(
    cfg: AppConfig, inspector: Inspector, scheduler: BlockingScheduler,
) -> None:
    """BUG 35 验证 3: 首次启动 (build_per_point_scheduler) + 后续周期 (_inspect_single_point)
    走同一个 pipeline 入口 _inspect_point_phased, 行为完全一致。

    这是 BUG 35 的核心铁律: 首次和后续周期的行为必须统一,
    否则会出现:
      - 首次: BUG 32 pipeline + BUG 34 简化 (新)
      - 后续: get_latest + decide + _execute_action (旧)
    两种行为交错运行, 日志和状态机不一致。
    """
    from main import build_per_point_scheduler

    points = [
        {
            "record_id": f"pt_{i:03d}",
            "fields": {"频率": "60", "巡检规则": [{"number": "20260624003", "sequence": "1"}]},
        }
        for i in range(3)
    ]
    # 把点位灌到 inspector 缓存
    inspector._points_cache = list(points)
    inspector._points_cache_by_id = {p["record_id"]: p for p in points}

    with patch.object(inspector, "_inspect_point_phased", return_value=1) as mock_phased:
        with patch.object(inspector, "_inspect_point", create=True) as mock_legacy:
            # 1) 首次启动: build_per_point_scheduler 应调 _inspect_point_phased
            new_scheduler = build_per_point_scheduler(inspector, points)
            try:
                # 2) 模拟后续周期: 调度器触发 _inspect_single_point 3 次
                from main import _inspect_single_point
                for p in points:
                    _inspect_single_point(inspector, p["record_id"])

                # 3) _inspect_point_phased 总共被调 1 + 3 = 4 次
                #    (首次 1 次 in build, 后续 3 次 in callbacks)
                assert mock_phased.call_count == 4, (
                    f"BUG 35 复现: 首次 (1) + 后续 (3) = 4 次 _inspect_point_phased, "
                    f"实际 {mock_phased.call_count} 次"
                )
                # 4) _inspect_point (旧) 一次也不调
                assert mock_legacy.call_count == 0, (
                    f"BUG 35 复现: 旧 _inspect_point 应完全不调, "
                    f"实际 {mock_legacy.call_count} 次 (行为不一致)"
                )
                # 5) 所有调用都传 list 类型 points
                for call in mock_phased.call_args_list:
                    points_arg = call.args[0]
                    assert isinstance(points_arg, list), (
                        f"BUG 35: 每次 _inspect_point_phased 调用都应传 list, "
                        f"实际 {type(points_arg)}"
                    )
            finally:
                try:
                    new_scheduler.shutdown(wait=False)
                except Exception:
                    pass


# ─── 测试 4: 完整 build_per_point_scheduler + per-point 调度全链路 (回归) ───


def test_per_point_scheduler_triggers_pipeline_callbacks(
    cfg: AppConfig, inspector: Inspector, scheduler: BlockingScheduler,
) -> None:
    """BUG 35 回归测试: per-point 调度器添加的 job 调用 _inspect_single_point 时
    100% 走 _inspect_point_phased, 没有走旧 _inspect_point 的可能。

    模拟场景:
      - build_per_point_scheduler 添加 3 个 per-point job
      - 每个 job 触发时调用 _inspect_single_point
      - _inspect_single_point 内部调 _inspect_point_phased, 调 1 次/点位
    """
    from main import build_per_point_scheduler, _inspect_single_point

    points = [
        {
            "record_id": f"pt_{i:03d}",
            "fields": {"频率": "60", "巡检规则": [{"number": "20260624003", "sequence": "1"}]},
        }
        for i in range(3)
    ]
    inspector._points_cache = list(points)
    inspector._points_cache_by_id = {p["record_id"]: p for p in points}

    with patch.object(inspector, "_inspect_point_phased", return_value=1) as mock_phased:
        with patch.object(inspector, "_inspect_point", create=True) as mock_legacy:
            new_scheduler = build_per_point_scheduler(inspector, points)
            try:
                # build_per_point_scheduler 自身已调 1 次 (首次触发全量点位)
                build_calls = mock_phased.call_count
                assert build_calls == 1, (
                    f"build_per_point_scheduler 首次应调 1 次 _inspect_point_phased, "
                    f"实际 {build_calls} 次"
                )
                # 重置计数, 准备统计后续 per-point 周期
                mock_phased.reset_mock()

                # 手动触发 3 个 per-point job 的回调
                for p in points:
                    _inspect_single_point(inspector, p["record_id"])

                # 1) 后续周期 _inspect_point_phased 被调 3 次 (3 个后续周期)
                assert mock_phased.call_count == 3, (
                    f"BUG 35 复现: 3 个 per-point 后续周期应调 3 次 _inspect_point_phased, "
                    f"实际 {mock_phased.call_count} 次"
                )
                # 2) _inspect_point (旧) 完全不被调
                assert mock_legacy.call_count == 0
                # 3) 每次调用的 points 列表都只含 1 个对应点位
                for i, call in enumerate(mock_phased.call_args_list):
                    points_arg = call.args[0]
                    assert len(points_arg) == 1
                    assert points_arg[0]["record_id"] == f"pt_{i:03d}", (
                        f"BUG 35: 第 {i+1} 次调用应传 pt_{i:03d}, "
                        f"实际 {points_arg[0]['record_id']}"
                    )
            finally:
                try:
                    new_scheduler.shutdown(wait=False)
                except Exception:
                    pass


# ─── 测试 5: 异常隔离 - 后续周期单点位失败不影响其他点位 (pipeline 行为继承) ───


def test_subsequent_cycle_exception_isolated(
    cfg: AppConfig, inspector: Inspector,
) -> None:
    """BUG 35 验证 5: 后续周期单点位异常时, _inspect_single_point 不抛到调度器

    WHY: _inspect_point_phased 内部已有 try/except 隔离 (BUG 32 修法),
    单点位失败不影响其他点位。_inspect_single_point 外层 try/except
    只需捕获 _inspect_point_phased 自身的异常 (例如配置错误),
    不应让 1 个点位的失败把整个调度器干掉。
    """
    from main import _inspect_single_point

    # 模拟 _inspect_point_phased 内部某点位失败但不抛
    def fake_phased(points, rules):
        # 内部已隔离: 单点位失败 return 0, 不抛
        return max(0, len(points) - 1)  # 假设 1 个失败, 返回成功的数量

    with patch.object(inspector, "_inspect_point_phased", side_effect=fake_phased) as mock_phased:
        # 调 3 次, 不应抛
        _inspect_single_point(inspector, "pt_000")
        _inspect_single_point(inspector, "pt_001")
        _inspect_single_point(inspector, "pt_002")

        # _inspect_point_phased 被调 3 次, 全部正常返回
        assert mock_phased.call_count == 3


def test_subsequent_cycle_catches_phased_exception(
    cfg: AppConfig, inspector: Inspector,
) -> None:
    """BUG 35 验证 6: _inspect_point_phased 自身异常 (如配置错误) 被 _inspect_single_point
    外层 try/except 捕获, 不让异常上抛到 apscheduler。
    """
    from main import _inspect_single_point

    # 模拟 _inspect_point_phased 抛异常 (例如 _rules_cache 类型错误)
    with patch.object(
        inspector, "_inspect_point_phased",
        side_effect=RuntimeError("simulated _inspect_point_phased failure"),
    ):
        # 不应抛 - 外层 try/except 应捕获
        try:
            _inspect_single_point(inspector, "pt_000")
        except Exception as e:
            pytest.fail(
                f"BUG 35 复现: _inspect_single_point 应捕获 _inspect_point_phased 异常, "
                f"但实际抛出 {type(e).__name__}: {e}"
            )


# ─── 测试 7: 点位不在缓存时, 走 _inspect_single_point 早退路径 (回归) ───


def test_point_not_in_cache_skips_silently(
    cfg: AppConfig, inspector: Inspector,
) -> None:
    """BUG 35 回归: 点位不在 _points_cache_by_id 时, _inspect_single_point 早退,
    不调 _inspect_point_phased (避免给一个不存在的点位跑全 pipeline)
    """
    from main import _inspect_single_point

    with patch.object(inspector, "_inspect_point_phased") as mock_phased:
        with patch.object(inspector, "_inspect_point", create=True) as mock_legacy:
            # 调一个不存在的点位
            _inspect_single_point(inspector, "pt_does_not_exist")

            # 1) _inspect_point_phased 完全不被调 (早退)
            assert mock_phased.call_count == 0, (
                f"BUG 35 复现: 点位不在缓存时, _inspect_point_phased 不应被调, "
                f"实际 {mock_phased.call_count} 次"
            )
            # 2) 旧 _inspect_point 也不被调
            assert mock_legacy.call_count == 0
