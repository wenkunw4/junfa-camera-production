#!/usr/bin/env python3
"""生成「摄像头明细表」信息收集进展报告（本地自包含 HTML）。

数据通过 plugins/feishu-video-inspection 的 MCP 连接器只读拉取。
只依赖标准库，与连接器保持一致。
"""

from __future__ import annotations

import collections
import html
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins" / "feishu-video-inspection"
ENV_FILE = ROOT / "ai_inspection" / ".env"
OUT = Path(__file__).resolve().parent / "摄像头信息收集进展.html"

APP_TOKEN = "U7BCbPxHeaA9ZLsnXU9cPVSanag"
CAM_TABLE = "tbl1j6f3yIuSxeSy"
ROSTER_TABLE = "tbl4J20uWO6lKBwx"

# 字段用前缀声明：飞书里的列名带长括号后缀，硬编码全名极易写错并静默读成空值。
CAM_FIELDS = {
    "note": "备注（选择不到",   # 表里另有一个新建的空字段就叫「备注」，前缀必须写到能区分为止
    "plot": "地块（确认",
    "ip": "摄像头ip地址",
    "name": "摄像头名称",
    "account": "摄像头账号",
    "password": "摄像头密码",
    "scene": "巡检场景描述",
    "custom": "自定义场景描述",
}
# 人工校正：备注列里手写的非标准值，按现场确认结果归属或剔除。
# 校正内容会显示在报告页脚，保证口径可追溯。
PLOT_OVERRIDES = {
    "俊螺物业": "俊螺物业",      # 项目级上报，归到俊螺物业项目
    "金尚尚座": "金尚项目",      # 手写名，非标准地块，按现场确认归属
    "俊发xx地块": None,          # 无效数据，剔除
    "生态半岛项目": None,        # 无效数据，剔除
}
# 已在项目级完成上报的项目：名下标准地块不再计入「尚未上报」。
REPORTED_AT_PROJECT_LEVEL = {"俊螺物业"}
# 不在本次 AI 巡检范围内的公司，整体排除，不计入任何统计。
EXCLUDED_PROJECTS = {"成都公司", "贵阳公司", "滇南公司", "无锡公司", "滇西公司"}
# 公园类地块无项目总也无地块主任，不纳入摄像头填报要求，整体排除。
EXCLUDED_PLOTS = {"东海岸公园", "瑞士园公园", "西亮塘公园"}
# 试点地块：已在接入中，不再算作「尚未上报」。
# 注意花名册的粒度更粗——六个试点只对应下面 3 条：
#   九语林溪林泉 + 松云雅苑 → 玉龙湾九语林溪
#   逸天峰2地块 + 逸天峰3地块 → 逸天峰2、3地块
#   俊发城蔷薇苑 → 俊发城蔷薇苑（金俊广场已有摄像头数据，无需在此列出）
PILOT_PLOTS = {"玉龙湾九语林溪", "逸天峰2、3地块", "俊发城蔷薇苑"}

# 现场回复「本地块是模拟信号 / 暂不涉及」——这类行不是摄像头点位，不进完备率统计，
# 但地块本身已经反馈过，不能算作「尚未上报」。
NA_PATTERNS = ("模拟", "暂不涉及", "不具备AI", "无法实现AI")

# 人工指定的不适用地块：现场已确认性质，但表里没有对应的说明行。
MANUAL_NA_PLOTS = {
    "俊发中心": "商业写字楼，暂不涉及AI视频巡检",
    "滨江商业广场": "商业写字楼，暂不涉及AI视频巡检",
    "盛唐城E2地块商写": "商业写字楼，暂不涉及AI视频巡检",
    "金尚壹号写字楼": "模拟信号摄像头",
}

# 这些字段按完整名精确匹配（前缀会和别的列撞）。
CAM_FIELDS_EXACT = {
    "analog_note": "备注",          # 后加的独立备注列，用来标注模拟摄像头
}

ROSTER_FIELDS = {
    "project": "项目|城市公司",
    "plot": "标准地块",
    "director": "项目总",
    "chief": "地块主任",
}


