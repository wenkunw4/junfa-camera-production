"""v2.4.14 王大人：inspection_unit 支持多个小区"""
import pytest
from src.config import AppConfig, ConfigError


def test_single_string_unit():
    """单字符串仍然兼容"""
    data = {
        "feishu": {
            "app_token": "T", "app_id_env": "FEISHU_APP_ID",
            "app_secret_env": "FEISHU_APP_SECRET", "tables": {
                "units": "u", "points": "p", "rules": "r",
                "records": "rec", "orders": "o",
            },
        },
        "ai_provider": {
            "type": "zhipu", "api_key_env": "ZHIPU_KEY_1",
            "base_url": "https://x", "model": "GLM-4.6V",
        },
        "inspection_unit": "俊发城",
    }
    import os
    os.environ.setdefault("FEISHU_APP_ID", "x")
    os.environ.setdefault("FEISHU_APP_SECRET", "x")
    os.environ.setdefault("ZHIPU_KEY_1", "x")
    cfg = AppConfig._from_dict(data)
    assert cfg.inspection_units == ["俊发城"]


def test_comma_separated_units():
    """逗号分隔字符串"""
    data = _base_data()
    data["inspection_unit"] = "俊发城,逸天峰,九语林溪林泉"
    cfg = AppConfig._from_dict(data)
    assert cfg.inspection_units == ["俊发城", "逸天峰", "九语林溪林泉"]


def test_chinese_comma_separated():
    """中文逗号也支持"""
    data = _base_data()
    data["inspection_unit"] = "俊发城，逸天峰"
    cfg = AppConfig._from_dict(data)
    assert cfg.inspection_units == ["俊发城", "逸天峰"]


def test_list_units():
    """YAML 列表格式"""
    data = _base_data()
    data["inspection_unit"] = ["俊发城", "逸天峰"]
    cfg = AppConfig._from_dict(data)
    assert cfg.inspection_units == ["俊发城", "逸天峰"]


def test_empty_units_raises():
    """空字符串报 ConfigError"""
    data = _base_data()
    data["inspection_unit"] = ""
    with pytest.raises(ConfigError):
        AppConfig._from_dict(data).validate()


def _base_data():
    import os
    os.environ.setdefault("FEISHU_APP_ID", "x")
    os.environ.setdefault("FEISHU_APP_SECRET", "x")
    os.environ.setdefault("ZHIPU_KEY_1", "x")
    return {
        "feishu": {
            "app_token": "T", "app_id_env": "FEISHU_APP_ID",
            "app_secret_env": "FEISHU_APP_SECRET", "tables": {
                "units": "u", "points": "p", "rules": "r",
                "records": "rec", "orders": "o",
            },
        },
        "ai_provider": {
            "type": "zhipu", "api_key_env": "ZHIPU_KEY_1",
            "base_url": "https://x", "model": "GLM-4.6V",
        },
        "inspection_unit": "俊发城",
    }
