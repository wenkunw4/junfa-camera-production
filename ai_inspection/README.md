# AI 视频智能巡检系统（Python 自建服务）

> **项目代号**: 摄像头智能巡检方案_新测试
> **架构**: 银柱出架构 / 金柱写代码 / 铁柱审核
> **大模型**: 智谱 / 通义 / 豆包 / 文心 4 选 1（v2 抽象层）
> **版本**: v2

按点位调度拉流截图 → 调大模型判定 → 按状态机去重写飞书多维表的批处理管道。

---

## 快速开始

### 1. 准备环境

- **Python**: 3.10+
- **ffmpeg**: 4.4+（`apt install ffmpeg`）
- **环境变量**:
  - `FEISHU_APP_ID` / `FEISHU_APP_SECRET`（飞书凭证）
  - `AI_API_KEY`（大模型凭证；变量名可改 `ai_provider.api_key_env`）

### 2. 安装依赖

```bash
cd /home/gem/workspace/agent/workspace/ai_inspection
pip install -r requirements.txt
```

### 3. 配置环境变量

```bash
export FEISHU_APP_ID="cli_xxxxxxxxxxxxxxxx"
export FEISHU_APP_SECRET="xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
export AI_API_KEY="xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
```

### 4. 选模式

```bash
# production: ffmpeg 拉 RTSP 摄像头（默认）
python main.py --once --config config.yaml

# development: 截桌面（不需摄像头）
python main.py --once --capture-source screenshot

# 覆盖巡检单位
python main.py --once --inspection-unit "测试单位"
```

### 5. 启动常驻进程

```bash
python main.py --config config.yaml
# 默认每 10 分钟一轮
```

### 6. 跑单元测试

```bash
pytest tests/ -v
```

### 7. 多小区部署（v2.4）

60+ 小区独立部署：见 [`deploy/README.md`](./deploy/README.md)

- 5-10 个飞书 base × 60+ 进程（每小区一个）
- 每进程读 1 个 base（`inspection_unit` 过滤自己小区）
- 每进程 5-10 个智谱 KEY（启动时随机选 1 个，失败时轮询切下个）

---

## 目录结构

```
ai_inspection/
├── config.yaml                  # 配置文件（v2）
├── main.py                      # 主程序入口（APScheduler 调度）
├── requirements.txt             # 依赖（v2: +mss +Pillow）
├── README.md                    # 本文档
├── .gitignore
├── src/
│   ├── __init__.py
│   ├── config.py                # 配置加载（dataclass + YAML + 环境变量注入）
│   ├── feishu_api.py            # 飞书多维表 API（CRUD + 鉴权 + 重试）
│   ├── feishu_business.py       # 飞书业务封装（按单位查点位等）
│   ├── feishu_constants.py      # 飞书 field_id 与业务常量（v1 不变）
│   ├── ai_provider/             # ⭐ v2 大模型抽象层
│   │   ├── __init__.py          # 暴露 AIProvider / get_ai_provider / AIResult / AIJSONError
│   │   ├── base.py              # BaseAIProvider（限流 + 重试 + JSON 解析 + 统计）
│   │   ├── zhipu.py             # ZhipuProvider（智谱）
│   │   ├── tongyi.py            # TongyiProvider（通义千问）
│   │   ├── doubao.py            # DoubaoProvider（豆包）
│   │   └── wenxin.py            # WenxinProvider（文心）
│   ├── rate_limit.py            # 通用令牌桶限流
│   ├── rtsp_capture.py          # 截图适配器（⭐ v2: camera / screenshot 双模式）
│   ├── inspector.py             # 巡检业务核心（状态机 + 去重 + 编排）
│   ├── notifier.py              # 飞书机器人推送（可选）
│   └── utils.py                 # 工具（日志/时间/异常基类/退避）
├── tests/
│   ├── __init__.py
│   ├── test_state_machine.py    # 状态机（21 个 case）
│   ├── test_ai_provider.py      # 智谱/BaseAIProvider（27 个 case）
│   ├── test_ai_provider_factory.py   # ⭐ v2 工厂（11 个 case）
│   ├── test_ai_provider_base.py      # ⭐ v2 Base 公共逻辑（27 个 case）
│   ├── test_screenshot_mode.py  # ⭐ v2 screenshot 模式（7 个 case）
│   ├── test_rtsp_capture.py     # RTSP（19 个 case）
│   └── test_inspector.py        # Inspector（19 个 case）
└── logs/                        # 日志目录（自动创建）
```

---

## 核心业务规则

### 状态机