class ReportError(RuntimeError):
    pass


def load_env() -> dict:
    env = dict(os.environ)
    if not ENV_FILE.exists():
        raise ReportError(f"找不到凭据文件 {ENV_FILE}")
    for line in ENV_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            env[key.strip()] = value.strip().strip('"').strip("'")
    for required in ("FEISHU_APP_ID", "FEISHU_APP_SECRET"):
        if not env.get(required):
            raise ReportError(f"{ENV_FILE} 里缺少 {required}")
    env["FEISHU_APP_TOKEN"] = APP_TOKEN
    return env


def call(env: dict, table_id: str, calls: list) -> list:
    """一次子进程里跑完多个 MCP 工具调用，返回各自的 structuredContent。"""
    child = dict(env)
    child["FEISHU_TABLE_ID"] = table_id
    lines = [json.dumps({"jsonrpc": "2.0", "id": 0, "method": "initialize",
                         "params": {"protocolVersion": "2025-06-18"}})]
    for index, (name, args) in enumerate(calls, start=1):
        lines.append(json.dumps({"jsonrpc": "2.0", "id": index, "method": "tools/call",
                                 "params": {"name": name, "arguments": args}}))
    proc = subprocess.run(
        [str(PLUGIN / "bin" / "feishu-video-inspection")],
        input="\n".join(lines) + "\n", capture_output=True, text=True,
        env=child, cwd=str(PLUGIN), timeout=600,
    )
    if proc.returncode != 0:
        raise ReportError(f"连接器退出码 {proc.returncode}：{proc.stderr.strip()[:300]}")
    responses = {}
    for line in proc.stdout.splitlines():
        if line.strip():
            message = json.loads(line)
            responses[message.get("id")] = message
    results = []
    for index, (name, _) in enumerate(calls, start=1):
        message = responses.get(index)
        if message is None:
            raise ReportError(f"{name} 没有返回响应")
        result = message["result"]
        if result.get("isError"):
            raise ReportError(f"{name} 失败：{result['content'][0]['text']}")
        results.append(result["structuredContent"])
    return results


def resolve_exact(schema: list, wanted: dict, label: str) -> dict:
    """按完整字段名精确解析；找不到就报错，不允许静默当空值。"""
    available = [f["field_name"] for f in schema]
    resolved = {}
    for key, name in wanted.items():
        if name not in available:
            raise ReportError(f"{label} 缺少字段 {name!r}（可用：{available}）")
        resolved[key] = name
    return resolved


def resolve_fields(schema: list, wanted: dict, label: str) -> dict:
    """把前缀声明解析成飞书里的真实字段名；匹配不到就报错，绝不静默当空值。"""
    available = [f["field_name"] for f in schema]
    resolved = {}
    for key, prefix in wanted.items():
        matches = [name for name in available if name.startswith(prefix)]
        if len(matches) != 1:
            raise ReportError(
                f"{label} 字段 {key!r}（前缀 {prefix!r}）匹配到 {len(matches)} 个："
                f"{matches or available}"
            )
        resolved[key] = matches[0]
    return resolved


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


def options(value) -> list:
    if not value:
        return []
    if isinstance(value, dict) and "value" in value:
        value = value["value"]
    if not isinstance(value, list):
        value = [value]
    return [str(i.get("name") if isinstance(i, dict) else i) for i in value if i]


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


def collect():
    env = load_env()
    cam_schema, cam_records = call(env, CAM_TABLE, [
        ("list_inspection_fields", {"max_fields": 200}),
        ("search_inspection_records", {"max_records": 5000, "page_size": 500,
                                       "automatic_fields": False}),
    ])
    roster_schema, roster_records = call(env, ROSTER_TABLE, [
        ("list_inspection_fields", {"max_fields": 200}),
        ("search_inspection_records", {"max_records": 5000, "page_size": 500,
                                       "automatic_fields": False}),
    ])
    for payload, label in ((cam_records, "摄像头明细表"), (roster_records, "主管花名册")):
        if payload["truncated"]:
            raise ReportError(f"{label} 结果被截断，请调高 max_records")
    cam = resolve_fields(cam_schema["fields"], CAM_FIELDS, "摄像头明细表")
    cam.update(resolve_exact(cam_schema["fields"], CAM_FIELDS_EXACT, "摄像头明细表"))
    roster = resolve_fields(roster_schema["fields"], ROSTER_FIELDS, "主管花名册")
    return cam, cam_records["records"], roster, roster_records["records"]


