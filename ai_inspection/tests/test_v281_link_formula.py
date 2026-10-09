"""link 是公式字段，回的是 [{"type":"text","text":"rtsp://..."}] 而不是字符串

生产事故：飞书把「link」从文本改成公式(20) 之后，它回 list。下游有**两条**
消费路径 —— 老的 _inspect_point_locked 和流水线 capture worker —— v2.7 只给
其中一条加了 _link_text，另一条继续裸取，而生产上跑的正是漏掉的那条。
ffmpeg 收到个 list，报 "expected str, bytes or os.PathLike object, not list"，
这条报错完全指不到根因。

所以这组用例盯的不是"能不能转换"，而是**每一条路径都转换了**。
"""
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.feishu_business import get_active_points_for_site
from src.feishu_constants import FIELDS
from src.inspector import _link_text
from src.rtsp_capture import RTSPCapture

URL = "rtsp://admin:pw@192.168.12.104:554/Streaming/Channels/101"
#: 飞书公式字段的真实回参形状（实测自 tblwHKS6ZNVRgtpo）
FORMULA_CELL = [{"text": URL, "type": "text"}]


# ─── 取值本身 ───────────────────────────────────────────────

@pytest.mark.parametrize(("cell", "want"), [
    (FORMULA_CELL, URL),                       # 公式回的 list
    (URL, URL),                                # 公式也可能直接回字符串
    ([{"type": "text", "text": URL}], URL),
    (None, ""),
    ([], ""),
    ("", ""),
])
def test_link_text_handles_every_shape(cell, want: str) -> None:
    assert _link_text(cell) == want


# ─── 装载处就拍平：下游永远拿不到 list ──────────────────────

def _api(rows: list[dict]) -> MagicMock:
    api = MagicMock()
    api._cfg.tables.points = "tbl_points"
    api.list_records.return_value = rows
    return api


def test_link_is_flattened_at_load() -> None:
    """⭐ 与其指望每个消费点都记得转换，不如让它们永远拿不到 list"""
    row = {"record_id": "rec1", "fields": {
        FIELDS.F_POINTS_PLOT: "逸天峰2、3地块",
        FIELDS.F_POINTS_SUBPLOT: "逸天峰2地块",
        FIELDS.F_POINTS_NAME: "10-10商铺",
        FIELDS.F_POINTS_LINK: FORMULA_CELL,
    }}
    pts = get_active_points_for_site(_api([row]), "逸天峰2、3地块", "逸天峰2地块")
    assert pts[0]["fields"][FIELDS.F_POINTS_LINK] == URL
    assert isinstance(pts[0]["fields"][FIELDS.F_POINTS_LINK], str)


# ─── 两条消费路径都得转 ─────────────────────────────────────

def _both_capture_call_sites() -> list[str]:
    src = (Path(__file__).resolve().parent.parent / "src" / "inspector.py").read_text(
        encoding="utf-8")
    return [ln.strip() for ln in src.splitlines()
            if "F_POINTS_LINK" in ln]


def test_every_link_read_goes_through_link_text() -> None:
    """⭐ 这条就是当初该有的守卫：漏掉任何一条路径都红"""
    for line in _both_capture_call_sites():
        assert "_link_text(" in line, f"这行裸取了 link，没过 _link_text：{line}"


def test_both_paths_exist() -> None:
    """确保上面那条不是因为"一条都没找到"而空过

    v2.9 起 --once 和常驻调度共用一条流水线，读 link 的地方只剩一处。"""
    assert len(_both_capture_call_sites()) >= 1


# ─── 边界兜底：非字符串必须被拦住并说清楚 ────────────────────

def _cap(tmp_path: Path) -> RTSPCapture:
    """用真的 ScreenshotConfig，别用 MagicMock —— mock 出来的阈值是
    MagicMock 对象，和 int 比大小会抛，把真正要测的东西盖掉"""
    from src.config import ScreenshotConfig
    return RTSPCapture(
        ScreenshotConfig(source="camera", output_dir=str(tmp_path)), MagicMock())


@pytest.mark.parametrize("bad", [FORMULA_CELL, {"text": URL}, 123])
def test_non_string_url_is_refused_with_a_useful_message(
    tmp_path: Path, bad,
) -> None:
    """不拦的话它一路传到 subprocess，报 "expected str... not list" ——
    现场拿着那条报错什么也查不出来"""
    with patch.object(RTSPCapture, "_run_ffmpeg") as run:
        r = _cap(tmp_path).capture_frame("p1", bad)
    assert r.success is False
    assert "不是字符串" in r.error
    assert type(bad).__name__ in r.error
    run.assert_not_called(), "非法地址不该走到 ffmpeg"


def test_crop_path_is_guarded_too(tmp_path: Path) -> None:
    """⭐ 裁剪那条路同样会中招 —— 生产日志里「截图中（裁剪）」也在报同一个错，
    所以守卫必须在公共入口，不能只放在 _capture_camera 里"""
    with patch.object(RTSPCapture, "_run_ffmpeg_with_crop") as run:
        r = _cap(tmp_path).capture_frame(
            "p1", FORMULA_CELL, detect_regions=[(0, 0, 10, 10)])
    assert r.success is False
    assert "不是字符串" in r.error
    run.assert_not_called()


def test_normal_string_url_still_works(tmp_path: Path) -> None:
    """守卫不能把正常地址也拦了"""
    with patch.object(RTSPCapture, "_run_ffmpeg") as run:
        _cap(tmp_path).capture_frame("p1", URL)
    run.assert_called_once()
