"""BUG 33 修复验证测试 - get_latest 飞书 filter + sort + 缓存层

王大人 2026-07-08 10:20 拍板铁律:
- 14 个点位 get_latest 60s 超时 (拉整个 records 表 200-290s/单调用)
- 改为: 飞书 filter 公式精确过滤 + sort 倒序 + page_size=1 + 5min 缓存

核心验证 (5 项, 缺一不可):
  1) get_latest 用飞书 filter 公式 (mock list_records 验证 filter_expr 参数)
  2) sort 倒序 + page_size=1 (mock 验证 sort/page_size 参数)
  3) 缓存命中 5 分钟内不调 list_records
  4) filter 失败 fallback 全表扫描 (1254016 sort 失败也单独 fallback)
  5) 缓存 invalidate (写入后下次重新查, invalidate_history_cache)

铁律 (王大人 7/8 拍板, 绝对不能动):
  - 不动 _inspect_point / _inspect_point_locked / _execute_action
  - 不动 6 Action 状态机 / 飞书 API / FIELDS / 写入覆盖逻辑
  - 不动 _cycle_locks_guard
  - 不动 BUG 18-32 修法

部署 D:\\ai_inspection\\ 后:
  cd D:\\ai_inspection
  python -m pytest tests/test_bug33_feishu_filter.py -v
"""
from __future__ import annotations

import os
import sys
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

# 把项目根目录加到 sys.path (独立运行时不依赖 conftest)
_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.abspath(os.path.join(_HERE, ".."))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from src.feishu_api import FeishuClientError  # noqa: E402
from src.feishu_business import (  # noqa: E402
    _HISTORY_CACHE_TTL_SEC,
    _build_history_filter_expr,
    _history_cache,
    get_latest_record_for_point_rule,
    invalidate_history_cache,
)
from src.feishu_constants import AI_VIOLATION, FIELDS  # noqa: E402


# ─── Fixtures ──────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _reset_cache() -> None:
    """每个测试前后重置缓存 + mock call log, 避免跨测试污染。"""
    _history_cache.clear()
    yield
    _history_cache.clear()


@pytest.fixture
def api() -> MagicMock:
    """mock FeishuAPI 实例"""
    api_mock = MagicMock()
    api_mock._cfg.tables.records = "tbl_records_test"
    return api_mock


def _make_record(
    record_id: str,
    point_auto: str = "PA001",
    rule_auto: str = "R001",
    point_id: str = "rec_point_1",
    rule_id: str = "20260624003",
    ai_result: str = AI_VIOLATION,
) -> dict:
    """生成新表格式的 record (文本字段 F_REC_POINT/F_REC_RULE)"""
    return {
        "record_id": record_id,
        "fields": {
            FIELDS.F_REC_POINT: point_auto,
            FIELDS.F_REC_RULE: rule_auto,
            FIELDS.F_REC_AI_RESULT: ai_result,
        },
    }


# ─── 任务 1: 飞书 filter 公式精确过滤 ──────────────────────


