"""Prepare a fresh Windows pilot installation using its management enrollment code."""
from getpass import getpass
import os
from pathlib import Path
import sys

import yaml
from cryptography.fernet import Fernet

from enroll_terminal import StoppedService

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from src.config import HubConfig
from src.hub_client import HubClient
from src.hub_enroll import Enroller, LAUNCHER_ENV


def main():
    config_path = ROOT / "config.yaml"
    current = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    if current.get("hub", {}).get("enabled"):
        print("已有中台配置，将使用现有配置自检。")
        return 0
    if (ROOT / ".env").exists():
        raise ValueError("该目录已有客户端配置，请在新目录安装")
    issued = os.environ.pop("JUNFA_SETUP_CODE", "")
    code = issued or getpass("请输入后台为本机生成的接入码：").strip().upper().replace("-", "")
    site = HubClient(HubConfig.base_url, "").enrollment_site(code)
    print("本机将接入", site["plot"], "/", site["sub_plot"])
    if issued and (site["plot"], site["sub_plot"]) != (
        os.environ.pop("JUNFA_SETUP_PLOT", ""), os.environ.pop("JUNFA_SETUP_SUB", "")
    ):
        raise ValueError("中台接入码与所选地块不一致，请重新生成安装包")
    if not issued and input("确认地块正确后输入 Y：").strip().upper() != "Y":
        return 1
    config = yaml.safe_load((ROOT / "deploy/config.template.yaml").read_text(encoding="utf-8"))
    config.update(site_name=site["plot"], sub_plot=site["sub_plot"])
    config["logging"]["file"] = str(ROOT / "logs/app.log")
    config["screenshot"]["output_dir"] = str(ROOT / "screenshots")
    config_path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
    key = ROOT / "config/install_key.bin"
    key.parent.mkdir(exist_ok=True)
    if not key.exists():
        with key.open("xb") as f:
            f.write(Fernet.generate_key())
    os.environ[LAUNCHER_ENV] = "set_env"
    result = Enroller(install_dir=ROOT, config_path=config_path, plot=site["plot"],
                      sub_plot=site["sub_plot"], version=(ROOT / "VERSION").read_text().strip(),
                      events=StoppedService(), report=lambda *_: None, settle_sec=0).run(code)
    return 0 if result.state == "switched" else 1


if __name__ == "__main__":
    sys.exit(main())
