"""Choose the authority for terminal configuration during cutover."""
import os

LOCAL_POINT_PREFIX = "cam_"


def event_mirror_enabled(site: dict | None = None) -> bool:
    if site and site.get("hub_records_only"):
        return False
    return os.environ.get("AI_INSPECTION_CONFIG_SOURCE") != "feishu_points_only"


def database_owned(table: str) -> bool:
    mode = os.environ.get("AI_INSPECTION_CONFIG_SOURCE", "feishu")
    if mode == "feishu_points_only":
        return table != "points"
    if mode not in ("feishu", "database_points", "database"):
        raise RuntimeError("Invalid AI_INSPECTION_CONFIG_SOURCE")
    if mode == "database" or (mode == "database_points" and table == "points"):
        return True
    if table == "models":
        source = os.environ.get("AI_INSPECTION_MODEL_SOURCE", "feishu")
        if source not in ("feishu", "database"):
            raise RuntimeError("Invalid AI_INSPECTION_MODEL_SOURCE")
        return source == "database"
    if table == "roster" and os.environ.get("AI_INSPECTION_ROSTER_SOURCE") == "database":
        return True
    if table == "releases":
        releases = os.environ.get("AI_INSPECTION_RELEASE_SOURCE", "database")
        if releases not in ("feishu", "database"):
            raise RuntimeError("Invalid AI_INSPECTION_RELEASE_SOURCE")
        return releases == "database"
    if table == "rules":
        rules = os.environ.get("AI_INSPECTION_RULE_SOURCE", "feishu")
        if rules not in ("feishu", "database"):
            raise RuntimeError("Invalid AI_INSPECTION_RULE_SOURCE")
        return rules == "database"
    return False
