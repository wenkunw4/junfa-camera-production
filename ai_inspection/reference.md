# AI 视频智能巡检系统 - 业务参考文档（v2 增强版）

> **版本**: v2
> **更新时间**: 2026-06-24
> **更新人**: 铁柱
> **变更**: 增强可配置多维表 + 多大模型厂商 + 单机部署 + capture_source 切换

---

## 0. v2 增强点（对比 v1）

| # | 增强项 | v1（已实现）| v2（待实现）| 优先级 |
|---|--------|------------|------------|--------|
| 1 | 多维表切换 | app_token 硬编码 | 配置文件可改 | P0 ⭐ |
| 2 | 大模型厂商 | 仅智谱 | 抽象层：智谱/通义/豆包/文心 | P0 ⭐ |
| 3 | 部署单位 | `inspection_units` 列表 | `inspection_unit` 单值（每台电脑 1 个单位）| P0 ⭐ |
| 4 | capture_source | 仅 rtsp | camera / screenshot | P0 ⭐ |
| 5 | Windows 路径兼容 | Linux 优先 | Windows + Linux 双兼容 | P0 ⭐ |
| 6 | 关键帧截图 | 不支持 | 不实现（v3 再说）| — |
| 7 | 检测点位框选 | 字段存了未用 | v3 再说 | — |
| 8 | 复核员判定 | 仅写 AI 判定 | v3 再说 | — |
| 9 | 工单反馈闭环 | 仅建工单 | v3 再说 | — |

---

## 1. 业务目标

部署在小区监控电脑上的常驻 Python 进程，**按本机配置的"巡检单位"自动调用多维表里该单位的所有摄像头**，循环截图 → 调大模型 → 按状态机去重写飞书多维表。

### 1.1 关键产品形态

```
┌─────────────────────────────────────────────────────┐
│  小区监控电脑 A（部署 1 个 Python 实例）              │
│  config.yaml:                                       │
│    inspection_unit: "俊启智能物业A小区"              │
│    feishu.app_token: "U7BCbPxHeaA9ZLsnXU9cPVSanag"  │
│  启动 → 查多维表 → 拉本单位的点位 → 循环巡检         │
└─────────────────────────────────────────────────────┘
         │
         ▼
   飞书多维表（共享 base，多台电脑查自己单位的点位）
   - 巡检单位表（每小区一个单位记录）
   - 巡检点位表（按单位 link 关联）
   - 巡检记录表（AI 写入）
   - 工单表（AI 写入）
```

### 1.2 关键约束

- 每台监控电脑**只跑一个单位**的巡检
- 同一个飞书 base 可被多台电脑共享（按单位过滤数据）
- 飞书应用凭证用环境变量注入（app_id / app_secret）
- 大模型厂商可在 config.yaml 切换（智谱/通义/豆包/文心）
- 大模型 API KEY 用环境变量注入
- capture_source 可切 `camera`（生产 RTSP）或 `screenshot`（测试用桌面截屏）

---

## 2. 飞书多维表（**可配置**）

### 2.1 base 切换

config.yaml 改 `feishu.app_token` 即可切换 base，**无需改代码**。

```yaml
feishu:
  app_token: "U7BCbPxHeaA9ZLsnXU9cPVSanag"   # ⭐ 可配置
  app_id_env: "FEISHU_APP_ID"
  app_secret_env: "FEISHU_APP_SECRET"
```

### 2.2 7 张表（与 v1 一致）

| # | 表名 | table_id | 用途 |
|---|------|----------|------|
| 1 | 巡检单位 | `tblzcmn03kwGznpY` | 配置要巡检的单位（按名称筛选）|
| 2 | 巡检点位 | `tblAy24TaPvMEoNQ` | 配置 RTSP 地址、规则、工作时长 |
| 3 | 巡检规则 | `tblu5NVTkmgm8mE7` | 场景 + Prompts（大模型提示词）|
| 4 | 巡检记录 | `tblBFdbifKvjHkbd` | AI 每次分析的记录（异常/正常）|
| 5 | 工单 | `tblTZ3tyC1FO9Ly8` | 二次异常生成工单 |
| 6 | 工单反馈表 | `tbl2LQ2sZc8vDoOU` | 整改反馈（v3 接入）|
| 7 | 周常汇总 | `tblgRW1STGhfiFwG` | 周报数据（v3 接入）|

### 2.3 field_id（v1 已抽取到 `feishu_constants.py`，v2 保持不变）

所有字段 ID 与 v1 一致（5 张表共 47 个字段 ID）。

---

## 3. 大模型厂商（**v2 抽象层**）

### 3.1 设计目标

