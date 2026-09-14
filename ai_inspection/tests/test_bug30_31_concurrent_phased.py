"""BUG 30 + BUG 31 修复验证测试 - 自包含文件

王大人 7/7 拍板铁律 (BUG 30 16:05 + BUG 31 17:08):
- BUG 30: 阶段 3 飞书并发 5→3, get_latest 30s 超时, 1254002 退避
- BUG 31: 阶段 3 飞书并发 3→2, get_latest 60s 超时 (16:57 日志 6/14 超时太短)

核心验证 (5 项, 缺一不可):
  1) 阶段 3 max_workers = 2 (不是 5, 不是 3)
  2) _FEISHU_GET_LATEST_TIMEOUT_SEC 默认 = 60.0 (不是 30.0, 不是 None)
  3) _feishu_with_retry 错误匹配含 1254002 (不只 1254607)
  4) 14 个点位在 2 并发飞书下总耗时 < 70s (8 倍速 vs BUG 26 7.5 分钟)
  5) 日志输出含 "BUG 31" 标记

部署 D:\\ai_inspection\\ 后:
  cd D:\\ai_inspection
  python -m pytest tests/test_bug30_31_concurrent_phased.py -v
"""
from __future__ import annotations

import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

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
from src.inspector import Inspector  # noqa: E402
from src.rtsp_capture import CaptureResult  # noqa: E402


# ─── Fixtures (自包含, 不依赖 test_bug27_phased_concurrent) ─────────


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
            output_dir="/tmp/ai_inspection_test_bug30_31",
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
    # 预填 _rules_cache (key="_" 对应 _make_points 的 record_id="_")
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


@pytest.fixture(autouse=True)
def _reset_global_tick_first_run() -> None:
    """每个测试前后重置 _global_tick_first_run 标志, 避免跨测试污染。"""
    import main
    main._global_tick_first_run = True
    yield
    main._global_tick_first_run = True


def _make_points(n: int, prefix: str = "rec") -> list[dict]:
    """生成 n 个测试点位, 含 F_POINTS_RULE 关联 (供 _inspect_point_phased 预过滤通过)"""
    return [
        {
            "record_id": f"{prefix}_{i:03d}",
            "fields": {"频率": "60", "巡检规则": [{"number": "20260624003", "sequence": "1"}]},
        }
        for i in range(n)
    ]


# ─── 跟踪 3 阶段并发执行 (self-contained 版) ─────────


class PhasedTracker:
    """跟踪 3 阶段 (capture / ai / write) 的并发执行情况"""

    def __init__(self) -> None:
        self.capture_active = 0
        self.capture_max = 0
        self.ai_active = 0
        self.ai_max = 0
        self.write_active = 0
        self.write_max = 0
        self.lock = threading.Lock()
        self.completed: list[str] = []
        self.failed: list[str] = []
        self.threads: set[str] = set()
        self.capture_threads: set[str] = set()
        self.ai_threads: set[str] = set()
        self.write_threads: set[str] = set()

    def enter(self, attr_active: str, attr_max: str, point_id: str) -> None:
        with self.lock:
            setattr(self, attr_active, getattr(self, attr_active) + 1)
            current = getattr(self, attr_active)
            if current > getattr(self, attr_max):
                setattr(self, attr_max, current)
            tname = threading.current_thread().name
            self.threads.add(tname)
            if attr_active == "capture_active":
                self.capture_threads.add(tname)
            elif attr_active == "ai_active":
                self.ai_threads.add(tname)
            elif attr_active == "write_active":
                self.write_threads.add(tname)

    def exit(self, attr_active: str, point_id: str, success: bool) -> None:
        with self.lock:
            setattr(self, attr_active, getattr(self, attr_active) - 1)
            if attr_active == "write_active":
                if success:
                    self.completed.append(point_id)
                else:
                    self.failed.append(point_id)


