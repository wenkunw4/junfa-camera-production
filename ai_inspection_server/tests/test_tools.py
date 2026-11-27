"""运维工具脚本离线单测：天问误判反馈监控、花名册同步与人员刷新。"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from conftest import jpeg

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"


def _load_tool(name: str):
    if str(TOOLS) not in sys.path:
        sys.path.insert(0, str(TOOLS))
    spec = importlib.util.spec_from_file_location(name, TOOLS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# ── monitor_tianwen_feedback.py ──

@pytest.mark.parametrize("text,expected", [
    ("现场核实属于AI误判，实际为业主合法停车", True),
    ("误报，垃圾桶为空", True),
    ("识别错误，阴影当成积水", True),
    ("经排查并非AI误判，确实违停", False),
    ("排查是否误判？", False),
    ("待核实误报", False),
    ("已清理完成", False),
])
def test_feedback_confirmed_filter(text, expected):
    mod = _load_tool("monitor_tianwen_feedback")
    assert mod.confirmed(text) is expected


def test_make_alert_parses_order_and_deduplicates_doubled_site_name():
    mod = _load_tool("monitor_tianwen_feedback")
    eid = "12345678-1234-4123-8123-123456789abc"
    row = {
        "id": "ord-1",
        "incident_num": "QYF202611011155",
        "incident_content": (
            f"【AI巡检 AIX-{eid}】观云海云漫岭观云海云漫岭·1栋垃圾房·保洁："
            "垃圾满溢。首次发现 2026-11-17 09:00。AI 视频巡检自动报事"
        ),
        "incident_state": "3",
        "note": "现场核查为AI误判，实际已清空",
        "action": "处理",
        "at_time": "2026-11-17 09:20:00",
    }
    text = mod.make_alert(row)
    assert text is not None
    assert "工单 QYF202611011155 反馈误判" in text
    assert "地块：观云海云漫岭\n" in text
    assert "点位：1栋垃圾房\n" in text
    assert "原报警（保洁）：垃圾满溢\n" in text

    # 测试单与未确认文本应被跳过
    assert mod.make_alert(dict(row, incident_content="测试" + row["incident_content"])) is None
    assert mod.make_alert(dict(row, note="并非误判，已整改")) is None


def test_image_sources_and_retained_path(tmp_path, monkeypatch):
    mod = _load_tool("monitor_tianwen_feedback")
    nested = json.dumps(json.dumps({
        "Img": ["https://twhr.wy-jf.com/crm/common/download?fileName=/2026/11/17/a.jpg&delete=false"],
        "dealBeforeImg": ["https://twhr.wy-jf.com/crm/common/download?fileName=/2026/11/17/b.jpg&delete=false"],
    }))
    assert mod.image_sources(nested, original=True) == [
        ("原报警截图", "https://twhr.wy-jf.com/crm/common/download?fileName=/2026/11/17/a.jpg&delete=false")
    ]
    assert mod.image_sources(nested, original=False) == [
        ("现场反馈（处理前）", "https://twhr.wy-jf.com/crm/common/download?fileName=/2026/11/17/b.jpg&delete=false"),
        ("现场反馈照片", "https://twhr.wy-jf.com/crm/common/download?fileName=/2026/11/17/a.jpg&delete=false"),
    ]

    monkeypatch.setattr(mod, "IMAGE_ROOT", tmp_path)
    eid = "12345678-1234-4123-8123-123456789abc"
    p = mod.retained_path(f"【AI巡检 AIX-{eid}】某地块·某点位·保洁：原因。首次发现 2026-11-17 09:00。")
    assert p == tmp_path / "2026" / "11" / "17" / f"{eid}_first.jpg"


def test_fetch_image_rejects_untrusted_urls():
    mod = _load_tool("monitor_tianwen_feedback")
    for bad in (
        "http://twhr.wy-jf.com/crm/common/download?fileName=/2026/11/17/a.jpg&delete=false",
        "https://evil.example/crm/common/download?fileName=/2026/11/17/a.jpg&delete=false",
        "https://twhr.wy-jf.com/crm/common/download?fileName=/../etc/passwd&delete=false",
        "https://twhr.wy-jf.com/other?fileName=/2026/11/17/a.jpg&delete=false",
    ):
        with pytest.raises(ValueError, match="无法识别的天问附件地址"):
            mod.fetch_image(bad)


def test_picture_card_falls_back_to_retained_local_image(tmp_path, monkeypatch):
    mod = _load_tool("monitor_tianwen_feedback")
    monkeypatch.setattr(mod, "IMAGE_ROOT", tmp_path)
    eid = "12345678-1234-4123-8123-123456789abc"
    retained = tmp_path / "2026" / "11" / "17" / f"{eid}_first.jpg"
    retained.parent.mkdir(parents=True)
    retained.write_bytes(jpeg())

    uploaded = []

    class FakeBot:
        def upload_image(self, data):
            uploaded.append(len(data))
            return f"img_{len(uploaded)}"

    row = {
        "incident_num": "QYF202611011155",
        "incident_content": f"【AI巡检 AIX-{eid}】测试地块·1号口·秩序：违停。首次发现 2026-11-17 09:00。",
        "original_files": None,
        "feedback_files": None,
    }
    card = mod.picture_card(row, "标题\n正文行", FakeBot())
    assert len(uploaded) == 1
    assert any(el.get("tag") == "img" and el.get("img_key") == "img_1" for el in card["elements"])
    assert any("中台留存" in str(el) for el in card["elements"])


# ── refresh_roster_people.py ──

def test_load_temporary_numbers_supports_list_dict_and_missing(tmp_path):
    mod = _load_tool("refresh_roster_people")
    assert mod.load_temporary_numbers(tmp_path / "missing.json") == {}

    as_list = tmp_path / "list.json"
    as_list.write_text(json.dumps([
        {"name": "测试甲", "old_number": "1001", "new_number": "2001"},
        {"name": "", "old_number": "1002", "new_number": "2002"},
    ], ensure_ascii=False), encoding="utf-8")
    assert mod.load_temporary_numbers(as_list) == {("测试甲", "1001"): "2001"}

    as_dict = tmp_path / "dict.json"
    as_dict.write_text(json.dumps({"测试乙|1003": "2003"}, ensure_ascii=False), encoding="utf-8")
    assert mod.load_temporary_numbers(as_dict) == {("测试乙", "1003"): "2003"}


# ── sync_roster_source.py ──

def test_sync_roster_source_index_validates_uniqueness():
    mod = _load_tool("sync_roster_source")
    rows = [
        {"record_id": "r1", "fields": {"序号": "1", "项目": "项目A", "标准地块": "地块A"}},
        {"record_id": "r2", "fields": {"序号": "2", "项目": "项目B", "标准地块": "地块B"}},
    ]
    by_serial, by_plot = mod.index(rows)
    assert by_serial["1"]["record_id"] == "r1"
    assert by_plot[("项目B", "地块B")]["record_id"] == "r2"

    with pytest.raises(ValueError, match="标识缺失或重复"):
        mod.index(rows + [{"record_id": "r3", "fields": {"序号": "1", "项目": "项目C", "标准地块": "地块C"}}])
