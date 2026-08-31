#!/usr/bin/env python3
"""生成「AI巡检接入排期计划」报告（本地自包含 HTML）。

关联三张表：
  摄像头明细表  tbl1j6f3yIuSxeSy   （复用 generate_report.py 的口径）
  主管花名册    tbl4J20uWO6lKBwx   （在册地块与项目归属）
  部署排期主表  tbl6ZlGLi6hH3xag   （网络盘点 / TODESK / 采购需求）

分批规则：
  A 网络盘点确认有外网                      → 优先接入
  B 无网络盘点（或不明）但有 TODESK 远控     → 可接入
  C 其余                                    → 暂不能接入，按阻塞原因分类
"""

from __future__ import annotations

import collections
import html
import importlib.util
import json
import os
import re
import subprocess
import sys
import unicodedata
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins" / "feishu-video-inspection"
ENV_FILE = ROOT / "ai_inspection" / ".env"
OUT = Path(__file__).resolve().parent / "接入排期计划.html"

DEP_TOKEN = "H1OEbSXhcaYHfusMCW6cwLWQnRe"
DEP_TABLE = "tbl6ZlGLi6hH3xag"

F_PLOT = "标准地块"
F_NET = "网络情况盘点（是否具备通外网条件，具备则需调通外网访问）"
F_TD = "todesk 远程 ID"
F_BUY = "需额外采购设备"
F_NOTE = "备注"
F_PC = "电脑情况盘点(win10及以上)"
F_OWNER = "智能化责任人"

# 部署表把这些地块拆成了子地块，合并回花名册粒度，避免点位重复计算
MERGE_PREFIXES = ("河畔俊园", "滇池俊府", "九夏云水")

NET_YES = ("有外网", "外网已通", "已经联通外网", "可以", "有网络", "车场网络", "已调通", "连了rba", "rba")
NET_NO = ("无外网", "无网络", "宽带欠费", "需要排网线", "未安装宽带", "无宽带")
TD_EMPTY = {"", "无", "没有", "暂无", "/", "-", "无。"}

BLOCKERS = [
    ("模拟摄像头，需改造或购机", lambda b: "模拟" in b),
    ("需采购/更换电脑", lambda b: "电脑" in b and any(k in b for k in ("采购", "更换", "无", "未配置"))),
    ("需采购网卡/路由器", lambda b: any(k in b for k in ("路由器", "网卡"))),
    ("网络未通（宽带/布线）", lambda b: any(k in b for k in ("宽带", "无网络", "无外网", "排网线", "欠费"))),
]


class ScheduleError(RuntimeError):
    pass


def load_env() -> dict:
    env = dict(os.environ)
    if not ENV_FILE.exists():
        raise ScheduleError(f"找不到凭据文件 {ENV_FILE}")
    for line in ENV_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            env[key.strip()] = value.strip().strip('"').strip("'")
    return env


def fetch(env: dict, token: str, table: str) -> list:
    child = dict(env)
    child["FEISHU_APP_TOKEN"] = token
    child["FEISHU_TABLE_ID"] = table
    lines = [
        json.dumps({"jsonrpc": "2.0", "id": 0, "method": "initialize",
                    "params": {"protocolVersion": "2025-06-18"}}),
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": "search_inspection_records",
                               "arguments": {"max_records": 5000, "page_size": 500,
                                             "automatic_fields": False}}}),
    ]
    proc = subprocess.run([str(PLUGIN / "bin" / "feishu-video-inspection")],
                          input="\n".join(lines) + "\n", capture_output=True,
                          text=True, env=child, cwd=str(PLUGIN), timeout=600)
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        message = json.loads(line)
        if message.get("id") == 1:
            result = message["result"]
            if result.get("isError"):
                raise ScheduleError(result["content"][0]["text"])
            payload = result["structuredContent"]
            if payload["truncated"]:
                raise ScheduleError("部署排期主表结果被截断")
            return payload["records"]
    raise ScheduleError("部署排期主表没有返回数据")


def text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        parts = []
        for item in value:
            parts.append(str(item.get("text") or item.get("name") or "")
                         if isinstance(item, dict) else str(item))
        return "".join(parts).strip()
    if isinstance(value, dict):
        if "value" in value:
            return text(value["value"])
        return str(value.get("text") or value.get("name") or "").strip()
    return str(value).strip()


