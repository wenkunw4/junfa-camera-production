"""统一取当前时间，测试里可以整体替换。库里存的都是北京时间（不带时区）。"""
from __future__ import annotations

import datetime as dt

BEIJING = dt.timezone(dt.timedelta(hours=8))


def now() -> dt.datetime:
    return dt.datetime.now(BEIJING).replace(tzinfo=None, microsecond=0)


def from_ms(ms) -> dt.datetime:
    """现场上报的 epoch 毫秒 → 北京时间"""
    return dt.datetime.fromtimestamp(float(ms) / 1000.0, BEIJING).replace(tzinfo=None, microsecond=0)


def to_ms(t: dt.datetime) -> int:
    return int(t.replace(tzinfo=BEIJING).timestamp() * 1000)