- 配置文件改 `ai_provider.type` 即可切换厂商，**无需改代码**
- 4 家厂商都用 **OpenAI 兼容协议**（Base URL 不同，API KEY 不同）
- 统一接口 `AIProvider.analyze(image_bytes, prompt) -> AIResult`

### 3.2 支持厂商（v2 必选 4 家）

| # | 厂商 | type | base_url | model | 备注 |
|---|------|------|----------|-------|------|
| 1 | **智谱** | `zhipu` | `https://open.bigmodel.cn/api/paas/v4` | `GLM-4.6V` | 当前 v1 在用 |
| 2 | **通义千问** | `tongyi` | `https://dashscope.aliycs.com/compatible-mode/v1` | `qwen-vl-plus` | 阿里 |
| 3 | **豆包** | `doubao` | `https://ark.cn-beijing.volces.com/api/v3` | `doubao-1-5-vision-pro-32k-250615` | 字节 |
| 4 | **文心** | `wenxin` | `https://qianfan.baidubce.com/v2` | `ernie-4.5-turbo-vl` | 百度 |

### 3.3 config.yaml 配置

```yaml
ai_provider:
  type: "zhipu"                    # ⭐ zhipu / tongyi / doubao / wenxin
  api_key_env: "AI_API_KEY"        # ⭐ 环境变量名
  base_url: "https://open.bigmodel.cn/api/paas/v4"
  model: "GLM-4.6V"
  qpm_limit: 60                    # 限流：每分钟请求数
  max_concurrency: 8               # 瞬时并发上限
  max_retries: 3
  retry_backoff: [1, 2, 4]         # 指数退避（秒）
  request_timeout_sec: 30
```

**部署时需要设置环境变量**：
```bash
export AI_API_KEY="智谱 KEY"   # 或通义/豆包/文心 KEY
```

### 3.4 接口契约（`AIProvider` 抽象基类）

```python
class AIProvider(ABC):
    @abstractmethod
    def analyze(self, image_bytes: bytes, prompt: str) -> AIResult: ...

@dataclass
class AIResult:
    status: str      # 正常 / 违规 / 无法判断 / 无相关图像
    reason: str      # 大模型返回的解释
    raw: str         # 原始响应（调试用）
```

**4 个实现类**：
- `ZhipuProvider`
- `TongyiProvider`
- `DoubaoProvider`
- `WenxinProvider`

**工厂方法**：
```python
def get_ai_provider(cfg: AIProviderConfig) -> AIProvider:
    if cfg.type == "zhipu": return ZhipuProvider(cfg)
    if cfg.type == "tongyi": return TongyiProvider(cfg)
    if cfg.type == "doubao": return DoubaoProvider(cfg)
    if cfg.type == "wenxin": return WenxinProvider(cfg)
    raise ConfigError(f"未知 ai_provider.type: {cfg.type}")
```

### 3.5 复用现有基础设施

- `rate_limit.py` 的 `TokenBucket`（60/min）通用
- 重试 + JSON 解析逻辑通用
- 限流参数（`qpm_limit` / `max_concurrency`）通用

**v2 重构建议**：
- 把 `zhipu_client.py` 改名为 `ai_provider.py`
- 抽出 `BaseAIProvider`（限流 + 重试 + JSON 解析公共逻辑）
- 4 个子类只实现 `analyze()` 私有方法
- `inspector.py` 改 import：`from src.ai_provider import get_ai_provider`

---

## 4. capture_source（**v2 新增**）

### 4.1 两种模式

| 模式 | config 值 | 用途 | 实现 |
|------|----------|------|------|
| **camera** | `"camera"` | 生产环境：拉 RTSP 摄像头 | ffmpeg 拉流截图（v1 实现）|
| **screenshot** | `"screenshot"` | 测试环境：截电脑屏幕 | `mss` / `PIL.ImageGrab` 截屏 |

### 4.2 config.yaml

```yaml
screenshot:
  source: "camera"          # ⭐ camera / screenshot
  output_dir: "/tmp/ai_inspection/screenshots"
  quality: 2
  timeout_sec: 10
  max_consecutive_failures: 3
  # screenshot 模式专用
  screenshot_region: null   # null=全屏；tuple=(x, y, w, h) 截指定区域
```

### 4.3 接口统一

`RTSPCapture.capture_frame(point_id, rtsp_url=None) -> CaptureResult`：
- `source="camera"`：用 `rtsp_url` 调 ffmpeg
- `source="screenshot"`：截屏幕，`rtsp_url` 忽略（用 `screenshot_region` 或全屏）

### 4.4 screenshot 模式用途

- 现场调试：把违规照片放桌面，看 AI 是否能识别
- 单元测试：mock screenshot 函数跑全流程
- 王大人开发联调：不依赖真实摄像头

---

## 5. 部署形态（**v2 单机化**）

### 5.1 部署拓扑