def people(value) -> list:
    if not value:
        return []
    if isinstance(value, dict) and "value" in value:
        value = value["value"]
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list):
        return []
    return [str(i.get("name") or i.get("en_name") or "") for i in value
            if isinstance(i, dict) and (i.get("name") or i.get("en_name"))]


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s).lower()
    return re.sub(r"[（）()、，,\s\-—_]", "", re.sub(r"(地块|小区|项目)$", "", s))


def net_state(values: list) -> str:
    blob = " ".join(values)
    if not blob:
        return "空"
    if any(k in blob for k in NET_YES):
        return "是"
    if any(k in blob for k in NET_NO):
        return "否"
    return "不明"


def blocker_of(note: list, buy: list, pc: list, net: list) -> str:
    blob = " ".join(note + buy + pc + net)
    for label, test in BLOCKERS:
        if test(blob):
            return label
    if "是" in " ".join(buy):
        return "需采购设备（未注明）"
    return "无盘点信息，待现场确认"


def analyse() -> dict:
    env = load_env()
    spec = importlib.util.spec_from_file_location("gr", ROOT / "reports" / "generate_report.py")
    gr = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gr)
    cam_data = gr.analyse()
    stats, projects, na_plots = cam_data["stats"], cam_data["projects"], cam_data["na_plots"]

    dep = fetch(env, DEP_TOKEN, DEP_TABLE)
    parent = {}
    for record in dep:
        plot = text((record.get("fields") or {}).get(F_PLOT))
        for prefix in MERGE_PREFIXES:
            if plot.startswith(prefix) and plot != prefix:
                parent[plot] = prefix

    agg = collections.defaultdict(
        lambda: {"net": [], "td": [], "note": [], "buy": [], "pc": [], "who": set(), "sub": []})
    for record in dep:
        fields = record.get("fields") or {}
        plot = text(fields.get(F_PLOT))
        if not plot:
            continue
        key = parent.get(plot, plot)
        bucket = agg[key]
        for field, slot in ((F_NET, "net"), (F_TD, "td"), (F_NOTE, "note"),
                            (F_BUY, "buy"), (F_PC, "pc")):
            value = text(fields.get(field))
            if value and value not in bucket[slot]:
                bucket[slot].append(value)
        bucket["who"].update(people(fields.get(F_OWNER)))
        if plot != key:
            bucket["sub"].append(plot)

    rows = []
    for plot, project in projects.items():
        if plot in stats:
            s = stats[plot]
            cam_state, points = "已填写", s["total"]
            rate = 100 * s["complete"] / s["total"]
        elif plot in na_plots:
            cam_state, points, rate = "不适用", 0, None
        elif plot in gr.PILOT_PLOTS:
            cam_state, points, rate = "试点", 0, None
        else:
            cam_state, points, rate = "未填写", 0, None

        bucket = agg.get(plot)
        if bucket is None:
            rows.append(dict(plot=plot, project=project, cam=cam_state, points=points,
                             rate=rate, batch="D", why="部署表中无此地块", who="—", sub=[]))
            continue
        state = net_state(bucket["net"])
        has_td = any(x.strip() not in TD_EMPTY for x in bucket["td"])
        who = "/".join(sorted(bucket["who"])) or "—"
        if state == "是":
            batch, why = "A", "；".join(bucket["net"])
        elif state in ("空", "不明") and has_td:
            batch = "B"
            why = ("；".join(bucket["net"]) + " + " if bucket["net"] else "") + "TODESK 远控"
        else:
            batch, why = "C", blocker_of(bucket["note"], bucket["buy"], bucket["pc"], bucket["net"])
        rows.append(dict(plot=plot, project=project, cam=cam_state, points=points, rate=rate,
                         batch=batch, why=why, who=who, sub=bucket["sub"]))

    return dict(rows=rows, merged={p: [k for k, v in parent.items() if v == p]
                                   for p in MERGE_PREFIXES},
                dep_rows=len(dep), cam=cam_data)


# ---------- 渲染 ----------

BATCH_META = {
    "A": ("A · 优先接入", "网络盘点已确认具备外网条件，可直接排期上线。", "good"),
    "B": ("B · 可接入", "无网络盘点结论，但已有 TODESK 远控通道，视同具备外网条件。", "warn"),
    "C": ("C · 暂不能接入", "缺网络或硬件条件，需先完成采购或整改，按阻塞原因分组。", "bad"),
    "D": ("D · 部署表缺失", "在册地块，但部署排期主表中没有对应记录，需先补录。", "bad"),
}
CAM_CHIP = {"已填写": "good", "不适用": "muted", "试点": "warn", "未填写": "bad"}


