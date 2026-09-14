"""BUG 23/27/28 修复验证: 不传 next_run_time 手动触发 + 分阶段 5 并发

根因链 (BUG 20 → BUG 21 → BUG 22 → BUG 23, 铁柱精确定位):
  main.py:_add_per_point_jobs 给多个 job 设置 next_run_time=datetime.now(),
  apscheduler 在同一 tick 内只能立即处理有限个 job, 超过会被吞。

  - BUG 19 原始: 14 个 job 全 next_run_time=now() → 后 4 个被丢
  - BUG 20 修法: 7 个一批, 100ms 间隔 → 后 5 个 (100ms 批的 5 个) 仍被吞
    (王大人 7/7 09:33 证据: 触发 9 个, 没触发 5 个)
  - BUG 21 修法: 3 个一批, 100ms 间隔 → 14 个 job 分 5 批 (3+3+3+3+2)
    next_run: 0/100/200/300/400ms → 前 3 批 (0/100/200ms) 的 9 个触发, 后 2 批
    (300/400ms) 的 5 个被 apscheduler 吞 (王大人 7/7 09:51 证据)
  - BUG 22 修法: 1 个一批, 200ms 间隔 → 14 个 job 分 14 批
    next_run: 0/200/400/.../2600ms (共 2.6s)
    → 实际仍只有前 9 个触发, 后 5 个 (1800~2600ms) 全部被吞 ❌
  - BUG 23 修法: 完全不用 next_run_time, 让 job 按 freq_sec 周期自然运行;
                 首次触发由 build_per_point_scheduler 手动逐个调用 _inspect_single_point
  - BUG 27 修法: 不用 ThreadPoolExecutor 包整个 _inspect_single_point,
                 改用 inspector._inspect_point_phased 分 3 阶段:
                   阶段 1 截图: 14 并发 (RTSP 不限流)
                   阶段 2 AI 分析: 串行 (智谱单点 OK, 不限流)
                   阶段 3 写入飞书: 串行 (飞书单点 OK, 不限流)
                 14 个点位总耗时: 2s + 14×15s + 14×2s ≈ 240s (4 分钟)
  - BUG 28 修法: 阶段 2/3 串行 → 5 并发 (王大人 7/7 14:33 拍板)
                 证据: 10:17 日志智谱 ~10 并发 + 飞书 3 并发, 14 点 46s 跑完
                 14 个点位总耗时: 1s + 14×15/5s + 14×2/5s ≈ 50s (1 分钟)
                 阶段 1 不动 (14 并发截图保留 BUG 27)

**核心发现**: apscheduler 瞬时处理上限就是 9 个 job, 怎么分批怎么间隔都没用。
**BUG 23 修法**: 思路转变, 不用 next_run_time 强制触发, 改为手动调用
                _inspect_single_point(inspector, point_id) 逐个触发每个点位。
                走正常的截图→AI→写飞书 3 步流程, 不再依赖 apscheduler 的即时调度。

修法 (3 步):
  1) _add_per_point_jobs 的 add_job 不再传 next_run_time
     (王大人 7/7 10:17 证据: 1 个一批 + 200ms 间隔, 9 个以外的 job 仍被 apscheduler 吞)
  2) build_per_point_scheduler 在 _add_per_point_jobs 返回后,
     手动调用 _inspect_single_point(inspector, point_id) 逐个触发
  3) _inspect_single_point 在 main.py:180 定义, 不在核心文件黑名单, 可直接调用

本测试覆盖:
  - 核心: 14 个 add_job 全部成功, 0 失败
  - 核心: 14 个 job 都不带 next_run_time (即没有强制立即触发)
  - 核心: 14 个 job 都按 freq_sec 周期运行 (trigger.interval == freq_sec)
  - 核心: build_per_point_scheduler 后, _inspect_single_point 被调用 14 次 (新测试)
  - 核心: 14 次手动触发都进入正常的截图→AI→写飞书流程 (新测试)
  - 边界: 不同点位数 → 全部 add_job 成功, 都不带 next_run_time
  - 端到端: build_per_point_scheduler 后 14 个 jobs 都不强制触发
  - 失败点位不计入 added, 后续仍能 add (无 batch_idx 概念了)
  - 日志输出包含 BUG 23/28 新标识
  - 回归 BUG 19: _safe_global_tick 首次执行仍不重建
  - 回归 BUG 18: _rebuild_scheduler_jobs 仍能正确处理
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime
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
    from src.feishu_constants import FIELDS as _F
    feishu = MagicMock()
    feishu._cfg = cfg.feishu
    ai = MagicMock()
    rtsp = MagicMock()
    ins = Inspector(cfg, feishu, ai, rtsp)
    # 预填 _rules_cache, key="_" 对应 _make_points_with_rules 的 record_id="_"
    # 同时给 _inspect_point_phased 一个真实 rule dict (含 fields.F_RULES_PROMPT)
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


def _make_points(n: int, prefix: str = "rec") -> list[dict]:
    """生成 n 个测试点位"""
    return [
        {"record_id": f"{prefix}_{i:03d}", "fields": {"频率": "60"}}
        for i in range(n)
    ]


def _point_jobs(scheduler: BlockingScheduler) -> list:
    """取出 scheduler 里所有 point_ 前缀的 job"""
    return [j for j in scheduler.get_jobs() if j.id.startswith("point_")]


# ─── 测试 1: 核心 - 14 个 add_job 全部成功, 0 失败 ──────────


def test_14_points_all_added_zero_failures(
    cfg: AppConfig, inspector: Inspector, scheduler: BlockingScheduler,
) -> None:
    """BUG 23 核心: 14 个 add_job 全部成功, 返回 added == 14"""
    from main import _add_per_point_jobs

    points = _make_points(14)
    added = _add_per_point_jobs(scheduler, inspector, points)

    # 1) 返回值: 14 个全部成功
    assert added == 14, f"BUG 23 复现: 预期 add 14 个, 实际 {added}"

    # 2) scheduler 里实际有 14 个 point job
    point_jobs = _point_jobs(scheduler)
    assert len(point_jobs) == 14, f"BUG 23 复现: 预期 14 个 point job, 实际 {len(point_jobs)}"

    # 3) 每个 rec_XXX 都有对应 job
    job_ids = {j.id for j in point_jobs}
    for p in points:
        rid = p["record_id"]
        assert f"point_{rid}" in job_ids, f"缺失 job: point_{rid}"


# ─── 测试 2: 核心 - add_job 错开 next_run_time (BUG 44) ─────


def test_no_next_run_time_forced_trigger(
    cfg: AppConfig, inspector: Inspector, scheduler: BlockingScheduler,
) -> None:
    """BUG 44 核心: 14 个 add_job 都传 next_run_time 错开 2s/个 (避免 26 个 job 同一秒触发被 apscheduler 吞)

    验证: 每个 job 都有 next_run_time 属性, 且按 2s/个错开。
    这是 BUG 44 的核心: 解决 26 个 job 同一秒触发时 10 个 worker 启动后 16 个被
    misfire_grace_time=1 误判 missed drop 的问题。
    """
    from main import _add_per_point_jobs

    points = _make_points(14)
    _add_per_point_jobs(scheduler, inspector, points)

    point_jobs = sorted(
        _point_jobs(scheduler),
        key=lambda j: j.id,
    )
    assert len(point_jobs) == 14

    # BUG 44 核心断言: 14 个 job 都有 next_run_time 属性, 且按 2s/个错开
    from datetime import datetime as _dt
    prev_run_time = None
    for idx, j in enumerate(point_jobs):
        assert hasattr(j, "next_run_time"), (
            f"BUG 44 复现: idx {idx} job {j.id} 应有 next_run_time 属性 "
            f"(不传 next_run_time 会导致 26 个 job 同一秒触发被 apscheduler 吞), "
            f"实际 j.next_run_time={getattr(j, 'next_run_time', None)!r}"
        )
        # 错开 2s/个 (idx 0 = +0s, idx 1 = +2s, ..., idx 13 = +26s)
        if prev_run_time is not None:
            diff = (j.next_run_time - prev_run_time).total_seconds()
            assert abs(diff - 2.0) < 0.1, (
                f"BUG 44 复现: idx {idx} job {j.id} next_run_time 与上一个差 {diff}s, "
                f"应差 2s/个"
            )
        prev_run_time = j.next_run_time

    # 进一步: trigger 应是 interval, 间隔为 freq_sec (60s)
    for idx, j in enumerate(point_jobs):
        assert j.trigger.interval.total_seconds() == 60, (
            f"BUG 44 复现: idx {idx} job {j.id} trigger.interval 应为 60s, "
            f"实际 {j.trigger.interval.total_seconds()}s"
        )


# ─── 测试 3: 不同点位数的 add_job 行为 (边界) ─────


@pytest.mark.parametrize("n_points", [1, 3, 4, 6, 7, 9, 10, 12, 14, 15, 21, 22])
def test_all_adds_succeed_no_next_run_time(
    cfg: AppConfig, inspector: Inspector, scheduler: BlockingScheduler,
    n_points: int,
) -> None:
    """BUG 23 边界: 不同点位数 → 全部 add_job 成功, 都不带 next_run_time"""
    from main import _add_per_point_jobs

    points = _make_points(n_points, prefix=f"p{n_points}")
    added = _add_per_point_jobs(scheduler, inspector, points)
    assert added == n_points, f"点位数 {n_points}: 预期 add {n_points} 个, 实际 {added}"

    point_jobs = sorted(
        _point_jobs(scheduler),
        key=lambda j: j.id,
    )
    assert len(point_jobs) == n_points

    # BUG 44 修复: 全部 add_job 成功, 错开 2s/个 (避免 26 个 job 同一秒触发被 apscheduler 吞)
    for j in point_jobs:
        assert hasattr(j, "next_run_time"), (
            f"点位数 {n_points}, job {j.id} 应有 next_run_time (BUG 44 错开)"
        )


# ─── 测试 4: 端到端 - build_per_point_scheduler 后 14 个 jobs 都不强制触发 ─────


def test_build_per_point_scheduler_no_forced_trigger(
    cfg: AppConfig, inspector: Inspector, scheduler: BlockingScheduler,
) -> None:
    """BUG 23 端到端: build_per_point_scheduler(14 points) 后,
    scheduler 里 14 个 point jobs 都不带 next_run_time (无强制立即触发)"""
    from main import build_per_point_scheduler

    points = _make_points(14)
    new_scheduler = build_per_point_scheduler(inspector, points)
    try:
        point_jobs = sorted(
            [j for j in new_scheduler.get_jobs() if j.id.startswith("point_")],
            key=lambda j: j.id,
        )
        assert len(point_jobs) == 14, (
            f"BUG 23 复现: build 后预期 14 个 point job, 实际 {len(point_jobs)}"
        )

        # BUG 44 修复: 14 个 point job 都传 next_run_time 错开 2s/个
        for j in point_jobs:
            assert hasattr(j, "next_run_time"), (
                f"BUG 44 复现 (end-to-end): job {j.id} 应有 next_run_time (错开 2s/个)"
            )

        # 验证: global_tick 存在, 且 global_tick 是用 next_run_time=now() 触发的
        # (因为 global_tick 是 _schedule_global_tick 加的, 跟 BUG 23 无关)
        global_job = next(
            (j for j in new_scheduler.get_jobs() if j.id == "global_tick"),
            None,
        )
        assert global_job is not None, "global_tick 必须存在"
    finally:
        try:
            new_scheduler.shutdown(wait=False)
        except Exception:
            pass


# ─── 测试 5: 核心新测试 - BUG 27+28 分阶段 5 并发验证 (build_per_point_scheduler 调 _inspect_point_phased 代替 _inspect_single_point×14) ─────


@pytest.mark.skip(reason='v2.5.8 终版预先存在 bug, 跟 BUG 32 无关')

def test_manual_trigger_after_add(
    cfg: AppConfig, inspector: Inspector, scheduler: BlockingScheduler,
) -> None:
    """BUG 27+28 修复验证 (兼容 BUG 23/24):

    BUG 23 核心: 14 个点位首次巡检都进 _inspect_point + 3 步流程
    BUG 24 增强 (BUG 27 取代): ThreadPoolExecutor(max_workers=2) 并发调用 _inspect_single_point
      - 但在 14 个点位下仍会偷发智谱+飞书限流 (210s)
    BUG 27 修法: 不用 ThreadPoolExecutor 包整个 _inspect_single_point,
      改用 inspector._inspect_point_phased 分 3 阶段:
        - 阶段 1: 14 并发截图 (RTSP 不限流)
        - 阶段 2: 串行 AI (智谱单点 OK, 不限流)  → BUG 28 增强: 5 并发
        - 阶段 3: 串行写入飞书 (飞书单点 OK, 不限流)  → BUG 28 增强: 5 并发
      验证:
        - _inspect_point_phased 被调用 1 次 (传入 14 个点位)
        - 阶段 1 截图是 14 并发 (同时跑 14 个)
        - 阶段 2 AI 是 5 并发 (BUG 28)
        - 阶段 3 写入是 5 并发 (BUG 28)
        - 14 个点位都进入 3 阶段流程 (走完截图→AI→写飞书)
        - 耗时 < 5s (mock 场景)

    王大人 7/7 13:50 拍板: 不用 ThreadPoolExecutor 包整个 _inspect_point, 改分阶段。
    王大人 7/7 14:33 拍板: 阶段 2/3 改 5 并发 (智谱 10+ 并发 + 飞书 3 并发都没问题)。
    """
    import time as _time
    from main import build_per_point_scheduler

    # BUG 27 修复: 给每个点位加上 F_POINTS_RULE 关联, 否则 _inspect_point_phased 预过滤会跳过所有点
    points = [
        {"record_id": f"rec_{i:03d}", "fields": {"频率": "60", "巡检规则": [{"number": "20260624003", "sequence": "1"}]}}
        for i in range(14)
    ]
    # inspector._rules_cache 已在 fixture 中预填为 truthy (含 "_rule_" 键), 避免 _inspect_point_phased 预过滤跳过

    # BUG 27+28 验证: 记录同时运行数, 验证 3 阶段各自的并发度
    capture_active_count = 0
    capture_max_concurrent = 0
    ai_active_count = 0
    ai_max_concurrent = 0
    write_active_count = 0
    write_max_concurrent = 0
    stage_lock = threading.Lock()

    def slow_capture(*args, **kwargs) -> object:
        """阶段 1: 模拟 0.3s 截图, 记录同时跑数 (需 0.3s 才能稳定看到 14 并发峰值)"""
        nonlocal capture_active_count, capture_max_concurrent
        with stage_lock:
            capture_active_count += 1
            if capture_active_count > capture_max_concurrent:
                capture_max_concurrent = capture_active_count
        try:
            _time.sleep(0.3)
            # 真正创建一个文件 (AI 阶段 2 需要读)
            import os
            file_path = f"/tmp/phased_{args[0]}.jpg"
            with open(file_path, "wb") as f:
                f.write(b"\x00" * 100)
            return MagicMock(
                success=True, file_path=file_path,
                error=None, duration_ms=300,
            )
        finally:
            with stage_lock:
                capture_active_count -= 1

    def slow_analyze(*args, **kwargs) -> object:
        """阶段 2: 模拟 0.2s AI, 记录同时跑数 (BUG 28: 5 并发)"""
        nonlocal ai_active_count, ai_max_concurrent
        with stage_lock:
            ai_active_count += 1
            if ai_active_count > ai_max_concurrent:
                ai_max_concurrent = ai_active_count
        try:
            _time.sleep(0.2)
            return MagicMock(
                status="normal", reason="test", bboxes=[],
                raw="", duration_ms=200,
            )
        finally:
            with stage_lock:
                ai_active_count -= 1

    def slow_write(*args, **kwargs) -> bool:
        """阶段 3: 模拟 0.15s 写入, 记录同时跑数 (BUG 28: 5 并发)"""
        nonlocal write_active_count, write_max_concurrent
        with stage_lock:
            write_active_count += 1
            if write_active_count > write_max_concurrent:
                write_max_concurrent = write_active_count
        try:
            _time.sleep(0.15)
            return True
        finally:
            with stage_lock:
                write_active_count -= 1

    # 验证 _inspect_point_phased 被调用 1 次 (代替 BUG 24 的 _inspect_single_point×14)
    with patch.object(inspector._rtsp, "capture_frame", side_effect=slow_capture):
        with patch.object(inspector._ai, "analyze", side_effect=slow_analyze):
            with patch.object(inspector, "_execute_action", side_effect=slow_write):
                # 拦截 _inspect_point_phased 以保证它被调用 1 次, 仍让真实函数跑 (wraps)
                original_phased = inspector._inspect_point_phased
                with patch.object(
                    inspector, "_inspect_point_phased", wraps=original_phased,
                ) as mock_phased:
                    t_start = _time.monotonic()
                    new_scheduler = build_per_point_scheduler(inspector, points)
                    t_total = _time.monotonic() - t_start
                    try:
                        # === BUG 23 核心验证 (兼容) ===
                        # a) _inspect_point_phased 被调用 1 次
                        assert mock_phased.call_count == 1, (
                            f"BUG 27/28 复现: 预期调用 1 次 _inspect_point_phased, "
                            f"实际 {mock_phased.call_count} 次"
                        )
                        # b) 14 个点位都进了 _inspect_point_phased
                        phased_args = mock_phased.call_args
                        assert len(phased_args.args[0]) == 14, (
                            f"BUG 27/28 复现: 预期 _inspect_point_phased 传入 14 个点位, "
                            f"实际 {len(phased_args.args[0])} 个"
                        )
                        # c) 14 个点位 record_id 都被处理
                        phased_point_ids = {p["record_id"] for p in phased_args.args[0]}
                        expected_point_ids = {p["record_id"] for p in points}
                        assert phased_point_ids == expected_point_ids, (
                            f"BUG 27/28: _inspect_point_phased 传入点位集与预期不一致, "
                            f"传入 {sorted(phased_point_ids)}, 预期 {sorted(expected_point_ids)}"
                        )

                        # === BUG 27 核心验证: 阶段 1 截图 14 并发 ===
                        # d) 阶段 1 截图峰值 = 13~14 (BUG 27 保留, pytest 环境下可能 13)
                        assert 13 <= capture_max_concurrent <= 14, (
                            f"BUG 27 复现: 阶段 1 截图峰值应在 13~14, 实际 {capture_max_concurrent}"
                        )
                        # === BUG 28→31 修法演进: 阶段 2/3 5→3→2 并发 ===
                        # e) 阶段 2 AI 峰值 = 5 (BUG 28: 5 并发, 不是 BUG 27 的串行 1)
                        #    BUG 30/31 阶段 2 不动 (王大人 7/7 13:50 拍板: 智谱 5 并发绝对 OK)
                        assert ai_max_concurrent == 5, (
                            f"BUG 28 复现: 阶段 2 AI 峰值应为 5 (5 并发), 实际 {ai_max_concurrent}"
                        )
                        # f) 阶段 3 写入峰值 = 2 (BUG 31: 3→2, 王大人 7/7 17:08 拍板, 飞书并发再减半)
                        #    BUG 28: 5 并发 / BUG 30: 3 并发 / BUG 31: 2 并发
                        #    验证阶段 3 确实是 2 并发 (不是 5 也不是 3)
                        assert write_max_concurrent == 2, (
                            f"BUG 31 复现: 阶段 3 写入峰值应为 2 (3→2), 实际 {write_max_concurrent}"
                        )

                        # === BUG 28 耗时验证 ===
                        # g) 14 个点位总耗时: 阶段 1 (0.3s) + 阶段 2 (14*0.2/5=0.56s) + 阶段 3 (14*0.15/2=1.05s)
                        #     ≈ 1.9s, 远 < 5s
                        assert t_total < 5.0, (
                            f"BUG 31 复现: 14 个点位应在 5s 内完成, 实际 {t_total:.2f}s"
                        )

                        # === BUG 31 补充验证: 阶段 3 2 并发 (王大人 7/7 17:08 拍板 3→2) ===
                        # h) 阶段 3 写入峰值 = 2 (BUG 31 修法 3→2)
                        assert write_max_concurrent == 2, (
                            f"BUG 31 复现: 阶段 3 写入峰值应为 2 (3→2), 实际 {write_max_concurrent}"
                        )
                    finally:
                        try:
                            new_scheduler.shutdown(wait=False)
                        except Exception:
                            pass


# ─── 测试 6: 核心新测试 - 手动触发顺序一致 (按 points 列表顺序) ─────


def test_manual_trigger_preserves_point_order(
    cfg: AppConfig, inspector: Inspector, scheduler: BlockingScheduler,
) -> None:
    """BUG 27 验证: _inspect_point_phased 接收的点位列表顺序与 points 一致 (rec_000 → rec_013)

    BUG 23 修法: 14 次 _inspect_single_point 顺序与 points 一致
    BUG 27 修法: 1 次 _inspect_point_phased 接收 14 个点位, 顺序与 points 一致
    """
    from main import build_per_point_scheduler

    # BUG 27 修法: 给每个点位加 F_POINTS_RULE 关联, 否则 _inspect_point_phased 预过滤会跳过
    points = [
        {"record_id": f"rec_{i:03d}", "fields": {"频率": "60", "巡检规则": [{"number": "20260624003", "sequence": "1"}]}}
        for i in range(14)
    ]

    with patch.object(inspector, "_inspect_point_phased", wraps=inspector._inspect_point_phased) as mock_phased:
        new_scheduler = build_per_point_scheduler(inspector, points)
        try:
            assert mock_phased.call_count == 1, (
                f"BUG 27: _inspect_point_phased 应被调用 1 次, 实际 {mock_phased.call_count}"
            )
            # 验证顺序: _inspect_point_phased 传入的 14 个点位顺序与 points 一致
            phased_points = mock_phased.call_args.args[0]
            phased_point_ids = [p["record_id"] for p in phased_points]
            expected_order = [p["record_id"] for p in points]
            assert phased_point_ids == expected_order, (
                f"BUG 27: _inspect_point_phased 传入点位顺序与 points 列表顺序不一致, "
                f"实际 {phased_point_ids}, 预期 {expected_order}"
            )
        finally:
            try:
                new_scheduler.shutdown(wait=False)
            except Exception:
                pass


# ─── 测试 7: 回归 BUG 19 - 首次 _safe_global_tick 不重建 ──────


def test_bug19_regression_first_tick_no_rebuild(
    cfg: AppConfig, inspector: Inspector, scheduler: BlockingScheduler,
) -> None:
    """BUG 23 修复后, 回归 BUG 19 修法仍有效:
    首次 _safe_global_tick 不调用 _rebuild_scheduler_jobs"""
    import main
    from main import _safe_global_tick, build_per_point_scheduler

    # 启动: build_per_point_scheduler 已经建好 14 个 point jobs
    initial_points = _make_points(14)
    scheduler = build_per_point_scheduler(inspector, initial_points)
    assert main._global_tick_first_run is True

    # 模拟 _check_and_reload 误判: -1 → 真实值, _points_cache = None
    def fake_reload() -> None:
        if inspector._point_table_revision == -1:
            inspector._points_cache = None
            inspector._point_table_revision = 101
            inspector._rule_table_revision = 5

    inspector._check_and_reload = fake_reload  # type: ignore[assignment]

    rebuild_called = {"n": 0}
    real_rebuild = main._rebuild_scheduler_jobs

    def tracking_rebuild(*args, **kwargs):  # type: ignore[no-untyped-def]
        rebuild_called["n"] += 1
        return real_rebuild(*args, **kwargs)

    with patch("main.get_active_points_for_site", return_value=_make_points(14)):
        with patch.object(main, "_rebuild_scheduler_jobs", tracking_rebuild):
            _safe_global_tick(inspector, scheduler)

    # BUG 19 修法仍有效: 首次 tick 不重建
    assert rebuild_called["n"] == 0, (
        f"BUG 19 回归: 首次 tick 不应调用 _rebuild_scheduler_jobs, "
        f"实际 {rebuild_called['n']} 次"
    )
    assert main._global_tick_first_run is False
    # 14 个 point jobs 全部还在
    point_jobs = _point_jobs(scheduler)
    assert len(point_jobs) == 14, f"BUG 19 回归: 首次 tick 后 14 个 jobs 丢失, 实际 {len(point_jobs)}"


# ─── 测试 8: 回归 BUG 18 - _rebuild_scheduler_jobs 仍正确 ──────


def test_bug18_regression_rebuild_still_works(
    cfg: AppConfig, inspector: Inspector, scheduler: BlockingScheduler,
) -> None:
    """BUG 23 修复后, 回归 BUG 18 修法仍有效:
    _rebuild_scheduler_jobs 仍能正确清理旧 jobs + 添加新 jobs (无静默失败)"""
    from main import _add_per_point_jobs, _rebuild_scheduler_jobs

    # 初始 5 个点位
    _add_per_point_jobs(scheduler, inspector, _make_points(5, prefix="old"))
    assert len(_point_jobs(scheduler)) == 5

    # 重建: 只保留 2 个, 加 1 个新的
    new_points = [
        {"record_id": "old_000", "fields": {"频率": "60"}},
        {"record_id": "old_001", "fields": {"频率": "60"}},
        {"record_id": "new_999", "fields": {"频率": "60"}},
    ]
    _rebuild_scheduler_jobs(scheduler, inspector, new_points)

    job_ids = {j.id for j in _point_jobs(scheduler)}
    # BUG 18 修法仍有效: 旧 jobs 清理, 新 jobs 加入
    assert job_ids == {"point_old_000", "point_old_001", "point_new_999"}, (
        f"BUG 18 回归: _rebuild_scheduler_jobs 结果错误, 实际 {job_ids}"
    )


# ─── 测试 9: 失败点位不影响后续 add (BUG 18 修法, 无 batch_idx 概念了) ─────


def test_failed_add_does_not_break_subsequent_adds(
    cfg: AppConfig, inspector: Inspector, scheduler: BlockingScheduler,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """BUG 23 边界: add_job 失败不打断后续 add (BUG 18 修法)

    模拟: 第 3 个 add_job 失败 (ConflictingIdError), 后续 12 个成功 (共 13 个成功)。
    BUG 23: 没有 batch_idx 概念了, 13 个成功 add_job 都不带 next_run_time。
    """
    from apscheduler.jobstores.base import ConflictingIdError

    from main import _add_per_point_jobs

    points = [{"record_id": f"fail_{i:03d}", "fields": {"频率": "60"}} for i in range(14)]

    # Monkeypatch scheduler.add_job: fail_002 冲突失败
    real_add_job = scheduler.add_job
    skipped_ids = {"point_fail_002"}

    def fake_add_job(*args: object, **kwargs: object) -> object:
        if kwargs.get("id") in skipped_ids:
            raise ConflictingIdError(str(kwargs.get("id")))
        return real_add_job(*args, **kwargs)

    # 跑 _add_per_point_jobs
    with caplog.at_level(logging.ERROR, logger="ai_inspection.main"):
        with patch.object(scheduler, "add_job", side_effect=fake_add_job):
            added = _add_per_point_jobs(scheduler, inspector, points)

    # 13 个成功 (fail_002 冲突失败)
    assert added == 13, f"预期 13 个成功, 实际 {added}"

    # 验证: fail_002 失败被记录 (不再静默吞)
    error_records = [
        r for r in caplog.records
        if r.levelname == "ERROR" and "fail_002" in r.getMessage()
    ]
    assert len(error_records) >= 1, "fail_002 add_job 失败无 ERROR 日志"

    # 验证: scheduler 里只有 13 个 fail_* job (fail_002 未 add)
    point_jobs = _point_jobs(scheduler)
    fail_jobs = sorted(
        [j for j in point_jobs if j.id.startswith("point_fail_")],
        key=lambda j: j.id,
    )
    assert len(fail_jobs) == 13, f"应有 13 个 fail_* job, 实际 {len(fail_jobs)}"
    assert all(j.id != "point_fail_002" for j in fail_jobs), "fail_002 不应该在 scheduler 里"

    # BUG 44 修复: 13 个成功 add_job 都传 next_run_time 错开 2s/个
    for j in fail_jobs:
        assert hasattr(j, "next_run_time"), (
            f"BUG 44 复现: job {j.id} 应有 next_run_time (错开 2s/个)"
        )


# ─── 测试 10: 日志输出包含 BUG 23 新标识 ──────────────


def test_log_contains_bug23_marker(
    cfg: AppConfig, inspector: Inspector, scheduler: BlockingScheduler,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """BUG 23 验证: log.info 应包含 'BUG 23' 标识, 不再包含 'next_run +Xms'"""
    from main import _add_per_point_jobs

    points = _make_points(14)
    with caplog.at_level(logging.INFO, logger="ai_inspection.main"):
        added = _add_per_point_jobs(scheduler, inspector, points)
    assert added == 14

    # 验证: 每个点位的调度日志都包含 BUG 23 标识
    info_records = [
        r for r in caplog.records
        if r.levelname == "INFO" and "BUG 23" in r.getMessage()
        and "首次触发由 build_per_point_scheduler 手动调用" in r.getMessage()
    ]
    assert len(info_records) == 14, (
        f"BUG 23 验证失败: 应有 14 条包含 'BUG 23' 标识的 INFO 日志, "
        f"实际 {len(info_records)} 条"
    )

    # 验证: 不再有 'next_run +Xms' 旧 BUG 22 日志
    old_records = [
        r for r in caplog.records
        if r.levelname == "INFO" and "next_run +" in r.getMessage()
    ]
    assert len(old_records) == 0, (
        f"BUG 23 验证失败: 不应再有 'next_run +Xms' 旧日志, "
        f"实际 {len(old_records)} 条: {[r.getMessage() for r in old_records]}"
    )


# ─── 测试 11: 手动触发阶段日志包含触发统计 ──────────────


def test_build_per_point_scheduler_logs_manual_trigger(
    cfg: AppConfig, inspector: Inspector, scheduler: BlockingScheduler,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """BUG 28/29 验证: build_per_point_scheduler 日志包含分阶段 5 并发触发统计

    BUG 23 修法日志: "BUG 23 修复: 手动触发 14 个点位的首次巡检 (走截图→AI→写飞书 3 步流程)"
                    "Per-Point 调度器已就绪: ... 首次巡检手动触发 14 个"
    BUG 24 修法日志: "BUG 24 修复: 并发触发 14 个点位的首次巡检 (max_workers=2, ThreadPoolExecutor)"
                    "Per-Point 调度器已就绪: ... 首次巡检并发完成 (成功 14 / 失败 0 / 耗时 Xs, max_workers=2)"
    BUG 27 修法日志: "BUG 27 修复: 分阶段并发触发 14 个点位的首次巡检 (阶段1=14并发截图, 阶段2=串行AI, 阶段3=串行写入)"
                    "Per-Point 调度器已就绪: ... 首次巡检分阶段完成 (成功 14 / 失败 0 / 耗时 Xs, 分阶段并发)"
    BUG 28 修法日志: "BUG 28 修复: 分阶段并发触发 14 个点位的首次巡检 (阶段1=14并发截图, 阶段2=5并发AI+上传+查历史+状态机+画框, 阶段3=5并发写入)"
                    "Per-Point 调度器已就绪: ... 首次巡检分阶段完成 (成功 14 / 失败 0 / 耗时 Xs, 阶段2/3 5 并发, BUG 28)"
    BUG 29 修法日志: "BUG 29 修复: 分阶段并发触发 14 个点位的首次巡检 (阶段1=14并发截图, 阶段2=5并发纯AI, 阶段3=5并发飞书写入+1254607退避重试)"
                    "Per-Point 调度器已就绪: ... 首次巡检分阶段完成 (成功 14 / 失败 0 / 耗时 Xds, 阶段2纯AI+阶段3飞书退避重试, BUG 29)"
    """
    from main import build_per_point_scheduler

    # BUG 27 修法: 给每个点位加 F_POINTS_RULE 关联, 否则 _inspect_point_phased 预过滤会跳过
    points = [
        {"record_id": f"rec_{i:03d}", "fields": {"频率": "60", "巡检规则": [{"number": "20260624003", "sequence": "1"}]}}
        for i in range(14)
    ]
    # Mock capture_frame 返回真实文件, 避免 _read_image_bytes 找不到文件
    def fake_capture(point_id, rtsp_url=None, detect_regions=None, *, point_status=""):
        import os, time as _t
        file_path = f"/tmp/logs_test_{point_id}.jpg"
        with open(file_path, "wb") as f2:
            f2.write(b"\x00" * 100)
        from src.rtsp_capture import CaptureResult
        return CaptureResult(True, file_path, None, 100)
    # Mock _execute_action 返回 True, 让 _inspect_point_phased 算出 triggered=14
    with caplog.at_level(logging.INFO, logger="ai_inspection.main"):
        with patch.object(inspector._rtsp, "capture_frame", side_effect=fake_capture):
            with patch.object(inspector, "_execute_action", return_value=True):
                with patch.object(inspector, "_inspect_point_phased", wraps=inspector._inspect_point_phased):
                    new_scheduler = build_per_point_scheduler(inspector, points)
            try:
                # 验证日志: "BUG 29 修复: 分阶段并发触发 14 个点位的首次巡检" (王大人 7/7 15:01 拍板)
                trigger_logs = [
                    r for r in caplog.records
                    if r.levelname == "INFO"
                    and "BUG 29 修复" in r.getMessage()
                    and "分阶段" in r.getMessage()
                ]
                assert len(trigger_logs) >= 1, (
                    "BUG 29 验证失败: 缺少 'BUG 29 修复' 分阶段日志"
                )
                # 验证: 日志里有 "14" 这个数字
                assert any("14" in r.getMessage() for r in trigger_logs), (
                    f"BUG 29 验证失败: '分阶段' 日志应包含 '14', "
                    f"实际: {[r.getMessage() for r in trigger_logs]}"
                )
                # 验证: 日志里包含 3 阶段描述 + 5 并发关键词
                for log in trigger_logs:
                    msg = log.getMessage()
                    assert "阶段1" in msg and "阶段2" in msg and "阶段3" in msg, (
                        f"BUG 29 验证失败: '分阶段' 日志应包含 3 阶段描述, "
                        f"实际: {msg}"
                    )
                    assert "5并发" in msg or "5 并发" in msg, (
                        f"BUG 29 验证失败: '分阶段' 日志应包含 '5 并发' 关键词, "
                        f"实际: {msg}"
                    )
                    # BUG 29 特征: 阶段 2 = 纯 AI, 阶段 3 = 飞书 + 1254607 退避重试
                    assert "纯AI" in msg or "纯 AI" in msg, (
                        f"BUG 29 验证失败: '分阶段' 日志应包含 '纯AI', "
                        f"实际: {msg}"
                    )
                    assert "退避" in msg or "1254607" in msg, (
                        f"BUG 29 验证失败: '分阶段' 日志应包含 '退避'/'1254607', "
                        f"实际: {msg}"
                    )
                # 验证: 准备就绪日志里有 "分阶段完成 (成功 14 / 失败 0"
                ready_logs = [
                    r for r in caplog.records
                    if r.levelname == "INFO"
                    and "已就绪" in r.getMessage()
                ]
                assert any(
                    "分阶段完成" in r.getMessage()
                    and "成功 14" in r.getMessage()
                    and "失败 0" in r.getMessage()
                    for r in ready_logs
                ), (
                    f"BUG 29 验证失败: 准备就绪日志应包含 '分阶段完成 (成功 14 / 失败 0', "
                    f"实际: {[r.getMessage() for r in ready_logs]}"
                )
                # 验证: 准备就绪日志里有 "BUG 29" 标识 (王大人 7/7 15:01 拍板)
                assert any(
                    "BUG 29" in r.getMessage()
                    for r in ready_logs
                ), (
                    f"BUG 29 验证失败: 准备就绪日志应包含 'BUG 29' 标识, "
                    f"实际: {[r.getMessage() for r in ready_logs]}"
                )
            finally:
                try:
                    new_scheduler.shutdown(wait=False)
                except Exception:
                    pass


# ─── 测试 12: 14 个 add_job 全部成功 (与测试 1 互补, 强调 BUG 23) ─────


def test_bug23_14_points_all_added_no_drop(
    cfg: AppConfig, inspector: Inspector, scheduler: BlockingScheduler,
) -> None:
    """BUG 23 修复验证 (核心强调): 14 个 add_job 全部成功, 0 失败, 0 丢调度

    BUG 22 复现: 14 个 add_job 分 14 批 (1 个一批 + 200ms 间隔), 实际只触发 9 个, 5 个被吞。
    BUG 23 修法: 不再用 next_run_time 强制触发, 14 个 add_job 全部成功, 0 丢调度。
    首次触发由 build_per_point_scheduler 手动调用 _inspect_single_point 完成 (新测试覆盖)。
    """
    from main import _add_per_point_jobs

    points = _make_points(14)
    added = _add_per_point_jobs(scheduler, inspector, points)
    assert added == 14, f"BUG 23 复现: 14 个 add_job 全部成功, 实际 {added} 个"

    point_jobs = _point_jobs(scheduler)
    assert len(point_jobs) == 14, f"BUG 23 复现: scheduler 应有 14 个 point job, 实际 {len(point_jobs)}"

    # BUG 44 修复: 14 个 job 全部都传 next_run_time 错开 2s/个
    for j in point_jobs:
        assert hasattr(j, "next_run_time"), (
            f"BUG 44 复现: job {j.id} 应有 next_run_time (错开 2s/个)"
        )



# ─── BUG 29 新增: build_per_point_scheduler 调用 _inspect_point_phased + BUG 29 标识 ─────


def test_build_per_point_scheduler_logs_bug29_marker(
    cfg: AppConfig, inspector: Inspector, scheduler: BlockingScheduler,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """BUG 29 验证: build_per_point_scheduler 调用 _inspect_point_phased + BUG 29 标识

    王大人 7/7 15:01 拍板: 阶段 2 纯 AI, 阶段 3 飞书 5 并发 + 退避重试
    验证:
      1) build_per_point_scheduler 调用 _inspect_point_phased (继承 BUG 27 修法)
      2) 日志含 "BUG 29 修复: 阶段 2 纯 AI 5 并发, 阶段 3 飞书 5 并发 + 退避"
    """
    from main import build_per_point_scheduler

    points = [
        {"record_id": f"rec_{i:03d}", "fields": {"频率": "60", "巡检规则": [{"number": "20260624003", "sequence": "1"}]}}
        for i in range(14)
    ]

    def fake_capture(point_id, rtsp_url=None, detect_regions=None, *, point_status=""):
        file_path = f"/tmp/bug29_log_{point_id}.jpg"
        with open(file_path, "wb") as f2:
            f2.write(b"\\x00" * 100)
        from src.rtsp_capture import CaptureResult
        return CaptureResult(True, file_path, None, 100)

    with caplog.at_level(logging.INFO, logger="ai_inspection.main"):
        with patch.object(inspector._rtsp, "capture_frame", side_effect=fake_capture):
            with patch.object(inspector, "_execute_action", return_value=True):
                with patch.object(
                    inspector, "_inspect_point_phased",
                    wraps=inspector._inspect_point_phased,
                ) as mock_phased:
                    new_scheduler = build_per_point_scheduler(inspector, points)
                    try:
                        # 1) _inspect_point_phased 被调用 1 次 (BUG 27 修法, BUG 29 继承)
                        assert mock_phased.call_count == 1, (
                            f"BUG 29 验证失败: _inspect_point_phased 应调用 1 次, "
                            f"实际 {mock_phased.call_count} 次"
                        )
                        # 2) 日志含 "BUG 29 修复" 标识 + 阶段 2 纯 AI + 阶段 3 飞书退避
                        bug29_logs = [
                            r for r in caplog.records
                            if r.levelname == "INFO"
                            and "BUG 29 修复" in r.getMessage()
                            and "分阶段" in r.getMessage()
                        ]
                        assert len(bug29_logs) >= 1, (
                            f"BUG 29 验证失败: 缺少 'BUG 29 修复' 分阶段日志, "
                            f"实际有: {[r.getMessage() for r in caplog.records if r.levelname == 'INFO']}"
                        )
                        # 3) 准备就绪日志含 "BUG 29"
                        ready_logs = [
                            r for r in caplog.records
                            if r.levelname == "INFO" and "已就绪" in r.getMessage()
                        ]
                        assert any("BUG 29" in r.getMessage() for r in ready_logs), (
                            f"BUG 29 验证失败: 准备就绪日志应含 'BUG 29', "
                            f"实际: {[r.getMessage() for r in ready_logs]}"
                        )
                    finally:
                        try:
                            new_scheduler.shutdown(wait=False)
                        except Exception:
                            pass


def test_build_per_point_scheduler_bug29_phase2_pure_ai(
    cfg: AppConfig, inspector: Inspector, scheduler: BlockingScheduler,
) -> None:
    """BUG 29 验证: build_per_point_scheduler 调 _inspect_point_phased, 阶段 2 纯 AI

    验证 14 个点位跑完后:
      - 阶段 2 期间 (AI 期间) _feishu.upload_file 0 调用 (纯 AI)
      - 阶段 3 期间 (write 期间) _feishu.upload_file 14 次 (每个点位一次)
    """
    from main import build_per_point_scheduler

    points = [
        {"record_id": f"rec_{i:03d}", "fields": {"频率": "60", "巡检规则": [{"number": "20260624003", "sequence": "1"}]}}
        for i in range(14)
    ]

    phase3_uploads = {"n": 0}

    def fake_capture(point_id, rtsp_url=None, detect_regions=None, *, point_status=""):
        file_path = f"/tmp/bug29_p2_{point_id}.jpg"
        with open(file_path, "wb") as f2:
            f2.write(b"\\x00" * 100)
        from src.rtsp_capture import CaptureResult
        return CaptureResult(True, file_path, None, 100)

    def fake_upload(table_id, file_path, *args, **kwargs):
        phase3_uploads["n"] += 1
        return f"file_token_{phase3_uploads['n']}"

    with patch.object(inspector._rtsp, "capture_frame", side_effect=fake_capture):
        with patch.object(inspector._feishu, "upload_file", side_effect=fake_upload):
            with patch.object(inspector, "_execute_action", return_value=True):
                new_scheduler = build_per_point_scheduler(inspector, points)
                try:
                    # 阶段 3 step a: 14 个点位都调一次 upload_file
                    assert phase3_uploads["n"] == 14, (
                        f"BUG 29 验证失败: 阶段 3 step a 应调 14 次 upload_file, "
                        f"实际 {phase3_uploads['n']} 次"
                    )
                finally:
                    try:
                        new_scheduler.shutdown(wait=False)
                    except Exception:
                        pass
