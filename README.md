# AI 视频巡检系统（junfa-Ai-Camera）

物业公区摄像头自动抓图、视觉大模型识别、事件去重与工单派发平台（含现场客户端、巡检中台、业务看板及飞书 MCP 插件）。

## 管理后台更新

管理后台「运行总览」顶部置入深墨绿翡翠主色系（与左侧导航 `#122e32` 统一）的「昆明地块 3D 实时态势」沙盘（占主屏核心视野），基于昆明 GeoJSON（`/api/manage/map-geo`）与地块经纬度（`/api/manage/map-meta`）零外链渲染真 3D 立体底图与六棱柱态势，与顶部筛选联动，支持 360° 旋转/缩放/巡航、全屏展示及点击地块下钻点位明细；「运行总览」移除冗余的「摄像头明细」长表（保留在 `02.1 摄像头台账` / `02.3 信息缺失`），独立大屏（`/manage/command-screen.html`）与原 `/` 看板保持兼容。

模型与远程维护列表显示地块模型配置状态，支持行内修改 API Key 和飞书群 ID。AI 审核统计按放行与拦截汇总，历史影子审核单列。

AI 审核与工单统计区分模型审核完成、审核通过且天问建单成功，以及审核拦截。模型与远程维护新增「大模型」页签。新版客户端单独上报模型服务限流、本地分钟配额等待超时及本地并发等待超时，发布客户端前先更新中台。

项目归属统一在「基础数据 → 地块与子地块」维护。标准地块的全部子地块共用同一项目映射。部署脚本执行中台迁移 017 后自动补齐项目映射，也可在中台运行环境下执行 `python -m app.plot_projects`。导入从已入库的飞书地块人员名册读取「项目」并补齐没有映射的地块。命令列出冲突和未匹配地块，已有人工映射优先。

停止名册同步时，在生产中台环境设置 `AI_INSPECTION_ROSTER_SOURCE=database`，重启 `ai-inspection-sync`，并执行 `systemctl disable --now ai-inspection-roster.timer` 停止独立名册定时器。名册后续通过后台维护。

角色权限管理新增智能化部门权限。管理员可将飞书「工程部-智能化专业组」绑定到该角色，使其可以维护所有标准地块的摄像头点位。点位维护默认汇总当前账号获授权的所有地块，复用未修改点位的展示字段解析结果，终端失联统一显示「终端心跳超时」。

摄像头点位维护在所属子地块终端心跳超时时，展示终端标识、最后心跳和摄像头状态待确认提示。

设备状态分布和摄像头点位维护支持按最近分析结果和离线原因查看数量、筛选点位。客户端发布区分别显示目标版本心跳、升级回执及两者冲突的状态。

## 3.0.10 新客户端安装

管理员在新电脑上打开同一份 `JunfaInspection_Universal_3.0.10_x64.exe`，选择标准地块和子地块后点击「开始安装」。下拉列表读取中台已启用的基础地块数据。先在后台维护子地块、点位及模型配置。每个新子地块首次安装会自动接入，已有运行记录的子地块需先核对现有终端。

完整安装包包含首次接入凭证，只向安装管理员分发。中台可用环境变量 `AI_INSPECTION_INSTALLER_SHA256=disabled` 停用此安装包的新接入权限。已有客户端继续使用原升级 ZIP。

## 3.0.9 新地块试点

单地块测试先部署中台和后台，并执行 015、016 两个迁移。在「中台维护 → 地块派单渠道」编辑试点标准地块及子地块，勾选「巡检记录仅存中台」。需要派单的地块选择天问并核对项目映射。该项优先于「同步写入飞书」，仅影响选中的地块组合。摄像头明细同步照常运行。

中台先执行迁移 `015_inspection_event_record.sql`。巡检事件主表 `ai_inspection_event` 保存当前状态，`ai_inspection_event_record` 保存切换后收到的首次报警、持续报警和恢复明细。每条记录通过事件 ID 关联点位、截图及天问工单。客户端重传同一序号可安全去重。

将中台 API、同步进程和 worker 的 `AI_INSPECTION_CONFIG_SOURCE` 统一设为 `feishu_points_only` 后，中台同步摄像头明细，其余配置由数据库提供。该模式停止巡检业务表镜像和判定结果读回，继续按地块已有的天问派单配置执行。这个配置影响共享这组服务的所有地块，应先在测试中台核对模型、规则、点位及派单配置。