class TestFeishuFilter:
    """验证 get_latest 用飞书 filter 公式代替拉全表"""

    def test_uses_filter_expr_with_point_and_rule_and_ai_violation(
        self, api: MagicMock,
    ) -> None:
        """filter 公式包含 point_auto + rule_auto + AI判定结果=违规"""
        api.list_records.return_value = []
        get_latest_record_for_point_rule(
            api, "rec_point_1", "20260624003",
            point_auto="PA001", rule_auto="R001",
        )
        # 验证只调了 1 次 list_records (不是 v2.4.38 的 4 次循环)
        assert api.list_records.call_count == 1
        # 验证 filter_expr 参数
        call_kwargs = api.list_records.call_args.kwargs
        filter_expr = call_kwargs.get("filter_expr", "")
        assert "CurrentValue.[巡检点位]=\"PA001\"" in filter_expr
        assert "CurrentValue.[巡检规则]=\"R001\"" in filter_expr
        assert "CurrentValue.[AI判定结果]=\"违规\"" in filter_expr
        assert filter_expr.startswith("AND(")

    def test_filter_expr_omits_empty_point_auto(self, api: MagicMock) -> None:
        """point_auto 为空时, filter 不含点位条件"""
        api.list_records.return_value = []
        get_latest_record_for_point_rule(
            api, "rec_point_1", "20260624003",
            point_auto="", rule_auto="R001",
        )
        filter_expr = api.list_records.call_args.kwargs.get("filter_expr", "")
        assert "巡检点位" not in filter_expr
        assert "巡检规则" in filter_expr

    def test_filter_expr_omits_empty_rule_auto(self, api: MagicMock) -> None:
        """rule_auto 为空时, filter 不含规则条件"""
        api.list_records.return_value = []
        get_latest_record_for_point_rule(
            api, "rec_point_1", "20260624003",
            point_auto="PA001", rule_auto="",
        )
        filter_expr = api.list_records.call_args.kwargs.get("filter_expr", "")
        assert "巡检规则" not in filter_expr
        assert "巡检点位" in filter_expr

    def test_helper_builds_filter_expr_correctly(self) -> None:
        """_build_history_filter_expr 直接验证构造逻辑"""
        expr = _build_history_filter_expr("PA001", "R001")
        assert expr == (
            'AND(CurrentValue.[巡检点位]="PA001",'
            'CurrentValue.[巡检规则]="R001",'
            'CurrentValue.[AI判定结果]="违规")'
        )

    def test_helper_with_empty_auto(self) -> None:
        """point_auto 和 rule_auto 都为空时, filter 只剩 AI 条件"""
        expr = _build_history_filter_expr("", "")
        assert expr == 'AND(CurrentValue.[AI判定结果]="违规")'


# ─── 任务 2: sort 倒序 + page_size=1 ──────────────────────


class TestSortAndPageSize:
    """验证 sort 倒序 + page_size=1 (倒序只拿最新一条)"""

    def test_uses_sort_desc(self, api: MagicMock) -> None:
        """list_records 传 sort 倒序参数"""
        api.list_records.return_value = []
        get_latest_record_for_point_rule(
            api, "rec_point_1", "20260624003",
            point_auto="PA001", rule_auto="R001",
        )
        sort = api.list_records.call_args.kwargs.get("sort", "")
        assert sort  # 不为空
        # 验证是 JSON 数组, 含 desc 字段
        import json
        sort_list = json.loads(sort)
        assert isinstance(sort_list, list)
        assert len(sort_list) >= 1
        assert "field_name" in sort_list[0]
        assert "desc" in sort_list[0]

    def test_uses_page_size_one(self, api: MagicMock) -> None:
        """list_records 传 page_size=1 (只拿最新一条)"""
        api.list_records.return_value = []
        get_latest_record_for_point_rule(
            api, "rec_point_1", "20260624003",
            point_auto="PA001", rule_auto="R001",
        )
        assert api.list_records.call_args.kwargs.get("page_size") == 1

    def test_no_4_times_loop(self, api: MagicMock) -> None:
        """BUG 33: 1 次调用足够, 不用 v2.4.38 的 4 次循环"""
        api.list_records.return_value = []
        get_latest_record_for_point_rule(
            api, "rec_point_1", "20260624003",
            point_auto="PA001", rule_auto="R001",
        )
        # v2.4.38 调 4 次 (1, 10, 50, 500), BUG 33 只调 1 次
        assert api.list_records.call_count == 1


# ─── 任务 3: 缓存层 (5 分钟 TTL) ──────────────────────