def analyse():
    cam, cam_rows, rfields, roster_rows = collect()

    projects, owners = {}, {}
    excluded_plots = 0
    for record in roster_rows:
        fields = record.get("fields") or {}
        plot = text(fields.get(rfields["plot"]))
        if not plot:
            continue
        project = text(fields.get(rfields["project"])) or "— 未填 —"
        if project in EXCLUDED_PROJECTS or plot in EXCLUDED_PLOTS:
            excluded_plots += 1
            continue
        projects[plot] = project
        owners[plot] = (people(fields.get(rfields["director"])),
                        people(fields.get(rfields["chief"])))

    dropped = collections.Counter()
    na_plots: dict = {}
    stats = collections.defaultdict(lambda: dict(total=0, ip=0, name=0, password=0,
                                                 scene=0, complete=0))
    scene_options = collections.Counter()
    custom_only = scene_none = 0

    for record in cam_rows:
        fields = record.get("fields") or {}
        note = text(fields.get(cam["note"]))
        plot_cell = text(fields.get(cam["plot"]))
        ip = text(fields.get(cam["ip"]))
        name = text(fields.get(cam["name"]))
        password = text(fields.get(cam["password"]))
        picked = options(fields.get(cam["scene"]))
        custom = text(fields.get(cam["custom"]))
        account = text(fields.get(cam["account"]))

        for option in picked:
            scene_options[option] += 1
        if not picked and custom:
            custom_only += 1
        if not picked and not custom:
            scene_none += 1

        if "示例" in note:
            dropped["示例数据"] += 1
            continue
        blob = " ".join([text(fields.get(cam["analog_note"])), note, ip, name])
        if any(k in blob for k in NA_PATTERNS):
            # 模拟信号 / 暂不涉及：地块已反馈，但没有可巡检的数字点位
            dropped["模拟信号·暂不涉及"] += 1
            reason = text(fields.get(cam["analog_note"])) or note
            if plot_cell or note:
                na_plots.setdefault(plot_cell or note, reason)
            continue
        plot = plot_cell or note
        if not plot:
            dropped["无地块空壳行"] += 1
            continue
        if not plot_cell and not any([ip, name, password, account, picked, custom]):
            dropped["仅备注无内容"] += 1
            continue
        if plot in PLOT_OVERRIDES and PLOT_OVERRIDES[plot] is None:
            dropped["人工判定无效"] += 1
            continue

        scene_ok = bool(picked or custom)
        row = stats[plot]
        row["total"] += 1
        row["ip"] += bool(ip)
        row["name"] += bool(name)
        row["password"] += bool(password)
        row["scene"] += scene_ok
        row["complete"] += bool(ip and name and password and scene_ok)

    plot_project = {}
    for plot in list(stats):
        resolved = PLOT_OVERRIDES.get(plot) or projects.get(plot)
        if resolved in EXCLUDED_PROJECTS:
            dropped["不在巡检范围的公司"] += stats.pop(plot)["total"]
            continue
        if resolved:
            plot_project[plot] = resolved
    # 人工指定的不适用地块：只对没有实际点位的地块生效，避免覆盖真实数据
    for plot, reason in MANUAL_NA_PLOTS.items():
        if plot in projects and plot not in stats:
            na_plots.setdefault(plot, reason)

    covered = set(stats)

    missing = collections.defaultdict(list)
    excluded = 0
    pilots = 0
    for plot, project in projects.items():
        if plot in covered:
            continue
        if project in REPORTED_AT_PROJECT_LEVEL:
            # 该项目已在项目级上报，名下地块不再算缺口
            excluded += 1
            continue
        if plot in PILOT_PLOTS:
            # 试点地块，接入中
            pilots += 1
            continue
        if plot in na_plots:
            # 已反馈：模拟信号或暂不涉及
            continue
        missing[project].append(plot)

    return dict(
        cam_total=len(cam_rows), dropped=dropped, stats=stats, projects=projects,
        plot_project=plot_project, excluded_project_level=excluded,
        owners=owners, missing=missing, roster_total=len(projects),
        excluded_plots=excluded_plots, pilot_excluded=pilots, na_plots=na_plots,
        scene_options=scene_options, custom_only=custom_only, scene_none=scene_none,
    )


