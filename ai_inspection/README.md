# AI 视频巡检现场客户端（`ai_inspection`）

> 当前版本：见 [VERSION](VERSION)（`3.0.5`）｜变更记录见 [CHANGELOG.md](CHANGELOG.md)

部署在物业监控室 Windows 主机上的定时视频巡检客户端：按点位拉取 RTSP 截图 → 调用视觉大模型识别违规并进行局部二次复核 → 追踪事件报警次数与画面恢复 → 上报至巡检中台（v3.0+，推荐）或直连飞书多维表（历史过渡模式）。

## 两种运行模式

| 模式 | 配置开关 | 通信方式 | 说明 |
|---|---|---|---|
| **中台模式（v3.0+，当前主推）** | `hub.enabled: true` | 仅与 `ai_inspection_server` HTTPS 通信 + 直连大模型网关 | 本地 SQLite 缓存配置与发件箱，支持断网续传、远程接入码接入（v3.0.1+）、后台线程独立心跳（v3.0.3+） |
| **飞书直连模式（兼容/回退）** | `hub.enabled: false`（默认） | 直接读写飞书主 base 与地块业务表 | 适用于尚未切入中台或应急回退的地块 |

> 巡检中台整体说明见 [ai_inspection_server/README.md](../ai_inspection_server/README.md) 与 [docs/巡检中台整体方案.md](docs/巡检中台整体方案.md)。

## 目录结构

```text
ai_inspection/
├── main.py                  # 主入口（单次 --once / 常驻调度 / --self-check 自检）
├── VERSION                  # 版本号唯一来源（同步校验见 tests/test_version_single_source.py）
├── CHANGELOG.md             # 完整版本发布记录
├── config.yaml              # 默认配置模板
├── requirements.txt         # 客户端依赖
├── src/
│   ├── config.py            # 配置加载（YAML + 环境变量 + 远端模型配置 + Hub 配置）
│   ├── inspector.py         # 巡检主流程编排（截图 → AI 识别 → 复核 → 事件追踪）
│   ├── rtsp_capture.py      # RTSP 拉流（ffmpeg）/ 桌面截图适配与失败状态维护
│   ├── violation_check.py   # v2.9.2+ 违规局部二次复核与整图兜底
│   ├── crop_compare.py      # 裁局部比对恢复（连续 2 轮「不在」判恢复）
│   ├── event_tracker.py     # 事件化状态追踪（新建 / 累加 / 恢复）
│   ├── event_writer.py      # 飞书业务表事件写入
│   ├── hub_client.py        # v3.0 中台 HTTP 客户端
│   ├── hub_store.py         # 本地 SQLite 配置缓存与发件箱
│   ├── hub_runtime.py       # 中台模式运行循环、心跳与补推
│   ├── hub_enroll.py        # v3.0.1+ 读取版本发布表「中台接入码」自动接入中台
│   ├── feishu_api.py        # 飞书多维表 API 封装
│   ├── feishu_business.py   # 飞书主表/业务表读写
│   ├── feishu_constants.py  # 飞书字段与表常量
│   ├── owners.py            # 花名册责任人解析
│   ├── readiness.py         # 升级自检（飞书/中台与大模型连通性闸门）
│   ├── rate_limit.py        # 令牌桶限流
│   ├── notifier.py          # 飞书群通知
│   ├── utils.py             # 日志与通用工具
│   └── ai_provider/         # 视觉大模型抽象层（OpenAI 兼容接口 + 多 KEY 池）
├── deploy/                  # Windows NSSM 服务脚本、set_env.py 解密启动器、apply_update.py 远程升级器
├── installer/               # PyQt5 Windows 离线安装器及打包脚本（build.py）
├── tools/
│   ├── event_migration/     # 飞书业务表迁移、取消反馈入口等运维脚本（见其 README.md）
│   ├── compare_eval/        # 离线模型与比对准确率评测工具
│   └── rtsp_field_test/     # 现场 RTSP 拉流诊断工具
├── docs/                    # 架构设计、接入流程、打包发布、字段字典等文档
└── tests/                   # 离线单元测试（含发布安全与版本号单一来源校验）
```

## 本地开发与测试

运行环境：Python 3.10+、`ffmpeg`（仅拉流时需要）。

```bash
cd ai_inspection
pip install -r requirements.txt

# 跑全量客户端与安装器单测（离线，不连接飞书和生产摄像头）
python3 -m pytest tests installer/tests -q

# 本地单次演练（截桌面，不需要 RTSP 摄像头）
python3 main.py --once --capture-source screenshot --config config.yaml
```

环境变量不要硬编码进源码或 YAML：
- 飞书直连模式：`FEISHU_APP_ID`、`FEISHU_APP_SECRET`（模型 KEY 优先从飞书「模型配置」表远端下发，本地环境变量兜底）。
- 中台模式：`AI_INSPECTION_MACHINE_TOKEN`（现场机器由 `deploy/set_env.py` 解密 `.env` 注入）。

## 打包与发布

- **Windows 离线安装器 EXE**：由 [.github/workflows/build-installer.yml](../.github/workflows/build-installer.yml) 在 GitHub Actions（`windows-latest` + Python 3.10）上自动打包并发布到 GitHub Release。
- **远程升级包（ZIP）**：通过 `installer/build.py` 的 `make_upgrade_zip` 生成 `ai_inspection_<版本>.zip` 及 `.sha256`。上传到客户端可访问的下载地址后，在中台管理后台配置版本号、URL 和 SHA256，再选择目标客户端。旧版飞书模式仍使用飞书版本发布表。

2026-12-02 的 3.0.6 增加中台逐点运行上报，含取流心跳、错误分类和最近 AI 分析完成时间。先用于一台已接入中台的 Windows 客户端验证，检查运行版本与升级结果回写后再扩大范围。
- 详细步骤见 [docs/打包与发布.md](docs/打包与发布.md) 与 [docs/新增地块接入流程.md](docs/新增地块接入流程.md)。

### 旧终端手动接入中台

3.0.5 等支持中台模式的旧终端可使用 `deploy/enroll_terminal.py`，输入后台「中台维护 → 终端接入状态」生成的一次性接入码。把脚本复制到监控电脑后，先停止该机的巡检服务，再使用安装目录的 Python 运行脚本。脚本校验 NSSM 启动入口、读取本机地块、预拉中台点位并保存本机配置。最后重新启动原服务并核对心跳和升级回执。已配置中台的客户端继续通过中台领取升级。
