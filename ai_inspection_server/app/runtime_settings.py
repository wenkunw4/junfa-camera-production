"""Validated, non-secret runtime settings shared by the hub and management dashboard."""
import json
import logging

from . import runtime

log = logging.getLogger(__name__)

# group -> field -> (config section, label, minimum, maximum)
SETTINGS = {
    "alerts": {
        "heartbeat_offline_min": ("api", "终端离线阈值（分钟）", 5, 1440),
        "stall_min": ("api", "巡检停滞阈值（分钟）", 10, 1440),
        "stall_first_round_min": ("api", "首次巡检宽限（分钟）", 10, 2880),
    },
    "sync": {
        "interval_sec": ("sync", "飞书同步检查间隔（秒）", 30, 3600),
        "full_refresh_sec": ("sync", "飞书全量复查间隔（秒）", 120, 86400),
    },
    "orders": {
        "daily_limit": ("tianwen", "每日派单上限", 1, 10000),
        "max_attempts": ("tianwen", "派单最大尝试次数", 1, 20),
        "first_image_wait_sec": ("tianwen", "首图等待告警阈值（秒）", 30, 3600),
    },
}


def key(group):
    return f"runtime-config:{group}"


def validate(group, values):
    schema = SETTINGS[group]
    if not isinstance(values, dict) or not values.keys() <= schema.keys():
        raise ValueError("含有未开放维护的配置项")
    for name, value in values.items():
        _, label, lower, upper = schema[name]
        if type(value) is not int or not lower <= value <= upper:
            raise ValueError(f"{label}须在 {lower} 至 {upper} 之间")
    for lower, upper in (("stall_min", "stall_first_round_min"), ("interval_sec", "full_refresh_sec")):
        if lower in values and upper in values and values[lower] > values[upper]:
            raise ValueError(f"{schema[upper][1]}须大于或等于{schema[lower][1]}")


def read(conn, group):
    raw = runtime.kv_get(conn, key(group))
    values = json.loads(raw) if raw is not None else {}
    validate(group, values)
    return values


def baseline(cfg, group):
    return {name: getattr(getattr(cfg, section), name)
            for name, (section, _, _, _) in SETTINGS[group].items()}


def refresh(conn, cfg, group, defaults):
    """Poll between task rounds; clearing an override restores the process startup value."""
    try:
        values = read(conn, group)
    except ValueError:
        log.error("中台运行参数 %s 数据格式无效，沿用原配置", group)
        return
    for name, (section, _, _, _) in SETTINGS[group].items():
        setattr(getattr(cfg, section), name, values.get(name, defaults[name]))


def offline_minutes(conn, default):
    try:
        return read(conn, "alerts").get("heartbeat_offline_min", default)
    except ValueError:
        return default
