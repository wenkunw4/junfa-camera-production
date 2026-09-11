"""v2.8 业务回填表两个新字段：摄像头场景分类 + 持续报警次数"""
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import main as main_mod
from src.config import AppConfig
from src.feishu_constants import FIELDS
from src.inspector import AlarmStreakCounter, Inspector

from tests.conftest import make_config  # noqa: E402


# ─── 持续报警次数：进程内计数 + 本地持久化 ───────────────────

@pytest.fixture
def counter(tmp_path: Path) -> AlarmStreakCounter:
    return AlarmStreakCounter(tmp_path / "config" / "alarm_counters.json")


def test_violation_increments(counter: AlarmStreakCounter) -> None:
    assert [counter.update("p1", "违规") for _ in range(3)] == [1, 2, 3]


def test_normal_resets_to_zero(counter: AlarmStreakCounter) -> None:
    for _ in range(3):
        counter.update("p1", "违规")
    assert counter.update("p1", "正常") == 0


@pytest.mark.parametrize("status", ["无法判断", "无相关图像"])
def test_uncertain_neither_counts_nor_resets(
    counter: AlarmStreakCounter, status: str,
) -> None:
    """⭐ 「这一轮没看清」不是「恢复正常」——当成正常会把连续报警错误地打断"""
    counter.update("p1", "违规")
    counter.update("p1", "违规")
    assert counter.update("p1", status) == 2
    assert counter.update("p1", "违规") == 3


def test_points_are_counted_independently(counter: AlarmStreakCounter) -> None:
    counter.update("p1", "违规")
    counter.update("p1", "违规")
    counter.update("p2", "违规")
    assert (counter.get("p1"), counter.get("p2")) == (2, 1)


def test_survives_restart(tmp_path: Path) -> None:
    """⭐ 选择持久化的理由：NSSM 崩溃自启、升级、断电重启都不算"恢复正常"，
    一个连续违规三天的点位不该因为服务重启就从头数"""
    f = tmp_path / "config" / "alarm_counters.json"
    a = AlarmStreakCounter(f)
    for _ in range(5):
        a.update("p1", "违规")
    assert AlarmStreakCounter(f).get("p1") == 5


def test_corrupt_file_degrades_quietly(tmp_path: Path) -> None:
    """断电写坏了也不该挡住巡检 —— 下个周期会把真实值重新数回来"""
    f = tmp_path / "config" / "alarm_counters.json"
    f.parent.mkdir(parents=True)
    f.write_text('{"p1": 3', encoding="utf-8")      # 截断的 json
    a = AlarmStreakCounter(f)
    assert a.get("p1") == 0
    assert a.update("p1", "违规") == 1


def test_unwritable_path_still_counts_in_memory(tmp_path: Path) -> None:
    """写盘失败只告警：内存计数照常用，只是重启后会丢"""
    a = AlarmStreakCounter(tmp_path / "nonexistent\0bad" / "c.json")
    assert a.update("p1", "违规") == 1


def test_no_write_when_already_zero(tmp_path: Path) -> None:
    f = tmp_path / "config" / "alarm_counters.json"
    a = AlarmStreakCounter(f)
    assert a.update("p1", "正常") == 0
    assert not f.exists(), "本来就是 0，不该为此写盘"


def test_prune_drops_deleted_points(counter: AlarmStreakCounter) -> None:
    counter.update("p1", "违规")
    counter.update("p2", "违规")
    counter.prune({"p1"})
    assert counter.get("p1") == 1
    assert counter.get("p2") == 0


def test_atomic_write_leaves_no_tmp(tmp_path: Path) -> None:
    f = tmp_path / "config" / "alarm_counters.json"
    a = AlarmStreakCounter(f)
    a.update("p1", "违规")
    assert json.loads(f.read_text(encoding="utf-8")) == {"p1": 1}
    assert not list(f.parent.glob("*.tmp"))


# ─── 记录字段构造 ───────────────────────────────────────────

def _inspector() -> Inspector:
    return Inspector(make_config(), MagicMock(), MagicMock(), MagicMock())


def test_scene_and_streak_written() -> None:
    f = _inspector()._build_record_fields(
        point_name="10栋球机", point_auto="20260910001", unit_name="逸天峰2地块",
        rule_auto="20260624003", photo_token="tok",
        ai_reason="有垃圾", ai_status="违规",
        rec_status="首次报警", duration_ms=1200,
        scene="环境卫生", alarm_streak=3,
    )
    assert f[FIELDS.F_REC_SCENE] == "环境卫生"
    assert f[FIELDS.F_REC_ALARM_STREAK] == 3
    assert isinstance(f[FIELDS.F_REC_ALARM_STREAK], int), "飞书那边是数字字段"


def test_zero_streak_is_written_not_dropped() -> None:
    """0 是有意义的值（刚恢复正常），不能被当成"空"漏掉"""
    f = _inspector()._build_record_fields(
        point_name="x", point_auto="1", unit_name="", rule_auto="r",
        photo_token="t", ai_reason="", ai_status="正常",
        rec_status="AI判断正常", duration_ms=1, alarm_streak=0,
    )
    assert f[FIELDS.F_REC_ALARM_STREAK] == 0


def test_scene_omitted_when_empty() -> None:
    f = _inspector()._build_record_fields(
        point_name="x", point_auto="1", unit_name="", rule_auto="r",
        photo_token="t", ai_reason="", ai_status="正常",
        rec_status="AI判断正常", duration_ms=1,
    )
    assert FIELDS.F_REC_SCENE not in f
    assert FIELDS.F_REC_ALARM_STREAK not in f