```
NONE ──违规──> 首次报警 ──违规──> 多次报警 ──正常──> AI判断正常 ──违规──> (新)首次报警
 │              │                    │                │
正常            正常                 持续违规          一直正常
↓              ↓                  (去重不建工单)       ↓
NOOP          UPDATE_NORMAL                       NOOP
              (恢复正常)
```

完整 8 个 case 见 `tests/test_state_machine.py`。

### 关键规则

1. **按单位筛选**: `config.yaml` 的 `inspection_units` 决定巡检哪些单位
2. **状态过滤**: 只处理点位"状态=有效"
3. **录制类型**: 只处理"截图"（视频舍弃）
4. **去重**: 同 `record_id` 全局只建一次工单
5. **保守策略**: AI 判定为"无法判断"或"无相关图像"时**默认按"正常"处理**

---

## 配置文件

`config.yaml` 的关键字段（完整见文件）：

| 字段 | 说明 |
|------|------|
| `feishu.app_token` | 飞书多维表 app_token（**v2 可配置**，切换 base 零代码改动） |
| `feishu.app_id_env` / `app_secret_env` | 飞书凭证环境变量名 |
| `feishu.tables.*` | 5 张表的 table_id |
| `inspection_unit` | **v2 单值**：本机巡检单位名称 |
| `ai_provider.type` | **v2 新增**：zhipu / tongyi / doubao / wenxin 4 选 1 |
| `ai_provider.api_key_env` | **v2 新增**：大模型凭证环境变量名（默认 AI_API_KEY） |
| `ai_provider.base_url` | **v2 可配置**：4 家厂商的 base_url 不同 |
| `ai_provider.model` | **v2 可配置**：4 家厂商的 model 不同 |
| `ai_provider.qpm_limit` | 限流：每分钟请求数（默认 60） |
| `ai_provider.max_concurrency` | 瞬时并发上限（默认 8） |
| `screenshot.source` | **v2 新增**：camera（RTSP） / screenshot（桌面） |
| `screenshot.screenshot_region` | **v2 新增**：null=全屏；(x, y, w, h)=区域 |
| `screenshot.output_dir` | 截图临时目录 |
| `screenshot.timeout_sec` | ffmpeg 截图超时（默认 10s） |
| `schedule.interval_minutes` | 调度间隔（默认 10 分钟） |

---

## 架构

**单进程 + 模块化 + 线程池并发**

```
main.py (调度)
  ↓
inspector.py (业务核心)
  ├─→ feishu_api.py (飞书适配)
  ├─→ zhipu_client.py (智谱适配 + 令牌桶)
  └─→ rtsp_capture.py (ffmpeg 适配)
```

详细架构见 `/tmp/architecture.md`（银柱编）。

---

## 常见问题

### Q: 飞书凭证怎么配？
A: 不要硬编码到代码或 yaml。设置环境变量 `FEISHU_APP_ID` 和 `FEISHU_APP_SECRET`。

### Q: 智谱 API 限流怎么办？
A: 默认 60/分钟限制，配置 `zhipu.qpm_limit` 调整。系统会：
1. 令牌桶限流（保证 qpm）
2. 信号量控制并发（默认 8）
3. 重试 + 指数退避（1s/2s/4s）

### Q: RTSP 摄像头离线怎么处理？
A: 连续失败 `screenshot.max_consecutive_failures` 次后自动标记点位"无效"。

### Q: 工单重复创建怎么办？
A: 系统用 `workorder_cache` 在 `run_cycle` 开始时一次性查全量，**同 `record_id` 全局只建一次**。

### Q: 智谱 JSON 解析失败会怎样？
A: **保守按"正常"处理**（不当作"违规"），同时坏样本写入 `/tmp/ai_inspection/bad_responses/`。

---

## 测试覆盖

```
$ pytest tests/ -v
============================= 131 passed in 6.97s ==============================
```

- 状态机: 21 个 case（覆盖 8 个核心 + 边界 + 幂等性）
- AI Provider: 27 个 case（限流/重试/解析/异常映射/统计）
- AI Provider 工厂: 11 个 case（⭐v2 4 厂商类型映射）
- BaseAIProvider 公共逻辑: 27 个 case（⭐v2 限流集成/重试路径/JSON 解析）
- Screenshot 模式: 7 个 case（⭐v2 mock mss）
- RTSP: 19 个 case（超时/失败/计数/标记无效）
- Inspector: 19 个 case（业务编排/去重/并发）

---

## 监控与日志

- **日志路径**: `logs/app.log`（滚动 100MB × 10 个文件）
- **坏样本**: `/tmp/ai_inspection/bad_responses/`
- **截图**: `/tmp/ai_inspection/screenshots/`（按需清理）

---

## License

Internal use only.
