"""Read live patrol metrics. No extra requests to the model or cameras."""
from collections import Counter
from contextlib import closing
from datetime import datetime
import argparse
import gzip
import os
import json
from pathlib import Path
import re
import sqlite3
import statistics
import subprocess
import time

ROOT = Path("/var/lib/junfa-a15")


def snapshot(all_routes=False):
    with gzip.open(ROOT / "fleet/execution.jsonl.gz") as fh:
        started, stamp, _ = json.loads(next(fh))
        sites = {a["owner"]: a for a in map(json.loads, fh) if a["valid"] and (all_routes or a.get("local_vllm"))}
    if time.time() - stamp > 125 or not sites:
        raise SystemExit("未发现新鲜的巡检 调度快照，请检查版本和服务，等刷新后重试")
    points = {p["id"]: p for a in sites.values() for p in a["points"]}
    print("快照", datetime.fromtimestamp(stamp), "有效地块", len(sites), "调度点位", len(points),
          "延迟>30/600/1200秒", [sum(p["delay"] > n for p in points.values()) for n in (30, 600, 1200)],
          "最长延迟秒", max((p["delay"] for p in points.values()), default=0))
    print("周期秒", dict(Counter(p["interval"] for p in points.values())),
          "无效时段", sum(p.get("invalid_hours", 0) for p in points.values()))
    return started, sites


def gpu():
    out = subprocess.check_output(["nvidia-smi", "-i", "0",
        "--query-gpu=utilization.gpu,memory.used,power.draw,temperature.gpu",
        "--format=csv,noheader,nounits"], text=True, timeout=4)
    return tuple(map(float, out.strip().split(",")))


def business(before, after, start, end):
    all_rows = Counter()
    causes = Counter()
    seen = set()
    covered = clear = 0
    with closing(sqlite3.connect((ROOT / "rounds.db").as_uri() + "?mode=ro", uri=True)) as db:
        for owner, site in {**before, **after}.items():
            ids = {p["id"] for group in (before, after)
                   for p in group.get(owner, {}).get("points", [])}
            counts = Counter()
            for key in ids - seen:
                rows = list(db.execute("SELECT outcome,reason FROM rounds WHERE point=? AND at>=? AND at<?",
                                       (key, start*1000, end*1000)))
                covered += bool(rows)
                clear += any(o in ("正常", "违规") for o, _ in rows)
                counts.update(o for o, _ in rows)
                causes.update(str(r)[:40] for o, r in rows if o == "分析失败")
            seen.update(ids)
            all_rows.update(counts)
            print(site["sub"], len(ids), dict(counts))
    ok = all_rows["正常"] + all_rows["违规"]
    attempts = ok + all_rows["分析失败"]
    print("巡检结果", dict(all_rows), "分析失败原因", dict(causes))
    print("有记录点位", covered, "有明确结论点位", clear, "观察点位", len(seen))
    print("有效吞吐 %.2f 张/分钟" % (ok*60/(end-start)))
    if attempts:
        print("旧基准口径成功率 %.2f%%" % (100*ok/attempts))
        print("含无法判断的明确结论率 %.2f%%" %
              (100*ok/(attempts+all_rows["无法判断"]+all_rows["无相关图像"])))


def engine(logs, seconds):
    codes = Counter(re.findall(r'POST /v1/chat/completions HTTP/[\d.]+"\s+(\d{3})', logs))
    print("vLLM HTTP", dict(codes) or "无匹配记录")
    if codes:
        print("接口成功 %.2f 次/分钟" % (codes["200"]*60/seconds))
    for field in ("Running", "Waiting"):
        values = list(map(int, re.findall(field+r":\s*(\d+)", logs)))
        if values:
            print(field, "均值 %.2f 峰值 %d 分布" % (statistics.mean(values), max(values)), dict(Counter(values)))
    print("OOM相关日志", len(re.findall("out of memory|OutOfMemoryError", logs, re.I)))


