"""真实中台配置、流水线和发件箱，模型与摄像头均为本地替身。"""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import Mock

from PIL import Image
import pytest

from src.ai_provider import AIJSONError, AIResult, BaseAIProvider
from src.event_tracker import Verdict
from src.inspection_tags import point_rules
from src.inspector import Inspector
from src.rtsp_capture import CaptureResult
from tests.test_hub_mode import _runtime


def _scene(code, status="正常", reason="", category="", boxes=None):
    return dict(code=code, status=status, reason=reason, category=category, bboxes=boxes or [])


def _response(*scenes):
    # 模型自报的总状态故意与分项不一致，聚合以逐条结论为准。
    return BaseAIProvider.__new__(BaseAIProvider)._parse_response(
        json.dumps({"status": "正常", "scenes": scenes}, ensure_ascii=False))


@pytest.fixture
def rig(tmp_path):
    hub, remote = _runtime(tmp_path)
    point = remote.package["points"][0]
    point["rule_codes"] = ["P", "E", "F", "W"]
    point["rule_code"] = "P"
    remote.package["rules"] = {
        code: {"tag": tag, "fields": {"Prompts": tag + "单项输出模板", "业务判定标准": tag + "判断标准"}}
        for code, tag in zip("PEFWX", ("违停车", "环境卫生", "火灾", "淹水", "禁止吸烟"))
    }
    hub.refresh(force=True)
    image = tmp_path / "frame.jpg"
    ai = Mock()
    camera = Mock()

    def take_frame(*args, **kwargs):
        Image.new("RGB", (640, 480)).save(image)
        return CaptureResult(True, str(image), None, 15)

    camera.capture_frame.side_effect = take_frame
    inspector = Inspector(hub.cfg, SimpleNamespace(hub=hub), ai, camera)
    inspector.fleet_single = True
    inspector._enable_hot_reload = False
    yield inspector, hub, remote, ai
    hub.store.close()


def test_single_analysis_one_create_and_one_bump(rig):
    inspector, hub, remote, ai = rig
    ai.analyze.return_value = _response(
        _scene("W", "违规", "道路积水", "保洁"),
        _scene("P"), _scene("E"), _scene("F", "违规", "明火", "秩序"),
    )
    for n in (1, 2):
        report = inspector.run_cycle()
        assert report.ai_success == report.screenshot_success == 1
        assert ai.analyze.call_count == n and not ai.ask.called
        prompt = ai.analyze.call_args.args[1]
        assert all(tag + "判断标准" in prompt for tag in ("违停车", "环境卫生", "火灾", "淹水"))
        assert "禁止吸烟" not in prompt and "单项输出模板" not in prompt
        hub.flush()
        assert len(remote.events) == n
        event = remote.events[-1]
        assert event["rule_code"] == "F"
        assert event["matched_rule_codes"] == ["F", "W"]
        assert event["category"] == "秩序" and event["ai_status"] == "违规"
        assert event["ai_reason"] == "【火灾】明火；【淹水】道路积水"
    assert [e["action"] for e in remote.events] == ["create", "bump"]
    assert len({e["event_id"] for e in remote.events}) == 1


def test_crop_rejection_keeps_unboxed_other_scene(rig, monkeypatch):
    inspector, hub, remote, ai = rig
    record = Mock()
    monkeypatch.setattr("src.central_capture.record_round", record)
    ai.analyze.return_value = _response(
        _scene("P", "违规", "疑似违停", "秩序",
               [{"label": "违停车", "box_2d": [70, 50, 500, 800]}]),
        _scene("E"), _scene("F", "违规", "有明火", "秩序"), _scene("W"),
    )
    ai.ask.return_value = '{"违规":"否","理由":"车位内"}'
    inspector.run_cycle()
    hub.flush()
    assert ai.ask.call_count == 2
    assert record.call_count == 1
    assert record.call_args.args[-1] == {"P": "正常", "E": "正常", "F": "违规", "W": "正常"}
    assert len(remote.events) == 1
    assert remote.events[0]["matched_rule_codes"] == ["F"]
    assert remote.events[0]["rule_code"] == "F"
    assert remote.events[0]["ai_reason"] == "【火灾】有明火"
    assert not remote.events[0]["boxes"]