```
┌──────────────┐  ┌──────────────┐  ┌──────────────┐
│ 小区 A 电脑   │  │ 小区 B 电脑   │  │ 小区 C 电脑   │
│ inspection_  │  │ inspection_  │  │ inspection_  │
│ unit=A 小区  │  │ unit=B 小区  │  │ unit=C 小区  │
└──────┬───────┘  └──────┬───────┘  └──────┬───────┘
       │                 │                 │
       └────────────────┬┴────────────────┘
                        │
                  ┌─────▼─────┐
                  │ 飞书多维表 │  ← 共享 base
                  │ (按单位过滤) │
                  └───────────┘
```

### 5.2 每台电脑的 config.yaml 差异

| 字段 | 小区 A | 小区 B | 小区 C |
|------|--------|--------|--------|
| `inspection_unit` | "A 小区" | "B 小区" | "C 小区" |
| `feishu.app_token` | 同 base | 同 base | 同 base |
| `ai_provider` | 同配置 | 同配置 | 同配置 |
| `screenshot.source` | camera | camera | camera |

**只有 `inspection_unit` 不同**，其他完全一样。

### 5.3 安装部署步骤

```bash
# 1. 安装 Python 3.10+（3.13 以下）
# 2. 拉代码
cd /home/gem/workspace/agent/workspace/ai_inspection

# 3. 装依赖
pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple

# 4. 改 config.yaml（改 inspection_unit、app_token）
vim config.yaml

# 5. 设置环境变量
export FEISHU_APP_ID="cli_xxx"
export FEISHU_APP_SECRET="xxx"
export AI_API_KEY="xxx"

# 6. 冒烟测试
python main.py --once --log-level DEBUG

# 7. 调度模式（每 10 分钟）
python main.py

# 8. [Windows] 后台运行：用 nssm 注册为 Windows 服务
# nssm install ai_inspection "C:\Python311\python.exe" "C:\ai_inspection\main.py"
```

### 5.4 Windows 兼容点

- 路径：用 `pathlib.Path` 不用 `os.path.join`
- subprocess：用 `subprocess.run([...], shell=False)` 不用字符串命令
- ffmpeg：Windows 自动找 `ffmpeg.exe`（已加 .exe 后缀兼容）
- 截图：用 `mss`（跨平台，Windows 友好）

---

## 6. v2 任务清单（铁柱派给金柱）

### 6.1 必做（P0）

- [ ] **ai_provider 抽象**：
  - 新建 `src/ai_provider.py`：定义 `AIProvider` ABC + `AIResult` dataclass
  - 抽出 `BaseAIProvider`（限流 + 重试 + JSON 解析）
  - 实现 4 个子类：`ZhipuProvider` / `TongyiProvider` / `DoubaoProvider` / `WenxinProvider`
  - 工厂方法 `get_ai_provider(cfg) -> AIProvider`
  - 删 `src/zhipu_client.py`（或保留为兼容层，标记 deprecated）
  
- [ ] **config.yaml 重构**：
  - `inspection_units` 列表 → `inspection_unit` 单值
  - 智谱块 → `ai_provider` 块（type/api_key_env/base_url/model）
  - `screenshot.source` 新增 `screenshot` 选项
  - `screenshot.screenshot_region` 新增

- [ ] **config.py 重构**：
  - 新增 `AIProviderConfig` dataclass
  - 改 `AppConfig`：单值 `inspection_unit`
  - env 读取：`AI_API_KEY`（动态名，按 `api_key_env`）

- [ ] **rtsp_capture.py 增强**：
  - 新增 `screenshot` 模式：用 `mss` 截屏
  - `capture_frame(point_id, rtsp_url=None)` 统一接口
  - Windows 兼容：ffmpeg 加 .exe 后缀

- [ ] **inspector.py 适配**：
  - `__init__` 接收 `AIProvider`（替换 `ZhipuClient`）
  - 内部变量名重命名 `self._zhipu` → `self._ai`
  - 调用 `self._ai.analyze(image_bytes, prompt)`

- [ ] **main.py 适配**：
  - `build_components()` 改用 `get_ai_provider(cfg.ai_provider)`
  - 删 `ZhipuClient` import

- [ ] **测试补充**：
  - `tests/test_ai_provider_factory.py`：4 个 provider 都能正确创建
  - `tests/test_screenshot.py`：screenshot 模式能截屏
  - 原有 84 个测试不能挂

### 6.2 不做（v3 再说）

- [ ] 关键帧截图（yolo）
- [ ] 检测点位框选
- [ ] 复核员判定工作流
- [ ] 工单反馈闭环
- [ ] 周常汇总自动生成

---

## 7. 配置文件示例（v2 完整版）

