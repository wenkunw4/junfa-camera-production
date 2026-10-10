"""v2.9 飞书接口：建记录幂等、附件长文件名、下载附件、查未关闭记录、读花名册"""
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src import feishu_api as feishu_api_mod
from src.feishu_api import FeishuAPI
from src.feishu_business import get_roster_rows, list_open_records
from src.feishu_constants import FIELDS, REVIEW_TRACKING
from src.utils import FeishuError
from tests.conftest import make_config


@pytest.fixture
def api() -> FeishuAPI:
    return FeishuAPI(make_config().feishu)


# ─── 建记录带 client_token ─────────────────────────────────

def test_create_record_sends_client_token(api) -> None:
    with patch.object(api, "_request", return_value={"record": {"record_id": "rec1"}}) as req:
        assert api.create_record("tbl_records", {"状态": "首次报警"}, client_token="uuid-1") == "rec1"
    assert req.call_args.kwargs["params"] == {"client_token": "uuid-1"}
    assert req.call_args.kwargs["json_body"] == {"fields": {"状态": "首次报警"}}


def test_create_record_without_token_unchanged(api) -> None:
    with patch.object(api, "_request", return_value={"record": {"record_id": "rec1"}}) as req:
        api.create_record("tbl_records", {})
    assert req.call_args.kwargs["params"] is None


# ─── 上传附件：飞书里的文件名可以和本地不同 ────────────────────

def test_upload_uses_given_file_name(api, tmp_path: Path) -> None:
    local = tmp_path / "marked_rec1_1.jpg"
    local.write_bytes(b"jpg")
    long_name = "marked_rec1_1__box_100-600-200-700.jpg"
    with patch.object(api, "_request", return_value={"file_token": "tok"}) as req:
        assert api.upload_file("tbl_records", str(local), file_name=long_name) == "tok"
    kw = req.call_args.kwargs
    assert kw["data"]["file_name"] == long_name and kw["files"]["file"][0] == long_name


def test_upload_defaults_to_local_name(api, tmp_path: Path) -> None:
    local = tmp_path / "rec1_1.jpg"
    local.write_bytes(b"jpg")
    with patch.object(api, "_request", return_value={"file_token": "tok"}) as req:
        api.upload_file("tbl_records", str(local))
    assert req.call_args.kwargs["data"]["file_name"] == "rec1_1.jpg"


# ─── 下载附件 ─────────────────────────────────────────────

def _resp(status=200, content=b"\xff\xd8jpeg", ctype="image/jpeg", text=""):
    r = MagicMock(status_code=status, content=content, text=text)
    r.headers = {"Content-Type": ctype}
    return r


def test_download_media_returns_bytes(api) -> None:
    with patch.object(api, "_get_token", return_value="t"), \
            patch.object(api._session, "get", return_value=_resp()) as get:
        assert api.download_media("boxcn123") == b"\xff\xd8jpeg"
    assert get.call_args.args[0].endswith("/drive/v1/medias/boxcn123/download")


def test_download_media_json_body_is_an_error(api, monkeypatch) -> None:
    """飞书出错时回的是 200 + JSON，不能当成图片返回"""
    monkeypatch.setattr(feishu_api_mod.time, "sleep", lambda s: None)
    err = _resp(content=b'{"code":91403}', ctype="application/json", text='{"code":91403}')
    with patch.object(api, "_get_token", return_value="t"), \
            patch.object(api._session, "get", return_value=err) as get:
        with pytest.raises(FeishuError):
            api.download_media("boxcn123")
    assert get.call_count == api._cfg.max_retries + 1


def test_download_media_retries_then_succeeds(api, monkeypatch) -> None:
    monkeypatch.setattr(feishu_api_mod.time, "sleep", lambda s: None)
    with patch.object(api, "_get_token", return_value="t"), \
            patch.object(api._session, "get", side_effect=[_resp(status=500, text="busy"), _resp()]):
        assert api.download_media("boxcn123") == b"\xff\xd8jpeg"


