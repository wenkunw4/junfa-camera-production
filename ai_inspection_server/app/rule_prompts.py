"""巡检规则提示词拆分与拼装（方案 A：单一真源）。

规则表 fields_json 维护两个明确分段：
- 业务判定标准：场景说明、违规判定、豁免清单（客户端一审 + 中台二审共用）
- 客户端输出要求：坐标规范、允许 label、bboxes JSON 输出格式与示例（仅下发客户端）

保存时与下发配置包时自动拼回完整 Prompts，保证现场客户端零改动兼容；
中台二审只读取「业务判定标准」，既同步豁免口径，又避免长篇坐标示例撑爆 8192 上下文。
"""
from __future__ import annotations

import re
from typing import Tuple

from . import cells

FIELD_PROMPT = "Prompts"
FIELD_CRITERIA = "业务判定标准"
FIELD_CLIENT_SHELL = "客户端输出要求"

DEFAULT_AUDIT_CRITERIA_MAX_CHARS = 3600

# 匹配现网 14 条老规则中「客户端框选/坐标/输出 JSON/示例」起始行的常见标题模式。
# 顺序从宽到窄：命中首个标志行即切分，前半段为业务判定标准，后半段为客户端输出要求。
_SPLIT_PATTERNS = (
    # 如：【十一、框选原则】 / 【十六、框选原则】 / 【十二、坐标规范】 / 【十三、坐标规范】 / 【十四、坐标规范】
    re.compile(r"^\s*(?:##+\s*)?【(?:[一二三四五六七八九十百0-9]+[、.\s]*)?(?:框选原则|坐标规范|输出要求|输出\s*JSON|输出格式|输出模板)"),
    # 如：## 坐标规范 / ## 输出格式（严格 JSON...） / 坐标规范 / 输出格式（严格 JSON...）
    re.compile(r"^\s*(?:##+\s*)?(?:坐标规范|输出格式|输出要求|输出\s*JSON|输出模板)\b"),
    # 螺蛳湾市场这类单段编号写法：7.bbox 归一化整数坐标 ...
    re.compile(r"^\s*\d+\.\s*bbox\b", re.IGNORECASE),
)

# 业务判定标准内部若残留纯「客户端画框/输出字段」短行（如测试车里的 "- 车辆需有完整 box_2d 框选"），
# 中台二审在送审时做轻量清洗，但不改写管理后台保存的原文。
_AUDIT_NOISE_LINE_RE = re.compile(
    r"^\s*[-*•]?\s*(?:.*(?:box_2d|bboxes|归一化坐标|最小外接矩形).*(?:框选|label|坐标).*)$",
    re.IGNORECASE,
)


def multiline_text(cell) -> str:
    """提取飞书富文本/多行字符串单元格，完整保留分段内的换行符（不破坏段落结构）。"""
    if cell is None:
        return ""
    if isinstance(cell, str):
        return cell.strip()
    if isinstance(cell, dict):
        if "value" in cell:
            return multiline_text(cell["value"])
        return str(cell.get("text") or cell.get("number") or cell.get("name") or "")
    if isinstance(cell, list):
        parts = []
        for item in cell:
            if isinstance(item, dict):
                parts.append(str(item.get("text") if item.get("text") is not None else multiline_text(item)))
            elif isinstance(item, list):
                parts.append(multiline_text(item))
            elif item is not None:
                parts.append(str(item))
        return "".join(parts).strip()
    return cells.text(cell)


def raw_prompt_text(fields: dict | None) -> str:
    if not isinstance(fields, dict):
        return ""
    return multiline_text(fields.get(FIELD_PROMPT))


def compose_client_prompt(criteria: str, client_shell: str) -> str:
    """将业务判定标准与客户端输出外壳拼回完整 Prompts。"""
    c = (criteria or "").strip()
    s = (client_shell or "").strip()
    if c and s:
        return c + "\n\n" + s
    return c or s