# ---------- 渲染 ----------

def tier(pct: float) -> str:
    return "good" if pct >= 90 else ("warn" if pct >= 60 else "bad")


def bar(pct: float) -> str:
    return (f'<div class="bar"><div class="bar-fill {tier(pct)}" style="width:{pct:.0f}%"></div></div>'
            f'<span class="pct {tier(pct)}">{pct:.0f}%</span>')


def rate(part: int, total: int) -> str:
    pct = 100 * part / total if total else 0
    return f'<td class="num"><span class="pct {tier(pct)}">{pct:.0f}%</span></td>'


def names_cell(names: list, e) -> str:
    """人名单元格；查找引用字段可能为空，用破折号占位而不是留白。"""
    return e("、".join(names)) if names else '<span class="muted">—</span>'


def render(data: dict) -> str:
    e = html.escape
    stats, projects = data["stats"], data["plot_project"]
    valid = sum(s["total"] for s in stats.values())
    complete = sum(s["complete"] for s in stats.values())
    overall = 100 * complete / valid if valid else 0
    missing_count = sum(len(v) for v in data["missing"].values())
    snapshot = datetime.now().strftime("%Y-%m-%d %H:%M")

    tiles = [
        ("有效点位", f"{valid}", f"全表 {data['cam_total']} 行，剔除无效 {sum(data['dropped'].values())} 行"),
        ("已覆盖地块", f"{len(stats)}", f"花名册标准地块共 {data['roster_total']} 个"),
        ("整体完备率", f"{overall:.0f}%", f"{complete} / {valid} 个点位四项齐全"),
        ("已反馈·不适用", f"{len(data['na_plots'])}", "模拟信号或暂不涉及，无数字点位"),
        ("尚未上报地块", f"{missing_count}", f"占在册地块 {100*missing_count/data['roster_total']:.0f}%"),
    ]
    tile_html = "".join(
        f'<div class="tile"><div class="tile-label">{e(l)}</div>'
        f'<div class="tile-value">{e(v)}</div><div class="tile-note">{e(n)}</div></div>'
        for l, v, n in tiles
    )

    rows = []
    for plot, s in sorted(stats.items(), key=lambda kv: -kv[1]["total"]):
        total = s["total"]
        project = projects.get(plot)
        cell = (f'{e(project)}' if project
                else '<span class="chip">未关联</span>')
        pct = 100 * s["complete"] / total
        rows.append(
            f'<tr><td>{cell}</td><td class="plot">{e(plot)}</td>'
            f'<td class="num">{total}</td>'
            f'<td class="barcell">{bar(pct)}</td>'
            f'{rate(s["ip"], total)}{rate(s["name"], total)}'
            f'{rate(s["password"], total)}{rate(s["scene"], total)}</tr>'
        )

    na_rows = []
    for plot, reason in sorted(data["na_plots"].items(),
                               key=lambda kv: (projects.get(kv[0], "zzz"), kv[0])):
        na_rows.append(
            f'<tr><td>{e(projects.get(plot, "")) or chr(45)}</td>'
            f'<td class="plot">{e(plot)}</td><td class="muted">{e(reason)}</td></tr>'
        )

    miss_rows = []
    for project, plots in sorted(data["missing"].items(), key=lambda kv: -len(kv[1])):
        miss_rows.append(
            f'<tr class="group"><td colspan="4">{e(project)}'
            f'<span class="count">{len(plots)} 个地块未上报</span></td></tr>'
        )
        for plot in sorted(plots):
            director, chief = data["owners"].get(plot, ([], []))
            miss_rows.append(
                f'<tr><td class="indent"></td><td class="plot">{e(plot)}</td>'
                f'<td>{names_cell(director, e)}</td>'
                f'<td>{names_cell(chief, e)}</td></tr>'
            )

    fixed = "、".join(f"{e(k)} → {e(v)}" for k, v in PLOT_OVERRIDES.items() if v)
    removed = "、".join(e(k) for k, v in PLOT_OVERRIDES.items() if v is None)
    scene_bits = "、".join(f"{e(k)} {v}" for k, v in data["scene_options"].most_common())
    drop_bits = "、".join(f"{e(k)} {v} 行" for k, v in data["dropped"].items())

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>摄像头信息收集进展</title>
<style>
:root {{
  --ground:#f7f9fa; --panel:#ffffff; --ink:#16212b; --ink-soft:#5c6b78;
  --line:#dde5ea; --line-soft:#eaf0f3; --accent:#1d6a86;
  --good:#1a7f52; --warn:#9a6410; --bad:#b23c2e;
  --good-bg:#d9efe4; --warn-bg:#f7e8cd; --bad-bg:#f7dcd7;
}}
@media (prefers-color-scheme: dark) {{
  :root:not([data-theme="light"]) {{
    --ground:#10171d; --panel:#161f27; --ink:#e4ecf2; --ink-soft:#93a4b2;
    --line:#26333d; --line-soft:#1d2831; --accent:#5fb0cc;
    --good:#5fc99a; --warn:#e0ac5c; --bad:#ef8878;
    --good-bg:#1a3a2c; --warn-bg:#3d3020; --bad-bg:#3d2420;
  }}
}}
* {{ box-sizing:border-box; }}
body {{
  margin:0; padding:40px 28px 72px; background:var(--ground); color:var(--ink);
  font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Noto Sans SC","Microsoft YaHei",sans-serif;
  font-size:14px; line-height:1.6; -webkit-font-smoothing:antialiased;
}}
.wrap {{ max-width:1180px; margin:0 auto; display:flex; flex-direction:column; gap:32px; }}
header {{ border-bottom:2px solid var(--accent); padding-bottom:20px; }}
h1 {{ margin:0 0 6px; font-size:27px; letter-spacing:-.4px; text-wrap:balance; }}
.meta {{ color:var(--ink-soft); font-size:13px; }}
.tiles {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(210px,1fr)); gap:14px; }}
.tile {{ background:var(--panel); border:1px solid var(--line); border-radius:8px; padding:16px 18px; }}
.tile-label {{ font-size:11px; letter-spacing:.09em; color:var(--ink-soft); text-transform:uppercase; }}
.tile-value {{ font-size:31px; font-weight:600; line-height:1.25; font-variant-numeric:tabular-nums; }}
.tile-note {{ font-size:12px; color:var(--ink-soft); }}
section h2 {{ font-size:17px; margin:0 0 4px; }}
section h2 .n {{ color:var(--ink-soft); font-weight:400; font-size:14px; margin-left:8px; }}
.lead {{ color:var(--ink-soft); font-size:13px; margin:0 0 14px; max-width:70ch; }}
.scroll {{ overflow-x:auto; background:var(--panel); border:1px solid var(--line); border-radius:8px; }}
table {{ border-collapse:collapse; width:100%; min-width:760px; }}
th, td {{ padding:9px 14px; text-align:left; border-bottom:1px solid var(--line-soft); }}
thead th {{
  position:sticky; top:0; background:var(--panel); font-size:11px; letter-spacing:.07em;
  color:var(--ink-soft); text-transform:uppercase; border-bottom:1px solid var(--line); white-space:nowrap;
}}
tbody tr:last-child td {{ border-bottom:none; }}
.num, td.num {{ text-align:right; font-variant-numeric:tabular-nums; white-space:nowrap; }}
.plot {{ font-weight:600; }}
.barcell {{ min-width:150px; display:flex; align-items:center; gap:9px; }}
.bar {{ flex:1; height:7px; background:var(--line-soft); border-radius:4px; overflow:hidden; min-width:60px; }}
.bar-fill {{ height:100%; border-radius:4px; }}
.bar-fill.good {{ background:var(--good); }} .bar-fill.warn {{ background:var(--warn); }}
.bar-fill.bad {{ background:var(--bad); }}
.pct {{ font-variant-numeric:tabular-nums; font-size:12.5px; font-weight:600; padding:1px 7px; border-radius:4px; }}
.pct.good {{ color:var(--good); background:var(--good-bg); }}
.pct.warn {{ color:var(--warn); background:var(--warn-bg); }}
.pct.bad {{ color:var(--bad); background:var(--bad-bg); }}
.chip {{ font-size:11.5px; padding:2px 8px; border-radius:4px; background:var(--warn-bg); color:var(--warn); font-weight:600; }}
tr.group td {{ background:var(--line-soft); font-weight:600; border-bottom:1px solid var(--line); }}
tr.group .count {{ float:right; font-weight:400; color:var(--ink-soft); font-size:12.5px; }}
.indent {{ width:26px; }}
.muted {{ color:var(--ink-soft); }}
.notes {{ background:var(--panel); border:1px solid var(--line); border-left:3px solid var(--accent); border-radius:8px; padding:18px 22px; }}
.notes h3 {{ margin:0 0 10px; font-size:14px; }}
.notes ul {{ margin:0; padding-left:20px; }}
.notes li {{ margin-bottom:7px; }}
.notes li:last-child {{ margin-bottom:0; }}
footer {{ color:var(--ink-soft); font-size:12.3px; border-top:1px solid var(--line); padding-top:16px; }}
footer dl {{ display:grid; grid-template-columns:max-content 1fr; gap:5px 16px; margin:0; }}
footer dt {{ font-weight:600; color:var(--ink); }} footer dd {{ margin:0; }}
</style>
</head>
<body>
<div class="wrap">

