"""v3.0.1 远程接入中台：读版本发布表的「中台接入码」，自己换令牌、打开中台模式。

只在飞书模式下跑。顺序不能乱：

1. 暂停写飞书，等手上那一轮写完 —— 中台马上要导入飞书里「AI跟踪中」的记录，
   导入之后飞书里再冒出新记录，切换后就会重复派单。
2. 用接入码换令牌（中台在同一次请求里先导入再发令牌）。
3. 用新令牌把配置包、未关闭事件和图预先拉到本地库。拉不到点位就不切。
4. 令牌加密写进 .env，config.yaml 末尾加中台段，再按新配置加载一遍确认没问题。
   任何一步失败都把两个文件还原，继续走飞书。
5. 回写版本发布表，然后进程退出，由服务管理器重启进中台模式。

接入码作废、过期、不是本地块的，记一个标记文件，同一个码不再试；
网络、中台忙之类的，下一轮（10 分钟后）再试。中台已经发了令牌但现场没切过来的，
30 分钟内同一个码还能再换一次（中台会按飞书里的新次数更新已导入的事件）。

写文件的顺序：先在临时文件上校验（按 set_env.py 的方式把令牌从 .env 解回来、按新配置加载一遍），
都通过才替换。先换 .env（多一行令牌，飞书模式下用不到，无害），最后换 config.yaml，
换完这一下才算切换。所以不会停在「config 是中台模式、令牌却读不到」的半路上。
"""
from __future__ import annotations

import hashlib
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

from src.config import AppConfig, HubConfig, default_hub_data_dir
from src.feishu_constants import FIELDS
from src.hub_client import HubClient, HubError
from src.utils import get_logger

log = get_logger("hub.enroll")

TOKEN_ENV = "AI_INSPECTION_MACHINE_TOKEN"
LAUNCHER_ENV = "AI_INSPECTION_LAUNCHER"
#: 中台明确拒绝这个接入码的几种情况。其余（网络、中台版本太旧没有这个接口、忙）都下一轮再试。
_FINAL_CODES = ("bad_code", "wrong_site", "expired", "used")
_WAIT_IDLE_SEC = 120
#: 暂停写飞书之后再等一会儿：飞书刚写的记录检索要过一阵才搜得到
_SETTLE_SEC = 30


@dataclass
class Outcome:
    state: str          # skip / retry / failed / switched
    message: str = ""


def code_from_fields(fields: dict) -> str:
    raw = fields.get(FIELDS.F_REL_HUB_CODE)
    if isinstance(raw, list):
        raw = "".join(str(item.get("text") or "") if isinstance(item, dict) else str(item) for item in raw)
    return "".join(ch for ch in str(raw or "").upper() if ch.isalnum())


def _marker(install_dir: Path, code: str) -> Path:
    return install_dir / "updates" / ("HUB_ENROLL_FAILED_" + hashlib.sha256(code.encode()).hexdigest()[:12])


def _has_hub_section(text: str) -> bool:
    return re.search(r"(?m)^hub\s*:", text) is not None


def _encrypt(install_dir: Path, token: str) -> str:
    """和安装器写 .env 的方式一样：有 install_key.bin 就加密，set_env.py 认 gAAAAA 开头的值。"""
    key = install_dir / "config" / "install_key.bin"
    if not key.exists():
        return token
    try:
        from cryptography.fernet import Fernet
        return Fernet(key.read_bytes()).encrypt(token.encode()).decode()
    except Exception as e:  # noqa: BLE001 - 加密不了就明文，set_env.py 两种都读
        log.warning("令牌加密失败，按明文写入 .env: %s", type(e).__name__)
        return token


