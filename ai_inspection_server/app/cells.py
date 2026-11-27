"""飞书单元格取值。search 接口回来的形态和现场程序用的 list 接口不完全一样，这里统一抹平。"""
from __future__ import annotations

from typing import Any, List


def text(cell: Any) -> str:
    """文本 / 单选 / 公式 / 自动编号 → 字符串"""
    if cell is None:
        return ""
    if isinstance(cell, dict):
        if "value" in cell:
            return text(cell["value"])
        return str(cell.get("text") or cell.get("number") or cell.get("name") or "").strip()
    if isinstance(cell, list):
        return "".join(text(x) if isinstance(x, (dict, list)) else str(x) for x in cell).strip()
    if isinstance(cell, float) and cell.is_integer():
        return str(int(cell))
    return str(cell).strip()


def field(fields: dict, name: str) -> str:
    return text((fields or {}).get(name))


def rule_code(cell: Any) -> str:
    """点位表「巡检规则」(查找引用) 和规则表「规则编码」(自动编号) 归一成同一个字符串"""
    if cell is None:
        return ""
    if isinstance(cell, dict):
        cell = cell.get("value", cell)
    for item in (cell if isinstance(cell, list) else [cell]):
        val: Any = item
        if isinstance(item, dict):
            val = item.get("number") or item.get("text")
            if val is None and isinstance(item.get("text_arr"), list) and item["text_arr"]:
                val = item["text_arr"][0]
        if val is None:
            continue
        if isinstance(val, float) and val.is_integer():
            val = int(val)
        s = str(val).strip()
        if s.endswith(".0") and s[:-2].isdigit():
            s = s[:-2]
        if s:
            return s
    return ""


def ids(cell: Any) -> List[dict]:
    """人员 / 群组单元格 → 写入用的 [{"id": ...}]"""
    if isinstance(cell, dict):
        cell = cell.get("groups") or cell.get("users") or cell.get("value") or []
    if not isinstance(cell, list):
        return []
    return [{"id": x["id"]} for x in cell if isinstance(x, dict) and x.get("id")]


def id_list(cell: Any) -> List[str]:
    return [x["id"] for x in ids(cell)]


def site_label(plot: str, sub_plot: str = "") -> str:
    """展示名称：同名地块只显示一次；不同名称保留原有拼接格式。"""
    plot, sub_plot = str(plot or "").strip(), str(sub_plot or "").strip()
    return plot if plot == sub_plot else plot + sub_plot
