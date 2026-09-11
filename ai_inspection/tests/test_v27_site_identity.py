"""v2.7 本机身份：site_name + sub_plot 取代 inspection_unit

取代 test_multi_unit.py —— 那套「一台机器跑多个巡检单位、单位名靠
f"{地块}秩序,{地块}环境" 拼出来」的模型在 v2.7 整个消失了。
但**老机器硬盘上的 config.yaml 还是那个格式**，升级到 v2.7 后必须还能起来，
所以推导路径仍然要有测试守着。
"""
import os

import pytest

from src.config import AppConfig, ConfigError


def _base_data(**over) -> dict:
    os.environ.setdefault("FEISHU_APP_ID", "x")
    os.environ.setdefault("FEISHU_APP_SECRET", "x")
    os.environ.setdefault("ZHIPU_KEY_1", "x")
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
        "site_name": "松云雅苑",
    }
    data.update(over)
    return data


# ─── 新身份：site_name + sub_plot ───────────────────────────

def test_plot_key_pair() -> None:
    cfg = AppConfig._from_dict(_base_data(sub_plot="逸天峰2地块"))
    assert cfg.plot_key() == ("松云雅苑", "逸天峰2地块")


def test_sub_plot_defaults_to_empty() -> None:
    """多数地块没拆子地块，缺 sub_plot 键时应是空串而不是报错"""
    cfg = AppConfig._from_dict(_base_data())
    assert cfg.sub_plot == ""
    assert cfg.plot_key() == ("松云雅苑", "")


def test_sub_plot_is_stripped() -> None:
    """运维手填容易带空格，两边都 strip 才不会串地块"""
    cfg = AppConfig._from_dict(_base_data(sub_plot="  逸天峰3地块  "))
    assert cfg.plot_key()[1] == "逸天峰3地块"


def test_empty_site_name_rejected() -> None:
    """site_name 空 = 三张表都匹配不上，起来也是空转，直接拒绝启动"""
    data = _base_data(site_name="")
    with pytest.raises(ConfigError, match="site_name"):
        AppConfig._from_dict(data).validate()


def test_units_table_is_optional() -> None:
    """v2.7 起单位表退出查询链路，config 里缺这个键也不该报错"""
    data = _base_data()
    del data["feishu"]["tables"]["units"]
    cfg = AppConfig._from_dict(data)
    assert cfg.feishu.tables.units == ""
    cfg.validate()          # 不抛


# ─── 老配置兼容：从 inspection_unit 推导 site_name ──────────

def test_legacy_inspection_unit_derives_site_name() -> None:
    """v2.6 之前的机器只有 inspection_unit，升级后必须还能起来"""
    data = _base_data()
    del data["site_name"]
    data["inspection_unit"] = "俊发城芙蓉苑公寓秩序,俊发城芙蓉苑公寓环境"
    cfg = AppConfig._from_dict(data)
    site, source = cfg.resolve_site_name()
    assert site == "俊发城芙蓉苑公寓"
    assert source != "config.site_name"      # 推导来的，调用方会打 WARNING


def test_explicit_site_name_beats_legacy_derivation() -> None:
    data = _base_data(site_name="松云雅苑")
    data["inspection_unit"] = "别的地块秩序,别的地块环境"
    assert AppConfig._from_dict(data).site() == "松云雅苑"


def test_ambiguous_legacy_units_refuse_to_guess() -> None:
    """两个不同地块拼在一起 → 推不出唯一值，宁可拒绝启动也不能猜"""
    data = _base_data()
    del data["site_name"]
    data["inspection_unit"] = "甲地块秩序,乙地块环境"
    cfg = AppConfig._from_dict(data)
    assert cfg.site() == ""
    with pytest.raises(ConfigError, match="site_name"):
        cfg.validate()
