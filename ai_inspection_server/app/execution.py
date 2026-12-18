"""One bounded, single-writer observation window per scheduled point."""
from collections import Counter, deque
import gzip
import json
import logging
import time

COUNTS = ("ok", "capture", "analysis", "skipped", "error", "missed")


class Window:
    def __init__(self):
        self.events = deque()
        self.totals = Counter()

    def add(self, now, kind, count=1):
        self.events.append((now, kind, count))
        self.totals[kind] += count

    def finish(self, now, report, failed):
        if failed:
            kind = "error"
        elif report.ai_success:
            kind = "ok"
        elif report.ai_total:
            kind = "analysis"
        elif report.screenshot_total and not report.screenshot_success:
            kind = "capture"
        elif report.normal_skipped:
            kind = "skipped"
        else:
            kind = "error"
        self.add(now, kind)

    def read(self, now):
        while self.events and self.events[0][0] <= now - 3600:
            _, kind, count = self.events.popleft()
            self.totals[kind] -= count
        return dict(self.totals)


def publish(root, sites, enabled, started, now, fields):
    # Publish one complete generation. Never block inspection on a failed disk write.
    path = root / "execution.jsonl.gz"
    tmp = path.with_suffix(".tmp")
    try:
        with gzip.open(tmp, "wt", compresslevel=1, encoding="utf8") as out:
            print(json.dumps([int(started), int(now)]), file=out)
            for owner, row in enabled.items():
                site = sites.get(owner)
                points = []
                if site:
                    for key, (due, freq, point) in site.schedule.items():
                        f = point.get("fields", {})
                        counts = site.windows[key].read(now)
                        points.append(dict(id=key, name=str(f.get(fields.F_POINTS_NAME) or "")[:100],
                                           code=str(f.get(fields.F_POINTS_AUTO) or "")[:60],
                                           delay=max(0, int(now-due)), busy=int(key in site.busy),
                                           interval=freq, **counts))
                item = dict(owner=owner, plot=row["plot"], sub=row["sub_plot"],
                            valid=bool(site and site.valid_until >= now), points=points)
                print(json.dumps(item, ensure_ascii=False, separators=(",", ":")), file=out)
        tmp.replace(path)
    except Exception:
        logging.getLogger("fleet").exception("巡检执行快照写入失败")


def summarize(points):
    totals = Counter()
    for p in points:
        for key in COUNTS:
            totals[key] += p.get(key, 0)
        totals["busy"] += p["busy"]
        totals["late"] += p["delay"] > 30
        attempts = sum(p.get(k, 0) for k in ("ok", "capture", "analysis", "error"))
        totals["attempted"] += bool(attempts)
        totals["covered"] += bool(p.get("ok"))
    return dict(totals, total=len(points))


def read_snapshot(root, allowed, owner=None):
    with gzip.open(root / "execution.jsonl.gz", "rt", encoding="utf8") as source:
        started, stamp = json.loads(source.readline())
        rows = []
        for line in source:
            site = json.loads(line)
            if allowed is not None and site["plot"] not in allowed:
                continue
            if owner is not None and str(site["owner"]) != str(owner):
                continue
            points = site.pop("points")
            rows.append(dict(site, **summarize(points)))
            if owner is not None:
                rows[-1]["points"] = points
                break
    return dict(sites=rows, since=max(started, stamp-3600), stamp=stamp,
                stale=not 0 <= time.time()-stamp <= 150)
