#!/usr/bin/env bash
(
set -euo pipefail
if [ "$(id -u)" != 0 ]; then
    echo '请在生产服务器的 root 会话运行。' >&2
    exit 1
fi
cd "$HOME/junfa-Ai-Camera-deploy"
export GIT_SSH="$HOME/.ssh/junfa-camera-git-ssh"
REV=${AI_CAMERA_DEPLOY_REV:-39783e89fc0423eec8e01d8cd4e3c4e2eaa5f3df}
if [[ ! "$REV" =~ ^[0-9a-f]{40}$ ]]; then
    echo 'AI_CAMERA_DEPLOY_REV 必须是完整提交号。' >&2
    exit 1
fi
REL=${REV:0:7}
H=/opt/ai-inspection
D=/opt/ai-dashboard
HR="$H/releases/$REL"
DR="$D/releases/$REL"
OLD_H=$(readlink -f "$H/src")
OLD_D=$(readlink -f "$D/src")
test -L "$H/src"
test -L "$D/src"
test -d "$OLD_H"
test -d "$OLD_D"
echo '核对私有发布仓库和当前服务目录…'
if [ "${1:-}" != "--fetched" ]; then git fetch origin main; fi
git merge-base --is-ancestor "$REV" FETCH_HEAD
if [ ! -f "$HR/.release-revision" ] || [ ! -f "$DR/.release-revision" ]; then
    if [ -e "$HR" ] || [ -e "$DR" ]; then
        echo "发布目录已存在且不完整，请先检查 $HR 和 $DR" >&2
        exit 1
    fi
    ARCHIVE=$(mktemp /tmp/ai-camera-release.XXXXXX)
    git archive --format=tar.gz -o "$ARCHIVE" "$REV" ai_inspection_server dashboard ai_inspection/main.py ai_inspection/src ai_inspection/requirements.txt ai_inspection/VERSION
    install -d -m 0755 "$HR" "$DR"
    tar -xzf "$ARCHIVE" -C "$HR" --strip-components=1 ai_inspection_server
    tar -xzf "$ARCHIVE" -C "$HR" ai_inspection
    tar -xzf "$ARCHIVE" -C "$DR" --strip-components=1 dashboard
    ln -s "$HR" "$DR/ai_inspection_server"
    printf '%s\n' "$REV" > "$HR/.release-revision"
    printf '%s\n' "$REV" > "$DR/.release-revision"
    rm -f "$ARCHIVE"
fi
test "$(cat "$HR/.release-revision")" = "$REV"
test "$(cat "$DR/.release-revision")" = "$REV"
test "$(readlink -f "$DR/ai_inspection_server")" = "$HR"
test -f "$HR/migrations/012_point_photos.sql"
test -f "$HR/migrations/013_client_releases.sql"
tag_release=0
if [ -f "$HR/app/inspection_tags.py" ]; then
    tag_release=1
    test -f "$HR/migrations/022_rule_tags.sql"
    test -f "$HR/migrations/023_point_rule_codes.sql"
    test -f "$HR/migrations/024_matched_rule_codes.sql"
fi
"$D/.venv/bin/python" -m pip install --only-binary=:all: -r "$DR/requirements.txt"
echo '执行中台数据库迁移…'
# 旧同步进程无法识别本地拆分规则，迁移到切换期间避免它将新规则误删。
if [ "$tag_release" = 1 ] && systemctl is-active --quiet ai-inspection-sync; then
    trap 'systemctl start ai-inspection-sync' EXIT
    systemctl stop ai-inspection-sync
fi
(
    cd "$HR"
    "$H/.venv/bin/python" - <<'PY'
import os
from pathlib import Path

for line in Path("/opt/ai-inspection/env").read_text(encoding="utf-8").splitlines():
    if not line.lstrip().startswith("#") and "=" in line:
        key, value = line.split("=", 1)
        os.environ[key.strip()] = value
from app import db, migrate

config = migrate.load()
migrate.run(config)
if (Path("migrations") / "017_plot_project.sql").is_file():
    import json
    from app.crypto import Vault
    from app.plot_projects import roster_seed

    with db.session(config.db) as conn:
        report = roster_seed(conn, Vault(config.api.data_key))
    print("项目映射导入 " + json.dumps(report, ensure_ascii=False))
with db.session(config.db, autocommit=True) as conn:
    required = ("012_point_photos.sql", "013_client_releases.sql")
    if Path("app/inspection_tags.py").is_file():
        required += ("022_rule_tags.sql", "023_point_rule_codes.sql", "024_matched_rule_codes.sql")
    inventory_migration = "014_camera_inventory_projection.sql"
    if (Path("migrations") / inventory_migration).is_file():
        required += (inventory_migration,)
    for filename in required:
        if not db.one(conn, "SELECT filename FROM ai_inspection_migration WHERE filename=%s", (filename,)):
            raise RuntimeError(f"迁移未登记：{filename}")
    if inventory_migration in required:
        from app import camera_inventory
        from app.crypto import Vault

        count, unreadable = camera_inventory.backfill(conn, Vault(config.api.data_key))
        print(f"点位摘要已补齐 {count} 条，原密文不可读 {unreadable} 条")
PY
)
services="ai-inspection-api ai-inspection-worker ai-inspection-sync ai-dashboard-api"
fleet=0
if systemctl is-active --quiet ai-inspection-fleet; then
    services="$services ai-inspection-fleet"
    fleet=1
fi
if [ -f /etc/systemd/system/ai-inspection-auditor.service ] && systemctl is-enabled --quiet ai-inspection-auditor 2>/dev/null; then
    services="$services ai-inspection-auditor"
fi
rollback() {
    trap - EXIT
    ln -sfnT "$OLD_H" "$H/src"
    ln -sfnT "$OLD_D" "$D/src"
    systemctl restart $services
}
healthy() {
    for unit in $services; do systemctl is-active --quiet "$unit" || return 1; done
    if [ "$fleet" = 1 ]; then
        [[ $(stat -c %Y /var/lib/junfa-a15/fleet/ready 2>/dev/null || echo 0) -ge $start ]] || return 1
    fi
    curl -fsS --max-time 8 --resolve chat.wy-jf.com:13121:127.0.0.1 \
        https://chat.wy-jf.com:13121/ai_inspection/v1/healthz >/dev/null || return 1
    curl -fsS --max-time 8 http://127.0.0.1:13520/api/health >/dev/null || return 1
    curl -fsS --max-time 8 http://127.0.0.1:13520/manage/ >/dev/null
}
echo '切换中台及看板并检查服务…'
trap rollback EXIT
ln -sfnT "$HR" "$H/src"
ln -sfnT "$DR" "$D/src"
start=$(date +%s)
systemctl restart $services
for attempt in {1..45}; do
    if healthy; then
        trap - EXIT
        printf '生产服务验收通过 %s\n' "$REV"
        exit 0
    fi
    sleep 2
done
echo '生产健康检查失败，正在恢复旧链接' >&2
exit 1
)
