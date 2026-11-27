# 部署文档：v2.4 多 base × 多进程（历史归档）

> **⚠️ 历史文档提示**：本文档记录的是早期 v2.4 Linux 多进程方案。
> 当前生产现场已统一采用 **Windows NSSM 服务 + 离线 EXE 安装器 + 巡检中台（v3.0.5）**，请以 [../README.md](../README.md)、[../docs/打包与发布.md](../docs/打包与发布.md) 和 [../../ai_inspection_server/README.md](../../ai_inspection_server/README.md) 为准。

王大人 60+ 小区局域网不互通，每小区需独立部署。
v2.4 架构：**5-10 个飞书 base × 60+ 进程**，每进程读 1 个 base（用 `inspection_unit` 过滤自己小区）。

---

## 1. 架构总览

```
┌────────────────────────────────────────────────────────────────────────┐
│                      60+ 小区（局域网不互通）                              │
├────────────────────────────────────────────────────────────────────────┤
│                                                                        │
│  小区 A 进程  小区 B 进程  小区 C 进程 ... 小区 Z 进程                  │
│      │            │            │                │                    │
│      ▼            ▼            ▼                ▼                    │
│   base_1       base_1       base_2           base_10                 │
│   (10 小区)    (10 小区)    (10 小区)         (10+ 小区)              │
│                                                                        │
│  同一 base 内多个小区共享：单位/规则/点位/记录/工单 5 张表                │
│  通过 inspection_unit 字段过滤                                          │
│                                                                        │
│  KEY 池：每小区 5-10 个智谱 KEY                                          │
│  启动时随机选 1 个 KEY（60+ 小区概率均分）                               │
│  失败时切下个 KEY（429/5xx 触发）                                        │
└────────────────────────────────────────────────────────────────────────┘
```

**核心约束：**
- 60+ 小区 → 5-10 个 base（每 base 含 10 个左右小区）
- 60+ 进程（每小区一个） → 读自己 base → `inspection_unit` 过滤
- **每进程读 1 个 base**（v2.4 取消混合 base 架构，所有表在同一 base）
- **每进程 1 个 KEY**（KEY 池在配置文件中，启动时随机选）
- 限流器 / 信号量按 KEY 独立（互不干扰）

---

## 2. base 划分（王大人负责）

王大人手动划分 60+ 小区到 5-10 个 base：

| base | 小区列表 | app_token | 包含的 inspection_unit |
|------|----------|-----------|------------------------|
| base_1 | 小区 1-10 | `Uxxx1` | "俊启智能物业一分公司"、"俊启智能物业二分公司"、... |
| base_2 | 小区 11-20 | `Uxxx2` | "俊启智能物业十一分公司"、... |
| ... | ... | ... | ... |
| base_10 | 小区 51-60+ | `Uxxx10` | "俊启智能物业五十一分公司"、... |

**base 划分原则：**
1. 同 base 的小区最好在同一地理区域（便于运维）
2. 单 base 不要超过 15 个小区（飞书 API 限流考虑）
3. base 之间的 inspection_unit 不能重复

---

## 3. KEY 池配置

每小区准备 **5-10 个智谱 KEY**（KEY 池大小 = 5-10）：

```bash
# 示例：小区 1 的 5 个 KEY
export ZHIPU_KEY_1="key1.xxxxxxxxxxxxx"
export ZHIPU_KEY_2="key2.xxxxxxxxxxxxx"
export ZHIPU_KEY_3="key3.xxxxxxxxxxxxx"
export ZHIPU_KEY_4="key4.xxxxxxxxxxxxx"
export ZHIPU_KEY_5="key5.xxxxxxxxxxxxx"
```

**KEY 池的关键：**
- 5-10 个 KEY 是合理范围（太少限流不均分；太多难运维）
- 60+ 小区 × 5 KEY = 300+ 个 KEY（王大人向智谱申请）
- KEY 共享：**同一 base 的多个小区可以共享 KEY 池**（同一局域网 KEY 限流独立计数）

