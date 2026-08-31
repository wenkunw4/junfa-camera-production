"""BUG 45: zhipu thinking mode 偶发输出残缺 JSON 的容错解析

王大人 2026-07-14 17:00 拍板:
- GLM-4.1V-Thinking-Flash 在 thinking 模式下偶尔输出:
  1. <|begin_of_box|> 前缀 (zhipu 内部 box 标记)
  2. 缺开头 {
  3. 缺 "reason" 字段的开头引号
  4. 整体结构不完整
- 修法: src/ai_provider/base.py _normalize_response + _extract_fields_fallback
  容错修复 4 类异常, 对正常 JSON 完全无影响.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.ai_provider.base import BaseAIProvider


def test_normalize_normal_json():
    """#1 baseline: 正常 JSON 不动"""
    raw = '{"reason":"ok","status":"正常","bboxes":[]}'
    out = BaseAIProvider._normalize_response(raw)
    assert out == raw, f"normal JSON should not change, got {out!r}"


def test_normalize_strip_begin_box():
    """去 <|begin_of_box|> 前缀"""
    raw = "<|begin_of_box|>{'reason':'ok','status':'正常','bboxes':[]}"
    out = BaseAIProvider._normalize_response(raw)
    assert "<|begin_of_box|>" not in out
    assert out.startswith("{")


def test_normalize_strip_end_box():
    """去 <|end_of_box|> 后缀"""
    raw = '{"reason":"ok","status":"正常","bboxes":[]}<|end_of_box|>'
    out = BaseAIProvider._normalize_response(raw)
    assert "<|end_of_box|>" not in out
    assert out.endswith("}")


def test_normalize_missing_leading_brace_reason():
    """缺开头 { + 缺 reason 引号: {reason":"..."""
    raw = '<|begin_of_box|>reason":"公区整洁","status":"正常","bboxes":[]}'
    out = BaseAIProvider._normalize_response(raw)
    # 修复后应能被正则提取
    extracted = BaseAIProvider._extract_fields_fallback(out)
    assert extracted is not None
    status, reason, bboxes = extracted
    assert status == "正常"
    assert reason == "公区整洁"
    assert bboxes == []


def test_normalize_missing_leading_brace_no_reason():
    """缺 { 但没有 reason 字段: 走 idx 找 {"""
    raw = '<|begin_of_box|><>{"reason":"ok","status":"正常"}'
    out = BaseAIProvider._normalize_response(raw)
    assert out.startswith("{")


def test_normalize_no_brace_at_all():
    """完全没有 {: 包成保守结果"""
    raw = "thinking now..."
    out = BaseAIProvider._normalize_response(raw)
    data = json.loads(out)
    assert data["status"] == "无法判断"
    assert "thinking now..." in data["reason"]


def test_normalize_empty():
    """空字符串不动"""
    assert BaseAIProvider._normalize_response("") == ""


def test_extract_fallback_complete():
    """正则提取: 完整 reason+status"""
    raw = '{reason":"公区整洁","status":"正常","bboxes":[]}'
    result = BaseAIProvider._extract_fields_fallback(raw)
    assert result is not None
    status, reason, bboxes = result
    assert status == "正常"
    assert reason == "公区整洁"


def test_extract_fallback_only_reason():
    """正则提取: 只有 reason 没有 status → 保守 status=无法判断"""
    raw = 'reason":"垃圾桶满溢","bboxes":[]}'
    result = BaseAIProvider._extract_fields_fallback(raw)
    assert result is not None
    status, reason, _ = result
    assert status == "无法判断"
    assert reason == "垃圾桶满溢"


def test_extract_fallback_violation():
    """正则提取: status=违规"""
    raw = 'reason":"垃圾桶满溢","status":"违规"'
    result = BaseAIProvider._extract_fields_fallback(raw)
    assert result is not None
    status, reason, _ = result
    assert status == "违规"
    assert reason == "垃圾桶满溢"


def test_extract_fallback_no_match():
    """正则提取: 完全提取不出 → None"""
    raw = "random text without json keywords"
    result = BaseAIProvider._extract_fields_fallback(raw)
    assert result is None


def test_real_world_zhihuibao_error():
    """王大人 2026-07-14 16:57:38 报错的真实原文"""
    raw = '<|begin_of_box|>reason":"公区及绿化区域整洁，垃圾桶无满溢，无乱扔垃圾","status":"正常","bboxes":[]}'
    out = BaseAIProvider._normalize_response(raw)
    # json.loads 失败 (缺引号), 但正则兜底成功
    try:
        json.loads(out)
        json_ok = True
    except json.JSONDecodeError:
        json_ok = False
    assert not json_ok, "should fail json.loads"
    extracted = BaseAIProvider._extract_fields_fallback(out)
    assert extracted is not None
    status, reason, bboxes = extracted
    assert status == "正常"
    assert "公区及绿化区域整洁" in reason
    assert bboxes == []


def test_full_parse_via_normalize():
    """端到端: _normalize_response 后 json.loads 应该成功（完整 JSON 场景）"""
    raw = '{"reason":"垃圾桶正常","status":"正常","bboxes":[]}'
    out = BaseAIProvider._normalize_response(raw)
    data = json.loads(out)
    assert data["status"] == "正常"
    assert data["reason"] == "垃圾桶正常"


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-v"]))