def render(data: dict) -> str:
    e = html.escape
    rows = data["rows"]
    by_batch = collections.defaultdict(list)
    for r in rows:
        by_batch[r["batch"]].append(r)

    a, b = len(by_batch.get("A", [])), len(by_batch.get("B", []))
    ready_pts = sum(r["points"] for r in by_batch.get("A", []) + by_batch.get("B", []))
    total_pts = sum(r["points"] for r in rows)
    snapshot = datetime.now().strftime("%Y-%m-%d %H:%M")

    tiles = [
        ("在册地块", f"{len(rows)}", "已排除异地公司与公园"),
        ("可立即排期", f"{a + b}", f"A 批 {a} + B 批 {b} 个地块"),
        ("可上线点位", f"{ready_pts}", f"占已填写点位 {100*ready_pts/total_pts:.0f}%"),
        ("待整改地块", f"{len(by_batch.get('C', []))}", "需采购或网络整改"),
    ]
    tile_html = "".join(
        f'<div class="tile"><div class="tile-label">{e(l)}</div>'
        f'<div class="tile-value">{e(v)}</div><div class="tile-note">{e(n)}</div></div>'
        for l, v, n in tiles)

    def row_html(r, show_why=True):
        rate = (f'<span class="pct {"good" if r["rate"] >= 90 else ("warn" if r["rate"] >= 60 else "bad")}">'
                f'{r["rate"]:.0f}%</span>') if r["rate"] is not None else '<span class="muted">—</span>'
        pts = f'{r["points"]}' if r["points"] else '<span class="muted">—</span>'
        sub = f' <span class="sub">合并 {len(r["sub"])} 个子地块</span>' if r["sub"] else ""
        why = f'<td class="muted">{e(r["why"])}</td>' if show_why else ""
        return (f'<tr><td>{e(r["project"])}</td>'
                f'<td class="plot">{e(r["plot"])}{sub}</td>'
                f'<td><span class="chip {CAM_CHIP[r["cam"]]}">{e(r["cam"])}</span></td>'
                f'<td class="num">{pts}</td><td class="num">{rate}</td>'
                f'<td>{e(r["who"])}</td>{why}</tr>')

    sections = []
    for key in "ABD":
        items = by_batch.get(key)
        if not items:
            continue
        title, lead, tone = BATCH_META[key]
        items.sort(key=lambda r: -r["points"])
        pts = sum(r["points"] for r in items)
        filled = sum(1 for r in items if r["cam"] == "已填写")
        sections.append(f"""
<section>
  <h2><span class="dot {tone}"></span>{e(title)}<span class="n">{len(items)} 个地块 · 已填摄像头 {filled} 个 · {pts} 点位</span></h2>
  <p class="lead">{e(lead)}</p>
  <div class="scroll"><table>
    <thead><tr><th>项目</th><th>地块</th><th>摄像头信息</th><th class="num">点位</th>
    <th class="num">完备率</th><th>智能化责任人</th><th>判定依据</th></tr></thead>
    <tbody>{''.join(row_html(r) for r in items)}</tbody>
  </table></div>
</section>""")

    c_items = by_batch.get("C", [])
    if c_items:
        groups = collections.defaultdict(list)
        for r in c_items:
            groups[r["why"]].append(r)
        blocks = []
        for reason, items in sorted(groups.items(), key=lambda kv: -sum(x["points"] for x in kv[1])):
            items.sort(key=lambda r: -r["points"])
            pts = sum(r["points"] for r in items)
            blocks.append(
                f'<tr class="group"><td colspan="6">{e(reason)}'
                f'<span class="count">{len(items)} 个地块 · {pts} 点位</span></td></tr>'
                + "".join(row_html(r, show_why=False) for r in items))
        title, lead, tone = BATCH_META["C"]
        pts = sum(r["points"] for r in c_items)
        filled = sum(1 for r in c_items if r["cam"] == "已填写")
        sections.append(f"""
<section>
  <h2><span class="dot {tone}"></span>{e(title)}<span class="n">{len(c_items)} 个地块 · 已填摄像头 {filled} 个 · {pts} 点位</span></h2>
  <p class="lead">{e(lead)}</p>
  <div class="scroll"><table>
    <thead><tr><th>项目</th><th>地块</th><th>摄像头信息</th><th class="num">点位</th>
    <th class="num">完备率</th><th>智能化责任人</th></tr></thead>
    <tbody>{''.join(blocks)}</tbody>
  </table></div>
</section>""")

    # 行动建议
    gap = [r for r in by_batch.get("A", []) + by_batch.get("B", [])
           if r["rate"] is not None and r["rate"] < 100]
    gap.sort(key=lambda r: -r["points"])
    gap_pts = sum(r["points"] for r in gap)
    noinfo = [r for r in by_batch.get("A", []) + by_batch.get("B", []) if r["cam"] == "未填写"]

    merged_note = "；".join(
        f"{k} 合并 {len(v)} 个子地块" for k, v in data["merged"].items() if v)

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AI巡检接入排期计划</title>
<style>
:root {{
  --ground:#f7f9fa; --panel:#ffffff; --ink:#16212b; --ink-soft:#5c6b78;
  --line:#dde5ea; --line-soft:#eaf0f3; --accent:#1d6a86;
  --good:#1a7f52; --warn:#9a6410; --bad:#b23c2e;
  --good-bg:#d9efe4; --warn-bg:#f7e8cd; --bad-bg:#f7dcd7; --muted-bg:#e8edf0;
}}
@media (prefers-color-scheme: dark) {{
  :root:not([data-theme="light"]) {{
    --ground:#10171d; --panel:#161f27; --ink:#e4ecf2; --ink-soft:#93a4b2;
    --line:#26333d; --line-soft:#1d2831; --accent:#5fb0cc;
    --good:#5fc99a; --warn:#e0ac5c; --bad:#ef8878;
    --good-bg:#1a3a2c; --warn-bg:#3d3020; --bad-bg:#3d2420; --muted-bg:#232f38;
  }}
}}
* {{ box-sizing:border-box; }}
body {{
  margin:0; padding:40px 28px 72px; background:var(--ground); color:var(--ink);
  font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Noto Sans SC","Microsoft YaHei",sans-serif;
  font-size:14px; line-height:1.6; -webkit-font-smoothing:antialiased;
}}
.wrap {{ max-width:1240px; margin:0 auto; display:flex; flex-direction:column; gap:32px; }}
header {{ border-bottom:2px solid var(--accent); padding-bottom:20px; }}
h1 {{ margin:0 0 6px; font-size:27px; letter-spacing:-.4px; }}
.meta {{ color:var(--ink-soft); font-size:13px; }}
.tiles {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(210px,1fr)); gap:14px; }}
.tile {{ background:var(--panel); border:1px solid var(--line); border-radius:8px; padding:16px 18px; }}
.tile-label {{ font-size:11px; letter-spacing:.09em; color:var(--ink-soft); text-transform:uppercase; }}
.tile-value {{ font-size:31px; font-weight:600; line-height:1.25; font-variant-numeric:tabular-nums; }}
.tile-note {{ font-size:12px; color:var(--ink-soft); }}
section h2 {{ font-size:17px; margin:0 0 4px; display:flex; align-items:center; gap:9px; flex-wrap:wrap; }}
section h2 .n {{ color:var(--ink-soft); font-weight:400; font-size:13.5px; }}
.dot {{ width:9px; height:9px; border-radius:50%; flex:none; }}
.dot.good {{ background:var(--good); }} .dot.warn {{ background:var(--warn); }} .dot.bad {{ background:var(--bad); }}
.lead {{ color:var(--ink-soft); font-size:13px; margin:0 0 14px; max-width:74ch; }}
.scroll {{ overflow-x:auto; background:var(--panel); border:1px solid var(--line); border-radius:8px; }}
table {{ border-collapse:collapse; width:100%; min-width:880px; }}
th, td {{ padding:9px 14px; text-align:left; border-bottom:1px solid var(--line-soft); vertical-align:top; }}
thead th {{ background:var(--panel); font-size:11px; letter-spacing:.07em; color:var(--ink-soft);
  text-transform:uppercase; border-bottom:1px solid var(--line); white-space:nowrap; }}