def test_unassigned_or_invalid_binding_never_runs_legacy_rules(rig):
    inspector, hub, _, ai = rig
    hub.package["points"][0]["rule_codes"] = []
    assert hub.points()[0]["rule_codes"] == []
    for codes in ([], ["P", "missing"], None):
        inspector._points_cache = None
        hub.package["points"][0]["rule_codes"] = codes
        assert inspector.run_cycle().normal_skipped == 1
    assert not ai.analyze.called and not inspector._rtsp.capture_frame.called
    assert point_rules({"fields": {"巡检规则": "old"}}) == ["old"]


def test_single_tag_prefers_binding_over_stale_lookup(rig):
    inspector, hub, remote, ai = rig
    hub.package["points"][0]["rule_codes"] = ["E", "E"]
    ai.analyze.return_value = AIResult("违规", "散落垃圾", "{}")
    inspector.run_cycle()
    hub.flush()
    assert len(remote.events) == 1
    assert "环境卫生单项输出模板" in ai.analyze.call_args.args[1]
    assert "违停车单项输出模板" not in ai.analyze.call_args.args[1]
    assert remote.events[0]["matched_rule_codes"] == ["E"]
    assert remote.events[0]["rule_code"] == "E"


@pytest.mark.parametrize("scenes", [
    [_scene("P")],
    [_scene("P"), _scene("E"), _scene("X", "违规")],
    [_scene("P"), _scene("P"), _scene("E")],
    [_scene("P"), _scene("E", "未知状态")],
])
def test_bad_response_never_counts_as_normal(rig, scenes, tmp_path):
    inspector, hub, remote, ai = rig
    image = tmp_path / "shot.jpg"
    image.write_bytes(b"test")
    ai.analyze.return_value = _response(*scenes)
    with pytest.raises(AIJSONError):
        inspector._analyze_scenes("recP", str(image), ["P", "E"], hub.rules(), True)


def test_uncertain_prevents_false_recovery(rig):
    inspector, hub, remote, ai = rig
    hub.package["points"][0]["rule_codes"] = ["P", "E"]
    ai.analyze.return_value = _response(_scene("P", "违规", "占用通道"), _scene("E"))
    inspector.run_cycle()
    ai.analyze.return_value = _response(_scene("P", "无法判断"), _scene("E"))
    for _ in range(3):
        inspector.run_cycle()
    hub.flush()
    assert [e["action"] for e in remote.events] == ["create"]
    ai.analyze.return_value = _response(_scene("P"), _scene("E"))
    for _ in range(3):
        inspector.run_cycle()
    hub.flush()
    assert [e["action"] for e in remote.events] == ["create", "close"]


def test_multiple_hit_boxes_merge_into_previous_event(rig):
    inspector, hub, remote, ai = rig
    first = _scene("F", "违规", "明火", "秩序", [{"label": "火情", "box_2d": [20, 30, 90, 90]}])
    second = _scene("E", "违规", "杂物", "保洁", [{"label": "杂物", "box_2d": [570, 540, 750, 810]}])
    ai.analyze.return_value = _response(_scene("P"), _scene("E"), first, _scene("W"))
    inspector.run_cycle()
    hub.flush()
    ai.analyze.return_value = _response(_scene("P"), second, first, _scene("W"))
    inspector.run_cycle()
    hub.flush()
    assert [e["action"] for e in remote.events] == ["create", "bump"]
    create, update = remote.events
    assert create["event_id"] == update["event_id"]
    assert update["matched_rule_codes"] == ["E", "F"]
    assert update["ai_reason"] == "【环境卫生】杂物；【火灾】明火"
    assert len(update["boxes"]) == 2


