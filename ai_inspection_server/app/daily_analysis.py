"""Read only completed rounds, sharing minute buckets between dashboard filters."""
import datetime as dt
import logging
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from threading import Lock

from . import clock

_lock = Lock()
_cache = {}
_by_scene = {}
_epoch = None


def summary(rows, now, groups=None):
    global _epoch
    ids = set(row["id"] for row in rows)
    day = now.date()
    start = clock.to_ms(dt.datetime.combine(day, dt.time()))
    path = Path(os.getenv("JUNFA_A15_HISTORY", "/var/lib/junfa-a15/rounds.db"))
    try:
        if not path.is_file():
            return None
        epoch = (path, now.replace(second=0, microsecond=0))
        with _lock:
            if _epoch != epoch:
                _cache.clear()
                _by_scene.clear()
                _epoch = epoch
            missing = sorted(ids - _cache.keys())
            if missing:
                with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=.25)) as conn:
                    with_scenes = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='scene_day'").fetchone()
                    # Use rounds_by_point(point, at); avoid scanning historical days.
                    for i in range(0, len(missing), 400):
                        batch = missing[i:i+400]
                        marks = ",".join("?" for _ in batch)
                        result = conn.execute(
                            "SELECT point, SUM(outcome IN ('正常','违规')), SUM(outcome NOT IN ('画面未变','无相关图像')), "
                            "SUM(outcome='画面未变'),SUM(outcome='无相关图像') FROM rounds "
                            f"WHERE point IN ({marks}) AND at>=? AND at<? "
                            "AND outcome IN ('正常','违规','无法判断','分析失败','画面未变','无相关图像') GROUP BY point",
                            (*batch, start, start+86400000))
                        found = {point:counts for point, *counts in result}
                        if with_scenes:
                            counters = conn.execute(
                                "SELECT point,code,normal,violation,uncertain,failed FROM scene_day "
                                f"WHERE point IN ({marks}) AND day=?", (*batch, (start+28800000)//86400000))
                            for point, code, *counts in counters:
                                _by_scene.setdefault(point, {})[code] = counts
                        _cache.update((point, found.get(point, (0, 0, 0, 0))) for point in batch)
            result = dict(day=day.isoformat(), success=0, total=0)
            for row in rows:
                point = row["id"]
                if point not in ids:
                    continue
                ids.remove(point)
                for code, values in _by_scene.get(point, {}).items():
                    stats = result.setdefault("by_rule", {}).setdefault(code, dict(normal=0, violation=0, uncertain=0, failed=0))
                    for key, count in zip(("normal","violation","uncertain","failed"), values):
                        stats[key] += count
                ok, total, skipped, no_image = _cache[point]
                # Preserve the historical success-rate denominator; every AI reply counts for skip rate.
                if no_image:
                    result["no_image"] = result.get("no_image", 0) + no_image
                if skipped:
                    result["unchanged"] = result.get("unchanged", 0) + skipped
                result["success"] += ok
                result["total"] += total
                if groups is not None:
                    stats = groups[row["plot"]].setdefault("daily_analysis", dict(success=0, total=0))
                    stats["success"] += ok
                    stats["total"] += total
                    if no_image:
                        stats["no_image"] = stats.get("no_image", 0) + no_image
                    if skipped:
                        stats["unchanged"] = stats.get("unchanged", 0) + skipped
            return result
    except (OSError, sqlite3.Error):
        logging.getLogger(__name__).warning("今日分析轮次暂不可用", exc_info=True)
        return None