# ─── 查未关闭记录 ─────────────────────────────────────────

def _row(rid, point, review):
    return {"record_id": rid, "fields": {FIELDS.F_REC_POINT: point, FIELDS.F_REC_REVIEW: review}}


def test_list_open_records_filters_point_and_tracking() -> None:
    api = MagicMock()
    api._cfg.tables.records = "tbl_records"
    api.list_records.return_value = [
        _row("a", "20260910001", REVIEW_TRACKING),
        _row("b", "20260910001", "工单"),              # filter 偶尔不生效时 Python 侧再筛
        _row("c", "20260910002", REVIEW_TRACKING),
    ]
    got = list_open_records(api, "20260910001")
    assert [r["record_id"] for r in got] == ["a"]
    kw = api.list_records.call_args.kwargs
    assert kw["filter_expr"] == ('AND(CurrentValue.[巡检点位]="20260910001",'
                                 f'CurrentValue.[复核员判定结果]="{REVIEW_TRACKING}")')
    assert kw["with_automatic"] is True                 # 要 created_time 算事件时长


def test_list_records_null_items_is_empty(api) -> None:
    """2026-10-10 观云海：筛选查不到时飞书回 "items": null，曾抛 TypeError，
    每个点位每轮都按「查未关闭记录失败」跳过，第一条记录永远建不出来"""
    empty = _json_resp(200, {"code": 0, "data": {"has_more": False, "items": None, "total": 0}})
    with patch.object(api, "_get_token", return_value="t"), \
            patch.object(api._session, "request", return_value=empty):
        assert api.list_records("tbl_records", filter_expr='CurrentValue.[巡检点位]="1"') == []
        assert api.list_fields("tbl_records") == []


def test_list_open_records_quote_in_key_falls_back_to_scan() -> None:
    api = MagicMock()
    api._cfg.tables.records = "tbl_records"
    api.list_records.return_value = [_row("a", 'A"1', REVIEW_TRACKING)]
    assert [r["record_id"] for r in list_open_records(api, 'A"1')] == ["a"]
    assert "filter_expr" not in api.list_records.call_args.kwargs


def test_list_open_records_failure_propagates() -> None:
    """查询失败必须抛出去：调用方这一轮不写，不能当成「没有未关闭记录」去新建"""
    api = MagicMock()
    api._cfg.tables.records = "tbl_records"
    api.list_records.side_effect = FeishuError("飞书 500")
    with pytest.raises(FeishuError):
        list_open_records(api, "20260910001")


def test_roster_reads_whole_table_first_row_per_plot() -> None:
    api = MagicMock()
    api._cfg.tables.roster = "tbljps5EtNkAqTnc"
    api.list_records.return_value = [
        {"fields": {FIELDS.F_ROSTER_PLOT: "观云海云中苑", "序号": "1"}},
        {"fields": {FIELDS.F_ROSTER_PLOT: "观云海云中苑", "序号": "2"}},
        {"fields": {FIELDS.F_ROSTER_PLOT: "盛唐城G4地块"}},
        {"fields": {}},
    ]
    rows = get_roster_rows(api)
    assert set(rows) == {"观云海云中苑", "盛唐城G4地块"} and rows["观云海云中苑"]["序号"] == "1"
    assert "view_id" not in api.list_records.call_args.kwargs     # 唯一的视图被人筛成 1 行，不能按视图读


# ─── 飞书 Data not ready（1254607）自动重试 ─────────────────────────

def _json_resp(status: int, body: dict):
    r = MagicMock(status_code=status, text=str(body))
    r.json.return_value = body
    r.headers = {}
    return r


NOT_READY = {"code": 1254607, "msg": "Data not ready, please try again later"}


