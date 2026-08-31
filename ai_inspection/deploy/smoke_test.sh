#!/bin/bash
# 一键冒烟测试脚本（v2.4.1 监控室单点）
# 用途：验证飞书读 + 智谱 AI + RTSP 拉流 + 飞书写 完整链路
# 王大人专用 — 监控室电脑部署后第一次跑
set -e

cd "$(dirname "$0")/.."
ROOT=$(pwd)

echo "========================================"
echo "AI 视频智能巡检 — 冒烟测试"
echo "时间: $(date -Iseconds)"
echo "========================================"

# ─── Step 1: 检查环境 ─────────────────────────────
echo ""
echo "[1/5] 检查环境..."

python3 -c "import sys; assert sys.version_info >= (3, 10), f'Python 版本不够: {sys.version}'" || { echo "❌ Python 3.10+"; exit 1; }
echo "  ✅ Python: $(python3 --version)"

if ! command -v ffmpeg &> /dev/null; then
    echo "  ❌ ffmpeg 未安装（apt install ffmpeg）"
    exit 1
fi
echo "  ✅ ffmpeg: $(ffmpeg -version | head -1 | cut -d' ' -f3)"

# ─── Step 2: 加载 .env ─────────────────────────────
echo ""
echo "[2/5] 加载凭证..."
if [ ! -f .env ]; then
    echo "  ❌ .env 不存在，参考 DEPLOY.md §2.3 创建"
    exit 1
fi
chmod 600 .env
set -a; source .env; set +a
echo "  ✅ FEISHU_APP_ID=$FEISHU_APP_ID"
echo "  ✅ ZHIPU_KEY_1=${ZHIPU_KEY_1:0:8}..."

# ─── Step 3: 飞书连通 ─────────────────────────────
echo ""
echo "[3/5] 飞书连通测试..."
TOKEN=$(curl -sf -X POST 'https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal' \
  -d "app_id=$FEISHU_APP_ID&app_secret=$FEISHU_APP_SECRET" | python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('tenant_access_token',''))")
if [ -z "$TOKEN" ]; then
    echo "  ❌ 飞书 token 获取失败"
    curl -s -X POST 'https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal' \
      -d "app_id=$FEISHU_APP_ID&app_secret=$FEISHU_APP_SECRET"
    exit 1
fi
echo "  ✅ 飞书 token: ${TOKEN:0:20}..."

# 查 base 信息
BASE_NAME=$(curl -sf -H "Authorization: Bearer $TOKEN" \
  'https://open.feishu.cn/open-apis/bitable/v1/apps/U7BCbPxHeaA9ZLsnXU9cPVSanag' | python3 -c "import sys,json; print(json.load(sys.stdin).get('data',{}).get('app',{}).get('name','unknown'))")
echo "  ✅ base name: $BASE_NAME"

# 查单位
UNIT_NAME=$(grep "^inspection_unit" config.yaml | cut -d'"' -f2)
echo "  巡检单位: $UNIT_NAME"

# ─── Step 4: 智谱连通 ─────────────────────────────
echo ""
echo "[4/5] 智谱 AI 连通测试..."
ZHIPU_RESP=$(curl -sf -X POST 'https://open.bigmodel.cn/api/paas/v4/chat/completions' \
  -H "Authorization: Bearer $ZHIPU_KEY_1" \
  -H "Content-Type: application/json" \
  -d '{"model":"GLM-4.6V","messages":[{"role":"user","content":"说hi"}],"max_tokens":10}' 2>&1)
if echo "$ZHIPU_RESP" | grep -q '"choices"'; then
    echo "  ✅ 智谱 OK"
else
    echo "  ❌ 智谱失败: $ZHIPU_RESP"
    exit 1
fi

# ─── Step 5: 跑一次巡检 ─────────────────────────────
echo ""
echo "[5/5] 跑一次完整巡检..."
source .venv/bin/activate
mkdir -p logs
python3 main.py --once --inspection-unit "$UNIT_NAME" --log-level INFO 2>&1 | tee logs/smoke_test_$(date +%Y%m%d_%H%M%S).log

# ─── 总结 ─────────────────────────────
echo ""
echo "========================================"
echo "冒烟测试完成"
echo "日志: logs/smoke_test_*.log"
echo "========================================"
echo ""
echo "下一步："
echo "1. 查飞书多维表 → 巡检记录表 → 看是否有新记录（状态=首次报警/正常+违规）"
echo "2. 如有 → 端到端跑通 ✅"
echo "3. 如无 → 看日志 ERROR/WARNING 行，参考 DEPLOY.md §4 排查"
