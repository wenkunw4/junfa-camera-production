"""创建管理员账号。

用法：python -m app.init_admin <用户名> [密码]
不给密码就随机生成并打印一次，之后无法找回。
"""
from __future__ import annotations

import secrets
import sys

from . import db
from .api.auth import hash_password
from .config import load


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    username = argv[1]
    password = argv[2] if len(argv) > 2 else secrets.token_urlsafe(12)
    cfg = load()
    with db.session(cfg.db, autocommit=True) as c:
        exists = db.one(c, "SELECT id FROM dash_user WHERE username=%s", (username,))
        if exists:
            db.execute(c, "UPDATE dash_user SET pwd_hash=%s, role='admin', "
                          "all_sites=1, is_active=1 WHERE id=%s",
                       (hash_password(password), exists["id"]))
            print(f"已重置管理员 {username}")
        else:
            db.execute(c, "INSERT INTO dash_user (username, display_name, pwd_hash, "
                          "role, all_sites) VALUES (%s,%s,%s,'admin',1)",
                       (username, username, hash_password(password)))
            print(f"已创建管理员 {username}")
    print(f"密码：{password}")
    print("这串密码只显示这一次，请立即保存。")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
