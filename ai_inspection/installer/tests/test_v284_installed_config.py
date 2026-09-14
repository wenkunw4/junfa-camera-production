"""装出来的 config.yaml 必须能通过 check_config —— 安装器的验收标准

这条测试是为了盖住一整类 bug，而不是某一个：

v2.7 加「版本发布表」时，同一份 tables 清单在 installer_core 里有三份
（step_4 内联、_write_config_fresh、_patch_config_template），releases 只进了
其中一份，而那一份恰好是**死代码**。结果所有装出来的机器 releases 为空，
自动升级和版本上报从没启用过 —— 而且装机日志一切正常，没有任何迹象。

v2.8 又把业务表两个输入框删了（改由模型配置表下发），写了空串，
于是装出来的机器连 records 都没有，一条巡检记录都写不了。

共同点：**没人检查"装出来的东西到底能不能用"**。
所以这里不去逐字段断言，而是直接跑安装器自己的闸门。
"""
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from installer_core import (  # noqa: E402
    FEISHU_BASE_APP_TOKEN, FEISHU_BASE_TABLES, Installer, build_tables_dict,
)

ROOT = Path(__file__).resolve().parent.parent.parent


def _fields(install_dir: Path, **over) -> dict:
    f = {
        "site_name": "逸天峰2、3地块", "sub_plot": "逸天峰2地块",
        "base_token": FEISHU_BASE_APP_TOKEN,
        "table_units": FEISHU_BASE_TABLES["units"],
        "table_points": FEISHU_BASE_TABLES["points"],
        "table_rules": FEISHU_BASE_TABLES["rules"],
        # v2.8 起 UI 不收这两项
        "biz_app_token": "", "biz_table_id": "",
        "app_id": "cli_" + "x" * 16, "app_secret": "s" * 32, "api_key": "k" * 32,
        "provider": "智谱", "provider_type": "zhipu", "api_key_env": "ZHIPU_API_KEY",
        "base_url": "https://open.bigmodel.cn/api/paas/v4/", "model": "glm-4.6v",
        "install_dir": str(install_dir) + "/",
    }
    f.update(over)
    return f


def _install(tmp_path: Path, *, with_template: bool = False, **over) -> Path:
    """跑 step_4，返回生成的 config.yaml 路径"""
    d = tmp_path / "ai_inspection"
    d.mkdir(parents=True, exist_ok=True)
    if with_template:
        # 业务包自带 config.yaml 的情形（正常装机就是这条路）
        shutil.copy2(ROOT / "config.yaml", d / "config.yaml")
    Installer(_fields(d, **over), lambda m: None, lambda p, t: None).step_4_write_config()
    return d / "config.yaml"


def _tables(cfg_path: Path) -> dict:
    return yaml.safe_load(cfg_path.read_text(encoding="utf-8"))["feishu"]["tables"]


# ─── 核心验收：装出来的配置能过自己的闸门 ────────────────────

@pytest.mark.parametrize("with_template", [False, True],
                         ids=["从零重写", "改业务包模板"])
def test_installed_config_passes_check_config(tmp_path: Path, with_template: bool) -> None:
    """⭐ 两条写配置的路，装出来的都必须能过 check_config

    这是唯一一条能同时盖住 releases 漏写、records 为空、模板识别失效的断言。
    """
    cfg = _install(tmp_path, with_template=with_template)
    deploy = cfg.parent / "deploy"
    deploy.mkdir(exist_ok=True)
    shutil.copy2(ROOT / "deploy" / "check_config.py", deploy / "check_config.py")
    r = subprocess.run([sys.executable, str(deploy / "check_config.py")],
                       capture_output=True, text=True, cwd=str(cfg.parent))
    assert r.returncode == 0, (
        f"装出来的 config.yaml 过不了 check_config：\n{r.stdout}{r.stderr}")


# ─── 具体字段（失败时能直接指出是哪一项）───────────────────

@pytest.mark.parametrize("with_template", [False, True],
                         ids=["从零重写", "改业务包模板"])
@pytest.mark.parametrize("key", ["points", "rules", "records", "models", "releases"])
def test_every_live_table_is_written(tmp_path: Path, with_template: bool, key: str) -> None:
    t = _tables(_install(tmp_path, with_template=with_template))
    assert t.get(key), f"{key} 没写进 config.yaml（值={t.get(key)!r}）"


@pytest.mark.parametrize("with_template", [False, True],
                         ids=["从零重写", "改业务包模板"])
def test_releases_enables_auto_upgrade(tmp_path: Path, with_template: bool) -> None:
    """⭐ 这一条就是 v2.7 漏掉的：releases 为空 = 自动升级和版本上报静默关闭"""
    assert _tables(_install(tmp_path, with_template=with_template))["releases"] \
        == FEISHU_BASE_TABLES["releases"]


def test_biz_tables_fall_back_when_ui_leaves_them_empty(tmp_path: Path) -> None:
    """v2.8 起 UI 不收业务表，但模型配置表那两列现在全是空的 ——
    没有兜底的话装出来的机器一条记录都写不了"""
    cfg = _install(tmp_path)
    data = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert data["feishu"]["biz_app_token"], "biz_app_token 为空"
    assert data["feishu"]["tables"]["records"], "records 为空"


# ─── 唯一出处 ───────────────────────────────────────────────

def test_tables_dict_has_one_source(tmp_path: Path) -> None:
    """⭐ 三份各写各的，才会出现"新表只进了其中一份"。收成一个函数之后，
    两条路产出的表清单必须完全一致。"""
    a = _tables(_install(tmp_path / "a", with_template=False))
    b = _tables(_install(tmp_path / "b", with_template=True))
    assert a == b, f"两条写配置的路产出不一致：\n 从零={a}\n 模板={b}"


def test_build_tables_dict_covers_config_schema() -> None:
    """新增表时只改 build_tables_dict —— 这条确认它没漏掉 schema 里的键"""
    from src.config import FeishuTables
    built = set(build_tables_dict("u", "p", "r", "biz"))
    declared = set(FeishuTables.__dataclass_fields__)
    assert declared - built == set(), f"build_tables_dict 漏了: {declared - built}"


# ─── 模板识别 ───────────────────────────────────────────────

def test_template_is_recognised_by_current_schema() -> None:
    """⭐ 原来的判据是 'inspection_unit' —— v2.7 删掉的字段。
    于是模板识别恒为 None，模板 patch 那条路从 v2.7 起就是死码，
    所有装机都悄悄回落到从零重写，两条分支只剩一条真在跑。"""
    from installer_core import _find_business_config_template

    class _Fake:
        def __init__(self, d: Path):
            self.install_dir = d

    with tempfile.TemporaryDirectory() as td:
        d = Path(td)
        shutil.copy2(ROOT / "config.yaml", d / "config.yaml")
        assert _find_business_config_template(_Fake(d)) is not None, \
            "现在的 config.yaml 认不出来是模板"