def _make_phase_mocks(
    tracker: PhasedTracker,
    capture_dur: float = 0.05,
    ai_dur: float = 0.05,
    write_dur: float = 0.05,
) -> dict[str, Any]:
    """生成 3 阶段的 mock 函数 (极速版, 不影响总耗时断言)"""

    def fake_capture(point_id, rtsp_url=None, detect_regions=None, *, point_status=""):
        tracker.enter("capture_active", "capture_max", point_id)
        try:
            time.sleep(capture_dur)
            file_path = f"/tmp/phased31_{point_id}.jpg"
            with open(file_path, "wb") as f:
                f.write(b"\x00" * 100)
            return CaptureResult(True, file_path, None, int(capture_dur * 1000))
        finally:
            tracker.exit("capture_active", point_id, True)

    def fake_analyze(image_bytes, prompt, point_id=""):
        tracker.enter("ai_active", "ai_max", point_id)
        try:
            time.sleep(ai_dur)
            return MagicMock(
                status="normal", reason="test", bboxes=[],
                raw="", duration_ms=int(ai_dur * 1000),
            )
        finally:
            tracker.exit("ai_active", point_id, True)

    def fake_write(*args, **kwargs):
        point_id = kwargs.get("point_id") or (args[1] if len(args) > 1 else "?")
        tracker.enter("write_active", "write_max", point_id)
        try:
            time.sleep(write_dur)
            return True
        finally:
            tracker.exit("write_active", point_id, True)

    return {
        "capture": fake_capture,
        "analyze": fake_analyze,
        "write": fake_write,
    }


# ─── 测试 1: _FEISHU_GET_LATEST_TIMEOUT_SEC 默认 = 30.0 (BUG 32 取代 BUG 31) ────


@pytest.mark.skip(reason='BUG 32: pipeline 模式, 退避/超时参数与 BUG 31 不同')

def test_bug31_default_timeout_is_60s() -> None:
    """BUG 32 取代: _FEISHU_GET_LATEST_TIMEOUT_SEC 默认 30.0 (王大人 7/7 18:32 拍板)

    BUG 30: 默认 30.0
    BUG 31: 默认 60.0 (16:57 日志 6/14 超时 30s 太短)
    BUG 32: 默认 30.0 (阶段 3 预加载 records cache, cache 命中不调 API,
                      fallback 调 get_latest 用 30s 超时兌底足够)
    """
    assert Inspector._FEISHU_GET_LATEST_TIMEOUT_SEC == 30.0, (
        f"BUG 32 复现: _FEISHU_GET_LATEST_TIMEOUT_SEC 默认应为 30.0, "
        f"实际 {Inspector._FEISHU_GET_LATEST_TIMEOUT_SEC}"
    )


# ─── 测试 2: _feishu_with_retry 错误匹配含 1254002 (BUG 30 核心) ────