**KEY 池大小怎么选：**
- 5 KEY：每 KEY 期望 QPS = 总 QPS / 5（适合小区点位 ≤ 50）
- 10 KEY：每 KEY 期望 QPS = 总 QPS / 10（适合小区点位 50-100）
- 20 KEY：不推荐（运维成本 > 限流收益）

---

## 4. 部署步骤

### 4.1 准备工作

每台电脑（60+ 台）需要：
- Linux 系统（Ubuntu 22.04+ / CentOS 8+）
- Python 3.10+
- systemd（管理服务）
- 出网权限（访问飞书 + 智谱 API）

### 4.2 安装

```bash
# 1. 创建部署目录
sudo mkdir -p /opt/ai_inspection
sudo chown $USER:$USER /opt/ai_inspection
cd /opt/ai_inspection

# 2. 复制代码（rsync / git pull / scp 任选）
git clone <repo_url> .
# 或：rsync -avz user@build-server:/path/to/ai_inspection/ ./

# 3. 创建 venv
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 4. 复制配置模板
cp deploy/config.template.yaml config.yaml
cp deploy/env.template .env

# 5. 编辑 config.yaml 和 .env（见下文）
vim config.yaml
vim .env
```

### 4.3 配置 config.yaml

参考 `deploy/config.template.yaml`：

```yaml
feishu:
  app_token: "Uxxx1"  # ⭐ 改：本小区所属的 base
  app_id_env: "FEISHU_APP_ID"
  app_secret_env: "FEISHU_APP_SECRET"
  tables: ...  # 5 张表（与 base 对应）

inspection_unit: "俊启智能物业一分公司"  # ⭐ 改：本小区名称

ai_provider:
  type: "zhipu"
  api_keys:                # ⭐ 改：本小区 KEY 池
    - env: "ZHIPU_KEY_1"
    - env: "ZHIPU_KEY_2"
    - env: "ZHIPU_KEY_3"
    - env: "ZHIPU_KEY_4"
    - env: "ZHIPU_KEY_5"
  base_url: "https://open.bigmodel.cn/api/paas/v4"
  model: "GLM-4.6V"
  qpm_limit: 60
  max_concurrency: 8
  max_retries: 3
  retry_backoff: [1, 2, 4]
  request_timeout_sec: 30
```

### 4.4 配置 .env

参考 `deploy/env.template`：

```bash
# 飞书应用凭证
FEISHU_APP_ID=cli_xxxxx
FEISHU_APP_SECRET=secret_xxxxx

# 智谱 KEY 池（5-10 个）
ZHIPU_KEY_1=key1.xxxxxxxxxxxxx
ZHIPU_KEY_2=key2.xxxxxxxxxxxxx
ZHIPU_KEY_3=key3.xxxxxxxxxxxxx
ZHIPU_KEY_4=key4.xxxxxxxxxxxxx
ZHIPU_KEY_5=key5.xxxxxxxxxxxxx
```

**注意：KEY 实际值从环境变量读，永不入 yaml。**

### 4.5 初始化小区（首次部署）

王大人提供的 init 脚本会创建 base 内的单位 / 规则 / 点位 / 记录 / 工单 5 张表的结构。

```bash
# 初始化小区（首次部署时执行）
./deploy/init_community.sh \
  --app-token "Uxxx1" \
  --unit-name "俊启智能物业一分公司" \
  --zhipu-key-index 1
```

`init_community.sh` 会：
1. 在 base 内创建 5 张表（如不存在）
2. 写入单位记录
3. 创建 1 个示例规则
4. 创建 1 个示例点位
5. 验证飞书 API 联通
6. 验证智谱 KEY 联通

### 4.6 启动服务

```bash
# 安装 systemd 服务
sudo cp deploy/ai_inspection@.service /etc/systemd/system/
sudo systemctl daemon-reload

# 启动本小区服务（@ 后面是小区标识）
sudo systemctl enable --now ai_inspection@community-1

# 查看状态
sudo systemctl status ai_inspection@community-1

# 查看日志
sudo journalctl -u ai_inspection@community-1 -f
```

---

## 5. systemd 模板服务

`deploy/ai_inspection@.service`：