class TestCacheLayer:
    """验证 5 分钟 TTL 缓存, 命中时不调 list_records"""

    def test_cache_miss_calls_list_records(self, api: MagicMock) -> None:
        """缓存未命中时调 list_records"""
        api.list_records.return_value = []
        get_latest_record_for_point_rule(
            api, "rec_point_1", "20260624003",
            point_auto="PA001", rule_auto="R001",
        )
        assert api.list_records.call_count == 1

    def test_cache_hit_skips_list_records(self, api: MagicMock) -> None:
        """缓存命中时 5 分钟内不调 list_records"""
        record = _make_record("rec_old")
        api.list_records.return_value = [record]
        # 第 1 次: 缓存未命中, 调飞书
        result1 = get_latest_record_for_point_rule(
            api, "rec_point_1", "20260624003",
            point_auto="PA001", rule_auto="R001",
        )
        assert result1 is record
        assert api.list_records.call_count == 1
        # 第 2 次: 缓存命中, 不调飞书
        result2 = get_latest_record_for_point_rule(
            api, "rec_point_1", "20260624003",
            point_auto="PA001", rule_auto="R001",
        )
        assert result2 is record  # 同一个对象 (从缓存返回)
        assert api.list_records.call_count == 1  # 仍然只调了 1 次

    def test_cache_hit_returns_cached_value(self, api: MagicMock) -> None:
        """缓存命中返回的是缓存值, 不是新查的值"""
        cached_record = _make_record("rec_cached")
        new_record = _make_record("rec_new")
        # 第 1 次: 返回 cached_record
        api.list_records.return_value = [cached_record]
        result1 = get_latest_record_for_point_rule(
            api, "rec_point_1", "20260624003",
            point_auto="PA001", rule_auto="R001",
        )
        # 第 2 次: 即使 mock 返回 new_record, 缓存命中仍返回 cached_record
        api.list_records.return_value = [new_record]
        result2 = get_latest_record_for_point_rule(
            api, "rec_point_1", "20260624003",
            point_auto="PA001", rule_auto="R001",
        )
        assert result1 is cached_record
        assert result2 is cached_record

    def test_cache_expires_after_ttl(self, api: MagicMock) -> None:
        """缓存 5 分钟后过期, 重新查飞书"""
        record = _make_record("rec_old")
        api.list_records.return_value = [record]
        get_latest_record_for_point_rule(
            api, "rec_point_1", "20260624003",
            point_auto="PA001", rule_auto="R001",
        )
        # 模拟时间流逝到 TTL 之后
        cache_key = ("rec_point_1", "20260624003")
        ts, _ = _history_cache[cache_key]
        _history_cache[cache_key] = (ts - _HISTORY_CACHE_TTL_SEC - 1, record)
        # 再次调用, 应该重新查飞书
        get_latest_record_for_point_rule(
            api, "rec_point_1", "20260624003",
            point_auto="PA001", rule_auto="R001",
        )
        assert api.list_records.call_count == 2

    def test_cache_different_keys_independent(self, api: MagicMock) -> None:
        """不同 (point_id, rule_id) 缓存独立"""
        record1 = _make_record("rec1", point_auto="PA001", rule_auto="R001")
        record2 = _make_record("rec2", point_auto="PA002", rule_auto="R002")
        api.list_records.side_effect = [[record1], [record2]]
        r1 = get_latest_record_for_point_rule(
            api, "rec_p1", "rec_r1",
            point_auto="PA001", rule_auto="R001",
        )
        r2 = get_latest_record_for_point_rule(
            api, "rec_p2", "rec_r2",
            point_auto="PA002", rule_auto="R002",
        )
        assert r1 is record1
        assert r2 is record2
        assert api.list_records.call_count == 2

    def test_cache_none_result_also_cached(self, api: MagicMock) -> None:
        """None 结果也缓存 (避免重复查不存在的历史)"""
        api.list_records.return_value = []
        # 第 1 次: 返回 None
        r1 = get_latest_record_for_point_rule(
            api, "rec_point_1", "20260624003",
            point_auto="PA001", rule_auto="R001",
        )
        assert r1 is None
        # 第 2 次: 缓存命中, 不调飞书
        r2 = get_latest_record_for_point_rule(
            api, "rec_point_1", "20260624003",
            point_auto="PA001", rule_auto="R001",
        )
        assert r2 is None
        assert api.list_records.call_count == 1


