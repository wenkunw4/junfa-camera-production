# AI 视频巡检系统（junfa-Ai-Camera）

物业公区摄像头自动抓图、视觉大模型识别、事件去重与工单派发平台（含现场客户端、巡检中台、业务看板及飞书 MCP 插件）。

## 系统架构

```text
现场监控室 Windows 主机（ai_inspection v3.0+）
  ├─ 拉 RTSP 截图 → 调用视觉大模型识别 / 违规二次复核 / 局部裁图判恢复
  └─ HTTPS ──▶ 巡检中台（ai_inspection_server，47.109.95.204:13121）
                 ├─ 飞书同步进程（sync）：统一用 search 接口同步主 base 配置
                 ├─ 接口进程（api）：配置下发、心跳、点位状态、事件与图片接收
                 ├─ 后台进程（worker）：写飞书业务表 / 天问建单 / 群卡片通知 / 自动接入 / 清理
                 ├─ 定时运维脚本（tools/）：花名册同步、天问误判反馈监控
                 └─ 共享 RDS（MySQL 5.7，aivideo 库）
                       ▲
                       │ 同库直读 + 飞书历史同步
                 业务在线看板（dashboard，47.109.95.204:13520）
```

## 仓库目录结构

| 目录 | 模块 | 运行环境 | 详细文档 |
|---|---|---|---|
| `ai_inspection/` | 现场巡检客户端（v3.0.5）与 Windows EXE 安装器 | Python 3.10+（Windows NSSM 服务） | [ai_inspection/README.md](ai_inspection/README.md) · [打包与发布](ai_inspection/docs/打包与发布.md) |
| `ai_inspection_server/` | 巡检中台服务端（API / Sync / Worker / 运维脚本） | Python 3.11 + MySQL 5.7（CentOS 7） | [ai_inspection_server/README.md](ai_inspection_server/README.md) |
| `dashboard/` | AI 巡检业务在线看板（FastAPI + 原生前端） | Python 3.10+ + MySQL 5.7 + Node（前端单测） | [dashboard/README.md](dashboard/README.md) |
| `plugins/feishu-video-inspection/` | 飞书视频巡检本地 MCP 连接器（支持 Claude Code / Codex） | Python 3.10+（零第三方依赖） | [plugins/feishu-video-inspection/README.md](plugins/feishu-video-inspection/README.md) |
| `.github/workflows/` | GitHub Actions：Windows 离线安装器自动构建与 Release | `windows-latest`（Python 3.10） | [build-installer.yml](.github/workflows/build-installer.yml) |
| `.claude/skills/onboard-inspection-site/` | 新地块接入自动化技能与脚本 | Python 3.10+ | [SKILL.md](.claude/skills/onboard-inspection-site/SKILL.md) |

## 本地开发与测试

各子项目均自带离线单元测试（不连生产库、不调线上飞书/天问）：

```bash
# 1. 巡检中台（推荐 Python 3.11）
cd ai_inspection_server
pip install -r requirements.txt -r requirements-dev.txt
python3 -m pytest tests -q

# 2. 现场巡检客户端与安装器（Python 3.10+）
cd ai_inspection
pip install -r requirements.txt
python3 -m pytest tests installer/tests -q

# 3. 业务看板（后端需 Python 3.10+；前端用 Node 内置测试）
pip install -r dashboard/requirements.txt -r dashboard/requirements-dev.txt
PYTHONPATH=dashboard python3.11 -m pytest dashboard/tests -q
node --test dashboard/tests/frontend.test.cjs
node --check dashboard/web/app.js

# 4. 飞书 MCP 插件
cd plugins/feishu-video-inspection
python3 -m unittest discover -s tests -v
```

> **⚠️ 数据库测试红线**：`ai_inspection_server` 支持设置 `AI_INSPECTION_TEST_MYSQL=1` 在真实 MySQL 上运行测试，但**会清空所有 `ai_inspection_` 表**。生产 RDS `aivideo` 库已有线上数据，**严禁对生产库开启 `AI_INSPECTION_TEST_MYSQL=1`**。

## 协作与安全规范

1. **分支与提交**：日常开发从 `main` 切出特性/修复分支（如 `feat/...`、`fix/...`），跑通对应模块测试后再合入 `main`。
2. **绝不提交敏感信息与个人数据**：
   - 所有密钥、数据库密码、飞书 Secret、天问账号密码仅通过环境变量或服务器 `600` 权限配置文件注入（参见 `ai_inspection_server/deploy/env.example`、`ai_inspection_server/deploy/monitor.env.example`、`dashboard/config.example.yaml`）。
   - `feishu-cri*.txt`、`.env`、`monitor.env`、`temporary_numbers.json`、`reference/`、`reports/`、`outputs/` 均已加入 `.gitignore`，禁止强行入库。
   - 本仓库保持 **Private**（含少量内部域名与飞书表 ID）。
3. **版本与发布**：
   - **中台与看板**：部署在 `47.109.95.204`（`/opt/ai-inspection` 与 `/opt/ai-dashboard`），每次发布前先执行数据库迁移（`migrate`），详细步骤见各自 README。
   - **现场客户端**：版本号唯一来源为 `ai_inspection/VERSION`（变更版本号后须同步跑 `test_version_single_source.py`）；Windows EXE 安装器在 GitHub Actions 中通过手动触发或推送 `v*` tag 自动构建发布。
   - **新地块接入**：优先使用 `.claude/skills/onboard-inspection-site/scripts/onboard.py`（先 `check`，再 `--dry-run`，最后执行），勿运行 `ai_inspection/tools/event_migration/` 下已停用的历史反馈脚本。