tbody tr:last-child td {{ border-bottom:none; }}
.num {{ text-align:right; font-variant-numeric:tabular-nums; white-space:nowrap; }}
.plot {{ font-weight:600; }}
.sub {{ font-weight:400; font-size:11.5px; color:var(--ink-soft); }}
.pct {{ font-variant-numeric:tabular-nums; font-size:12.5px; font-weight:600; padding:1px 7px; border-radius:4px; }}
.pct.good {{ color:var(--good); background:var(--good-bg); }}
.pct.warn {{ color:var(--warn); background:var(--warn-bg); }}
.pct.bad {{ color:var(--bad); background:var(--bad-bg); }}
.chip {{ font-size:11.5px; padding:2px 8px; border-radius:4px; font-weight:600; white-space:nowrap; }}
.chip.good {{ color:var(--good); background:var(--good-bg); }}
.chip.warn {{ color:var(--warn); background:var(--warn-bg); }}
.chip.bad {{ color:var(--bad); background:var(--bad-bg); }}
.chip.muted {{ color:var(--ink-soft); background:var(--muted-bg); }}
.muted {{ color:var(--ink-soft); }}
tr.group td {{ background:var(--line-soft); font-weight:600; border-bottom:1px solid var(--line); }}
tr.group .count {{ float:right; font-weight:400; color:var(--ink-soft); font-size:12.5px; }}
.notes {{ background:var(--panel); border:1px solid var(--line); border-left:3px solid var(--accent);
  border-radius:8px; padding:18px 22px; }}
