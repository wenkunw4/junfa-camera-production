"""AI 视频智能巡检系统 - 业务核心包

架构层次（自上而下）：
- main.py              调度入口
- inspector.py         业务核心（状态机 + 去重）
- feishu_api.py        飞书多维表适配器
- ai_provider/         v2 大模型厂商抽象层（智谱/通义/豆包/文心）
- rtsp_capture.py      截图适配器（camera / screenshot）
- notifier.py          飞书机器人推送（可选）
- config.py            配置加载
- utils.py             基础设施（日志 / 时间 / 异常基类）
"""

from pathlib import Path

#: 版本号唯一来源 —— 仓库根的 VERSION 文件（installer_constants.py 读同一份）。
#: 打包后 VERSION 可能不在预期位置，所以带硬编码兜底；两者必须同步升级，
#: tests/test_version_single_source.py 会守住这条。
_VERSION_FALLBACK = "3.0.10"


def _read_version() -> str:
    try:
        return (Path(__file__).resolve().parent.parent / "VERSION").read_text(
            encoding="utf-8",
        ).strip() or _VERSION_FALLBACK
    except OSError:
        return _VERSION_FALLBACK


__version__ = _read_version()
__all__ = [
    "ai_provider",
    "config",
    "feishu_api",
    "inspector",
    "notifier",
    "rtsp_capture",
    "utils",
]