已接入中台的客户端可从管理后台单点发布 3.0.9。在尚无巡检服务的新电脑上，将业务 ZIP 解压到固定目录，准备项目标准运行时 `python/python.exe`（含客户端依赖）和 `deploy/nssm.exe`。以管理员 PowerShell 在该目录运行 `.\deploy\install_hub_pilot.ps1`，输入为该终端签发的接入码，核对显示的标准地块和子地块。客户端从中台获取配置和模型参数，自检通过后启动服务。试点验收时核对实际版本、心跳、点位分析结果及产生的巡检事件。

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
| `ai_inspection/` | 现场巡检客户端（v3.0.6）与 Windows EXE 安装器 | Python 3.10+（Windows NSSM 服务） | [ai_inspection/README.md](ai_inspection/README.md) · [打包与发布](ai_inspection/docs/打包与发布.md) |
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

### WWK 本地开发约定（2026-11-27）

- 接手基线：`c2e6a81`，客户端 `3.0.5`；本地日常开发分支为 `dev/wwk`。
- 上述版本仅是接手时的快照，不是后续开发的固定基线。每次开始开发前先保护本地未提交改动，
  获取远端最新代码，阅读双方新增的 README 记录、提交差异和版本信息，再同步到本地开发分支。
  同事期间发布的新功能、新代码和新版本必须纳入本次开发判断，不沿用旧会话中的版本假设。
- 双方共同接手维护本项目，目前没有约定的待办清单；后续新增功能和优化以明确提出的需求为准。
  历史文档中的待办或未完事项仅作为背景核实，不自动转为本轮开发任务。
- 本地开发和测试通过后，按下文「生产代码发布顺序」先推协作仓库，再同步私有发布仓库，最后从服务器拉取部署。
  客户端发版还需版本号、安装器或升级包、SHA256 与发布表配置。
- 每次改动同步更新本 README 及涉及模块的 README：写明改动原因、行为、验证结果、
  配置/迁移影响、部署和回滚事项；客户端发布同步维护 `VERSION` 和 `CHANGELOG.md`。
- 发布版本在最新已合并版本基础上确定，避免双方重复使用版本号或覆盖已发布产物；
  README 区分本地已验证、已合入 main、已发布、已部署状态，供双方下一轮开发续接。
- 合并前获取最新远端 `main`，纳入同事改动后重新跑受影响测试；不强推 main，不覆盖同事提交。
- 双方各自维护本地测试环境，没有共用测试环境；各自验证后，合入最新 main 的集成结果仍需重新测试。
  本地测试使用独立虚拟环境及假服务/测试数据；中台与看板都有顶层 `app` 包，须分进程、分工作目录运行测试。
- 代码地图、当前逻辑、文档差异及交接问题见 [开发接手与协作说明](docs/开发接手与协作说明.md)。

### 本次接手记录

2026-11-27：建立 `dev/wwk`，梳理四个模块和发布链路，仅更新协作文档，未改运行代码、
未提交/推送 GitHub、未访问或变更生产服务。离线验证：插件 38 项、看板前端 28 项通过；
185 个已跟踪 Python 文件 AST 解析通过。客户端/中台/看板后端全量 pytest 尚未执行，
当前 Python 缺少 pytest 和业务依赖。详细边界及待确认问题见上述接手说明。

1. **分支与提交**：日常开发从 `main` 切出特性/修复分支（如 `feat/...`、`fix/...`），跑通对应模块测试后再合入 `main`。
2. **绝不提交敏感信息与个人数据**：
   - 所有密钥、数据库密码、飞书 Secret、天问账号密码仅通过环境变量或服务器 `600` 权限配置文件注入（参见 `ai_inspection_server/deploy/env.example`、`ai_inspection_server/deploy/monitor.env.example`、`dashboard/config.example.yaml`）。
   - `feishu-cri*.txt`、`.env`、`monitor.env`、`temporary_numbers.json`、`reference/`、`reports/`、`outputs/` 均已加入 `.gitignore`，禁止强行入库。
   - 本仓库保持 **Private**（含少量内部域名与飞书表 ID）。
3. **版本与发布**：
   - **中台与看板**：部署在 `47.109.95.204`（`/opt/ai-inspection` 与 `/opt/ai-dashboard`），每次发布前先执行数据库迁移（`migrate`），详细步骤见各自 README。
   - **现场客户端**：版本号唯一来源为 `ai_inspection/VERSION`（变更版本号后须同步跑 `test_version_single_source.py`）；Windows EXE 安装器在 GitHub Actions 中通过手动触发或推送 `v*` tag 自动构建发布。
   - **新地块接入**：优先使用 `.claude/skills/onboard-inspection-site/scripts/onboard.py`（先 `check`，再 `--dry-run`，最后执行），勿运行 `ai_inspection/tools/event_migration/` 下已停用的历史反馈脚本。

### 2026-12-01 管理后台与中台更新

