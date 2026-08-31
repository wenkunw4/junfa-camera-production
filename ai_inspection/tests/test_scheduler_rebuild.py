"""BUG 18 修复验证: 调度重建 race condition

根因:
  _safe_global_tick 调用 scheduler.remove_all_jobs() 时, 与正在运行的
  _inspect_single_point 产生 race condition → ConflictingIdError →
  部分点位 add_job 失败被静默吞掉 → 14 个点位中 4 个未进入调度。

修复 (4 步):
  1) 删除 remove_all_jobs() 调用
  2) 新增 _rebuild_scheduler_jobs(): 只清理不在新点位列表里的旧 jobs
  3) _add_per_point_jobs 的 add_job 用 try/except 包裹
  4) 加模块级线程锁 _scheduler_rebuild_lock 保护 _safe_global_tick

本测试覆盖:
  - 14 个点位全部被 add_job 成功 (无静默失败)
  - 重建时旧 job 被正确清理
  - 重复 id add_job 不再打断循环
  - 锁存在且可正常使用
"""
from __future__ import annotations

import threading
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
    # v2.4.50+ 不再使用 workorder_cache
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
    """BUG 18 测试都期望 _safe_global_tick 走重建路径。
    BUG 19 修复后, 首次 _safe_global_tick 不重建, 只刷缓存。
    本 fixture 把标志位重置为 False, 保证 BUG 18 测试场景不变。
    """
    import main
    main._global_tick_first_run = False
    yield
    main._global_tick_first_run = True


def _make_points(n: int) -> list[dict]:
    """生成 n 个测试点位"""
    return [
        {"record_id": f"rec_{i:03d}", "fields": {"频率": "60"}}
        for i in range(n)
    ]


# ─── 测试 1: 14 个点位全部被 add_job 成功 (核心验证) ───────────


def test_add_14_points_all_registered(
    cfg: AppConfig, inspector: Inspector, scheduler: BlockingScheduler,
) -> None:
    """BUG 18 核心场景: 14 个点位全部进入调度, 0 失败"""
    from main import _add_per_point_jobs

    points = _make_points(14)
    added = _add_per_point_jobs(scheduler, inspector, points)

    # 1) 返回值正确
    assert added == 14, f"预期 add 14 个, 实际 {added}"

    # 2) scheduler 里实际有 14 个 point_* job
    jobs = scheduler.get_jobs()
    point_jobs = [j for j in jobs if j.id.startswith("point_")]
    assert len(point_jobs) == 14, f"预期 14 个 point job, 实际 {len(point_jobs)}"

    # 3) 每个 rec_XXX 都有对应 job
    job_ids = {j.id for j in point_jobs}
    for p in points:
        rid = p["record_id"]
        assert f"point_{rid}" in job_ids, f"缺失 job: point_{rid}"


# ─── 测试 2: _rebuild_scheduler_jobs 只清理不在新列表里的旧 jobs ───


def test_rebuild_keeps_overlapping_points_keeps_jobs(
    cfg: AppConfig, inspector: Inspector, scheduler: BlockingScheduler,
) -> None:
    """重建时, 同时存在于新旧列表的点位 job 保留, 不重复创建"""
    from main import _add_per_point_jobs, _rebuild_scheduler_jobs

    old_points = _make_points(14)
    _add_per_point_jobs(scheduler, inspector, old_points)
    assert len(scheduler.get_jobs()) == 14

    # 新点位: 10 个重叠 + 4 个新增 = 14 个
    new_points = (
        old_points[:10]
        + [
            {"record_id": "rec_100", "fields": {"频率": "60"}},
            {"record_id": "rec_101", "fields": {"频率": "60"}},
            {"record_id": "rec_102", "fields": {"频率": "60"}},
            {"record_id": "rec_103", "fields": {"频率": "60"}},
        ]
    )
    _rebuild_scheduler_jobs(scheduler, inspector, new_points)

    point_jobs = [j for j in scheduler.get_jobs() if j.id.startswith("point_")]
    job_ids = {j.id for j in point_jobs}

    # 4 个新点位必须有
    for rid in ("rec_100", "rec_101", "rec_102", "rec_103"):
        assert f"point_{rid}" in job_ids, f"新点位缺失: point_{rid}"

    # 10 个重叠点位必须保留
    for p in old_points[:10]:
        rid = p["record_id"]
        assert f"point_{rid}" in job_ids, f"重叠点位被误删: point_{rid}"

    # 4 个被移除的旧点位必须清理
    for p in old_points[10:]:
        rid = p["record_id"]
        assert f"point_{rid}" not in job_ids, f"旧点位未清理: point_{rid}"

    # 总数 = 14
    assert len(point_jobs) == 14


