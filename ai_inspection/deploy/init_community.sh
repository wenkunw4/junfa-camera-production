#!/usr/bin/env bash
# 金柱 v2.4 - 初始化小区（首次部署时执行）
#
# 用途：在飞书 base 内创建 5 张表（单位/规则/点位/记录/工单），
#       写入示例数据，验证飞书 + 智谱联通。
#
# 用法：
#   ./init_community.sh --app-token "Uxxx" --unit-name "俊启智能物业一分公司" [--zhipu-key-index 1]
#
# 注意：执行前需要：
#   1. 飞书应用已开通 bitable:app 权限
#   2. .env 已配置 FEISHU_APP_ID / FEISHU_APP_SECRET / ZHIPU_KEY_*

set -euo pipefail

# ─── 参数解析 ──────────────────────────────────────────────
APP_TOKEN=""
UNIT_NAME=""
ZHIPU_KEY_INDEX=1

while [[ $# -gt 0 ]]; do
  case "$1" in
    --app-token)
      APP_TOKEN="$2"
      shift 2
      ;;
    --unit-name)
      UNIT_NAME="$2"
      shift 2
      ;;
    --zhipu-key-index)
      ZHIPU_KEY_INDEX="$2"
      shift 2
      ;;
    *)
      echo "未知参数: $1" >&2
      exit 1
      ;;
  esac
done

if [[ -z "$APP_TOKEN" || -z "$UNIT_NAME" ]]; then
  echo "用法: $0 --app-token <token> --unit-name <name> [--zhipu-key-index <N>]" >&2
  exit 1
fi

# ─── 环境变量检查 ──────────────────────────────────────────
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
cd "$PROJECT_DIR"

if [[ ! -f .env ]]; then
  echo "❌ .env 不存在，请先 cp deploy/env.template .env 并配置" >&2
  exit 1
fi

# shellcheck source=.env
source .env

if [[ -z "${FEISHU_APP_ID:-}" || -z "${FEISHU_APP_SECRET:-}" ]]; then
  echo "❌ .env 缺 FEISHU_APP_ID / FEISHU_APP_SECRET" >&2
  exit 1
fi

# 选中的 KEY
ZHIPU_KEY_VAR="ZHIPU_KEY_${ZHIPU_KEY_INDEX}"
ZHIPU_KEY="${!ZHIPU_KEY_VAR:-}"
if [[ -z "$ZHIPU_KEY" ]]; then
  echo "❌ .env 缺 $ZHIPU_KEY_VAR" >&2
  exit 1
fi

echo "=============================================================="
echo "金柱 v2.4 - 初始化小区"
echo "=============================================================="
echo "  base (app_token): $APP_TOKEN"
echo "  unit (单位名):   $UNIT_NAME"
echo "  zhipu KEY:       $ZHIPU_KEY_VAR (前 8 位: ${ZHIPU_KEY:0:8}...)"
echo ""

# ─── 1. 验证飞书 API 联通 ──────────────────────────────────
echo "▶ 步骤 1/4: 验证飞书 API 联通..."

# 获取 tenant_access_token
TOKEN=$(curl -s -X POST "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal" \
  -H "Content-Type: application/json" \
  -d "{\"app_id\":\"$FEISHU_APP_ID\",\"app_secret\":\"$FEISHU_APP_SECRET\"}" \
  | python3 -c "import sys, json; print(json.load(sys.stdin)['tenant_access_token'])")

if [[ -z "$TOKEN" ]]; then
  echo "❌ 飞书认证失败" >&2
  exit 1
fi
echo "  ✓ 飞书 API 联通"

# ─── 2. 检查 base 是否存在 ──────────────────────────────────
echo "▶ 步骤 2/4: 检查 base $APP_TOKEN..."

BASE_INFO=$(curl -s -X GET "https://open.feishu.cn/open-apis/bitable/v1/apps/$APP_TOKEN" \
  -H "Authorization: Bearer $TOKEN")

if echo "$BASE_INFO" | python3 -c "import sys, json; sys.exit(0 if 'app' in json.load(sys.stdin).get('data', {}) else 1)"; then
  echo "  ✓ base 存在"
else
  echo "  ⚠ base 不存在，需要先在飞书手动创建" >&2
  echo "    创建地址: https://feishu.cn/base  (新建多维表格 → 复制 app_token)" >&2
  exit 1
fi

# ─── 3. 创建 5 张表（如不存在）─────────────────────────────
echo "▶ 步骤 3/4: 创建 5 张表（单位/规则/点位/记录/工单）..."

# 这里实际部署时应调用飞书 API 创建表
# v2.4 简化：要求运维先手动建表，脚本只做验证
echo "  ⚠ v2.4 暂未自动建表，请手动在飞书 base 内创建 5 张表"
echo "    表名建议: units / points / rules / records / orders"
echo "    字段定义参考 src/feishu_constants.py"

# ─── 4. 验证智谱 KEY 联通 ──────────────────────────────────
echo "▶ 步骤 4/4: 验证智谱 KEY 联通..."

ZHIPU_RESP=$(curl -s -X POST "https://open.bigmodel.cn/api/paas/v4/chat/completions" \
  -H "Authorization: Bearer $ZHIPU_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"GLM-4.6V","messages":[{"role":"user","content":"hi"}],"max_tokens":10}')

if echo "$ZHIPU_RESP" | python3 -c "import sys, json; sys.exit(0 if 'choices' in json.load(sys.stdin) else 1)"; then
  echo "  ✓ 智谱 API 联通"
else
  echo "  ❌ 智谱 KEY 验证失败：$ZHIPU_RESP" >&2
  exit 1
fi

# ─── 完成 ───────────────────────────────────────────────────
echo ""
echo "=============================================================="
echo "✅ 小区初始化完成"
echo "=============================================================="
echo ""
echo "下一步："
echo "  1. 编辑 config.yaml，确认 app_token / inspection_unit / api_keys"
echo "  2. 启动服务："
echo "     sudo systemctl enable --now ai_inspection@community-$ZHIPU_KEY_INDEX"
echo "  3. 查看日志："
echo "     sudo journalctl -u ai_inspection@community-$ZHIPU_KEY_INDEX -f"