```ini
[Unit]
Description=AI Video Inspection - Community %i
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=ai_inspection
Group=ai_inspection
WorkingDirectory=/opt/ai_inspection
EnvironmentFile=/opt/ai_inspection/.env
ExecStart=/opt/ai_inspection/.venv/bin/python main.py
Restart=always
RestartSec=10
StandardOutput=journal
StandardError=journal
# 资源限制（每进程 1 CPU + 1GB 内存足够）
CPUQuota=100%
MemoryMax=1G
# 安全
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/opt/ai_inspection/logs /tmp/ai_inspection

[Install]
WantedBy=multi-user.target
```

**关键设计：**
- `@.service` 模板：60+ 小区共享一个 service 文件
- 启动命令：`ai_inspection@community-1`、`ai_inspection@community-2`、...
- `EnvironmentFile`：每小区一个 .env（或共用一个 .env 包含所有 KEY）

---

## 6. 监控与运维

### 6.1 关键指标

每进程暴露以下指标（写入日志）：

```
[cycle-summary] 巡检周期完成: {
  total_points: 60,
  success: 58,
  failed: 2,
  duration_sec: 245.3,
  ai_success: 58,
  ai_total: 60,
  key_pool_size: 5,
  current_key_prefix: "key3.xx"
}
```

### 6.2 告警规则

| 指标 | 阈值 | 含义 |
|------|------|------|
| 连续 failed > 10 | 紧急 | 进程可能卡死 |
| key_pool_size = 1 | 警告 | 单 KEY 模式（应升级为多 KEY） |
| AllKeysExhaustedError | 紧急 | KEY 池全失败，需人工介入 |
| 巡检周期 > 600s | 警告 | 性能下降 |

### 6.3 升级流程

```bash
# 1. 停止服务
sudo systemctl stop ai_inspection@community-1

# 2. 备份配置
cp config.yaml config.yaml.bak
cp -r logs logs.bak

# 3. 拉新代码 + 更新依赖
git pull
source .venv/bin/activate
pip install -r requirements.txt

# 4. 启动服务
sudo systemctl start ai_inspection@community-1

# 5. 验证
sudo journalctl -u ai_inspection@community-1 --since "5 minutes ago"
```

---

## 7. 常见问题

### Q1: 启动时 `AllKeysExhaustedError`？

**A**: KEY 池全失败。可能原因：
- KEY 都被智谱禁用（违反 ToS）
- 网络无法访问智谱
- KEY 全部过期

排查：
```bash
source .env
# 测试 KEY 是否有效
for i in 1 2 3 4 5; do
  curl -X POST "https://open.bigmodel.cn/api/paas/v4/chat/completions" \
    -H "Authorization: Bearer $ZHIPU_KEY_$i" \
    -d '{"model":"GLM-4.6V","messages":[{"role":"user","content":"hi"}]}'
done
```

### Q2: KEY 池大小怎么选？

**A**: 见上文 §3。简单公式：
- 小区点位 ≤ 30：3-5 KEY
- 小区点位 30-60：5-8 KEY
- 小区点位 60-100：8-10 KEY

### Q3: 单 KEY 模式还能用吗？

**A**: 可以。v2.3 的 `api_key_env: "AI_API_KEY"` 配置完全兼容（v2.4 默认 `api_keys` 优先，没有 `api_keys` 时降级为单 KEY）。这方便老用户无痛升级。

### Q4: 60+ 进程同时启动会不会有性能问题？

**A**: 不会。启动时随机选 KEY，60+ 进程均匀分布到 5-10 个 KEY × N 个 base 上，限流压力均分。

### Q5: 飞书 base 切换需要改代码吗？

**A**: 不用。改 `config.yaml` 的 `app_token` 字段即可（v2.4 单 base 架构已支持）。

---

## 8. 文件清单

```
deploy/
├── README.md                  # 本文件
├── config.template.yaml       # config.yaml 模板
├── env.template               # .env 模板
├── init_community.sh          # 初始化小区（首次部署）
└── ai_inspection@.service     # systemd 模板服务
```

部署到 60+ 小区时，复制整个 `deploy/` 目录到目标机器即可。