<header>
  <h1>摄像头信息收集进展</h1>
  <div class="meta">快照时间 {e(snapshot)}</div>
</header>

<div class="tiles">{tile_html}</div>

<section>
  <h2>已收到反馈的地块<span class="n">{len(stats)} 个地块 · {valid} 个点位</span></h2>
  <p class="lead">完备率 = 该地块中 摄像头IP、摄像头名称、摄像头密码、场景四项全部填写的点位占比（逐点位判定）。
  后四列为各项单独的填写率，可直接看出缺的是哪一项。</p>
  <div class="scroll"><table>
    <thead><tr><th>项目</th><th>地块</th><th class="num">已收到点位数</th>
    <th>综合完备率</th><th class="num">摄像头IP</th><th class="num">摄像头名称</th>
    <th class="num">摄像头密码</th><th class="num">场景</th></tr></thead>
    <tbody>{''.join(rows)}</tbody>
  </table></div>
</section>

<section>
  <h2>已反馈 · 不适用<span class="n">{len(na_rows)} 个地块</span></h2>
  <p class="lead">现场已回复，但该地块是模拟信号摄像头或暂不涉及智能摄像头安装，没有可接入 AI 巡检的数字点位。
  这些地块算已反馈，不计入「尚未上报」，其说明行也不计入点位统计。</p>
  <div class="scroll"><table>
    <thead><tr><th>项目</th><th>地块</th><th>现场说明</th></tr></thead>
    <tbody>{''.join(na_rows)}</tbody>
  </table></div>
