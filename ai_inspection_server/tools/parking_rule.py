"""更新现有环境卫生标准，保留管理员维护的其他判断和输出格式。"""
import argparse
import json

from app import clock, config, config_source, db, inspection_tags, parking_fixtures, rule_prompts, sync
from app.crypto import Vault


def update(conn, vault, *, rollback=False):
    rows = db.query(conn, "SELECT id,tag,fields_json FROM ai_inspection_rule WHERE rule_code=%s "
                          "AND is_deleted=0 AND fs_status<>'无效' FOR UPDATE", (inspection_tags.ENVIRONMENT_CODE,))
    if len(rows) != 1 or rows[0]["tag"] != "环境卫生":
        raise RuntimeError("未找到唯一有效的环境卫生规则")
    row = rows[0]
    fields = json.loads(row["fields_json"])
    text = fields.get(rule_prompts.FIELD_CRITERIA)
    if not isinstance(text, str) or not text.strip() or not fields.get(rule_prompts.FIELD_CLIENT_SHELL):
        raise RuntimeError("请先核对环境卫生判定标准及输出格式")
    prefix = parking_fixtures.CRITERIA + "\n"
    if text.startswith(prefix) == (not rollback):
        return False
    if not rollback and "【车位设施排除】" in text:
        raise RuntimeError("规则已被修改，请核对现有车位设施条款")
    fields[rule_prompts.FIELD_CRITERIA] = text.removeprefix(prefix) if rollback else prefix + text
    fields = rule_prompts.sync_rule_fields(fields)
    db.update(conn, "ai_inspection_rule", {
        "fields_json": json.dumps(fields, ensure_ascii=False),
        "content_hash": vault.digest(sync._stable("rules", fields)), "synced_at": clock.now(),
    }, "id=%s", (row["id"],))
    sync.bump_site(conn, *sync.ALL_SITES)
    return True


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("apply", "rollback"))
    args = parser.parse_args()
    if not config_source.database_owned("rules"):
        raise RuntimeError("规则未由中台维护")
    cfg = config.load()
    with db.session(cfg.db) as conn:
        changed = update(conn, Vault(cfg.api.data_key), rollback=args.action == "rollback")
    print("环境卫生", args.action, "已更新" if changed else "无变化")
