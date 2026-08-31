#!/usr/bin/env python3
"""交互式写入本机连接器配置，避免密钥进入 shell 历史。"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from feishu_client import (  # noqa: E402
    DEFAULT_APP_ID,
    DEFAULT_CONFIG_PATH,
    USER_ID_TYPES,
)


def main() -> None:
    parser = argparse.ArgumentParser(description="配置视频巡检测试飞书连接器")
    parser.add_argument(
        "--path",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help=f"配置文件位置（默认：{DEFAULT_CONFIG_PATH}）",
    )
    args = parser.parse_args()
    path = args.path.expanduser().resolve()

    existing: dict[str, object] = {}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except (OSError, json.JSONDecodeError):
            pass

    app_id = _prompt("App ID", str(existing.get("app_id", DEFAULT_APP_ID)))
    secret_prompt = "App Secret（输入不回显；直接回车保留现有值）"
    app_secret = getpass.getpass(secret_prompt + ": ").strip()
    if not app_secret:
        app_secret = str(existing.get("app_secret", ""))
    if not app_secret:
        raise SystemExit("App Secret 不能为空。")
    app_token = _prompt("默认 app_token（可稍后配置）", str(existing.get("app_token", "")))
    table_id = _prompt("默认 table_id（可稍后配置）", str(existing.get("table_id", "")))
    user_id_type = _prompt(
        f"人员字段 ID 类型（{'/'.join(USER_ID_TYPES)}）",
        str(existing.get("user_id_type", "open_id")),
    )
    if user_id_type not in USER_ID_TYPES:
        raise SystemExit(f"user_id_type 必须是 {'、'.join(USER_ID_TYPES)} 之一。")
    upload_root = _prompt(
        "允许上传的目录（留空=不限制，建议指向截图目录）",
        str(existing.get("upload_root", "")),
    )
    if upload_root and not Path(upload_root).expanduser().is_dir():
        raise SystemExit(f"上传目录不存在：{upload_root}")

    payload = {
        "app_id": app_id,
        "app_secret": app_secret,
        "app_token": app_token,
        "table_id": table_id,
        "user_id_type": user_id_type,
        "upload_root": upload_root,
        "timeout_seconds": 15,
    }
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_suffix(path.suffix + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    finally:
        if temporary.exists():
            temporary.unlink()
    print(f"配置已保存到 {path}（权限 600）。")
    if not app_token or not table_id:
        print("尚未设置默认 app_token/table_id；调用工具时可显式传入。")
    if not upload_root:
        print("未限制上传目录：附件工具可以读取本机任意文件，建议设置 upload_root。")


def _prompt(label: str, default: str) -> str:
    suffix = f" [{default}]" if default else ""
    value = input(f"{label}{suffix}: ").strip()
    return value or default


if __name__ == "__main__":
    main()