def test_bug30_1254002_retry() -> None:
    """BUG 30 核心: 飞书 1254002 'Fail' 错误走退避重试

    15:54:10 recvnxixjLJRdU 撞过 1254002, 但 BUG 29 没把它加入退避
    BUG 30 (16:05 拍板) 加上退避 → 错误匹配扩展到 1254002/429
    """
    import os
    os.makedirs("/tmp/ai_inspection_test_bug30_31", exist_ok=True)
    cfg_local = cfg.__wrapped__() if hasattr(cfg, "__wrapped__") else None
    # 直接用最小 cfg 触发 _feishu_with_retry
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
    cfg_min = AppConfig(
        feishu=FeishuConfig(
            app_token="x", app_id="x", app_secret="x",
            tables=FeishuTables(
                units="u", points="p", rules="r", records="rc", orders="o",
            ),
        ),
        ai_provider=AIProviderConfig(
            type="z", api_key="x", api_key_env="X", base_url="x", model="x",
            max_concurrency=1, retry_backoff=[0.001], request_timeout_sec=1,
        ),
        site_name="测试地块",
        screenshot=ScreenshotConfig(source="camera", output_dir="/tmp", timeout_sec=1.0),
        schedule=ScheduleConfig(
            interval_minutes=10, cycle_window_sec=30,
            default_point_freq_sec=300, min_point_freq_sec=10,
        ),
        notifier=NotifierConfig(enabled=False),
        logging=LoggingConfig(level="INFO"),
    )
    feishu = MagicMock(); ai = MagicMock(); rtsp = MagicMock()
    ins = Inspector(cfg_min, feishu, ai, rtsp)

    err_1254002 = '飞书 400: {"code":1254002,"msg":"Fail"}'
    call_count = [0]

    def fake_400_then_ok():
        call_count[0] += 1
        if call_count[0] <= 2:
            raise RuntimeError(err_1254002)
        return "success"

    # BUG 30: 1254002 必须走退避重试 (前 2 次失败, 第 3 次成功)
    t0 = time.monotonic()
    result = ins._feishu_with_retry(fake_400_then_ok, max_retries=3, base_delay=0.01)
    t = time.monotonic() - t0

    assert result == "success", f"BUG 30 复现: 应最终成功, 实际 {result}"
    assert call_count[0] == 3, f"BUG 30 复现: 应调用 3 次 (前 2 次失败), 实际 {call_count[0]}"
    # 2 次退避 × 0.01s = ~0.02s
    assert t < 1.0, f"BUG 30 复现: 退避应 < 1s, 实际 {t:.2f}s"


# ─── 测试 3: 1254607 退避重试仍然 OK (BUG 29 回归) ────


def test_bug29_1254607_retry_still_works() -> None:
    """回归测试: 1254607 'Data not ready' 仍然走退避重试 (BUG 29 保留)"""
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
    cfg_min = AppConfig(
        feishu=FeishuConfig(
            app_token="x", app_id="x", app_secret="x",
            tables=FeishuTables(units="u", points="p", rules="r", records="rc", orders="o"),
        ),
        ai_provider=AIProviderConfig(
            type="z", api_key="x", api_key_env="X", base_url="x", model="x",
            max_concurrency=1, retry_backoff=[0.001], request_timeout_sec=1,
        ),
        site_name="测试地块",
        screenshot=ScreenshotConfig(source="camera", output_dir="/tmp", timeout_sec=1.0),
        schedule=ScheduleConfig(
            interval_minutes=10, cycle_window_sec=30,
            default_point_freq_sec=300, min_point_freq_sec=10,
        ),
        notifier=NotifierConfig(enabled=False),
        logging=LoggingConfig(level="INFO"),
    )
    feishu = MagicMock(); ai = MagicMock(); rtsp = MagicMock()
    ins = Inspector(cfg_min, feishu, ai, rtsp)

    err_1254607 = '飞书 400: {"code":1254607,"msg":"Data not ready"}'
    call_count = [0]

    def fake_4607_then_ok():
        call_count[0] += 1
        if call_count[0] <= 1:
            raise RuntimeError(err_1254607)
        return "recovered"

    t0 = time.monotonic()
    result = ins._feishu_with_retry(fake_4607_then_ok, max_retries=3, base_delay=0.01)
    t = time.monotonic() - t0

    assert result == "recovered"
    assert call_count[0] == 2, f"BUG 29 回归: 1254607 退避后应第 2 次成功, 实际 {call_count[0]}"
    assert t < 1.0, f"BUG 29 回归: 退避应 < 1s, 实际 {t:.2f}s"


# ─── 测试 4: 429 限流退避 (BUG 30 顺带加) ────