def _write_atomic(path: Path, data: bytes) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def read_env_like_set_env(install_dir: Path, env_bytes: bytes) -> dict:
    """按 deploy/set_env.py 的规则读 .env：用它自己的解析函数，gAAAAA 开头的用 install_key 解密。"""
    import importlib.util
    import tempfile

    spec = importlib.util.spec_from_file_location("_set_env_for_check", install_dir / "deploy" / "set_env.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    with tempfile.TemporaryDirectory() as d:
        probe = Path(d) / ".env"
        probe.write_bytes(env_bytes)
        values = mod.parse_env_file(probe)
    key = install_dir / "config" / "install_key.bin"
    fernet = None
    if key.exists():
        from cryptography.fernet import Fernet
        fernet = Fernet(key.read_bytes())
    out = {}
    for k, v in values.items():
        if v.startswith("gAAAAA") and not (k.startswith("INSTALL_") or k.startswith("INSTALLER_")):
            if fernet is None:
                continue
            try:
                v = fernet.decrypt(v.encode()).decode()
            except Exception:  # noqa: BLE001 - set_env.py 解不开也是跳过这一项
                continue
        out[k] = v
    return out


def env_with_token(raw: bytes, value: str) -> bytes:
    """在 .env 里换上令牌那一行。其余字节原样保留（注释常是 GBK）。"""
    newline = b"\r\n" if b"\r\n" in raw else b"\n"
    lines = [ln for ln in raw.split(newline) if not ln.strip().startswith(TOKEN_ENV.encode() + b"=")]
    while lines and not lines[-1].strip():
        lines.pop()
    lines.append(f"{TOKEN_ENV}={value}".encode())
    return newline.join(lines) + newline


def config_with_hub(text: str, base_url: str, data_dir: str) -> str:
    """text 要按原始字节解码（不能用 read_text，它会把 CRLF 抹成 LF）。"""
    newline = "\r\n" if "\r\n" in text else "\n"
    block = [
        "",
        "# ─── 巡检中台（%s 由接入码自动打开）────────────" % time.strftime("%Y-%m-%d %H:%M"),
        "hub:",
        "  enabled: true",
        '  base_url: "%s"' % base_url,
        '  token_env: "%s"' % TOKEN_ENV,
        "  data_dir: '%s'" % data_dir.replace("'", "''"),
        "",
    ]
    return text.rstrip("\r\n") + newline + newline.join(block)


class Enroller:
    def __init__(self, *, install_dir: Path, config_path: Path, plot: str, sub_plot: str, version: str,
                 events: Any, report: Callable[[str, str], Any],
                 client_factory: Callable[[str, str], HubClient] = HubClient,
                 base_url: str = HubConfig.base_url, settle_sec: float = _SETTLE_SEC):
        self.install_dir = Path(install_dir)
        self.config_path = Path(config_path).resolve()
        self.env_path = self.install_dir / ".env"
        self.plot, self.sub_plot, self.version = plot, sub_plot, version
        self.events = events
        self.report = report
        self.client_factory = client_factory
        self.base_url = base_url
        self.settle_sec = settle_sec

    def run(self, code: str) -> Outcome:
        if not code:
            return Outcome("skip")
        marker = _marker(self.install_dir, code)
        if marker.exists():
            return Outcome("skip", "这个接入码之前失败过，等运维换新码")
        if os.environ.get(LAUNCHER_ENV) != "set_env":
            return self._fail(marker, "服务不是经 deploy/set_env.py 启动的，重启后读不到写进 .env 的令牌，"
                                      "请重装服务或手动接入")
        config_raw = self.config_path.read_bytes()
        if _has_hub_section(config_raw.decode("utf-8")):
            return self._fail(marker, "config.yaml 里已经有 hub 段，请人工检查后删掉再重新发接入码")

        log.warning("读到中台接入码，开始接入巡检中台（%s%s）", self.plot, self.sub_plot)
        self.events.pause("正在接入巡检中台，这一轮不写")
        switched = False
        try:
            if not self.events.wait_idle(_WAIT_IDLE_SEC):
                return Outcome("retry", "还有巡检在写飞书，下一轮再接入")
            if self.settle_sec:
                time.sleep(self.settle_sec)
            outcome = self._enroll(code, marker, config_raw)
            switched = outcome.state == "switched"
            return outcome
        finally:
            if not switched:
                self.events.resume()

    def _enroll(self, code: str, marker: Path, config_raw: bytes) -> Outcome:
        recent = getattr(self.events, "recent_record_ids", lambda: [])()
        try:
            resp = self.client_factory(self.base_url, "").enroll(
                code, self.plot, self.sub_plot, self.version, recent)
        except HubError as e:
            if e.code in _FINAL_CODES:
                return self._fail(marker, f"中台拒绝接入码（{e.status} {e.code}）: {e}")
            log.warning("接入中台暂时不成功，10 分钟后再试: %s", e)
            return Outcome("retry", str(e))
        token = str(resp.get("token") or "")
        machine_id = str(resp.get("machine_id") or "")
        if not token:
            return self._fail(marker, "中台没有返回令牌")

        data_dir = default_hub_data_dir(str(self.config_path))
        state, problem = self._prefetch(token, data_dir)
        if state == "retry":
            # 中台 30 分钟内允许同一个码再换一次（这台机器还没发过心跳）
            log.warning("预拉中台配置没成功，10 分钟后再试: %s", problem)
            return Outcome("retry", problem)
        if problem:
            return self._fail(marker, problem)

        env_raw = self.env_path.read_bytes() if self.env_path.exists() else b""
        new_env = env_with_token(env_raw, _encrypt(self.install_dir, token))
        new_config = config_with_hub(config_raw.decode("utf-8"), self.base_url, data_dir).encode("utf-8")
        problem = self._check(new_env, new_config, token)
        if problem:
            return self._fail(marker, problem)
        try:
            _write_atomic(self.env_path, new_env)          # 多一行令牌，飞书模式下无害
            _write_atomic(self.config_path, new_config)    # 这一下才算切换
        except OSError as e:
            log.warning("写本机配置失败，10 分钟后再试: %s", e)
            return Outcome("retry", f"写本机配置失败: {e}")

        imported = (resp.get("imported") or {})
        msg = (f"{time.strftime('%Y-%m-%d %H:%M')} 已接入巡检中台（机器 {machine_id}，"
               f"接管飞书跟踪中记录 {imported.get('seen', imported.get('imported', 0))} 条），重启进中台模式")
        log.warning(msg)
        try:
            self.report(msg, "")
        except Exception as e:  # noqa: BLE001 - 文件已经切好了，回写不成也要重启
            log.warning("接入结果回写飞书失败: %s", e)
        return Outcome("switched", msg)

    def _check(self, new_env: bytes, new_config: bytes, token: str) -> str:
        """在临时文件上走一遍重启后的读法。返回问题描述，没问题返回空串。"""
        tmp_config = self.config_path.with_name(self.config_path.name + ".hubcheck")
        saved = os.environ.get(TOKEN_ENV)
        try:
            env = read_env_like_set_env(self.install_dir, new_env)
            if env.get(TOKEN_ENV) != token:
                return "写进 .env 的令牌按 set_env.py 的方式读不回来，没有切换"
            tmp_config.write_bytes(new_config)
            os.environ[TOKEN_ENV] = env[TOKEN_ENV]
            cfg = AppConfig.load(str(tmp_config))
            if not cfg.hub.enabled or cfg.hub.token != token:
                return "按新配置加载后中台模式没有打开，没有切换"
            return ""
        except Exception as e:  # noqa: BLE001
            return f"新配置校验不通过，没有切换: {e}"
        finally:
            tmp_config.unlink(missing_ok=True)
            if saved is None:
                os.environ.pop(TOKEN_ENV, None)
            else:
                os.environ[TOKEN_ENV] = saved

    def _prefetch(self, token: str, data_dir: str) -> tuple[str, str]:
        """用新令牌把配置包和未关闭事件拉到本地。返回 (状态, 问题)：ok / retry / failed。"""
        from src.hub_runtime import HubRuntime
        from src.hub_store import HubStore

        cfg = SimpleNamespace(site_name=self.plot, sub_plot=self.sub_plot,
                              hub=SimpleNamespace(cache_hours=24),
                              ai_provider=SimpleNamespace(get_all_keys=lambda: []))
        store = HubStore(data_dir)
        try:
            runtime = HubRuntime(cfg, store, self.client_factory(self.base_url, token))
            runtime.refresh(force=True)
            if runtime.package is None or not runtime.version:
                return "retry", "用新令牌拉不到中台配置"
            if not runtime.points() and os.environ.get("JUNFA_FRESH_INSTALL") != "1":
                return "failed", "中台没有下发这个地块的点位，没有切换。检查接入码的标准地块 / 子地块"
            return "ok", ""
        finally:
            store.close()

    def _fail(self, marker: Path, message: str) -> Outcome:
        log.error("接入中台失败: %s", message)
        try:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(message, encoding="utf-8")
        except OSError:
            pass
        try:
            self.report(f"{time.strftime('%Y-%m-%d %H:%M')} 接入中台失败", message)
        except Exception as e:  # noqa: BLE001
            log.warning("接入失败原因回写飞书失败: %s", e)
        return Outcome("failed", message)
