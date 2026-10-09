"""服务要注册在安装目录里那份 nssm.exe 上，不能是安装器解压的临时目录

2026-10-09 观云海：服务程序路径是 C:\\Users\\Lenovo\\AppData\\Local\\Temp\\_MEI168642\\nssm.exe，
临时目录一被清理软件清掉，服务下次就起不来。
"""
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load(rel: str):
    spec = importlib.util.spec_from_file_location(f"nssm_{rel.replace('/', '_')}", ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str((ROOT / rel).parent))
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.path.pop(0)
    return mod


@pytest.mark.parametrize("rel", ["deploy/installer_nssm.py", "installer/installer_nssm.py"])
def test_installed_copy_preferred_over_temp_extract(rel, tmp_path, monkeypatch) -> None:
    mod = _load(rel)
    install = tmp_path / "ai_inspection"
    (install / "deploy").mkdir(parents=True)
    (install / "deploy" / "nssm.exe").write_bytes(b"MZ")
    meipass = tmp_path / "Temp" / "_MEI168642"
    meipass.mkdir(parents=True)
    (meipass / "nssm.exe").write_bytes(b"MZ")
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)
    assert mod._nssm_path(install) == install / "deploy" / "nssm.exe"