</section>

<section>
  <h2>尚未上报的地块<span class="n">{missing_count} / {data['roster_total']} 个标准地块</span></h2>
  <p class="lead">花名册里有、但摄像头明细表中一条记录都没有的地块，按项目归组，附对应责任人。</p>
  <div class="scroll"><table>
    <thead><tr><th colspan="2">项目 / 地块</th><th>项目总</th><th>地块主任</th></tr></thead>
    <tbody>{''.join(miss_rows)}</tbody>
  </table></div>
</section>

<div class="notes">
  <h3>需要现场跟进的问题</h3>
  <ul>
    <li><b>摄像头IP和密码缺失较多，地块可以拉通对应智能化负责人确认。</b></li>
  </ul>
</div>

<footer>
  <dl>
    <dt>统计口径</dt><dd>地块以第二列「地块（确认摄像头为数字信号的地块）」为准，该列为空时回退到第一列备注。</dd>
    <dt>完备判定</dt><dd>逐点位判定，四项须同时非空；场景以「巡检场景描述」有选即算齐，未选则看「自定义场景描述」。</dd>
    <dt>场景分布</dt><dd>{scene_bits}</dd>
    <dt>剔除数据</dt><dd>{drop_bits}（共 {sum(data['dropped'].values())} 行，不计入任何统计）</dd>
    <dt>人工校正</dt><dd>归属修正：{fixed}；判定无效并剔除：{removed}。
      「俊螺物业」项目已在项目级完成上报，其名下 {data['excluded_project_level']} 个标准地块不计入「尚未上报」。</dd>
    <dt>统计范围</dt><dd>已排除 {e("、".join(sorted(EXCLUDED_PROJECTS)))}，
      以及无责任人、不作填报要求的 {e("、".join(sorted(EXCLUDED_PLOTS)))}，
      共 {data['excluded_plots']} 个地块，不计入任何统计。</dd>
    <dt>不适用判定</dt><dd>行内出现「模拟 / 暂不涉及 / 不具备AI / 无法实现AI」即视为该地块已反馈但无数字点位，不计入完备率；
      另有 {len(MANUAL_NA_PLOTS)} 个地块（{e("、".join(sorted(MANUAL_NA_PLOTS)))}）由现场确认为商业写字楼或模拟信号，人工归入不适用。</dd>
    <dt>试点地块</dt><dd>{e("、".join(sorted(PILOT_PLOTS)))} 共 {data['pilot_excluded']} 个地块正在接入，已从「尚未上报」中移除。</dd>
    <dt>数据时效</dt><dd>源表正在被现场持续填写，本页为 {e(snapshot)} 的快照，重跑 reports/generate_report.py 可刷新。</dd>
  </dl>