def test_data_not_ready_http400_is_retried(api, monkeypatch) -> None:
    """2026-10-09 观云海升级自检拉点位撞上 1254607，直接判失败、版本被拉黑"""
    monkeypatch.setattr(feishu_api_mod.time, "sleep", lambda s: None)
    with patch.object(api, "_get_token", return_value="t"), \
            patch.object(api._session, "request", side_effect=[
                _json_resp(400, NOT_READY), _json_resp(200, {"code": 0, "data": {"items": [1]}})]) as req:
        assert api._request("GET", "https://x/records") == {"items": [1]}
    assert req.call_count == 2


def test_data_not_ready_in_200_body_is_retried(api, monkeypatch) -> None:
    monkeypatch.setattr(feishu_api_mod.time, "sleep", lambda s: None)
    with patch.object(api, "_get_token", return_value="t"), \
            patch.object(api._session, "request", side_effect=[
                _json_resp(200, NOT_READY), _json_resp(200, {"code": 0, "data": {"ok": 1}})]):
        assert api._request("GET", "https://x/records") == {"ok": 1}


def test_data_not_ready_gives_up_after_retries(api, monkeypatch) -> None:
    from src.utils import FeishuClientError
    monkeypatch.setattr(feishu_api_mod.time, "sleep", lambda s: None)
    with patch.object(api, "_get_token", return_value="t"), \
            patch.object(api._session, "request", return_value=_json_resp(400, NOT_READY)) as req:
        with pytest.raises(FeishuClientError):
            api._request("GET", "https://x/records")
    assert req.call_count == api._cfg.max_retries + 1


def test_other_client_errors_not_retried(api) -> None:
    from src.utils import FeishuClientError
    with patch.object(api, "_get_token", return_value="t"), \
            patch.object(api._session, "request",
                         return_value=_json_resp(400, {"code": 1254045, "msg": "FieldNameNotFound"})) as req:
        with pytest.raises(FeishuClientError):
            api._request("GET", "https://x/records")
    assert req.call_count == 1


def test_upload_retry_resends_whole_file(api, monkeypatch, tmp_path: Path) -> None:
    """重试时文件要从头再读，否则第二次发出去的是空文件"""
    monkeypatch.setattr(feishu_api_mod.time, "sleep", lambda s: None)
    local = tmp_path / "a.jpg"
    local.write_bytes(b"0123456789")
    sent = []

    def fake_request(method, url, headers=None, files=None, data=None, **kw):
        sent.append(files["file"][1].read())
        return _json_resp(400, NOT_READY) if len(sent) == 1 else \
            _json_resp(200, {"code": 0, "data": {"file_token": "tok"}})

    with patch.object(api, "_get_token", return_value="t"), \
            patch.object(api._session, "request", side_effect=fake_request):
        assert api.upload_file("tbl_records", str(local)) == "tok"
    assert sent == [b"0123456789", b"0123456789"]


# ─── 升级成功时清掉上一次的报错日志 ────────────────────────────

def test_success_clears_previous_error_log() -> None:
    """观云海：升级成功了，「报错日志」里还留着上一次失败的原因"""
    from src.feishu_business import report_upgrade_result
    from src.feishu_constants import FIELDS
    api = MagicMock()
    api._cfg.tables.releases = "tblRel"
    assert report_upgrade_result(api, "recR", "2026-10-09 16:08 2.8.4→2.8.6 成功")
    fields = api.update_record.call_args.args[2]
    assert fields[FIELDS.F_REL_RESULT].endswith("成功")
    assert FIELDS.F_REL_ERR_LOG in fields and fields[FIELDS.F_REL_ERR_LOG] is None


def test_failure_writes_error_log() -> None:
    from src.feishu_business import report_upgrade_result
    from src.feishu_constants import FIELDS
    api = MagicMock()
    api._cfg.tables.releases = "tblRel"
    report_upgrade_result(api, "recR", "… 失败", err_log="配置闸门失败")
    assert api.update_record.call_args.args[2][FIELDS.F_REL_ERR_LOG] == "配置闸门失败"
