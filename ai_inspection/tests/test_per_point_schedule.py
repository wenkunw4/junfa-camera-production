"""Per-Point 调度测试（v2.3 任务 1：频率字段生效）

WHY: 王大人运维场景：地下车库 5min，大堂 30min。v2.2 用全局 10min 一刀切，
     导致配置 freq=300（5min）的点位被强制按 10min 跑。v2.3 必须为每个
     点位按 F_POINTS_FREQ 字段独立调度。

覆盖：
- parse_frequency 解析各种格式
- 最小频率限制
- 默认频率兜底
- per-point scheduler 构建
- 热重载触发 job 重建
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
from src.inspector import Inspector
from src.utils import ConfigError, parse_frequency


# ─── Fixture ────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _reset_global_tick_first_run() -> None:
    """BUG 19 修复后, 首次 _safe_global_tick 不重建, 只刷缓存。
    本文件的老测试 (test_hot_reload_rebuilds_jobs) 期待首次重建,
    所以在每个测试前重置标志为 False。新的 BUG 19 测试在独立文件里
    精确控制标志位, 不受影响。
    """
    import main
    main._global_tick_first_run = False
    yield
    main._global_tick_first_run = True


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
        schedule=ScheduleConfig(
            interval_minutes=10,
            cycle_window_sec=30,
            default_point_freq_sec=300,
            min_point_freq_sec=10,
        ),
        notifier=NotifierConfig(enabled=False),
        logging=LoggingConfig(level="INFO"),
    )


# ─── 任务 1.1: parse_frequency 各种格式 ──────────────────────


def test_parse_frequency_pure_number() -> None:
    """纯数字 → 秒"""
    assert parse_frequency("30") == 30
    assert parse_frequency("300") == 300
    assert parse_frequency("60") == 60
    assert parse_frequency("1") == 1


def test_parse_frequency_with_seconds_unit() -> None:
    """带 s/sec/second 单位"""
    assert parse_frequency("30s") == 30
    assert parse_frequency("30sec") == 30
    assert parse_frequency("30secs") == 30
    assert parse_frequency("30second") == 30
    assert parse_frequency("30seconds") == 30
    assert parse_frequency("30S") == 30  # 大小写不敏感


def test_parse_frequency_with_minutes_unit() -> None:
    """带 min/minute 单位"""
    assert parse_frequency("5min") == 300
    assert parse_frequency("5mins") == 300
    assert parse_frequency("1minute") == 60
    assert parse_frequency("2minutes") == 120
    assert parse_frequency("5MIN") == 300


def test_parse_frequency_with_hours_unit() -> None:
    """带 h/hr/hour 单位"""
    assert parse_frequency("1h") == 3600
    assert parse_frequency("1hr") == 3600
    assert parse_frequency("2hour") == 7200
    assert parse_frequency("1hours") == 3600
    assert parse_frequency("0.5h") == 1800  # 0.5 小时 = 30 分钟


def test_parse_frequency_with_whitespace() -> None:
    """前后空格可忽略"""
    assert parse_frequency("  30  ") == 30
    assert parse_frequency("  5min  ") == 300


def test_parse_frequency_numeric_input() -> None:
    """数字类型输入"""
    assert parse_frequency(30) == 30
    assert parse_frequency(300) == 300


# ─── 任务 1.2: parse_frequency 非法输入 ──────────────────────


def test_parse_frequency_invalid_negative() -> None:
    """负数 / 0 → ConfigError"""
    with pytest.raises(ConfigError, match="频率"):
        parse_frequency("-30")
    with pytest.raises(ConfigError, match="频率"):
        parse_frequency("0")


def test_parse_frequency_invalid_empty() -> None:
    """空 / None → ConfigError"""
    with pytest.raises(ConfigError, match="频率"):
        parse_frequency("")
    with pytest.raises(ConfigError, match="频率"):
        parse_frequency("   ")
    with pytest.raises(ConfigError, match="频率"):
        parse_frequency(None)


def test_parse_frequency_invalid_garbage() -> None:
    """乱码 → ConfigError"""
    with pytest.raises(ConfigError, match="频率"):
        parse_frequency("abc")
    with pytest.raises(ConfigError, match="频率"):
        parse_frequency("30x")  # x 不是合法单位
    with pytest.raises(ConfigError, match="频率"):
        parse_frequency("min5")  # 单位在前不合法


# ─── 任务 1.3: per-point scheduler 构建 ──────────────────────


def test_build_per_point_scheduler_creates_job_per_point(cfg: AppConfig) -> None:
    """每个点位 → 一个 job"""
    from main import build_per_point_scheduler

    feishu = MagicMock()
    ai = MagicMock()
    rtsp = MagicMock()
    inspector = Inspector(cfg, feishu, ai, rtsp)
    inspector._rules_cache = {}
    inspector._workorder_cache = set()

    points = [
        {"record_id": "rec_p1", "fields": {"频率": "60"}},
        {"record_id": "rec_p2", "fields": {"频率": "5min"}},
        {"record_id": "rec_p3", "fields": {"频率": "1h"}},
    ]
    scheduler = build_per_point_scheduler(inspector, points)

    try:
        jobs = scheduler.get_jobs()
        # 3 个点位 + 1 个全局兜底 = 4 个 job
        assert len(jobs) == 4
        job_ids = {j.id for j in jobs}
        assert "point_rec_p1" in job_ids
        assert "point_rec_p2" in job_ids
        assert "point_rec_p3" in job_ids
        assert "global_tick" in job_ids
    finally:
        try:
            scheduler.shutdown(wait=False)
        except Exception:
            pass


def test_build_per_point_scheduler_uses_correct_frequencies(cfg: AppConfig) -> None:
    """每个 job 的频率按点位 freq 字段独立设置"""
    from main import build_per_point_scheduler

    feishu = MagicMock()
    ai = MagicMock()
    rtsp = MagicMock()
    inspector = Inspector(cfg, feishu, ai, rtsp)
    inspector._rules_cache = {}
    inspector._workorder_cache = set()

    points = [
        {"record_id": "rec_p1", "fields": {"频率": "60"}},        # 60 秒
        {"record_id": "rec_p2", "fields": {"频率": "5min"}},      # 300 秒
    ]
    scheduler = build_per_point_scheduler(inspector, points)

    try:
        jobs_by_id = {j.id: j for j in scheduler.get_jobs()}
        # 验证间隔
        assert jobs_by_id["point_rec_p1"].trigger.interval.total_seconds() == 60
        assert jobs_by_id["point_rec_p2"].trigger.interval.total_seconds() == 300
    finally:
        try:
            scheduler.shutdown(wait=False)
        except Exception:
            pass


# ─── 任务 1.4: 最小频率强制 ──────────────────────


def test_min_freq_enforced(cfg: AppConfig) -> None:
    """频率 < min_point_freq_sec 时强制为 min_point_freq_sec"""
    from main import _resolve_point_frequency

    # 配置：min=10 秒
    point = {"record_id": "rec_p1", "fields": {"频率": "1"}}
    freq = _resolve_point_frequency(point, default_sec=300, min_sec=10)
    assert freq == 10

    point = {"record_id": "rec_p2", "fields": {"频率": "5"}}
    freq = _resolve_point_frequency(point, default_sec=300, min_sec=10)
    assert freq == 10


# ─── 任务 1.5: 全局兜底（无 freq 字段）──────────────────────


def test_global_fallback_for_missing_freq(cfg: AppConfig) -> None:
    """点位无 freq 字段 → 用 default_point_freq_sec"""
    from main import _resolve_point_frequency

    # 点位无 F_POINTS_FREQ
    point = {"record_id": "rec_p1", "fields": {}}
    freq = _resolve_point_frequency(point, default_sec=300, min_sec=10)
    assert freq == 300

    # 点位 F_POINTS_FREQ 为空字符串
    point = {"record_id": "rec_p2", "fields": {"频率": ""}}
    freq = _resolve_point_frequency(point, default_sec=600, min_sec=10)
    assert freq == 600


def test_global_fallback_for_invalid_freq_uses_default(cfg: AppConfig) -> None:
    """频率字段非法 → 用 default_point_freq_sec + 警告"""
    from main import _resolve_point_frequency

    # 非法格式
    point = {"record_id": "rec_p1", "fields": {"频率": "abc"}}
    freq = _resolve_point_frequency(point, default_sec=300, min_sec=10)
    assert freq == 300


# ─── 任务 1.6: 热重载触发 job 重建 ──────────────────────


def test_hot_reload_rebuilds_jobs(cfg: AppConfig) -> None:
    """revision 变化时移除所有 jobs 并按新点位重建"""
    from main import _safe_global_tick, build_per_point_scheduler

    feishu = MagicMock()
    feishu._cfg = cfg.feishu
    ai = MagicMock()
    rtsp = MagicMock()
    inspector = Inspector(cfg, feishu, ai, rtsp)
    inspector._rules_cache = {}
    inspector._workorder_cache = set()

    # 初始点位（2 个）
    initial_points = [
        {"record_id": "rec_p1", "fields": {"频率": "60"}},
        {"record_id": "rec_p2", "fields": {"频率": "300"}},
    ]
    scheduler = build_per_point_scheduler(inspector, initial_points)
    try:
        # 验证初始 jobs
        jobs_initial = {j.id for j in scheduler.get_jobs()}
        assert "point_rec_p1" in jobs_initial
        assert "point_rec_p2" in jobs_initial

        # 模拟点位表 revision 变化 + 加载到新点位（3 个）
        with patch(
            "src.inspector.get_table_revision",
            side_effect=[101, 5],  # 新点位 revision
        ):
            with patch(
                "main.get_active_points_for_units",
                return_value=[
                    {"record_id": "rec_p1", "fields": {"频率": "60"}},
                    {"record_id": "rec_p2", "fields": {"频率": "300"}},
                    {"record_id": "rec_p3", "fields": {"频率": "600"}},
                ],
            ) as mock_get_points:
                # 触发全局 tick
                _safe_global_tick(inspector, scheduler)

        # 验证：新 job rec_p3 被加入
        jobs_after = {j.id for j in scheduler.get_jobs()}
        assert "point_rec_p3" in jobs_after
        assert "point_rec_p1" in jobs_after
        assert "point_rec_p2" in jobs_after
        # 验证：get_active_points_for_units 被调用
        mock_get_points.assert_called_once()
        # 验证：revision 已更新
        assert inspector._point_table_revision == 101
    finally:
        try:
            scheduler.shutdown(wait=False)
        except Exception:
            pass


def test_hot_reload_no_change_no_rebuild(cfg: AppConfig) -> None:
    """revision 不变时不重建 jobs"""
    from main import _safe_global_tick, build_per_point_scheduler

    feishu = MagicMock()
    feishu._cfg = cfg.feishu
    ai = MagicMock()
    rtsp = MagicMock()
    inspector = Inspector(cfg, feishu, ai, rtsp)
    inspector._rules_cache = {}
    inspector._workorder_cache = set()
    # 预置 revision
    inspector._point_table_revision = 10
    inspector._rule_table_revision = 5
    inspector._points_cache = [
        {"record_id": "rec_p1", "fields": {"频率": "60"}},
    ]
    inspector._points_cache_by_id = {"rec_p1": inspector._points_cache[0]}

    points = [
        {"record_id": "rec_p1", "fields": {"频率": "60"}},
    ]
    scheduler = build_per_point_scheduler(inspector, points)
    try:
        # revision 不变（10, 5）
        with patch(
            "src.inspector.get_table_revision",
            side_effect=[10, 5],
        ):
            with patch(
                "main.get_active_points_for_units",
            ) as mock_get_points:
                _safe_global_tick(inspector, scheduler)
        # 验证：没调用 get_active_points_for_units
        mock_get_points.assert_not_called()
        # 验证：jobs 仍是初始 2 个（1 个点位 + 1 个 global）
        jobs = {j.id for j in scheduler.get_jobs()}
        assert "point_rec_p1" in jobs
        assert "global_tick" in jobs
        assert len(jobs) == 2
    finally:
        try:
            scheduler.shutdown(wait=False)
        except Exception:
            pass


# ─── 任务 1.7: 调度重建会清空 workorder 缓存后刷新 ──────────────