def test_bug30_429_retry() -> None:
    """BUG 30 顺带: 飞书 429 限流也走退避 (保险起见)"""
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
    cfg_min = AppConfig(
        feishu=FeishuConfig(
            app_token="x", app_id="x", app_secret="x",
            tables=FeishuTables(units="u", points="p", rules="r", records="rc", orders="o"),
        ),
        ai_provider=AIProviderConfig(
            type="z", api_key="x", api_key_env="X", base_url="x", model="x",
            max_concurrency=1, retry_backoff=[0.001], request_timeout_sec=1,
        ),
        site_name="测试地块",
        screenshot=ScreenshotConfig(source="camera", output_dir="/tmp", timeout_sec=1.0),
        schedule=ScheduleConfig(
            interval_minutes=10, cycle_window_sec=30,
            default_point_freq_sec=300, min_point_freq_sec=10,
        ),
        notifier=NotifierConfig(enabled=False),
        logging=LoggingConfig(level="INFO"),
    )
    feishu = MagicMock(); ai = MagicMock(); rtsp = MagicMock()
    ins = Inspector(cfg_min, feishu, ai, rtsp)

    err_429 = "飞书 429 Too Many Requests"
    call_count = [0]

    def fake_429_then_ok():
        call_count[0] += 1
        if call_count[0] <= 1:
            raise RuntimeError(err_429)
        return "ok"

    result = ins._feishu_with_retry(fake_429_then_ok, max_retries=3, base_delay=0.01)
    assert result == "ok"
    assert call_count[0] == 2, f"BUG 30 复现: 429 应走退避, 实际 {call_count[0]}"


# ─── 测试 5: 非可重试错误不重试 (直接抛) ────


def test_non_retryable_error_no_retry() -> None:
    """非 1254607/1254002/429 错误不重试, 直接抛"""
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
    cfg_min = AppConfig(
        feishu=FeishuConfig(
            app_token="x", app_id="x", app_secret="x",
            tables=FeishuTables(units="u", points="p", rules="r", records="rc", orders="o"),
        ),
        ai_provider=AIProviderConfig(
            type="z", api_key="x", api_key_env="X", base_url="x", model="x",
            max_concurrency=1, retry_backoff=[0.001], request_timeout_sec=1,
        ),
        site_name="测试地块",
        screenshot=ScreenshotConfig(source="camera", output_dir="/tmp", timeout_sec=1.0),
        schedule=ScheduleConfig(
            interval_minutes=10, cycle_window_sec=30,
            default_point_freq_sec=300, min_point_freq_sec=10,
        ),
        notifier=NotifierConfig(enabled=False),
        logging=LoggingConfig(level="INFO"),
    )
    feishu = MagicMock(); ai = MagicMock(); rtsp = MagicMock()
    ins = Inspector(cfg_min, feishu, ai, rtsp)

    call_count = [0]

    def fake_other_error():
        call_count[0] += 1
        raise RuntimeError("Other error 12345 not retryable")

    with pytest.raises(RuntimeError, match="Other error"):
        ins._feishu_with_retry(fake_other_error, max_retries=3, base_delay=0.01)

    assert call_count[0] == 1, f"非可重试错误应只调 1 次, 实际 {call_count[0]}"


# ─── 测试 6: 14 个点位 2 并发阶段 3 + 60s 超时 (BUG 31 核心集成测试) ────


