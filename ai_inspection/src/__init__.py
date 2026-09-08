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

__version__ = "2.6.2"
__all__ = [
    "ai_provider",
    "config",
    "feishu_api",
    "inspector",
    "notifier",
    "rtsp_capture",
    "utils",
]
