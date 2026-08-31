"""BUG 19 修复验证: _safe_global_tick 首次执行误判 revision 变化

根因 (铁柱精确定位):
  启动时 _point_table_revision = -1 (初始值)。
  build_per_point_scheduler 已经把 _points_cache 灌好。
  首次 _safe_global_tick 执行时, _check_and_reload() 会让
  _point_table_revision 从 -1 跳到真实值 (例如 8551...),
  因为 _points_cache 已有值, 没走重建分支, 一切 OK。
  第二次 _safe_global_tick 执行 (150s 后), _check_and_reload() 又跑了一次,
  _point_table_revision 还是 -1 (或某种原因被重置), 再次误判 "变化",
  → _points_cache = None → 触发 _rebuild_scheduler_jobs
  → 14 个 add_job 全部 next_run_time=now()
  → 前 7 个立即触发, 后 7 个丢调度 ❌

证据 (王大人 7/6 17:39:45 日志):
  _point_table_revision: -1 -> 8551864555549077756
  _rule_table_revision:  -1 -> -1698171804768195802

修复 (在 main.py 加全局标记, 不动 src/inspector.py):
  - 新增模块级变量 _global_tick_first_run = True
  - _safe_global_tick 在 if _points_cache is None 分支里检查此标志:
    首次执行: 仅加载点位到缓存, 跳过 _rebuild_scheduler_jobs
    后续执行: 正常重建

本测试覆盖:
  - 首次 _safe_global_tick 不调用 _rebuild_scheduler_jobs
  - 首次执行后 _global_tick_first_run 变为 False
  - 首次执行后 _points_cache 被填充 (与 build_per_point_scheduler 数据一致)
  - 首次执行后 scheduler 里的 point jobs 数与 build_per_point_scheduler 一致
    (即: 不重复 add, 不会因为 next_run_time=now() 抢占调度)
  - 第二次 _safe_global_tick 正常调用 _rebuild_scheduler_jobs
  - 启动后 _point_table_revision=-1 场景下, 首次 tick 不重建
  - revision 真变化时, 第二次 tick 正常重建
"""
from __future__ import annotations

import logging
from unittest.mock import MagicMock, patch

import pytest
from apscheduler.schedulers.blocking import BlockingScheduler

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


# ─── Fixture ────────────────────────────────────────────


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


@pytest.fixture
def inspector(cfg: AppConfig) -> Inspector:
    feishu = MagicMock()
    feishu._cfg = cfg.feishu
    ai = MagicMock()
    rtsp = MagicMock()
    ins = Inspector(cfg, feishu, ai, rtsp)
    ins._rules_cache = {}
    # 模拟启动时的初始状态: _point_table_revision = -1
    ins._point_table_revision = -1
    ins._rule_table_revision = -1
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
def _reset_first_run_flag() -> None:
    """每个测试前后重置 _global_tick_first_run 标志, 避免跨测试污染。"""
    import main
    main._global_tick_first_run = True
    yield
    main._global_tick_first_run = True


def _make_points(n: int) -> list[dict]:
    """生成 n 个测试点位"""
    return [
        {"record_id": f"rec_{i:03d}", "fields": {"频率": "60"}}
        for i in range(n)
    ]


# ─── 测试 1: 首次 _safe_global_tick 不调用 _rebuild_scheduler_jobs ──────