def split_legacy_prompt(raw_prompt: str) -> Tuple[str, str]:
    """把未拆分的老 Prompts 拆为 (业务判定标准, 客户端输出要求)。

    找不到明确边界时，整段保留为业务判定标准、外壳为空（调用方仍可安全截断）。
    """
    text = (raw_prompt or "").strip()
    if not text:
        return "", ""
    lines = text.splitlines()
    split_idx = None
    for idx, line in enumerate(lines):
        if idx == 0:
            continue
        for pat in _SPLIT_PATTERNS:
            if pat.search(line):
                split_idx = idx
                break
        if split_idx is not None:
            break
    if split_idx is None:
        return text, ""
    criteria = "\n".join(lines[:split_idx]).strip()
    shell = "\n".join(lines[split_idx:]).strip()
    return criteria, shell


def extract_rule_parts(fields: dict | None) -> Tuple[str, str, str]:
    """返回 (业务判定标准, 客户端输出要求, 完整客户端 Prompts)。

    - 已按方案 A 拆分保存的规则：优先读「业务判定标准」与「客户端输出要求」，并拼回完整 Prompts。
    - 尚未拆分的存量规则：自动按标题切分出业务标准用于展示/二审，同时完整保留原 Prompts。
    """
    f = fields if isinstance(fields, dict) else {}
    criteria = multiline_text(f.get(FIELD_CRITERIA))
    shell = multiline_text(f.get(FIELD_CLIENT_SHELL))
    raw = raw_prompt_text(f)
    if criteria:
        full = compose_client_prompt(criteria, shell) if shell else (raw if raw and raw != criteria else criteria)
        return criteria, shell, full
    auto_criteria, auto_shell = split_legacy_prompt(raw)
    return auto_criteria, auto_shell, raw


def sync_rule_fields(fields: dict) -> dict:
    """管理后台保存规则时调用：确保两段与拼装后的 Prompts 保持一致。"""
    out = dict(fields)
    criteria = multiline_text(out.get(FIELD_CRITERIA))
    shell = multiline_text(out.get(FIELD_CLIENT_SHELL))
    if criteria:
        out[FIELD_CRITERIA] = criteria
        out[FIELD_CLIENT_SHELL] = shell
        out[FIELD_PROMPT] = compose_client_prompt(criteria, shell)
    else:
        raw = raw_prompt_text(out)
        auto_c, auto_s = split_legacy_prompt(raw)
        if auto_c:
            out[FIELD_CRITERIA] = auto_c
            out[FIELD_CLIENT_SHELL] = auto_s
            out[FIELD_PROMPT] = compose_client_prompt(auto_c, auto_s)
    return out


def prepare_rule_fields_for_client(fields: dict | None) -> dict:
    """中台下发配置包给现场客户端时使用：保证 fields['Prompts'] 始终为最新拼装文本。"""
    out = dict(fields or {})
    criteria = multiline_text(out.get(FIELD_CRITERIA))
    if criteria:
        shell = multiline_text(out.get(FIELD_CLIENT_SHELL))
        out[FIELD_PROMPT] = compose_client_prompt(criteria, shell)
    return out


def audit_criteria_for_rule(fields: dict | None, max_chars: int = DEFAULT_AUDIT_CRITERIA_MAX_CHARS) -> str:
    """提取供中台二审使用的精炼业务判定标准，去除纯画框噪音行并做长度保护。"""
    criteria, _, _ = extract_rule_parts(fields)
    if not criteria:
        return ""
    cleaned_lines = []
    for line in criteria.splitlines():
        if _AUDIT_NOISE_LINE_RE.match(line):
            continue
        cleaned_lines.append(line.rstrip())
    # 压缩连续空行，节省上下文 token
    out_lines = []
    prev_blank = False
    for line in cleaned_lines:
        blank = not line.strip()
        if blank and prev_blank:
            continue
        out_lines.append(line)
        prev_blank = blank
    text = "\n".join(out_lines).strip()
    if max_chars > 0 and len(text) > max_chars:
        text = text[: max_chars - 20].rstrip() + "\n…（其余细则已截断）"
    return text