def compare_report(start, end):
    """Compare two equal fleet-wide windows, even across midnight."""
    root = Path(os.getenv("JUNFA_FLEET_ROOT", ROOT / "fleet"))
    duration = end - start
    if duration <= 0 or end > time.time():
        raise SystemExit("请选择已经结束的有效时间段")
    buckets = [Counter(), Counter()]
    path = root.parent / "rounds.db"
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=5)) as db:
        first, last = db.execute("SELECT (SELECT MIN(rowid) FROM rounds), MAX(rowid) FROM rounds").fetchone()
        if first is None:
            raise SystemExit("暂无巡检记录")
        # Keep read transactions short to avoid blocking patrol writers.
        lo = first - 1
        while lo < last:
            hi = min(lo+10000, last)
            for window, outcome, count in db.execute(
                    "SELECT at>=?,outcome,COUNT(*) FROM rounds WHERE rowid>? AND rowid<=? "
                    "AND at>=? AND at<? GROUP BY 1,2",
                    (start*1000, lo, hi, (start-duration)*1000, end*1000)):
                buckets[window][outcome] += count
            lo = hi
    for begin, counts in zip((start-duration, start), buckets):
        skipped = counts["画面未变"]
        ok = counts["正常"] + counts["违规"]
        attempted = sum(counts.values()) - skipped - counts["截图失败"]
        print("全盘", datetime.fromtimestamp(begin), "至", datetime.fromtimestamp(begin+duration))
        print("巡检轮次", dict(counts))
        print("画面未变跳过", skipped, "跳过率", "%.2f%%" % (100*skipped/(attempted+skipped)) if attempted+skipped else "—")
        print("明确结论率", "%.2f%%" % (100*ok/attempted) if attempted else "—",
              "有效分析 %.2f 张/分钟" % (60*ok/duration))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--all", action="store_true", help="按推理服务分别统计全部巡检")
    parser.add_argument("--compare", nargs=2, type=datetime.fromisoformat, metavar=("START", "END"),
                        help="汇总指定时间段和此前等长时间段，使用服务器本地时间")
    args = parser.parse_args()
    if args.compare:
        return compare_report(*(int(t.timestamp()) for t in args.compare))
    proc, before = snapshot(args.all)
    start = int(time.time())
    t = time.monotonic()
    samples = []
    print("开始", datetime.fromtimestamp(start), "持续10分钟，不增加巡检流量")
    for i in range(600):
        time.sleep(max(0, t+i-time.monotonic()))
        if time.monotonic() >= t+i+1:
            continue
        try:
            samples.append(gpu())
        except (OSError, ValueError, subprocess.SubprocessError):
            if not i:
                print("GPU采样失败，请检查 nvidia-smi")
        if (i+1)%60 == 0 and samples:
            print(i+1, "秒 累计 GPU 均值 %.2f%%" % statistics.mean(x[0] for x in samples))
    time.sleep(max(0, t+600-time.monotonic()))
    end = start+600
    print("结束", datetime.fromtimestamp(end))
    if samples:
        util, mem, power, temp = zip(*samples)
        print("GPU 样本 %d 平均 %.2f%% 峰值 %.0f%% 显存峰值 %.0f MiB 平均功耗 %.1f W 最高 %.0f℃" %
              (len(samples), statistics.mean(util), max(util), max(mem), statistics.mean(power), max(temp)))
    proc2, after = snapshot(args.all)
    if proc != proc2 or before.keys() != after.keys():
        print("注意：期间进程或地块集合变化，结果仅供参考")
    stable = {k for k in before.keys() & after.keys()
              if before[k].get("route") == after[k].get("route")}
    if len(stable) != len(before.keys() | after.keys()):
        print("排除新增、移除或切换推理服务的地块", len(before.keys() | after.keys())-len(stable))
    for route in ("vllm", "ollama", "cloud"):
        ids = sorted(k for k in stable if after[k].get("route") == route)
        if not ids:
            continue
        print("==========", route, "地块数", len(ids), "==========")
        for label, items in (("起始", before), ("结束", after)):
            points = {p["id"]: p for k in ids for p in items[k]["points"]}
            print(label, "调度点位", len(points), "延迟>30/600/1200秒",
                  [sum(p["delay"] > n for p in points.values()) for n in (30, 600, 1200)])
        if route == "vllm" and proc == proc2:
            # The shared pipeline appears on every local site. Read it only once.
            a, b = (items[ids[0]]["model_stats"] for items in (before, after))
            print("vLLM 快照间增量", {key: b[key]-a[key] for key in (
                "sent", "reviews", "timeouts", "review_timeouts", "queue_expired",
                "review_expired", "rate_limits")})
            print("vLLM 结束快照", b)
        business({k: before[k] for k in ids}, {k: after[k] for k in ids}, start, end)
    result = subprocess.run(["docker", "logs", "--since", str(start), "--until", str(end), "patrol9b-prod"],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    result.check_returncode()
    engine(result.stdout, end-start)
    journal = subprocess.check_output(["journalctl", "-u", "ai-inspection-fleet",
        "--since", "@"+str(start), "--until", "@"+str(end), "--no-pager", "-o", "cat"], text=True)
    for line in journal.splitlines():
        if "vLLM 巡检调度" in line:
            print(line)


if __name__ == "__main__":
    main()