- 新增设备管理后台和基础数据维护，包含飞书部门授权、点位和厂家模板、巡检规则、地块、模型、人员名册及版本发布。
- 中台增加台账查询、点位运行上报和天问工单处理状态回填。本次服务端发布保留飞书配置同步，现场客户端的运行上报改动随单独客户端发版生效。
- 部署前核对迁移登记、后台管理账号、飞书回调、中台 API 连接和天问监控的 MySQL 写回连接。部署与回滚方式分别见中台和看板 README。

### 生产代码发布顺序

1. 本地开发、测试和更新说明完成后，将通过验证的变更合入郭宇浩的协作仓库 `HenryGuo1019/junfa-Ai-Camera` 的 `main`。本机远端名为 `origin`。
2. 核对该发布提交已在协作仓库 `main`，再把同一个提交快进推送到私有发布仓库 `wenkunw4/junfa-camera-production` 的 `main`。本机远端名为 `production`，命令为 `git push production <已验证的提交号>:refs/heads/main`。
3. 生产服务器从私有发布仓库拉取。进入服务器上的 `~/junfa-Ai-Camera-deploy` 后，设置 `export GIT_SSH="$HOME/.ssh/junfa-camera-git-ssh"`，再执行 `git fetch origin main`。服务器 Git 1.8.3.1 使用这个 SSH 包装脚本选择仓库部署密钥。按发布提交号准备目录、执行迁移、切换版本并验收。
4. 发布完成后记录提交号、服务健康检查和待验收事项。服务部署与客户端发版分别记录。

### 2026-12-02 点位资料、推送群与客户端发布

- 点位照片随飞书同步后台导入 MySQL。授权用户可在点位台账预览并维护照片。点位台账支持明细下载、Excel 批导和原有 CSV 导入。批导按行校验地块、IP 和必填资料，整批通过后提交。Excel 下拉读取系统规则并标示停用或缺场景规则。
- 模型与远程维护可查看及编辑推送群。中台按照标准地块和子地块读取同一份群配置。飞书同步持续开启时，模型表同步仍可覆盖本地群配置。
- 客户端版本发布保存最新包的版本号、URL 和 SHA256，并支持按客户端单点或批量下发。新终端经中台接入后自动登记，当前版本以心跳为准，定向发布结果按机器和任务匹配。
- 服务部署前安装看板 `dashboard/requirements.txt`，执行中台迁移 `012_point_photos.sql` 和 `013_client_releases.sql`，部署同一提交的中台、看板并保留当前飞书同步配置。验证覆盖中台 231 项、看板后端 118 项、看板前端 28 项。
- [服务端部署脚本](ai_inspection_server/deploy/deploy-39783e8.sh) 默认部署提交 `39783e8`，也可用 `AI_CAMERA_DEPLOY_REV` 指定生产仓库 `main` 上已批准的完整提交号。从服务器上的私有仓库拉取代码，迁移后检查中台、看板和管理后台。健康检查未通过时恢复旧服务链接，保留已执行的数据库迁移。

### 2026-12-02 管理后台取数优化

- 生产实测台账首屏 8.1 秒、单地块台账 6.3 秒、运行总览 7.6 秒。中台改读点位表内的加密摘要，只补查当前页的派单记录和离线日志。总览首屏合并一次取数，改变地块范围时刷新统计，其他筛选和翻页复用统计结果。
- 发布脚本执行 `014_camera_inventory_projection.sql` 后批量补齐历史摘要，再切换中台与管理后台。后台点位维护和飞书同步会在更新点位时同步生成摘要。飞书同步配置、客户端版本和工单统计口径按现有方式运行。
- 本地通过中台 232 项、看板后端 118 项及前端 30 项测试。用生产库现有 6,339 条点位只读估算，列表所需的点位配置密文从约 33 MB 降到约 1.5 MB，未计其他字段和当前页补查。部署后在生产后台核对全局总览和单地块台账的响应时间、设备数量及工单统计。

### 2026-12-03 管理后台登录与刷新

- 刷新时立即显示会话校验进度。会话校验超时或遇到服务错误时可重试，登录成功后先显示工作台，再加载设备总览。
- 管理员密码登录直接返回已验证的用户信息，页面省去一次重复的会话查询。后端将登录的数据库读操作和密码校验放到工作线程。本地只读预览复用数据库连接，并在每次查询后结束只读事务。
- 本次发布无新增数据库迁移。部署后检查管理员登录、登录后刷新和设备目录加载提示。

### 2026-12-03 飞书会话提速与升级切换