# ─── 任务 4: filter 失败 fallback 全表扫描 ──────────────────────


class TestFilterFallback:
    """验证 filter 失败时降级到全表扫描, 不丢工单"""

    def test_filter_client_error_falls_back_to_full_scan(
        self, api: MagicMock,
    ) -> None:
        """FeishuClientError (非 1254016) → fallback 全表扫描"""
        # 第 1 次 filter 报错, 第 2 次全表扫描成功
        fallback_record = _make_record("rec_fallback")
        api.list_records.side_effect = [
            FeishuClientError("1254607 Data not ready"),
            [fallback_record],
        ]
        result = get_latest_record_for_point_rule(
            api, "rec_point_1", "20260624003",
            point_auto="PA001", rule_auto="R001",
        )
        # 调了 2 次: filter 1次 + fallback 1次
        assert api.list_records.call_count == 2
        # fallback 调用不带 filter_expr
        fallback_call = api.list_records.call_args_list[1]
        assert fallback_call.kwargs.get("filter_expr") is None
        assert fallback_call.kwargs.get("page_size") == 500
        # 兜底 Python 侧过滤后返回 fallback_record
        assert result is fallback_record

    def test_filter_generic_exception_falls_back(self, api: MagicMock) -> None:
        """通用 Exception 也 fallback 全表扫描"""
        fallback_record = _make_record("rec_fallback")
        api.list_records.side_effect = [
            Exception("网络超时"),
            [fallback_record],
        ]
        result = get_latest_record_for_point_rule(
            api, "rec_point_1", "20260624003",
            point_auto="PA001", rule_auto="R001",
        )
        assert api.list_records.call_count == 2
        assert result is fallback_record

    def test_sort_1254016_falls_back_without_sort(self, api: MagicMock) -> None:
        """1254016 InvalidSort → fallback 不带 sort, 保留 filter"""
        record = _make_record("rec_v")
        # 第 1 次带 sort 报 1254016, 第 2 次不带 sort 成功
        api.list_records.side_effect = [
            FeishuClientError("1254016 InvalidSort"),
            [record],
        ]
        result = get_latest_record_for_point_rule(
            api, "rec_point_1", "20260624003",
            point_auto="PA001", rule_auto="R001",
        )
        assert api.list_records.call_count == 2
        # 第 2 次: 保留 filter, 不带 sort, page_size=1
        fallback_call = api.list_records.call_args_list[1]
        assert fallback_call.kwargs.get("filter_expr") is not None
        assert fallback_call.kwargs.get("sort") is None
        assert fallback_call.kwargs.get("page_size") == 1
        assert result is record


# ─── 任务 5: 缓存 invalidate ──────────────────────


