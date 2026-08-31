"""v2.5.0+ 王大人多小区: biz_app_token 路由测试

WHY: 验证 FeishuAPI 按 table_id 自动选 app_token:
- 基础表 (units/points/rules) → app_token (王大人多维表, 共享)
- 业务表 (records/orders) → biz_app_token (各小区多维表, 独立)

王大人 10:18 规则: 写入/覆盖/更新逻辑不动
此测试只验证 app_token 路由, 不验证业务逻辑
"""
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from src.config import AppConfig, FeishuConfig, FeishuTables
from src.feishu_api import FeishuAPI


def _make_config(biz_app_token: str = "") -> FeishuConfig:
    """构造测试用 FeishuConfig"""
    return FeishuConfig(
        app_token="U_BASE_TOKEN",
        biz_app_token=biz_app_token or "U_BASE_TOKEN",  # 缺省 = app_token
        app_id="cli_test",
        app_secret="secret_test",
        tables=FeishuTables(
            units="tbl_units",
            points="tbl_points",
            rules="tbl_rules",
            records="tbl_records",
            orders="tbl_orders",
        ),
    )


def test_get_app_token_base_table():
    """基础表 (units/points/rules) → app_token (王大人共享)"""
    cfg = _make_config(biz_app_token="U_BIZ_TOKEN")
    assert cfg.get_app_token("tbl_units") == "U_BASE_TOKEN", "units 应走 app_token"
    assert cfg.get_app_token("tbl_points") == "U_BASE_TOKEN", "points 应走 app_token"
    assert cfg.get_app_token("tbl_rules") == "U_BASE_TOKEN", "rules 应走 app_token"
    print("✅ 基础表走 app_token (王大人共享)")


def test_get_app_token_biz_table():
    """业务表 (records/orders) → biz_app_token (各小区独立)"""
    cfg = _make_config(biz_app_token="U_BIZ_TOKEN")
    assert cfg.get_app_token("tbl_records") == "U_BIZ_TOKEN", "records 应走 biz_app_token"
    assert cfg.get_app_token("tbl_orders") == "U_BIZ_TOKEN", "orders 应走 biz_app_token"
    print("✅ 业务表走 biz_app_token (各小区独立)")


def test_biz_app_token_compat_default():
    """biz_app_token 缺省 = app_token (兼容单小区, v2.4.54 行为不变)"""
    cfg = _make_config(biz_app_token="")  # 缺省
    # _from_dict 处理: biz_app_token = feishu_raw.get("biz_app_token") or app_token
    cfg.biz_app_token = cfg.app_token  # 模拟 _from_dict 逻辑
    assert cfg.get_app_token("tbl_records") == "U_BASE_TOKEN", "缺省时 records 走 app_token"
    assert cfg.get_app_token("tbl_orders") == "U_BASE_TOKEN", "缺省时 orders 走 app_token"
    print("✅ biz_app_token 缺省 = app_token (兼容单小区)")


def test_create_record_uses_biz_app_token():
    """create_record 写入 records 表时 URL 用 biz_app_token"""
    cfg = _make_config(biz_app_token="U_BIZ_TOKEN")
    api = FeishuAPI(cfg)
    
    captured_url = []
    
    def mock_request(method, url, **kwargs):
        captured_url.append(url)
        # 返回 mock 成功响应
        return {"record": {"record_id": "rec_test123"}}
    
    api._request = MagicMock(side_effect=mock_request)
    
    # 写入 records 表
    api.create_record("tbl_records", {"字段": "值"})
    assert "U_BIZ_TOKEN" in captured_url[0], f"records 写入应使用 biz_app_token, 实际: {captured_url[0]}"
    assert "tbl_records" in captured_url[0]
    print(f"✅ create_record(records) URL: {captured_url[0][:80]}...")
    
    # 写入 units 表 (基础表)
    api.create_record("tbl_units", {"字段": "值"})
    assert "U_BASE_TOKEN" in captured_url[1], f"units 写入应使用 app_token, 实际: {captured_url[1]}"
    print(f"✅ create_record(units) URL: {captured_url[1][:80]}...")


def test_update_record_uses_biz_app_token():
    """update_record 更新 records 时 URL 用 biz_app_token"""
    cfg = _make_config(biz_app_token="U_BIZ_TOKEN")
    api = FeishuAPI(cfg)
    captured_url = []
    api._request = MagicMock(side_effect=lambda m, u, **k: captured_url.append(u) or {})
    
    api.update_record("tbl_records", "rec_xxx", {"字段": "新值"})
    assert "U_BIZ_TOKEN" in captured_url[0]
    print(f"✅ update_record(records) URL: {captured_url[0][:80]}...")


def test_list_records_uses_biz_app_token():
    """list_records 查 records 时 URL 用 biz_app_token"""
    cfg = _make_config(biz_app_token="U_BIZ_TOKEN")
    api = FeishuAPI(cfg)
    captured_url = []
    api._request = MagicMock(side_effect=lambda m, u, **k: captured_url.append(u) or {"items": []})
    
    api.list_records("tbl_records")
    assert "U_BIZ_TOKEN" in captured_url[0]
    print(f"✅ list_records(records) URL: {captured_url[0][:80]}...")


def test_upload_file_uses_biz_app_token():
    """upload_file 上传到 records 表时 parent_node 用 biz_app_token"""
    import tempfile
    cfg = _make_config(biz_app_token="U_BIZ_TOKEN")
    api = FeishuAPI(cfg)
    
    with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as f:
        f.write(b"fake image data")
        tmp_path = f.name
    
    captured = {}
    def mock_request(method, url, **kwargs):
        # upload 用 data 参数, 不是 json_body
        captured["data"] = kwargs.get("data", {})
        captured["url"] = url
        return {"file_token": "tok_test"}
    
    api._request = MagicMock(side_effect=mock_request)
    
    api.upload_file("tbl_records", tmp_path)
    assert captured["data"]["parent_node"] == "U_BIZ_TOKEN", \
        f"upload records 应使用 biz_app_token 作为 parent_node, 实际: {captured['data']}"
    print(f"✅ upload_file(records) parent_node: {captured['data']['parent_node']}")
    
    import os
    os.unlink(tmp_path)


def test_get_table_revision_uses_biz_app_token():
    """get_table_revision 查 records 表时也用 biz_app_token (为热重载准备)"""
    cfg = _make_config(biz_app_token="U_BIZ_TOKEN")
    api = FeishuAPI(cfg)
    captured_url = []
    
    def mock_request(method, url, **kwargs):
        captured_url.append(url)
        if "fields" in url:
            return {"items": []}
        return {"items": []}
    
    api._request = MagicMock(side_effect=mock_request)
    api.get_table_revision("tbl_records")
    assert any("U_BIZ_TOKEN" in u for u in captured_url), \
        f"get_table_revision(records) 应使用 biz_app_token, 实际: {captured_url}"
    print(f"✅ get_table_revision(records) URL: {captured_url[0][:80]}...")


if __name__ == "__main__":
    test_get_app_token_base_table()
    test_get_app_token_biz_table()
    test_biz_app_token_compat_default()
    test_create_record_uses_biz_app_token()
    test_update_record_uses_biz_app_token()
    test_list_records_uses_biz_app_token()
    test_upload_file_uses_biz_app_token()
    test_get_table_revision_uses_biz_app_token()
    print()
    print("🎉 v2.5.0 biz_app_token 路由测试 8/8 通过!")