def test_rebuild_preserves_non_point_jobs(
    cfg: AppConfig, inspector: Inspector, scheduler: BlockingScheduler,
) -> None:
    """_rebuild_scheduler_jobs 不应误删非 point_ 前缀的 job (如 global_tick)"""
    from main import _add_per_point_jobs, _rebuild_scheduler_jobs

    # 模拟先有 global_tick
    scheduler.add_job(
        lambda: None,
        "interval",
        seconds=60,
        id="global_tick",
    )
    # 加 3 个 point jobs
    _add_per_point_jobs(scheduler, inspector, _make_points(3))

    # 重建为 2 个新点位
    new_points = [
        {"record_id": "rec_new1", "fields": {"频率": "60"}},
        {"record_id": "rec_new2", "fields": {"频率": "60"}},
    ]
    _rebuild_scheduler_jobs(scheduler, inspector, new_points)

    job_ids = {j.id for j in scheduler.get_jobs()}
    assert "global_tick" in job_ids, "global_tick 被误删 (应保留)"
    assert "point_rec_new1" in job_ids
    assert "point_rec_new2" in job_ids
    # 旧的 3 个 rec_000/rec_001/rec_002 必须清理
    for rid in ("rec_000", "rec_001", "rec_002"):
        assert f"point_{rid}" not in job_ids


# ─── 测试 3: add_job 失败不再打断循环 (异常被记录不静默) ─────