- 进入管理端时，若飞书用户接口未返回部门 ID，回退查询只核对角色部门。点位维护仍校验地块权限。验收时用飞书管理员登录后刷新，并用地块用户核对授权范围。
- 升级包、定向下发及回执默认走后台和中台数据库。升级切换独立于业务配置来源。点位、规则等继续按 `AI_INSPECTION_CONFIG_SOURCE` 同步。本次没有新增库表或迁移。
- 未接入的旧终端通过「中台维护 → 终端接入状态」获取接入码，由现场运行 `ai_inspection/deploy/enroll_terminal.py`。逸天峰 4 地块已用这一流程接入中台并领取原任务，13:15:22 收到升级到 3.0.6 的成功回执。验收须核对终端心跳、安装回执和实际版本。
- 发布升级包前，先在后台验证客户端心跳、目标版本和任务权限。首轮只选择一台已接入中台的客户端，等待实际版本和升级结果写回。旧客户端仍可按既有流程使用飞书发布表。

### 2026-12-03 中台本地 `qwen3.8` 影子审核与每日误判日报（分支 `feat/hub-ai-audit-shadow`）

- 新增中台视觉大模型影子审核模块（`ai_inspection_server/app/ai_audit.py`）及迁移 `015_ai_audit.sql`（新建 `ai_inspection_audit` 表），默认关闭（`AI_INSPECTION_AUDIT_ENABLED=0`）。
- 开启后以 `shadow` 模式运行：仅在 `worker` 发件箱空闲时调用本机 Ollama `qwen3.8:27b-q4_K_M`（`think=false`，传全景带框图 + 框内局部放大原图），只记录 `确认 / 误判 / 存疑` 与理由，**不拦截天问建单与群通知**；记水位避免回扫旧事件，带 3 次失败熔断保护同卡服务。
- 运维监控补充每日 `09:00` 自动推送「昨日误判识别与影子审核日报」飞书卡片至运维群（`AI_INSPECTION_OPS_CHAT_ID`），包含昨日审核结论分布、与天问一线反馈的昨日+近 7 天交叉对账、潜在误杀及拟拦截样本；配套新增 `GET /admin/audits*` 接口与 `run.sh audit-once / audit-report / audit-daily-report` 命令。
- 部署前执行 `run.sh migrate` 创建 `ai_inspection_audit` 表；回滚只需在 `/opt/ai-inspection/env` 设 `AI_INSPECTION_AUDIT_ENABLED=0` 并重启 `ai-inspection-worker`。

2026-12-01 生产发布记录。中台和管理后台已切换到 `4f05021`，中台健康检查返回正常、管理后台入口返回 HTTP 200，飞书配置同步继续运行。部署时为看板虚拟环境补装了 `cryptography`。天问反馈脚本已更新，12:00 首轮新版任务验证回填 87 条工单。点位飞书登录由看板环境变量 `DASH_POINT_MAINTENANCE` 控制。

### 2026-12-01 中台维护与运行总览

- 「俊巡」管理后台调整导航层级和独立滚动。运行总览合并工单质量图表，可按设备状态及工单处理状态查看标准地块数量明细。工单分类分为秩序、环境（天问保洁）和绿化。
- 数字摄像头项目范围由数据库维护，初始名单 72 个标准地块。范围外记录保留在原表，后台列表和统计按项目范围取数。手工新增地块时自动纳入。尚无终端心跳的地块及其摄像头计为未上线。
- 点位维护增加状态筛选、截图区域、基础与更多配置页签。授权用户可在当前页查看点位连接信息。新增默认通道为 1，工作时段为 09:00 起 9 小时，单一子地块自动选中。
- 「中台维护」集中管理地块派单渠道、规则派单控制、天问运行参数、终端告警、飞书同步间隔和终端接入状态。飞书同步继续运行。
- 发布前执行中台迁移 `011_order_dispatch_category.sql`。新派单保存实际使用的分类，历史工单沿用原分类规则还原。看板环境需安装 `cryptography` 并链接到同版本中台代码。
- 本次更新范围为中台与管理后台，客户端版本继续独立发布。隔离验证通过的测试包括中台 228 项、看板后端 118 项以及前端 2 项。

## 2026-12-03 客户端 3.0.7 试点

先部署中台和后台，再给逸天峰 1 地块、4 地块的两台终端发布 3.0.7。摄像头台账和点位维护展示取流故障、客户端离线及最近一轮 AI 分析状态。常规分析失败后等待下一轮巡检。验收时核对两台终端实际版本、升级回执和点位分析时间。

管理后台「中台维护 → 终端接入状态」分别展示接入权限和心跳在线状态。离线起算时间按最后心跳加上中台配置的离线阈值计算。

## 2026-12-04 客户端更新进度

在「基础数据 → 客户端版本发布」选择目标版本，可查看已完成、进行中和升级失败的终端数量。点击数量可查看终端明细和回执，页面每 30 秒刷新。已完成按客户端上报版本达到或超过目标版本统计，现场更新器的最终结果以升级回执为准。