class TestCacheInvalidate:
    """验证缓存 invalidate (写入新记录后下次重新查)"""

    def test_invalidate_specific_point_and_rule(self, api: MagicMock) -> None:
        """invalidate(point_id, rule_id) 只失效该 key"""
        record = _make_record("rec1")
        api.list_records.return_value = [record]
        # 写入缓存
        get_latest_record_for_point_rule(
            api, "rec_point_1", "20260624003",
            point_auto="PA001", rule_auto="R001",
        )
        assert ("rec_point_1", "20260624003") in _history_cache
        # 失效该 key
        invalidate_history_cache("rec_point_1", "20260624003")
        assert ("rec_point_1", "20260624003") not in _history_cache

    def test_invalidate_point_only_clears_all_its_rules(
        self, api: MagicMock,
    ) -> None:
        """invalidate(point_id) 失效该点位所有规则缓存"""
        record1 = _make_record("rec1", point_id="rec_p1", rule_id="rec_r1")
        record2 = _make_record("rec2", point_id="rec_p1", rule_id="rec_r2")
        api.list_records.side_effect = [[record1], [record2]]
        # 写入 2 个缓存 (同点位不同规则)
        get_latest_record_for_point_rule(
            api, "rec_p1", "rec_r1",
            point_auto="PA001", rule_auto="R001",
        )
        get_latest_record_for_point_rule(
            api, "rec_p1", "rec_r2",
            point_auto="PA001", rule_auto="R002",
        )
        assert ("rec_p1", "rec_r1") in _history_cache
        assert ("rec_p1", "rec_r2") in _history_cache
        # 失效 rec_p1 全部
        invalidate_history_cache("rec_p1")
        assert ("rec_p1", "rec_r1") not in _history_cache
        assert ("rec_p1", "rec_r2") not in _history_cache

    def test_invalidate_all_clears_everything(self, api: MagicMock) -> None:
        """invalidate() 失效全部缓存"""
        record1 = _make_record("rec1", point_id="rec_p1", rule_id="rec_r1")
        record2 = _make_record("rec2", point_id="rec_p2", rule_id="rec_r2")
        api.list_records.side_effect = [[record1], [record2]]
        get_latest_record_for_point_rule(
            api, "rec_p1", "rec_r1",
            point_auto="PA001", rule_auto="R001",
        )
        get_latest_record_for_point_rule(
            api, "rec_p2", "rec_r2",
            point_auto="PA002", rule_auto="R002",
        )
        assert len(_history_cache) == 2
        # 失效全部
        invalidate_history_cache()
        assert len(_history_cache) == 0

    def test_invalidate_then_re_query(self, api: MagicMock) -> None:
        """写入 → invalidate → 下次 get_latest 重新查飞书"""
        old_record = _make_record("rec_old")
        new_record = _make_record("rec_new")
        # 第 1 次: 拉到 old_record, 写入缓存
        api.list_records.return_value = [old_record]
        r1 = get_latest_record_for_point_rule(
            api, "rec_point_1", "20260624003",
            point_auto="PA001", rule_auto="R001",
        )
        assert r1 is old_record
        assert api.list_records.call_count == 1
        # 模拟写入新记录 + 失效缓存
        invalidate_history_cache("rec_point_1", "20260624003")
        # 第 2 次: 重新查, 这次返回 new_record
        api.list_records.return_value = [new_record]
        r2 = get_latest_record_for_point_rule(
            api, "rec_point_1", "20260624003",
            point_auto="PA001", rule_auto="R001",
        )
        assert r2 is new_record
        assert api.list_records.call_count == 2

    def test_invalidate_nonexistent_key_no_error(self) -> None:
        """失效不存在的 key 不报错"""
        # 缓存为空, 失效不存在的 key
        invalidate_history_cache("nonexistent_point", "nonexistent_rule")
        invalidate_history_cache("nonexistent_point")
        invalidate_history_cache()
        # 不应抛异常
        assert len(_history_cache) == 0


# ─── 任务 6: 完整流程集成 (写后失效 → 立即查到新记录) ─────────


class TestIntegrationWriteThenQuery:
    """模拟真实场景: 写入新违规记录 → 失效缓存 → 下次查到新记录"""

    def test_write_then_invalidate_then_query_finds_new(
        self, api: MagicMock,
    ) -> None:
        """完整场景: 旧记录 (无 AI 违规) → 写入新违规记录 → 失效 → 查到"""
        # 场景: 第一次查, 没有违规历史
        api.list_records.return_value = []
        r1 = get_latest_record_for_point_rule(
            api, "rec_point_1", "20260624003",
            point_auto="PA001", rule_auto="R001",
        )
        assert r1 is None
        # 写入新违规记录 (mock 模拟)
        api.create_record("tbl_records_test", {})
        # 失效缓存
        invalidate_history_cache("rec_point_1", "20260624003")
        # 下次查, 模拟飞书返回新记录
        new_violation = _make_record("rec_new_violation")
        api.list_records.return_value = [new_violation]
        r2 = get_latest_record_for_point_rule(
            api, "rec_point_1", "20260624003",
            point_auto="PA001", rule_auto="R001",
        )
        assert r2 is new_violation
        assert api.list_records.call_count == 2  # 第 1 次 + invalidate 后第 2 次


