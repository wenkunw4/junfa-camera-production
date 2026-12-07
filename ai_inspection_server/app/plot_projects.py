"""Resolve the canonical project for a standard plot."""
from . import cells, db


def mapping(conn):
    return {row["plot"]: row["project"] for row in db.query(
        conn, "SELECT plot,project FROM ai_inspection_plot_project"
    )}


def roster_seed(conn, vault):
    """Use the existing imported Feishu roster without overwriting maintained mappings."""
    registered = {row["plot"] for row in db.query(conn, "SELECT DISTINCT plot FROM ai_inspection_site")}
    candidates = {}
    for row in db.query(conn, "SELECT plot,fields_enc FROM ai_inspection_config_row "
                              "WHERE table_key='roster' AND is_deleted=0"):
        if row["plot"] not in registered:
            continue
        project = cells.field(vault.open(row["fields_enc"]), "项目").strip()
        if project:
            candidates.setdefault(row["plot"], set()).add(project)
    existing = mapping(conn)
    inserted = 0
    for plot, projects in sorted(candidates.items()):
        if plot not in existing and len(projects) == 1:
            project = next(iter(projects))
            if len(project) <= 128:
                inserted += db.insert(conn, "ai_inspection_plot_project", dict(plot=plot, project=project), ignore=True)
    mapped = mapping(conn)
    return {"added": inserted, "conflicts": sorted(plot for plot, names in candidates.items() if len(names) > 1),
            "unmapped": sorted(registered - mapped.keys())}


if __name__ == "__main__":
    import json

    from .config import load
    from .crypto import Vault

    cfg = load()
    with db.session(cfg.db) as connection:
        report = roster_seed(connection, Vault(cfg.api.data_key))
    print(json.dumps(report, ensure_ascii=False, indent=2))