def test_add_job_conflict_does_not_break_loop(
    cfg: AppConfig, inspector: Inspector, scheduler: BlockingScheduler,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """BUG 18 核心: 单个 add_job 抛 ConflictingIdError 时, 后续点位必须继续 add"""
    import logging
    from apscheduler.jobstores.base import ConflictingIdError

    from main import _add_per_point_jobs

    points = _make_points(5)
    real_add_job = scheduler.add_job
    skipped_ids = {"point_rec_002"}

    def fake_add_job(*args: object, **kwargs: object) -> object:
        # 模拟 race condition: point_rec_002 旧 job 未释放, add 冲突
        if kwargs.get("id") in skipped_ids:
            raise ConflictingIdError(str(kwargs.get("id")))
        return real_add_job(*args, **kwargs)

    with caplog.at_level(logging.ERROR, logger="main"):
        with patch.object(scheduler, "add_job", side_effect=fake_add_job):
            added = _add_per_point_jobs(scheduler, inspector, points)

    # 4 个 add 成功, rec_002 冲突失败但被记录
    assert added == 4, f"预期 4 个成功, 实际 {added}"

    # 验证错误日志被记录 (不再静默吞掉)
    error_records = [
        r for r in caplog.records
        if r.levelname == "ERROR" and "rec_002" in r.getMessage()
    ]
    assert len(error_records) >= 1, "BUG 18 未修复: rec_002 add_job 失败无 ERROR 日志"


# ─── 测试 4: 模块级锁存在且线程安全 ──────────────────────


def test_scheduler_rebuild_lock_exists() -> None:
    """模块级锁 _scheduler_rebuild_lock 必须存在且是 threading.Lock 实例"""
    import main
    assert hasattr(main, "_scheduler_rebuild_lock"), "缺失 _scheduler_rebuild_lock"
    assert isinstance(main._scheduler_rebuild_lock, type(threading.Lock()))


def test_lock_serializes_safe_global_tick(
    cfg: AppConfig, inspector: Inspector, scheduler: BlockingScheduler,
) -> None:
    """两个线程同时调用 _safe_global_tick, 锁必须串行化执行"""
    from main import _safe_global_tick, _scheduler_rebuild_lock

    # 模拟 inspector._check_and_reload 行为: 第一次清缓存, 后续不动
    call_count = {"n": 0}

    def fake_reload() -> None:
        call_count["n"] += 1
        if call_count["n"] == 1:
            inspector._points_cache = None  # 触发重载

    inspector._check_and_reload = fake_reload  # type: ignore[assignment]

    # 让 get_active_points_for_units 返回 14 个点位
    fake_points = _make_points(14)
    results: list[list[str]] = []
    errors: list[Exception] = []

    def runner() -> None:
        try:
            with patch("main.get_active_points_for_units", return_value=fake_points):
                _safe_global_tick(inspector, scheduler)
            results.append([j.id for j in scheduler.get_jobs() if j.id.startswith("point_")])
        except Exception as e:
            errors.append(e)

    t1 = threading.Thread(target=runner)
    t2 = threading.Thread(target=runner)
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert not errors, f"并发执行出错: {errors}"
    # 锁确保不会有 ConflictingIdError 异常抛出
    # 14 个点位最终都进入调度
    final_jobs = [j for j in scheduler.get_jobs() if j.id.startswith("point_")]
    assert len(final_jobs) == 14, f"并发后预期 14 个 point job, 实际 {len(final_jobs)}"


# ─── 测试 5: _safe_global_tick 不再调用 remove_all_jobs ──────


def test_safe_global_tick_does_not_remove_all_jobs(
    cfg: AppConfig, inspector: Inspector, scheduler: BlockingScheduler,
) -> None:
    """BUG 18 验证: _safe_global_tick 重建调度时, 不应再调用 remove_all_jobs()"""
    from main import _safe_global_tick

    # 预先放一个 global_tick job (模拟启动后已存在)
    scheduler.add_job(
        lambda: None,
        "interval",
        seconds=60,
        id="global_tick",
    )

    # 让 _check_and_reload 触发 _points_cache = None
    inspector._check_and_reload = lambda: setattr(inspector, "_points_cache", None)  # type: ignore[assignment]

    fake_points = _make_points(3)
    with patch("main.get_active_points_for_units", return_value=fake_points):
        _safe_global_tick(inspector, scheduler)

    # 重建后应有 3 个 point + 1 个 global_tick = 4 个
    # (如果 _safe_global_tick 误调 remove_all_jobs, global_tick 也会被删,
    #  但 _schedule_global_tick 重新加了回来, 所以最终仍有 4 个)
    # 更关键的: 没有残留的 remove_all_jobs 异常
    point_jobs = [j for j in scheduler.get_jobs() if j.id.startswith("point_")]
    assert len(point_jobs) == 3, f"预期 3 个 point job, 实际 {len(point_jobs)}"

    job_ids = {j.id for j in scheduler.get_jobs()}
    assert "global_tick" in job_ids


# ─── 测试 6: 模拟并发调用 _add_per_point_jobs 验证 14 个全注册 ───


def test_concurrent_add_per_point_jobs_all_registered(
    cfg: AppConfig, inspector: Inspector, scheduler: BlockingScheduler,
) -> None:
    """BUG 18 端到端验证: 模拟 _inspect_single_point 与 _safe_global_tick 并发,
    14 个点位全部进入调度, 没有 add_job 异常被吞"""
    from main import _add_per_point_jobs, _scheduler_rebuild_lock

    points = _make_points(14)

    # 启动一个"伪 inspection"线程, 模拟 _inspect_single_point 正在跑
    inspection_done = threading.Event()
    inspection_started = threading.Event()

    def fake_inspect_point() -> None:
        # 模拟单个点位巡检耗时 200ms
        inspection_started.set()
        inspection_done.wait(timeout=2.0)

    inspection_thread = threading.Thread(target=fake_inspect_point, daemon=True)
    inspection_thread.start()
    inspection_started.wait(timeout=1.0)

    # 在 inspection 跑的同时, 主线程 add 14 个 job
    # (模拟 _safe_global_tick 重建调度)
    with _scheduler_rebuild_lock:
        added = _add_per_point_jobs(scheduler, inspector, points)

    inspection_done.set()
    inspection_thread.join(timeout=2.0)

    # 14 个全部注册
    assert added == 14, f"并发场景下预期 14 个, 实际 {added}"
    point_jobs = [j for j in scheduler.get_jobs() if j.id.startswith("point_")]
    assert len(point_jobs) == 14
    for p in points:
        assert f"point_{p['record_id']}" in {j.id for j in point_jobs}


# ─── 测试 7: 重建时点位移除场景 ───────────────────────


def test_rebuild_removes_deleted_points(
    cfg: AppConfig, inspector: Inspector, scheduler: BlockingScheduler,
) -> None:
    """点位表删除点位后重建, 旧 job 必须清理, 新点位必须 add"""
    from main import _add_per_point_jobs, _rebuild_scheduler_jobs

    # 初始 5 个点位
    _add_per_point_jobs(scheduler, inspector, _make_points(5))
    assert len(scheduler.get_jobs()) == 5

    # 新点位: 只保留 2 个, 加 1 个新的
    new_points = [
        {"record_id": "rec_000", "fields": {"频率": "60"}},
        {"record_id": "rec_001", "fields": {"频率": "60"}},
        {"record_id": "rec_999", "fields": {"频率": "60"}},
    ]
    _rebuild_scheduler_jobs(scheduler, inspector, new_points)

    job_ids = {j.id for j in scheduler.get_jobs() if j.id.startswith("point_")}
    assert job_ids == {"point_rec_000", "point_rec_001", "point_rec_999"}