```yaml
# AI 视频智能巡检系统 - 配置文件（v2）
# 部署到不同小区时改 inspection_unit 即可，其他字段通常不变

# ─── 飞书多维表（可配置 base）────────────────────────
feishu:
  app_token: "U7BCbPxHeaA9ZLsnXU9cPVSanag"  # ⭐ 可改：切换 base
  app_id_env: "FEISHU_APP_ID"
  app_secret_env: "FEISHU_APP_SECRET"
  tables:
    units:   "tblzcmn03kwGznpY"
    points:  "tblAy24TaPvMEoNQ"
    rules:   "tblu5NVTkmgm8mE7"
    records: "tblBFdbifKvjHkbd"
    orders:  "tblTZ3tyC1FO9Ly8"
  http_timeout_sec: 15
  max_retries: 3

# ─── 巡检单位（⭐v2 改为单值：每台电脑 1 个单位）────
inspection_unit: "俊启智能物业一分公司"

# ─── 大模型厂商（⭐v2 抽象层）─────────────────────
ai_provider:
  type: "zhipu"                              # ⭐ zhipu / tongyi / doubao / wenxin
  api_key_env: "AI_API_KEY"                  # ⭐ 环境变量名
  base_url: "https://open.bigmodel.cn/api/paas/v4"
  model: "GLM-4.6V"
  qpm_limit: 60
  max_concurrency: 8
  max_retries: 3
  retry_backoff: [1, 2, 4]
  request_timeout_sec: 30

# ─── 截图（⭐v2 支持 screenshot 测试模式）─────────
screenshot:
  source: "camera"                           # ⭐ camera / screenshot
  output_dir: "/tmp/ai_inspection/screenshots"
  quality: 2
  timeout_sec: 10
  max_consecutive_failures: 3
  screenshot_region: null                    # null=全屏；(x, y, w, h)=区域

# ─── 调度 ──────────────────────────────────────
schedule:
  interval_minutes: 10
  cycle_window_sec: 60

# ─── 飞书机器人推送（可选）──────────────────────
notifier:
  enabled: false
  webhook_url_env: "FEISHU_WEBHOOK_URL"

# ─── 日志 ──────────────────────────────────────
logging:
  level: "INFO"
  file: "/home/gem/workspace/agent/workspace/ai_inspection/logs/app.log"
  max_size_mb: 100
  backup_count: 10
```

---

## 8. requirements.txt（v2 完整版）

```txt
apscheduler>=3.10.0
openai>=1.0.0
requests>=2.31.0
pyyaml>=6.0
Pillow>=10.0.0
mss>=9.0.0            # ⭐ v2 新增：跨平台截屏（Windows 友好）
pytest>=7.4.0          # 开发依赖
pytest-mock>=3.11.0    # 开发依赖
```

---

## 9. 业务逻辑（与 v1 一致，未变）

### 9.1 状态机 8 个 case

| 当前状态 | AI判定 | 动作 |
|---------|--------|------|
| NONE | 正常 | NOOP |
| NONE | 违规 | CREATE_FIRST_ALARM |
| 首次报警 | 正常 | UPDATE_NORMAL |
| 首次报警 | 违规 | UPDATE_MULTI_ALARM |
| 多次报警 | 正常 | UPDATE_NORMAL |
| 多次报警 | 违规 | UPDATE_MULTI_ALARM |
| AI判断正常 | 正常 | NOOP |
| AI判断正常 | 违规 | CREATE_FIRST_ALARM |

### 9.2 保守策略

- "无法判断" / "无相关图像" → 当作"正常"处理
- 智谱 JSON 解析失败 → 当作"正常"处理

### 9.3 工单去重

- 同 record_id 全局只建一次工单（`existing_order_record_ids` 缓存）

### 9.4 周期幂等锁

- 同点位本周期只跑一次（`self._cycle_locks`）

---

## 10. 部署前 checklist（v2 完整版）

- [ ] 改 `config.yaml` 的 `inspection_unit` 为本电脑实际单位名
- [ ] 改 `config.yaml` 的 `feishu.app_token` 为目标 base token
- [ ] 改 `config.yaml` 的 `ai_provider.type` 选择大模型厂商
- [ ] 改 `config.yaml` 的 `ai_provider.base_url` 和 `model`
- [ ] 装 ffmpeg（`apt install ffmpeg` / `choco install ffmpeg`）
- [ ] 装 Python 3.10~3.12
- [ ] `pip install -r requirements.txt`
- [ ] 设置环境变量：`FEISHU_APP_ID` / `FEISHU_APP_SECRET` / `AI_API_KEY`
- [ ] 跑 `python main.py --once --log-level DEBUG` 冒烟
- [ ] 看飞书多维表"巡检记录"表是否有新增
- [ ] 切调度模式：`python main.py`
