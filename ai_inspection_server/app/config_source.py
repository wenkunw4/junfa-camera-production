"""Choose the authority for terminal configuration during cutover."""
import os

LOCAL_POINT_PREFIX = "cam_"


def database_owned(table: str) -> bool:
    mode = os.environ.get("AI_INSPECTION_CONFIG_SOURCE", "feishu")
    if mode not in ("feishu", "database_points", "database"):
        raise RuntimeError("Invalid AI_INSPECTION_CONFIG_SOURCE")
    return mode == "database" or (mode == "database_points" and table == "points")
