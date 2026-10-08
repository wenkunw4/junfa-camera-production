"""比对测试统计：复核结论（labels.jsonl）+ 模型结果（results.jsonl）→ 各项指标

用法：
    python report.py --data <测试数据目录> [--final adjudication.jsonl] [--html]

标准答案：A/B 组来自复核；C 组构造决定「上次问题=不在」；D 组构造决定「在 + 没有」。
复核里标「不确定」的那一问不计入对应指标。分歧复查后的最终结论放在 --final，
按对覆盖复核结论。
"""
from __future__ import annotations

import argparse
import collections
import json
import math
import statistics

from common import data_dir, load_json

VARIANTS = ("V1", "V2", "V3", "V4")
Q1_ONLY = {"V4"}          # 裁局部只问「上次的问题还在吗」


def wilson(k: int, n: int) -> tuple[float, float]:
    if not n:
        return (0.0, 0.0)
    z, p = 1.96, k / n
    c = (p + z * z / (2 * n)) / (1 + z * z / n)
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return (max(0.0, c - h), min(1.0, c + h))


def fmt(k: int, n: int) -> str:
    if not n:
        return "—（0）"
    lo, hi = wilson(k, n)
    return f"{100 * k / n:.1f}%（{k}/{n}，区间 {100 * lo:.0f}–{100 * hi:.0f}%）"


def load(d, final_path=None, results="results.jsonl"):
    pairs = {p["id"]: p for p in load_json(d / "pairs.json") if not p.get("excluded")}
    truth: dict[str, dict] = {}
    for line in (d / "labels.jsonl").read_text(encoding="utf-8").splitlines():
        r = json.loads(line)
        truth[r["pair"]] = {"q1": r["q1"], "q2": r["q2"], "note": r["note"]}
    if final_path and final_path.exists():
        for line in final_path.read_text(encoding="utf-8").splitlines():
            r = json.loads(line)
            truth[r["pair"]].update({k: r[k] for k in ("q1", "q2") if k in r}, final=r.get("verdict", ""))
    for pid, p in pairs.items():
        if p["group"] == "C":
            truth[pid] = {"q1": "不在", "q2": None, "note": "构造：不同摄像头"}
        elif p["group"] == "D":
            truth[pid] = {"q1": "在", "q2": "没有", "note": "构造：同一张图"}
    latest: dict[tuple, dict] = {}
    for line in (d / results).read_text(encoding="utf-8").splitlines():
        r = json.loads(line)
        if r["pair"] in pairs:
            latest[(r["pair"], r["variant"], r["rep"])] = r
    return pairs, truth, latest


def answer(latest, pid, v, rep=1):
    r = latest.get((pid, v, rep))
    return (r or {}).get("parsed")