def test_partial_answer_keeps_clear_violation(rig, monkeypatch):
    inspector, hub, remote, ai = rig
    record = Mock()
    monkeypatch.setattr("src.central_capture.record_round", record)
    payload = {"scenes": [_scene("F", "违规", "可见明火", "秩序")]}
    raw = "```json\n" + json.dumps(payload, ensure_ascii=False) + "\n```"
    ai.analyze.return_value = BaseAIProvider.__new__(BaseAIProvider)._parse_response(raw)
    inspector.run_cycle()
    hub.flush()
    assert len(remote.events) == 1
    assert remote.events[0]["matched_rule_codes"] == ["F"]
    assert "可见明火" in remote.events[0]["ai_reason"]
    assert "未返回" in remote.events[0]["ai_reason"]
    assert record.call_args.args[-1] == {"P": "分析失败", "E": "分析失败", "F": "违规", "W": "分析失败"}


@pytest.mark.parametrize("status", ["正常", "违规", "无法判断"])
def test_scene_counts_are_independent_of_point_outcome(rig, status, monkeypatch):
    inspector, hub, remote, ai = rig
    record = Mock()
    monkeypatch.setattr("src.central_capture.record_round", record)
    ai.analyze.return_value = _response(_scene("W"), _scene("E", status), _scene("F"), _scene("P"))
    inspector.run_cycle()
    assert record.call_count == 1
    assert record.call_args.args[1] == status
    assert record.call_args.args[-1] == {"P": "正常", "E": status, "F": "正常", "W": "正常"}


def test_partial_without_hit_is_not_a_recovery_but_keeps_answered_counts(rig, monkeypatch):
    inspector, hub, remote, ai = rig
    record = Mock()
    monkeypatch.setattr("src.central_capture.record_round", record)
    ai.analyze.return_value = _response(_scene("P"), _scene("E", "无法判断"))
    inspector.run_cycle()
    hub.flush()
    assert not remote.events
    assert record.call_count == 1
    assert record.call_args.args[1] == "分析失败"
    assert record.call_args.args[-1] == {"P": "正常", "E": "无法判断", "F": "分析失败", "W": "分析失败"}


def test_invalid_coordinates_still_report_new_hits_on_open_event(rig):
    inspector, hub, remote, ai = rig
    ai.analyze.return_value = _response(_scene("P"), _scene("E"), _scene("F", "违规", "明火"), _scene("W"))
    inspector.run_cycle()
    hub.flush()
    ai.analyze.return_value = _response(
        _scene("P"), _scene("E"), _scene("F", "违规", "明火"),
        _scene("W", "违规", "积水", "保洁", [{"label": "积水", "box_2d": [0, 0, 0, 0]}]),
    )
    inspector.run_cycle()
    hub.flush()
    assert [r["action"] for r in remote.events] == ["create", "bump"]
    assert remote.events[-1]["matched_rule_codes"] == ["F", "W"]
    assert remote.events[-1]["ai_reason"] == "【火灾】明火；【淹水】积水"


def test_compare_only_never_replaces_old_reason_or_category(rig, monkeypatch):
    inspector, hub, remote, ai = rig
    fire = _scene("F", "违规", "可见明火", "秩序", [{"label":"明火", "box_2d":[20, 30, 90, 90]}])
    ai.analyze.return_value = _response(_scene("P"), _scene("E"), fire, _scene("W"))
    inspector.run_cycle()
    hub.flush()
    first = remote.events[0]
    monkeypatch.setattr(inspector._events, "_compare", lambda *args: Verdict.PRESENT)
    ai.analyze.return_value = _response(_scene("P"), _scene("E"), _scene("F"), _scene("W"))
    inspector.run_cycle()
    hub.flush()
    other = _scene("W", "违规", "路面积水", "保洁", [{"label":"积水", "box_2d":[650, 710, 770, 910]}])
    ai.analyze.return_value = _response(_scene("P"), _scene("E"), _scene("F"), other)
    inspector.run_cycle()
    hub.flush()
    updates = [r for r in remote.events if r["event_id"] == first["event_id"] and r["action"] == "bump"]
    assert len(updates) == 2
    for update in updates:
        assert not update["ai_reason"] and not update["category"] and not update.get("matched_rule_codes")
    assert hub.store.get_event(first["event_id"])["ai_reason"] == first["ai_reason"]