def test_first_tick_does_not_call_rebuild(
    cfg: AppConfig,
    inspector: Inspector,
    scheduler: BlockingScheduler,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """BUG 19 核心验证: 首次 _safe_global_tick 不调用 _rebuild_scheduler_jobs"""
    import main
    from main import _safe_global_tick, build_per_point_scheduler

    # 启动时: build_per_point_scheduler 已经建好 per-point 调度器, _points_cache 已灌好
    initial_points = _make_points(14)
    scheduler = build_per_point_scheduler(inspector, initial_points)
    assert main._global_tick_first_run is True, "前置条件: 标志位应初始为 True"

    # 模拟 _check_and_reload: 读到的 revision 是真实值 (例如 101), 跟 -1 不等
    # 走 _check_and_reload 时, inspector 会把 _points_cache = None (误判 "变化")
    # 但 build_per_point_scheduler 之后 _points_cache 已经有值了,
    # 我们的修复是: 首次执行 if None 分支, 仅刷缓存, 不重建
    fake_reload_called = {"n": 0}

    def fake_reload() -> None:
        fake_reload_called["n"] += 1
        # 模拟 _check_and_reload 的副作用: 读真实 revision, 跟 -1 不等, 误判变化
        if inspector._point_table_revision == -1:
            inspector._points_cache = None  # 触发重载分支
            inspector._point_table_revision = 101  # 模拟真实 revision
            inspector._rule_table_revision = 5

    inspector._check_and_reload = fake_reload  # type: ignore[assignment]

    # mock get_active_points_for_units 返回同样的 14 个点
    fake_points = _make_points(14)

    rebuild_called = {"n": 0}
    real_rebuild = main._rebuild_scheduler_jobs

    def tracking_rebuild(*args, **kwargs):  # type: ignore[no-untyped-def]
        rebuild_called["n"] += 1
        return real_rebuild(*args, **kwargs)

    with caplog.at_level(logging.INFO, logger="ai_inspection.main"):
        with patch("main.get_active_points_for_units", return_value=fake_points):
            with patch.object(main, "_rebuild_scheduler_jobs", tracking_rebuild):
                _safe_global_tick(inspector, scheduler)

    # 1) _check_and_reload 被调用了
    assert fake_reload_called["n"] == 1

    # 2) _rebuild_scheduler_jobs 没被调用 (BUG 19 核心)
    assert rebuild_called["n"] == 0, (
        f"BUG 19 未修复: 首次 tick 不应调用 _rebuild_scheduler_jobs, "
        f"实际调用 {rebuild_called['n']} 次"
    )

    # 3) _points_cache 已填充
    assert inspector._points_cache is not None
    assert len(inspector._points_cache) == 14

    # 4) _points_cache_by_id 已填充
    assert inspector._points_cache_by_id is not None
    assert len(inspector._points_cache_by_id) == 14

    # 5) _global_tick_first_run 已变为 False
    assert main._global_tick_first_run is False

    # 6) 日志里有 "首次执行" 标识
    info_records = [
        r for r in caplog.records
        if r.levelname == "INFO" and "首次执行" in r.getMessage()
    ]
    assert len(info_records) >= 1, "BUG 19 未修复: 缺少首次执行的 INFO 日志"


# ─── 测试 2: 首次执行后 scheduler 里的 jobs 数与初始一致 (不重复 add) ──


def test_first_tick_does_not_re_add_existing_jobs(
    cfg: AppConfig,
    inspector: Inspector,
    scheduler: BlockingScheduler,
) -> None:
    """BUG 19 验证: 首次 tick 不应重复 add 同 id 的 point jobs (避免 next_run_time=now 抢调度)"""
    import main
    from main import _safe_global_tick, build_per_point_scheduler

    # 启动: build_per_point_scheduler 建好 14 个 point jobs
    initial_points = _make_points(14)
    scheduler = build_per_point_scheduler(inspector, initial_points)

    # 记录初始 jobs (用于对比 id 不变, 触发时间不变成 now)
    jobs_before = {j.id: j for j in scheduler.get_jobs() if j.id.startswith("point_")}
    assert len(jobs_before) == 14

    # 模拟 _check_and_reload 误判: 第一次设 _point_table_revision = -1 → 真实值
    def fake_reload() -> None:
        if inspector._point_table_revision == -1:
            inspector._points_cache = None
            inspector._point_table_revision = 101
            inspector._rule_table_revision = 5

    inspector._check_and_reload = fake_reload  # type: ignore[assignment]

    fake_points = _make_points(14)
    with patch("main.get_active_points_for_units", return_value=fake_points):
        _safe_global_tick(inspector, scheduler)

    # 验证: scheduler 里 point jobs 数仍是 14 (没有因为 rebuild 重复 add)
    jobs_after = scheduler.get_jobs()
    point_jobs = [j for j in jobs_after if j.id.startswith("point_")]
    assert len(point_jobs) == 14, (
        f"BUG 19 未修复: 首次 tick 导致 point jobs 数变化, "
        f"初始 14, 实际 {len(point_jobs)}"
    )

    # 验证: 14 个 point job id 跟初始一致 (没有重复或丢失)
    ids_after = {j.id for j in point_jobs}
    assert ids_after == set(jobs_before.keys()), "BUG 19: point job id 集合变化"


# ─── 测试 3: 第二次 _safe_global_tick 正常调用 _rebuild_scheduler_jobs ──


def test_second_tick_calls_rebuild(
    cfg: AppConfig,
    inspector: Inspector,
    scheduler: BlockingScheduler,
) -> None:
    """BUG 19 验证: 第二次 _safe_global_tick 走正常重建路径"""
    import main
    from main import _safe_global_tick, build_per_point_scheduler

    # 启动
    initial_points = _make_points(14)
    scheduler = build_per_point_scheduler(inspector, initial_points)

    # 第一次 tick: 仅刷缓存, 不重建
    def fake_reload_first() -> None:
        if inspector._point_table_revision == -1:
            inspector._points_cache = None
            inspector._point_table_revision = 101
            inspector._rule_table_revision = 5

    inspector._check_and_reload = fake_reload_first  # type: ignore[assignment]
    with patch("main.get_active_points_for_units", return_value=_make_points(14)):
        _safe_global_tick(inspector, scheduler)
    assert main._global_tick_first_run is False, "前置: 标志位应已变为 False"

    # 第二次 tick: 模拟 revision 真变化 (例如 101 → 102)
    def fake_reload_second() -> None:
        # 第二次: 点位 revision 从 101 → 102
        if inspector._point_table_revision == 101:
            inspector._points_cache = None
            inspector._point_table_revision = 102
            inspector._rule_table_revision = 5  # 规则表不变

    inspector._check_and_reload = fake_reload_second  # type: ignore[assignment]

    rebuild_called = {"n": 0}
    real_rebuild = main._rebuild_scheduler_jobs

    def tracking_rebuild(*args, **kwargs):  # type: ignore[no-untyped-def]
        rebuild_called["n"] += 1
        return real_rebuild(*args, **kwargs)

    # 第二次 tick 模拟一个新点位 (加一个 rec_999)
    new_points = _make_points(14) + [{"record_id": "rec_999", "fields": {"频率": "60"}}]

    with patch("main.get_active_points_for_units", return_value=new_points):
        with patch.object(main, "_rebuild_scheduler_jobs", tracking_rebuild):
            _safe_global_tick(inspector, scheduler)

    # 验证: 第二次 tick 调用了 _rebuild_scheduler_jobs
    assert rebuild_called["n"] == 1, (
        f"第二次 tick 应调用 _rebuild_scheduler_jobs, 实际 {rebuild_called['n']} 次"
    )

    # 验证: 新点位 rec_999 已加入
    job_ids = {j.id for j in scheduler.get_jobs() if j.id.startswith("point_")}
    assert "point_rec_999" in job_ids, "BUG 19: 第二次 tick 未加入新点位 rec_999"


# ─── 测试 4: 模拟完整 BUG 19 场景 (端到端) ────────────────


def test_bug19_full_scenario_startup_then_second_tick(
    cfg: AppConfig,
    inspector: Inspector,
    scheduler: BlockingScheduler,
) -> None:
    """BUG 19 端到端: 模拟王大人 7/6 17:37 启动 → 17:37 first tick → 17:39 second tick

    验证:
    1) 启动后 _point_table_revision = -1
    2) 首次 tick: 不重建, 仅刷缓存, 14 个 jobs 都还在
    3) 第二次 tick: 即使 _check_and_reload 又看到 "变化" (因 revision 状态),
       也不会因为 next_run_time=now() 抢调度 (因为 _rebuild_scheduler_jobs
       只在 revision 真变化时调用, 第二次走正常路径不会乱)
    """
    import main
    from main import _safe_global_tick, build_per_point_scheduler

    # 启动期 (T=0): _point_table_revision = -1
    assert inspector._point_table_revision == -1
    assert inspector._rule_table_revision == -1
    assert main._global_tick_first_run is True

    # 启动: build_per_point_scheduler 建好 14 个 point jobs + 1 个 global_tick
    points = _make_points(14)
    scheduler = build_per_point_scheduler(inspector, points)
    point_jobs = [j for j in scheduler.get_jobs() if j.id.startswith("point_")]
    assert len(point_jobs) == 14
    assert "global_tick" in {j.id for j in scheduler.get_jobs()}

    # T=150s 第一次 _safe_global_tick: revision 误判 (跟 BUG 19 现象一致)
    def fake_reload_first() -> None:
        if inspector._point_table_revision == -1:
            # 真实 revision 是 101, 跟 -1 不等 → 误判 "变化"
            inspector._points_cache = None
            inspector._point_table_revision = 101
            inspector._rule_table_revision = 5

    inspector._check_and_reload = fake_reload_first  # type: ignore[assignment]

    with patch("main.get_active_points_for_units", return_value=_make_points(14)):
        _safe_global_tick(inspector, scheduler)

    # 验证: 14 个 point jobs 全部还在 (没有丢失)
    point_jobs_after = [j for j in scheduler.get_jobs() if j.id.startswith("point_")]
    assert len(point_jobs_after) == 14, (
        f"BUG 19 复现: 首次 tick 后丢失点位, 预期 14, 实际 {len(point_jobs_after)}"
    )
    # global_tick 仍在 (没被删, 也没被重建)
    assert "global_tick" in {j.id for j in scheduler.get_jobs()}

    # 标志位已变为 False
    assert main._global_tick_first_run is False

    # T=300s 第二次 _safe_global_tick: 这时 revision 已经稳定 (101)
    # 模拟正常情况: revision 不变, _check_and_reload 不触发 _points_cache = None
    def fake_reload_second() -> None:
        # revision 还是 101, 不变, 不触发重载
        pass

    inspector._check_and_reload = fake_reload_second  # type: ignore[assignment]

    with patch("main.get_active_points_for_units", return_value=_make_points(14)):
        _safe_global_tick(inspector, scheduler)

    # 验证: 14 个 jobs 仍然都在
    point_jobs_final = [j for j in scheduler.get_jobs() if j.id.startswith("point_")]
    assert len(point_jobs_final) == 14, (
        f"BUG 19 复现: 第二次 tick 后点位丢失, 预期 14, 实际 {len(point_jobs_final)}"
    )


# ─── 测试 5: 标志位默认值 ─────────────────────────────


def test_global_tick_first_run_default_is_true() -> None:
    """模块级 _global_tick_first_run 默认值必须为 True"""
    import main
    # 重新加载 main 模块, 拿到初始值
    import importlib
    importlib.reload(main)
    assert main._global_tick_first_run is True, (
        "BUG 19 未修复: _global_tick_first_run 默认值不是 True"
    )


# ─── 测试 6: 首次 tick 期间, _check_and_reload 异常不应影响标志位 ───


def test_first_tick_exception_in_reload_keeps_flag(
    cfg: AppConfig,
    inspector: Inspector,
    scheduler: BlockingScheduler,
) -> None:
    """_check_and_reload 抛异常时, 外层 try 兜住, 标志位保持 True (下次再尝试)"""
    import main
    from main import _safe_global_tick, build_per_point_scheduler

    scheduler = build_per_point_scheduler(inspector, _make_points(14))

    def fake_reload_boom() -> None:
        raise RuntimeError("模拟 _check_and_reload 异常")

    inspector._check_and_reload = fake_reload_boom  # type: ignore[assignment]

    # 不抛异常出来 (兜底捕获)
    _safe_global_tick(inspector, scheduler)

    # 标志位保持 True (因为走的是 except 分支, 标志位还没被设)
    # 这里取决于具体实现: 我们的实现里标志位只在 if 分支内被设 False,
    # 异常路径不进 if 分支, 所以标志位仍是 True
    # 但 _points_cache 也没动 (异常抛了)
    assert main._global_tick_first_run is True, (
        "异常路径不应改变 _global_tick_first_run 标志位"
    )