def metrics(pairs, truth, latest, v):
    g = collections.defaultdict(list)
    for pid, p in pairs.items():
        g[p["group"]].append(pid)
    out = {}

    def rate(ids, cond_truth, cond_pred):
        n = k = 0
        for pid in ids:
            a, t = answer(latest, pid, v), truth.get(pid)
            if not a or not t or not cond_truth(t):
                continue
            n += 1
            k += bool(cond_pred(a))
        return k, n

    out["A 组答「有新问题」（真实没有）"] = rate(g["A"], lambda t: t["q2"] == "没有", lambda a: a["q2"] == "有")
    out["A 组答「不在」（真实还在）"] = rate(g["A"], lambda t: t["q1"] == "在", lambda a: a["q1"] == "不在")
    out["B 组真有新问题时答「有」"] = rate(g["B"], lambda t: t["q2"] == "有", lambda a: a["q2"] == "有")
    out["B 组上次问题已消失时答「不在」"] = rate(g["B"], lambda t: t["q1"] == "不在", lambda a: a["q1"] == "不在")
    out["B 组没有新问题时答「有」"] = rate(g["B"], lambda t: t["q2"] == "没有", lambda a: a["q2"] == "有")
    out["C 组答「在」"] = rate(g["C"], lambda t: True, lambda a: a["q1"] == "在")
    out["D 组答「在 + 没有」"] = rate(g["D"], lambda t: True, lambda a: a["q1"] == "在" and a["q2"] in ("没有", "—"))
    if v in Q1_ONLY:
        for k in [k for k in out if "新问题" in k or "答「有」" in k]:
            del out[k]
    all_ids = list(pairs)
    out["答「看不清」（任一问）"] = rate(all_ids, lambda t: True, lambda a: "看不清" in (a["q1"], a["q2"]))
    rows = [latest.get((pid, v, 1)) for pid in all_ids]
    rows = [r for r in rows if r]
    if not rows:
        return {}
    ok = [r for r in rows if r["ok"]]
    out["调用失败"] = (len(rows) - len(ok), len(rows))
    out["JSON 解析失败"] = (sum(1 for r in ok if not r["parsed"]), len(ok))
    lat = sorted(r["latency"] for r in ok if r.get("latency"))
    out["超过 30 秒"] = (sum(1 for x in lat if x > 30), len(lat))
    out["_latency"] = (statistics.median(lat) if lat else 0, lat[int(0.95 * (len(lat) - 1))] if lat else 0)
    if v == "V1":
        n = k = 0
        for pid in all_ids:
            ans = [answer(latest, pid, "V1", r) for r in (1, 2, 3)]
            if all(ans):
                n += 1
                k += len({(a["q1"], a["q2"]) for a in ans}) == 1
        out["3 次答案一致"] = (k, n)
    return out


THRESH = {
    "A 组答「有新问题」（真实没有）": ("≤", 0.05),
    "A 组答「不在」（真实还在）": ("≤", 0.10),
    "B 组真有新问题时答「有」": ("≥", 0.80),
    "C 组答「在」": ("≤", 0.05),
    "D 组答「在 + 没有」": ("≥", 0.95),
    "答「看不清」（任一问）": ("≤", 0.10),
    "3 次答案一致": ("≥", 0.90),
    "JSON 解析失败": ("≤", 0.01),
}


def verdict(name, k, n):
    if name not in THRESH or not n:
        return ""
    op, th = THRESH[name]
    p = k / n
    return "达标" if (p <= th if op == "≤" else p >= th) else "不达标"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data")
    ap.add_argument("--final", default="adjudication.jsonl")
    ap.add_argument("--results", default="results.jsonl")
    ap.add_argument("--disagree", action="store_true", help="列出 V1 第 1 次与复核不一致的配对")
    a = ap.parse_args()
    d = data_dir(a.data)
    pairs, truth, latest = load(d, d / a.final, a.results)
    for v in VARIANTS:
        m = metrics(pairs, truth, latest, v)
        if not m:
            continue
        print(f"\n== {v} ==")
        for name, val in m.items():
            if name.startswith("_"):
                continue
            k, n = val
            op = THRESH.get(name)
            print(f"  {name:28} {fmt(k, n):32} {('门槛 ' + op[0] + str(int(op[1] * 100)) + '%') if op else ''} {verdict(name, k, n)}")
        print(f"  耗时 中位数 {m['_latency'][0]:.1f}s  p95 {m['_latency'][1]:.1f}s")
    if a.disagree:
        print("\n== V1 第 1 次与复核不一致 ==")
        for pid in sorted(pairs):
            t, ans = truth.get(pid), answer(latest, pid, "V1")
            if not t or not ans or pairs[pid]["group"] not in "AB":
                continue
            bad = [q for q in ("q1", "q2") if t[q] and ans[q] != t[q]]
            if bad:
                print(f"{pid}\t复核 {t['q1']}/{t['q2']}\t模型 {ans['q1']}/{ans['q2']}\t{t['note'][:40]}\t模型理由: {ans['reason'][:90]}")


if __name__ == "__main__":
    main()
