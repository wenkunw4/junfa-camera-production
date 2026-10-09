"""责任人写进巡检记录（《报警事件化改造方案》第 5 节）

| 巡检记录字段 | 环境类                 | 其余场景                | 来源 |
|--------------|------------------------|-------------------------|------|
| 责任人       | 地块环境主管           | 地块秩序主管            | 花名册 |
| 项目责任人   | 项目环境负责人         | 项目秩序负责人          | 花名册 |
| 地块主任     | 地块主任               | 同左                    | 花名册 |
| 项目总       | 项目总                 | 同左                    | 花名册 |
| 职能负责人   | 点位所用规则的职能负责人 | 同左                  | 巡检规则表 |
| 推送群组     | 本地块的群             | 同左                    | 模型配置表「推送群」 |

花名册按标准地块匹配（没有子地块列），读整表、10 分钟缓存。缺人的字段不写、记一次日志。
"""
from __future__ import annotations

import threading
import time
from typing import Any

from src.feishu_business import get_roster_rows, get_site_push_group
from src.feishu_constants import FIELDS, SCENE_ENV
from src.utils import get_logger

log = get_logger("owners")

CACHE_TTL_SEC = 600


def _cell_str(cell: Any) -> str:
    if isinstance(cell, list):
        return "".join(str(x.get("text", "")) if isinstance(x, dict) else str(x) for x in cell).strip()
    return str(cell or "").strip()


def to_ids(cell: Any) -> list[dict]:
    """人员 / 群组单元格 → 写入用的 [{"id": ...}]；取不到返回空列表"""
    if not isinstance(cell, list):
        return []
    return [{"id": x["id"]} for x in cell if isinstance(x, dict) and x.get("id")]


class OwnerResolver:
    """按点位 + 规则算出要写进巡检记录的责任人字段"""

    def __init__(self, feishu: Any, cfg: Any):
        self._feishu = feishu
        self._cfg = cfg
        self._lock = threading.Lock()
        self._roster: tuple[float, dict[str, dict]] | None = None
        self._group: tuple[float, list[dict]] | None = None
        self._warned: set[tuple[str, str]] = set()

    def _roster_rows(self) -> dict[str, dict]:
        with self._lock:
            if self._roster and time.monotonic() - self._roster[0] < CACHE_TTL_SEC:
                return self._roster[1]
        try:
            rows = get_roster_rows(self._feishu)
        except Exception as e:  # noqa: BLE001 - 读不到花名册不能挡住报警，责任人留空
            log.warning("读花名册失败，本轮责任人留空: %s", e)
            with self._lock:
                return self._roster[1] if self._roster else {}
        with self._lock:
            self._roster = (time.monotonic(), rows)
        return rows

    def _push_group(self) -> list[dict]:
        with self._lock:
            if self._group and time.monotonic() - self._group[0] < CACHE_TTL_SEC:
                return self._group[1]
        try:
            group = to_ids(get_site_push_group(self._feishu, *self._cfg.plot_key()))
        except Exception as e:  # noqa: BLE001
            log.warning("读模型配置表推送群失败，本轮推送群组留空: %s", e)
            with self._lock:
                return self._group[1] if self._group else []
        with self._lock:
            self._group = (time.monotonic(), group)
        return group

    def fields_for(self, point_fields: dict, rule_fields: dict) -> dict[str, list[dict]]:
        plot = _cell_str(point_fields.get(FIELDS.F_POINTS_PLOT))
        env = _cell_str(point_fields.get(FIELDS.F_POINTS_SCENE_CLASS)) == SCENE_ENV
        row = self._roster_rows().get(plot, {})
        wanted = {
            FIELDS.F_REC_OWNER: row.get(FIELDS.F_ROSTER_ENV_SUPERVISOR if env
                                        else FIELDS.F_ROSTER_ORDER_SUPERVISOR),
            FIELDS.F_REC_PROJECT_OWNER: row.get(FIELDS.F_ROSTER_PROJECT_ENV if env
                                                else FIELDS.F_ROSTER_PROJECT_ORDER),
            FIELDS.F_REC_PLOT_DIRECTOR: row.get(FIELDS.F_ROSTER_DIRECTOR),
            FIELDS.F_REC_PROJECT_HEAD: row.get(FIELDS.F_ROSTER_PROJECT_HEAD),
            FIELDS.F_REC_FUNC_OWNER: rule_fields.get(FIELDS.F_RULES_FUNC_OWNER),
        }
        out: dict[str, list[dict]] = {}
        for name, cell in wanted.items():
            ids = to_ids(cell)
            if ids:
                out[name] = ids
            else:
                self._warn_missing(plot, name)
        group = self._push_group()
        if group:
            out[FIELDS.F_REC_PUSH_GROUP] = group
        else:
            self._warn_missing(plot, FIELDS.F_REC_PUSH_GROUP)
        return out

    def _warn_missing(self, plot: str, name: str) -> None:
        key = (plot, name)
        if key not in self._warned:
            self._warned.add(key)
            log.warning("地块 %s 的「%s」取不到，巡检记录里这一项留空", plot or "（未填标准地块）", name)