def test_single_builder_no_duplicated_dicts() -> None:
    """⭐ 原先四处各拼一遍 fields，加个字段要改四处、必漏一处。
    这条守住"只有一个出处"。"""
    src = (Path(__file__).resolve().parent.parent / "src" / "inspector.py").read_text(
        encoding="utf-8")
    assert src.count("FIELDS.F_REC_POINT: point_auto") == 1


def test_scene_comes_from_scene_class_field() -> None:
    """⭐ 取的必须是点位表的「摄像头场景分类」（单选，回 '环境类' 这种文字），
    **不是**「巡检场景选择」—— 后者是查找引用，回的是选项 ID（["optkNZ4KrE"]），
    写进记录就是一串 optXXXX。两个字段名字像、位置挨着，最容易取错。"""
    src = (Path(__file__).resolve().parent.parent / "src" / "inspector.py").read_text(
        encoding="utf-8")
    assert "FIELDS.F_POINTS_SCENE_CLASS" in src
    assert "FIELDS.F_POINTS_SCENE_SELECT" not in src, "选项 ID 字段不该被读"


def test_scene_read_from_real_cell_shapes() -> None:
    """按真实单元格形状走一遍读取 —— 上一版就是因为测试直接手传
    scene="环境卫生"、没走读取路径，才没发现取错了字段"""
    from src.inspector import _cell_text_local
    assert _cell_text_local("环境类") == "环境类"          # 单选真实形状
    assert _cell_text_local(None) == ""
    # 选项 ID 形状：真取到这个说明字段选错了，这里只是记录它长什么样
    assert _cell_text_local(["optkNZ4KrE"]) == "optkNZ4KrE"


def test_pipeline_reads_scene_from_point_fields() -> None:
    """流水线里 scene 必须从 point 的 fields 取，不是从规则或别处"""
    src = (Path(__file__).resolve().parent.parent / "src" / "inspector.py").read_text(
        encoding="utf-8")
    assert 'point.get("fields", {}).get(FIELDS.F_POINTS_SCENE_CLASS)' in src


def test_streak_advances_before_noop_branch() -> None:
    """⭐ 仅违规模式下 AI 正常不写记录，但计数照样要归零 ——
    计数跟的是现实，不是写没写。所以推进必须在 NOOP 分支之前。"""
    src = (Path(__file__).resolve().parent.parent / "src" / "inspector.py").read_text(
        encoding="utf-8")
    i_update = src.index("streak = self._alarm_streak.update(point_id, ai_result.status)")
    i_noop = src.index("if action == Action.NOOP:", i_update - 4000)
    assert i_update < i_noop


# ─── v2.8 业务表下发 ────────────────────────────────────────

def _cfg() -> AppConfig:
    c = make_config()
    c.feishu.biz_app_token = "老token"
    c.feishu.tables.records = "tbl老表"
    return c


def test_biz_tables_applied_from_model_row() -> None:
    c = _cfg()
    assert main_mod._apply_biz_tables(
        c, {"_biz_app_token": "Bxdgbi0RTau5mBsb09qcaufcncE",
            "_biz_records_table": "tblFSL6TvXDoiKPb"}) is True
    assert c.feishu.biz_app_token == "Bxdgbi0RTau5mBsb09qcaufcncE"
    assert c.feishu.tables.records == "tblFSL6TvXDoiKPb"


@pytest.mark.parametrize("remote", [
    None,
    {},
    {"_biz_app_token": "", "_biz_records_table": ""},
])
def test_falls_back_to_config_yaml(remote) -> None:
    """171 行里任何一行没填，那台机器就完全写不了记录 —— 回落必须留着"""
    c = _cfg()
    assert main_mod._apply_biz_tables(c, remote) is False
    assert (c.feishu.biz_app_token, c.feishu.tables.records) == ("老token", "tbl老表")


@pytest.mark.parametrize(("tok", "tbl"), [("只有token", ""), ("", "只有表")])
def test_half_filled_is_refused(tok: str, tbl: str) -> None:
    """⭐ 只填一半会变成"新 base 的旧表"或反过来，比完全没配更难查"""
    c = _cfg()
    assert main_mod._apply_biz_tables(
        c, {"_biz_app_token": tok, "_biz_records_table": tbl}) is False
    assert c.feishu.tables.records == "tbl老表"


def test_no_write_when_identical() -> None:
    c = _cfg()
    assert main_mod._apply_biz_tables(
        c, {"_biz_app_token": "老token", "_biz_records_table": "tbl老表"}) is False


def test_get_app_token_picks_up_change() -> None:
    """FeishuConfig.get_app_token 是调用时读的，所以回填后立刻生效，
    不用重建已经建好的 FeishuAPI 客户端"""
    c = _cfg()
    main_mod._apply_biz_tables(
        c, {"_biz_app_token": "新token", "_biz_records_table": "tbl新表"})
    assert c.feishu.get_app_token("tbl新表") == "新token"


def test_installer_no_longer_asks_for_biz_tables() -> None:
    ui = (Path(__file__).resolve().parent.parent / "installer" / "installer_ui.py").read_text(
        encoding="utf-8")
    assert "self.biz_token = QLineEdit()" not in ui
    assert "业务表 token 不能为空" not in ui