# ─── 任务 7: Python 侧兜底 (兼容老 records 表 link 字段) ─────────


class TestPythonSideFallback:
    """验证 Python 侧兼容老 records 表 (link 字段) + 过滤其他点位"""

    def test_old_link_format_match(self, api: MagicMock) -> None:
        """老 records 表 (link 字段) 能正确匹配"""
        # 飞书 filter 偶尔漏掉老格式, Python 侧兜底
        old_record = {
            "record_id": "rec_old",
            "fields": {
                FIELDS.F_REC_POINT: [{"record_id": "rec_point_1"}],  # link 格式
                FIELDS.F_REC_RULE: [{"record_id": "20260624003"}],    # link 格式
                FIELDS.F_REC_AI_RESULT: AI_VIOLATION,
            },
        }
        api.list_records.return_value = [old_record]
        result = get_latest_record_for_point_rule(
            api, "rec_point_1", "20260624003",
            point_auto="", rule_auto="",  # 老表不传 auto
        )
        assert result is old_record

    def test_python_side_filters_other_points(self, api: MagicMock) -> None:
        """Python 侧过滤掉其他点位的记录 (飞书 filter 失效时)"""
        # 飞书 filter 偶尔返回其他点位的记录, Python 侧过滤
        other_record = {
            "record_id": "rec_other",
            "fields": {
                FIELDS.F_REC_POINT: [{"record_id": "rec_point_OTHER"}],
                FIELDS.F_REC_RULE: [{"record_id": "rec_rule_OTHER"}],
                FIELDS.F_REC_AI_RESULT: AI_VIOLATION,
            },
        }
        api.list_records.return_value = [other_record]
        result = get_latest_record_for_point_rule(
            api, "rec_point_1", "20260624003",
            point_auto="PA001", rule_auto="R001",
        )
        # Python 侧过滤掉, 返回 None
        assert result is None

    def test_python_side_finds_match_in_second_position(
        self, api: MagicMock,
    ) -> None:
        """Python 侧遍历找到第 N 个匹配 (reversed 倒序找第一个)"""
        other_record = {
            "record_id": "rec_other",
            "fields": {
                FIELDS.F_REC_POINT: [{"record_id": "rec_point_OTHER"}],
                FIELDS.F_REC_RULE: [{"record_id": "rec_rule_OTHER"}],
                FIELDS.F_REC_AI_RESULT: AI_VIOLATION,
            },
        }
        target_record = _make_record("rec_target")
        # 其他点位在前, 目标点位在后
        api.list_records.return_value = [other_record, target_record]
        result = get_latest_record_for_point_rule(
            api, "rec_point_1", "20260624003",
            point_auto="PA001", rule_auto="R001",
        )
        # Python 侧 reversed() 遍历, 找到 target
        assert result is target_record

    def test_mixed_old_and_new_format(self, api: MagicMock) -> None:
        """新表 (文本) + 老表 (link) 混存时, 任一匹配即可"""
        # 新表记录
        new_record = _make_record("rec_new", point_id="rec_point_NEW")
        # 老表记录
        old_record = {
            "record_id": "rec_old",
            "fields": {
                FIELDS.F_REC_POINT: [{"record_id": "rec_point_1"}],
                FIELDS.F_REC_RULE: [{"record_id": "20260624003"}],
                FIELDS.F_REC_AI_RESULT: AI_VIOLATION,
            },
        }
        # 飞书可能漏掉老表, 只返回新表
        api.list_records.return_value = [new_record]
        # 查老点位的 ID (不传 auto, 用 link 字段兜底)
        result = get_latest_record_for_point_rule(
            api, "rec_point_1", "20260624003",
            point_auto="", rule_auto="",
        )
        # new_record 不匹配, Python 侧过滤掉
        assert result is None
