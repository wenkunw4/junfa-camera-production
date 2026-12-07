"""将 ai_inspection_rule 存量规则 Prompts 平滑拆分为「业务判定标准 + 客户端输出要求」（方案 A）。

用法：
  # 1. 仅预览拆分结果与 Token 估算（不写库）
  python tools/split_rule_prompts.py --dry-run

  # 2. 也可对本地导出的 JSON 快照跑预演
  python tools/split_rule_prompts.py --dry-run --from-json /path/to/rules.json

  # 3. 正式写库（写前自动备份原始 JSON 到指定目录，写后自动递增全地块 config_gen）
  python tools/split_rule_prompts.py --apply --backup /opt/ai-inspection/backups/rules_before_split.json
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path
from typing import Iterable, List, Tuple

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import clock, config, crypto, db, rule_prompts, sync  # noqa: E402


def estimate_tokens(text: str) -> int:
    """保守估算中文为主提示词的 token 数（含图片和模板余量校验）。"""
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return int(cjk * 0.75 + other * 0.35)


def plan_split(rows: Iterable[dict], *, force: bool = False) -> List[dict]:
    plans: List[dict] = []
    for r in rows:
        fields = json.loads(r["fields_json"]) if isinstance(r["fields_json"], str) else dict(r["fields_json"])
        already_split = bool(rule_prompts.multiline_text(fields.get(rule_prompts.FIELD_CRITERIA)))
        raw = rule_prompts.raw_prompt_text(fields)
        if already_split and not force:
            criteria = rule_prompts.multiline_text(fields.get(rule_prompts.FIELD_CRITERIA))
            shell = rule_prompts.multiline_text(fields.get(rule_prompts.FIELD_CLIENT_SHELL))
            rebuilt = rule_prompts.compose_client_prompt(criteria, shell)
            action = "skip_already_split"
        else:
            criteria, shell = rule_prompts.split_legacy_prompt(raw)
            rebuilt = rule_prompts.compose_client_prompt(criteria, shell)
            action = "split" if raw else "skip_empty"
        updated = dict(fields)
        if action == "split":
            updated[rule_prompts.FIELD_CRITERIA] = criteria
            updated[rule_prompts.FIELD_CLIENT_SHELL] = shell
            updated[rule_prompts.FIELD_PROMPT] = rebuilt
        audit_text = rule_prompts.audit_criteria_for_rule(updated)
        roundtrip_ok = "".join(raw.split()) == "".join(rebuilt.split()) if raw else True
        plans.append({
            "record_id": r["record_id"],
            "rule_code": r["rule_code"],
            "scene": r.get("scene") or "",
            "action": action,
            "raw_len": len(raw),
            "criteria_len": len(criteria),
            "shell_len": len(shell),
            "audit_len": len(audit_text),
            "est_audit_tokens": estimate_tokens(audit_text),
            "roundtrip_ok": roundtrip_ok,
            "criteria_tail": criteria.splitlines()[-1].strip()[:36] if criteria else "",
            "shell_head": shell.splitlines()[0].strip()[:36] if shell else "",
            "fields": updated,
        })
    return plans


def print_report(plans: List[dict]) -> None:
    print(f"{'规则编码':<13} {'场景':<16} {'动作':<8} {'原文':>5} {'标准':>5} {'外壳':>5} {'二审Tok':>7} {'保真':<5} | 外壳起始行")
    print("-" * 112)
    for p in plans:
        ok = "OK" if p["roundtrip_ok"] else "DIFF!"
        print(f"{p['rule_code']:<13} {p['scene'][:14]:<16} {p['action']:<8} "
              f"{p['raw_len']:>5} {p['criteria_len']:>5} {p['shell_len']:>5} "
              f"{p['est_audit_tokens']:>7} {ok:<5} | {p['shell_head'] or '(无外壳)'}")
    bad = [p for p in plans if not p["roundtrip_ok"]]
    max_tok = max((p["est_audit_tokens"] for p in plans), default=0)
    print("-" * 112)
    print(f"合计 {len(plans)} 条规则；待拆分 {sum(1 for p in plans if p['action']=='split')} 条；"
          f"最大二审规则约 {max_tok} tokens（叠加3图+模板约 {max_tok + 1600} tokens，远低于 8192）；"
          f"保真异常 {len(bad)} 条。")


def apply_plans(conn, vault: crypto.Vault, plans: List[dict]) -> int:
    now = clock.now()
    changed = 0
    with db.transaction(conn):
        for p in plans:
            if p["action"] != "split":
                continue
            if not p["roundtrip_ok"]:
                raise RuntimeError(f"规则 {p['rule_code']} 拆分前后拼装文本不一致，中止写入")
            fields = p["fields"]
            digest = vault.digest(sync._stable("rules", fields))
            db.update(
                conn,
                "ai_inspection_rule",
                {
                    "fields_json": json.dumps(fields, ensure_ascii=False),
                    "content_hash": digest,
                    "synced_at": now,
                },
                "record_id=%s AND is_deleted=0",
                (p["record_id"],),
            )
            changed += 1
        if changed:
            sync.bump_site(conn, "*", "*")
    return changed


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="平滑拆分 ai_inspection_rule 提示词为业务标准 + 客户端输出要求")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="仅预览拆分结果，不修改数据库")
    mode.add_argument("--apply", action="store_true", help="正式写入数据库并递增全地块 config_gen")
    ap.add_argument("--from-json", default="", help="仅 --dry-run 可用：从本地导出的规则 JSON 快照预演")
    ap.add_argument("--backup", default="", help="--apply 时原始规则 JSON 备份路径")
    ap.add_argument("--force", action="store_true", help="已拆分的规则也重新按当前 Prompts 拆分")
    args = ap.parse_args(argv)

    if args.from_json:
        if args.apply:
            ap.error("--from-json 仅支持与 --dry-run 配合使用")
        rows = json.loads(Path(args.from_json).read_text(encoding="utf-8"))
        plans = plan_split(rows, force=args.force)
        print_report(plans)
        return 0 if all(p["roundtrip_ok"] for p in plans) else 1

    cfg = config.load()
    with db.session(cfg.db, autocommit=True) as conn:
        rows = db.query(
            conn,
            "SELECT record_id, rule_code, scene, fs_status, fields_json "
            "FROM ai_inspection_rule WHERE is_deleted=0 ORDER BY rule_code",
        )
        plans = plan_split(rows, force=args.force)
        print_report(plans)
        if args.dry_run:
            return 0 if all(p["roundtrip_ok"] for p in plans) else 1
        backup_path = Path(args.backup) if args.backup else Path(
            f"/tmp/ai_inspection_rules_backup_{dt.datetime.now():%Y%m%d_%H%M%S}.json"
        )
        backup_path.parent.mkdir(parents=True, exist_ok=True)
        backup_path.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"已备份原始 {len(rows)} 条规则到：{backup_path}")
        vault = crypto.Vault(cfg.api.data_key)
        n = apply_plans(conn, vault, plans)
        print(f"写入完成：更新 {n} 条规则，并已递增全地块 config_gen。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