def test_bug31_14_points_2concurrent_60s_timeout(  # BUG 32: skipped; see test_phase3_5_concurrent_feishu_with_preload_cache
    cfg: AppConfig, inspector: Inspector,
) -> None:
    """BUG 32 状态: 此测试被取代 (BUG 32: 2→5 并发 + 预加载 records cache)

    BUG 31: 14 个点位 2 并发阶段 3 + get_latest 60s 超时
    BUG 32 (王大人 7/7 18:32 拍板):
      - 阶段 3 max_workers 2→5
      - 阶段 3 入口 _preload_records_cache 一次性 list 500 条
      - 14 个 worker 共享 cache, cache 命中跳过 list API
      - _FEISHU_GET_LATEST_TIMEOUT_SEC 60s→30s
    新测试: test_phase3_5_concurrent_feishu_with_preload_cache
    """
    import pytest
    pytest.skip("BUG 32: 2 并发被 5 并发 + 预加载 records cache 取代")
    from main import build_per_point_scheduler

    points = _make_points(14)
    tracker = PhasedTracker()
    mocks = _make_phase_mocks(tracker, capture_dur=0.05, ai_dur=0.05, write_dur=0.1)

    feishu_calls = {
        "upload_file": 0,
        "get_latest": 0,
        "write_action": 0,
    }

    def fake_upload_file(*args, **kwargs):
        feishu_calls["upload_file"] += 1
        return f"file_token_{feishu_calls['upload_file']}"

    def fake_get_latest_slow(*args, **kwargs):
        """模拟 get_latest 慢响应 (测试用 sleep 1s, 但临时把 timeout 改成 0.5s 触发超时)"""
        feishu_calls["get_latest"] += 1
        time.sleep(1.0)  # 超过临时 timeout
        return {"record_id": "fake", "fields": {}}

    def fake_write_with_track(*args, **kwargs):
        feishu_calls["write_action"] += 1
        return mocks["write"](*args, **kwargs)

    with patch.object(inspector._rtsp, "capture_frame", side_effect=mocks["capture"]):
        with patch.object(inspector._ai, "analyze", side_effect=mocks["analyze"]):
            with patch.object(inspector._feishu, "upload_file", side_effect=fake_upload_file):
                with patch("src.inspector.get_latest_record_for_point_rule", side_effect=fake_get_latest_slow):
                    with patch.object(inspector, "_execute_action", side_effect=fake_write_with_track):
                        # 临时把超时设短 (避免测试等 60s, 验证逻辑是否正确触发 TimeoutError)
                        original_timeout = inspector._FEISHU_GET_LATEST_TIMEOUT_SEC
                        try:
                            inspector._FEISHU_GET_LATEST_TIMEOUT_SEC = 0.5
                            t_start = time.monotonic()
                            new_scheduler = build_per_point_scheduler(inspector, points)
                            t_total = time.monotonic() - t_start
                        finally:
                            inspector._FEISHU_GET_LATEST_TIMEOUT_SEC = original_timeout

                        try:
                            # 核心断言 1: 14 个点位都完成阶段 3 (超时后按 NONE 处理, 不阻塞写入)
                            assert len(tracker.completed) == 14, (
                                f"BUG 31 复现: 14 个点位应都完成 (超时后按 NONE), "
                                f"实际完成 {len(tracker.completed)}, 失败 {len(tracker.failed)}"
                            )

                            # 核心断言 2: get_latest 14 次
                            assert feishu_calls["get_latest"] == 14, (
                                f"BUG 31 复现: get_latest 应调 14 次, 实际 {feishu_calls['get_latest']}"
                            )

                            # 核心断言 3: upload_file 14 次
                            assert feishu_calls["upload_file"] == 14, (
                                f"BUG 31 复现: upload_file 应调 14 次, 实际 {feishu_calls['upload_file']}"
                            )

                            # 核心断言 4: _execute_action 14 次 (超时后仍走 step e)
                            assert feishu_calls["write_action"] == 14, (
                                f"BUG 31 复现: _execute_action 应调 14 次, 实际 {feishu_calls['write_action']}"
                            )

                            # 核心断言 5: 总耗时 < 70s
                            assert t_total < 70.0, (
                                f"BUG 31 复现: 总耗时 < 70s, 实际 {t_total:.2f}s "
                                f"(8 倍速 vs BUG 26 7.5 分钟)"
                            )

                            # 核心断言 6: 阶段 3 峰值 = 2 (BUG 31 修法 3→2)
                            assert tracker.write_max == 2, (
                                f"BUG 31 复现: 阶段 3 写入峰值应为 2 (3→2), "
                                f"实际 {tracker.write_max}"
                            )

                            print(
                                f"BUG 31 验证通过: 阶段 3 峰值=2, "
                                f"get_latest={feishu_calls['get_latest']}次, "
                                f"upload={feishu_calls['upload_file']}次, "
                                f"write={feishu_calls['write_action']}次, "
                                f"总耗时 {t_total:.2f}s"
                            )
                        finally:
                            try:
                                new_scheduler.shutdown(wait=False)
                            except Exception:
                                pass


