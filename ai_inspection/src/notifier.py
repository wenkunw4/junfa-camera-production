"""飞书机器人消息推送（可选模块）

WHY: 做成可选，notifier 自身失败不影响主流程。
     推送摘要 + 告警，按业务场景区分。
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any, TYPE_CHECKING

import requests

from src.config import NotifierConfig
from src.utils import get_logger

if TYPE_CHECKING:
    from src.inspector import InspectionReport

log = get_logger("notifier")


@dataclass
class Notifier:
    """飞书机器人推送器（custom robot webhook）"""

    cfg: NotifierConfig

    def __post_init__(self) -> None:
        self._webhook_url = self._resolve_webhook()

    def _resolve_webhook(self) -> str:
        """webhook 优先从 config 取，fallback 到环境变量"""
        if self.cfg.webhook_url:
            return self.cfg.webhook_url
        if self.cfg.webhook_url_env:
            import os
            return os.environ.get(self.cfg.webhook_url_env, "").strip()
        return ""

    # ─── 摘要推送 ──────────────────────────────────────────

    def push_summary(self, report: "InspectionReport") -> None:
        """推送巡检周期摘要"""
        if not self._is_ready():
            return
        content = self._format_summary(report)
        self._send("summary", content)

    def _format_summary(self, report: "InspectionReport") -> str:
        """格式化摘要为飞书消息"""
        d = report.to_dict()
        lines = [
            f"【AI 巡检摘要】 {d['start_time']}",
            f"- 巡检点位: {d['total_points']} 个",
            f"- 正常跳过: {d['normal_skipped']} 个",
            f"- 首次报警: {d['first_alarm']} 个",
            f"- 多次报警: {d['multi_alarm']} 个",
            f"- 恢复正常: {d['normal_recovered']} 个",
            f"- 失败: {d['failed']} 个",
            f"- 耗时: {d['duration_sec']}s",
            "详情见飞书多维表「巡检记录」",
        ]
        return "\n".join(lines)

    # ─── 告警推送 ──────────────────────────────────────────

    def alert(self, title: str, detail: str) -> None:
        """推送告警"""
        if not self._is_ready():
            log.warning("Notifier 未启用，告警仅记日志: %s | %s", title, detail)
            return
        content = (
            f"【告警】{title}\n"
            f"原因: {detail}\n"
            f"时间: {time.strftime('%Y-%m-%d %H:%M:%S')}"
        )
        self._send("alert", content)

    # ─── 底层发送 ──────────────────────────────────────────

    def _is_ready(self) -> bool:
        if not self.cfg.enabled:
            return False
        if not self._webhook_url:
            log.warning("Notifier 已启用但 webhook_url 未配置")
            return False
        return True

    def _send(self, msg_type: str, content: str) -> None:
        """发送飞书消息（失败重试 2 次）"""
        payload = {"msg_type": "text", "content": {"text": content}}
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                resp = requests.post(
                    self._webhook_url, json=payload, timeout=10,
                )
                if resp.status_code == 200:
                    try:
                        data = resp.json()
                    except json.JSONDecodeError:
                        log.warning("飞书 webhook 返回非 JSON: %s", resp.text[:100])
                        return
                    if data.get("StatusCode") == 0 or data.get("code") == 0:
                        log.debug("Notifer %s 推送成功", msg_type)
                        return
                    log.warning("Notifer %s 业务失败: %s", msg_type, data)
                    return  # 业务失败不重试
                log.warning("Notifer %s HTTP %d: %s", msg_type,
                            resp.status_code, resp.text[:200])
                last_err = RuntimeError(f"HTTP {resp.status_code}")
            except requests.RequestException as e:
                log.warning("Notifer %s 网络错误: %s", msg_type, e)
                last_err = e
            # 退避
            time.sleep(2 ** attempt)
        log.error("Notifer %s 推送失败（重试 2 次后）: %s", msg_type, last_err)