</footer>

</div>
</body>
</html>
"""


def main() -> None:
    try:
        data = analyse()
    except ReportError as exc:
        print(f"生成失败：{exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    OUT.write_text(render(data), encoding="utf-8")

    valid = sum(s["total"] for s in data["stats"].values())
    complete = sum(s["complete"] for s in data["stats"].values())
    missing = sum(len(v) for v in data["missing"].values())
    print(f"已生成 {OUT}")
    print(f"  全表 {data['cam_total']} 行 - 剔除 {sum(data['dropped'].values())} 行 = 有效 {valid}")
    print(f"  覆盖地块 {len(data['stats'])} / 花名册 {data['roster_total']}，"
          f"已反馈不适用 {len(data['na_plots'])}，未上报 {missing}")
    print(f"  整体完备率 {100*complete/valid:.1f}%")
    # 交叉校验，数字对不上就不要拿去汇报
    assert data["cam_total"] - sum(data["dropped"].values()) == valid, "剔除数与有效数对不上"
    covered_standard = len(set(data["stats"]) & set(data["projects"]))
    na_standard = len((set(data["na_plots"]) & set(data["projects"]))
                      - set(data["stats"]))
    assert (missing + covered_standard + data["excluded_project_level"]
            + data["pilot_excluded"] + na_standard) == data["roster_total"], \
        "表二 + 表一命中花名册 + 项目级已上报 + 试点 + 不适用 != 花名册总数"
    print("  ✓ 交叉校验通过")


if __name__ == "__main__":
    main()