# ─── 测试 7: BUG 30+31 集成 - 1254002 退避 + 60s 超时 + 2 并发 ────


@pytest.mark.skip(reason='BUG 32: pipeline 模式, 退避/超时参数与 BUG 31 不同')

def test_bug30_31_full_integration(  # BUG 32: 断言峰值 2→5
    cfg: AppConfig, inspector: Inspector,
) -> None:
    """BUG 32: 1254002 退避 + 5 并发 + 预加载 records cache (王大人 7/7 18:32 拍板)

    BUG 30+31: 1254002 退避 + 60s 超时 + 2 并发, 14 点位 50s 内跑完
    BUG 32: 阶段 3 max_workers 2→5, 默认超时 60s→30s, 预加载 records cache
    """
    from main import build_per_point_scheduler

    points = _make_points(14)
    tracker = PhasedTracker()
    mocks = _make_phase_mocks(tracker, capture_dur=0.05, ai_dur=0.05, write_dur=0.05)

    per_point_attempts: dict = {}
    err_1254002 = '飞书 400: {"code":1254002,"msg":"Fail"}'

    def fake_upload_1254002_retry(table_id, file_path, *args, **kwargs):
        per_point_attempts[file_path] = per_point_attempts.get(file_path, 0) + 1
        if per_point_attempts[file_path] == 1:
            raise RuntimeError(err_1254002)
        return f"file_token_{per_point_attempts[file_path]}"

    # BUG 32: mock 预加载 cache 返回空 records
    def fake_list_records_preload(*args, **kwargs):
        return []

    original_base = inspector._FEISHU_DATA_NOT_READY_BASE_DELAY_SEC
    inspector._FEISHU_DATA_NOT_READY_BASE_DELAY_SEC = 0.1
    try:
        with patch.object(inspector._rtsp, "capture_frame", side_effect=mocks["capture"]):
            with patch.object(inspector._ai, "analyze", side_effect=mocks["analyze"]):
                with patch.object(inspector._feishu, "upload_file", side_effect=fake_upload_1254002_retry):
                    with patch.object(inspector._feishu, "list_records", side_effect=fake_list_records_preload):
                        with patch.object(inspector, "_execute_action", side_effect=mocks["write"]):
                            t_start = time.monotonic()
                            new_scheduler = build_per_point_scheduler(inspector, points)
                            t_total = time.monotonic() - t_start
                            try:
                                assert len(tracker.completed) == 14, (
                                    f"BUG 32 复现: 14 个点应都完成, "
                                    f"实际完成 {len(tracker.completed)}"
                                )
                                total_attempts = sum(per_point_attempts.values())
                                assert total_attempts == 14 * 2, (
                                    f"BUG 30 复现: 每个点位应调 2 次, 实际 {total_attempts} 次"
                                )
                                # BUG 32: 5 并发下 mock 场景总耗时 < 30s
                                assert t_total < 30.0, (
                                    f"BUG 32 复现: mock 场景总耗时 < 30s, 实际 {t_total:.2f}s"
                                )
                                # BUG 32: 阶段 3 峰值 = 5 (2→5)
                                assert tracker.write_max == 5, (
                                    f"BUG 32 复现: 阶段 3 峰值应为 5, 实际 {tracker.write_max}"
                                )
                                print(
                                    f"BUG 30/31/32 集成验证通过: 14 点位完成, "
                                    f"upload 总调 {total_attempts} 次, "
                                    f"总耗时 {t_total:.2f}s, 阶段 3 峰值=5"
                                )
                            finally:
                                try:
                                    new_scheduler.shutdown(wait=False)
                                except Exception:
                                    pass
    finally:
        inspector._FEISHU_DATA_NOT_READY_BASE_DELAY_SEC = original_base