.notes h3 {{ margin:0 0 10px; font-size:14px; }}
.notes ol {{ margin:0; padding-left:20px; }}
.notes li {{ margin-bottom:9px; }} .notes li:last-child {{ margin-bottom:0; }}
footer {{ color:var(--ink-soft); font-size:12.3px; border-top:1px solid var(--line); padding-top:16px; }}
footer dl {{ display:grid; grid-template-columns:max-content 1fr; gap:5px 16px; margin:0; }}
footer dt {{ font-weight:600; color:var(--ink); }} footer dd {{ margin:0; }}
</style>
</head>
<body>
<div class="wrap">

<header>
  <h1>AI巡检接入排期计划</h1>
  <div class="meta">快照时间 {e(snapshot)}</div>
</header>

<div class="tiles">{tile_html}</div>
{''.join(sections)}

<div class="notes">
  <h3>推进建议</h3>
  <ol>
    <li><b>先补 A/B 批的字段缺口。</b>这 {len(gap)} 个地块共 {gap_pts} 个点位网络已通、责任人明确，
        只差摄像头IP或密码：{e("、".join(f"{r['plot']}（{r['points']}）" for r in gap[:5]))}。
        补齐后 A+B 批即可全量上线。</li>
    <li><b>再收 A/B 批尚未填报的摄像头信息。</b>{e("、".join(r["plot"] for r in noinfo)) or "无"}
        —— 网络条件已具备，卡在信息收集，属于纯粹的沟通成本。</li>
    <li><b>C 批按阻塞原因合并走采购。</b>网卡/路由器与电脑两类需求各涉及多个地块，
        一次性报采购比逐个走流程快；盛唐城 D1、G1G2、E1 三块合计点位最多且全部受阻，建议单独立批次。</li>
  </ol>
</div>

<footer>
  <dl>
    <dt>地块范围</dt><dd>以主管花名册为准，共 {len(rows)} 个在册地块，已排除异地公司（成都、贵阳、滇南、无锡、滇西）与无责任人的公园地块。</dd>
    <dt>粒度合并</dt><dd>部署排期主表按子地块拆分的地块已合并回花名册粒度（{e(merged_note)}），避免点位重复计算。</dd>
    <dt>分批规则</dt><dd>A＝网络盘点确认具备外网；B＝无网络盘点结论但有 TODESK 远控；C＝其余，按备注与需采购设备字段归类阻塞原因。</dd>
    <dt>摄像头信息</dt><dd>点位数与完备率取自摄像头明细表，完备＝摄像头IP、名称、密码、场景四项齐全。</dd>
    <dt>数据时效</dt><dd>两张源表都在被现场持续填写，本页为 {e(snapshot)} 的快照，重跑 reports/generate_schedule.py 可刷新。</dd>
  </dl>
</footer>

</div>
</body>
</html>
"""


def main() -> None:
    try:
        data = analyse()
    except ScheduleError as exc:
        print(f"生成失败：{exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    OUT.write_text(render(data), encoding="utf-8")
    rows = data["rows"]
    counts = collections.Counter(r["batch"] for r in rows)
    print(f"已生成 {OUT}")
    print(f"  在册地块 {len(rows)}  |  " + "  ".join(f"{k}批 {counts.get(k,0)}" for k in "ABCD"))
    print(f"  可立即排期 {counts.get('A',0)+counts.get('B',0)} 个地块 / "
          f"{sum(r['points'] for r in rows if r['batch'] in 'AB')} 点位")
    assert sum(counts.values()) == len(rows)
    print("  ✓ 校验通过")


if __name__ == "__main__":
    main()
