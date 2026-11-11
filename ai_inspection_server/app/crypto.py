"""点位表有摄像头账号密码、模型配置表有 API KEY：整行加密后再入库。

密钥只放在中台服务器的环境变量里，看板和中台共用数据库账号，看板读到的只是密文。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from typing import Any

from cryptography.fernet import Fernet, InvalidToken


class Vault:
    def __init__(self, data_key: str):
        if not data_key:
            raise RuntimeError("未配置 AI_INSPECTION_DATA_KEY，拒绝启动（用 manage gen-keys 生成）")
        try:
            self._fernet = Fernet(data_key.encode())
        except Exception as e:  # noqa: BLE001
            raise RuntimeError("AI_INSPECTION_DATA_KEY 格式不对，应是 Fernet 密钥") from e
        self._mac_key = hashlib.sha256(b"hash:" + data_key.encode()).digest()

    def seal(self, obj: Any) -> str:
        raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return self._fernet.encrypt(raw.encode("utf-8")).decode("ascii")

    def open(self, token: str) -> Any:
        try:
            return json.loads(self._fernet.decrypt(token.encode("ascii")).decode("utf-8"))
        except InvalidToken as e:
            raise RuntimeError("解密失败：数据密钥和入库时不一致") from e

    def digest(self, obj: Any) -> str:
        """内容指纹。带密钥，库里的指纹不能用来反推密码。"""
        raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hmac.new(self._mac_key, raw.encode("utf-8"), hashlib.sha256).hexdigest()


def new_data_key() -> str:
    return Fernet.generate_key().decode("ascii")


def new_token() -> str:
    return secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def sign(secret: str, message: str) -> str:
    return hmac.new(secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))
