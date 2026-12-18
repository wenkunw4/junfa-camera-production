"""One bounded, single-writer observation window per scheduled point."""
from collections import Counter, deque
from .capture_status import GUIDE
import gzip
import hashlib
import os
import json
import logging
import time
from datetime import datetime
from math import floor

COUNTS = ("ok", "capture", "analysis", "skipped", "error", "missed")


class Window:
    def __init__(self):
        self.events = deque()
        self.totals = Counter()
        self.latest_capture = None
        self.plan = None
        self.working = None
        self.bounds = None
        self.priority = False
        self.results = {}

    def configure(self, due, interval, hours, working, now):
        if self.plan != (interval, hours):
            self.plan = (interval, hours)
            self.first = due + interval
            if self.first <= now:
                self.first += (1 + floor((now-self.first)/interval))*interval
            self.working = working
            self.bounds = None
            self.results.clear()
            self.priority = False

    def performance(self, now):
        if not self.plan or self.working is False:
            return dict(expected=0, actual=0, punctual=0, invalid_hours=int(self.plan is not None))
        interval = self.plan[0]
        low = max(0, 1+floor((now-3600-self.first)/interval))
        high = floor((now-self.first)/interval)
        for index in tuple(self.results):
            if index < low:
                del self.results[index]
        # A slot is judged only after its next scheduled start. Include undispatched slots.
        expected = max(0, high-low+1)
        if self.working:
            if self.bounds != (low, high):
                self.expected = sum(self.in_hours(i) for i in range(low, high+1))
                self.bounds = (low, high)
            expected = self.expected
        actual = punctual = 0
        for index, ok in self.results.items():
            if index <= high:
                actual += 1
                punctual += ok
        return dict(expected=expected, actual=actual, punctual=punctual, invalid_hours=0)

    def active_at(self, stamp):
        if self.working is None:
            return True
        return self.working and self.working(datetime.fromtimestamp(stamp))

    def in_hours(self, index):
        return self.active_at(self.first+(index-1)*self.plan[0])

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
        if kind == "capture":
            cause = getattr(report, "capture_cause", "原因待确认")
            if cause not in GUIDE:
                cause = "原因待确认"
            self.add(now, cause)
            self.latest_capture = (now, cause)
        else:
            self.add(now, kind)
            if getattr(report, "screenshot_success", 0):
                self.latest_capture = None
        deadline = getattr(report, "deadline", None)
        if self.plan and deadline is not None and deadline >= self.first and kind != "skipped":
            index = round((deadline-self.first)/self.plan[0])
            if self.in_hours(index):
                clear = getattr(report, "clear_at", None)
                self.results[index] = int(clear is not None and clear <= deadline)
                self.priority = clear is None and kind in ("ok", "analysis")

    def read(self, now):
        while self.events and self.events[0][0] <= now - 3600:
            _, kind, count = self.events.popleft()
            self.totals[kind] -= count
            if not self.totals[kind] and kind in GUIDE:
                del self.totals[kind]
        counts = dict(self.totals)
        causes = {k:counts.pop(k) for k in self.totals if k in GUIDE}
        if causes:
            counts["capture"] = sum(causes.values())
            counts["causes"] = causes
            if self.latest_capture and self.latest_capture[0] > now-3600:
                counts["last_failure"], counts["cause"] = self.latest_capture
        return counts


def publish(root, sites, enabled, started, now, fields, previous=None):
    # Keep one atomic snapshot. For unchanged idle data only refresh its observation time.
    path = root / "execution.jsonl.gz"
    tmp = path.with_suffix(".tmp")
    try:
        digest = hashlib.sha256()
        lines = []
        idle = True
        for owner, row in enabled.items():
            site = sites.get(owner)
            points = []
            if site:
                for key, (due, freq, point) in site.schedule.items():
                    f = point.get("fields", {})
                    counts = site.windows[key].read(now)
                    counts.update(site.windows[key].performance(now))
                    if idle and (counts["expected"] or counts.get("ok") or counts.get("capture")
                                 or counts.get("analysis") or counts.get("error") or key in site.busy):
                        idle = False
                    points.append(dict(id=key, name=str(f.get(fields.F_POINTS_NAME) or "")[:100],
                                       code=str(f.get(fields.F_POINTS_AUTO) or "")[:60],
                                       delay=max(0, int(now-due)), busy=int(key in site.busy),
                                       interval=freq, **counts))
            item = dict(owner=owner, plot=row["plot"], sub=row["sub_plot"],
                        valid=bool(site and site.valid_until >= now), points=points)
            if getattr(site, "limit", None):
                item.update(site.limit.snapshot(now))
            line = (json.dumps(item, ensure_ascii=False, separators=(",", ":"))+"\n").encode()
            lines.append(line)
            if idle:
                digest.update(line)
        fingerprint = (started, digest.digest()) if idle else None
        if fingerprint is not None and previous == fingerprint and path.is_file():
            os.utime(path, (now, now))
            return fingerprint
        with gzip.open(tmp, "wb", compresslevel=1) as out:
            out.write((json.dumps([int(started), int(now), idle])+"\n").encode())
            out.writelines(lines)
        if idle:
            os.utime(tmp, (now, now))
        tmp.replace(path)
        return fingerprint
    except Exception:
        logging.getLogger("fleet").exception("巡检执行快照写入失败")


def summarize(points):
    totals = Counter()
    causes = Counter()
    for p in points:
        if p.get("causes"):
            causes.update(p["causes"])
        for key in COUNTS + ("expected", "actual", "punctual", "invalid_hours"):
            totals[key] += p.get(key, 0)
        totals["below"] += p.get("expected", 0) > p.get("punctual", 0)
        totals["busy"] += p["busy"]
        totals["late"] += p["delay"] > 30
        attempts = sum(p.get(k, 0) for k in ("ok", "capture", "analysis", "error"))
        totals["attempted"] += bool(attempts)
        totals["covered"] += bool(p.get("ok"))
    return dict(totals, total=len(points), causes=dict(causes))


def read_snapshot(root, allowed, owner=None):
    with gzip.open(root / "execution.jsonl.gz", "rt", encoding="utf8") as source:
        started, stamp, *flags = json.loads(source.readline())
        if flags and flags[0]:
            # Read freshness from the same inode even if the worker replaces the path.
            stamp = int(os.fstat(source.fileno()).st_mtime)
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
    return dict(sites=rows, guide=GUIDE, since=max(started, stamp-3600), stamp=stamp,
                stale=not 0 <= time.time()-stamp <= 150)
