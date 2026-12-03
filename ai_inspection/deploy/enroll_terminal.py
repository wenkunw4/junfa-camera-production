"""Enter a management-issued enrollment code on an existing Windows client."""
from __future__ import annotations

import argparse
import getpass
import os
from pathlib import Path
import re
import subprocess
import sys


class StoppedService:
    """The caller verifies the inspection service is stopped before enrolling."""

    def pause(self, reason: str) -> None:
        pass

    def wait_idle(self, timeout: int) -> bool:
        return True

    def resume(self) -> None:
        pass


def service_directory(name: str) -> Path:
    if not re.fullmatch(r"AiInspection(?:_[0-9_]+)?", name, flags=re.I):
        raise ValueError("请输入该电脑上的 AiInspection 服务名")
    import winreg

    state = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
         "(Get-Service -Name $env:AI_CAMERA_ENROLL_SERVICE -ErrorAction Stop).Status.ToString()"],
        env={**os.environ, "AI_CAMERA_ENROLL_SERVICE": name}, timeout=15,
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    if state != "Stopped":
        raise ValueError("请先停止指定的巡检服务，避免接入时仍有旧巡检任务在运行")
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, rf"SYSTEM\CurrentControlSet\Services\{name}\Parameters") as key:
        directory = Path(winreg.QueryValueEx(key, "AppDirectory")[0]).resolve()
        parameters = winreg.QueryValueEx(key, "AppParameters")[0]
    if "set_env.py" not in parameters.casefold():
        raise ValueError("巡检服务未使用 deploy/set_env.py 启动")
    return directory


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--service", default="AiInspection")
    parser.add_argument("--config", type=Path, help="默认使用服务目录下的 config.yaml")
    args = parser.parse_args(argv)
    if os.name != "nt":
        parser.error("此工具应在 Windows 监控电脑上执行")
    try:
        install_dir = service_directory(args.service)
        config_path = (args.config or install_dir / "config.yaml").resolve(strict=True)
        sys.path.insert(0, str(install_dir))
        import yaml
        from src.hub_enroll import Enroller, LAUNCHER_ENV

        try:
            config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        except yaml.YAMLError:
            raise ValueError("config.yaml 格式错误") from None
        if not isinstance(config, dict):
            raise ValueError("config.yaml 格式错误")
        if "hub" in config:
            raise ValueError("配置已包含中台段，请先检查现有接入状态")
        version = (install_dir / "VERSION").read_text(encoding="utf-8").strip()
        plot, sub = str(config.get("site_name") or "").strip(), str(config.get("sub_plot") or "").strip()
        if not plot:
            raise ValueError("config.yaml 缺少标准地块 site_name")
        os.environ[LAUNCHER_ENV] = "set_env"
        print(f"准备接入 {plot} / {sub}，客户端版本 {version}")
        code = re.sub(r"[^A-Z0-9]", "", getpass.getpass("请输入管理后台生成的接入码: ").upper())
        if len(code) != 12:
            raise ValueError("接入码格式不正确")
        enroller = Enroller(install_dir=install_dir, config_path=config_path, plot=plot, sub_plot=sub,
                            version=version, events=StoppedService(), report=lambda *_: None)
        outcome = enroller.run(code)
        if outcome.state == "switched":
            print("接入配置已写入，可以启动巡检服务。")
            return 0
        print(f"接入未完成（{outcome.state}），请核对点位、接入码和网络。", file=sys.stderr)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"接入工具无法继续: {exc}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