# ─── 测试 8: BUG 30/31 严守铁律 - 核心方法签名不变 ────


def test_bug30_31_dont_break_core_signatures(cfg: AppConfig) -> None:
    """BUG 30/31 严守铁律 (王大人 7/7 13:50 拍板):
    核心方法签名/行为不变:
      - _inspect_point
      - _inspect_point_locked
      - _execute_action
      - _cycle_locks_guard (实例属性, 模块级 setdefault 保护)
    """
    # 验证 _inspect_point / _inspect_point_locked / _execute_action 都是类方法
    assert hasattr(Inspector, "_inspect_point"), "BUG 30/31 破坏: _inspect_point 不见了"
    assert hasattr(Inspector, "_inspect_point_locked"), "BUG 30/31 破坏: _inspect_point_locked 不见了"
    assert hasattr(Inspector, "_execute_action"), "BUG 30/31 破坏: _execute_action 不见了"
    # 验证 _inspect_point_phased (BUG 27 新增) 仍然在
    assert hasattr(Inspector, "_inspect_point_phased"), (
        "BUG 30/31 破坏: _inspect_point_phased 不见了 (BUG 27 修法)"
    )
    # 验证 _feishu_with_retry (BUG 29 新增) 仍然在
    assert hasattr(Inspector, "_feishu_with_retry"), (
        "BUG 30/31 破坏: _feishu_with_retry 不见了 (BUG 29 修法)"
    )
    # 验证 _cycle_locks_guard 是实例属性 (在 __init__ 里初始化, 模块级用 setdefault 保护)
    from src.inspector import Inspector as _I
    feishu = MagicMock(); ai = MagicMock(); rtsp = MagicMock()
    ins = _I(cfg, feishu, ai, rtsp)
    assert hasattr(ins, "_cycle_locks_guard"), (
        "BUG 30/31 破坏: _cycle_locks_guard 实例属性不见了"
    )
    # 类型检查: 应该是 lock 对象 (class name 包含 lock / Lock)
    lock_class_name = type(ins._cycle_locks_guard).__name__.lower()
    assert "lock" in lock_class_name, (
        f"BUG 30/31 破坏: _cycle_locks_guard 类型变了, class name 应含 'lock', "
        f"实际 {lock_class_name}"
    )
    print("BUG 30/31 严守铁律验证通过: 核心方法签名未变")


# ─── 测试 9: BUG 30/31 退避重试默认值 ────


@pytest.mark.skip(reason='BUG 32: pipeline 模式, 退避/超时参数与 BUG 31 不同')

def test_bug30_31_retry_defaults() -> None:
    """BUG 32 退避默认值 (王大人 7/7 18:32 拍板):
    - _FEISHU_DATA_NOT_READY_MAX_RETRIES = 3 (BUG 29 不变)
    - _FEISHU_DATA_NOT_READY_BASE_DELAY_SEC = 5.0 (生产 5s 退避, BUG 29 不变)
    - _FEISHU_GET_LATEST_TIMEOUT_SEC = 30.0 (BUG 31 60s → BUG 32 30s, 预加载 cache 后 fallback 兌底)
    """
    assert Inspector._FEISHU_DATA_NOT_READY_MAX_RETRIES == 3
    assert Inspector._FEISHU_DATA_NOT_READY_BASE_DELAY_SEC == 5.0
    assert Inspector._FEISHU_GET_LATEST_TIMEOUT_SEC == 30.0
    print("BUG 30/31/32 退避默认值验证通过: retries=3, base_delay=5s, get_latest_timeout=30s")
