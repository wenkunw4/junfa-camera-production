# 摄像头智能巡检 — Windows EXE 安装器（v2.5.8 早期开发说明，历史归档）

> **⚠️ 历史文档提示**：本文档记录的是 v2.5.8 初始版本（当时为 9 字段手动配置与 Python 3.12）。
> v2.6 起已改为远端模型配置、Python 3.10.2 embeddable 与 GitHub Actions 自动打包，当前构建与装机流程请以 [../docs/打包与发布.md](../docs/打包与发布.md) 和 [.github/workflows/build-installer.yml](../../.github/workflows/build-installer.yml) 为准。

> 角色: **金柱 (全栈开发)**
> 日期: 2026-07-01
> 依据: 银柱架构文档 [`../docs/UI_INSTALLER_ARCHITECTURE.md`](../docs/UI_INSTALLER_ARCHITECTURE.md)

## 📦 文件清单

| 文件 | 作用 | 大小 |
|------|------|------|
| `installer_ui.py` | PyQt5 3-Tab GUI (9 字段 + 进度条) | ~17KB |
| `installer_core.py` | 后台 8 步安装 (解压→配置→加密→服务) | ~21KB |
| `installer_nssm.py` | NSSM Windows 服务注册 | ~8KB |
| `installer.iss` | Inno Setup 6.x 安装脚本 | ~8KB |
| `build.py` | PyInstaller 打包脚本 | ~5KB |
| `requirements.txt` | 安装器自身依赖 | ~1KB |
| `tests/test_installer.py` | 单元测试 (10+ 个) | ~10KB |
| `assets/installer.ico` | 安装器图标 | ~30KB |
| `deploy/` | 资源目录 (nssm.exe, python embed, start.bat) | - |

## 🚀 快速开始

### 开发模式 (本地跑 GUI)

```bash
# 1. 装依赖
pip install -r requirements.txt

# 2. 跑 GUI (会弹窗)
python installer_ui.py
```

### 打包 EXE (PyInstaller)

```bash
# 1. 准备资源
mkdir -p deploy
cp /path/to/nssm.exe deploy/
cp /path/to/python-3.12-embed-amd64.zip deploy/
cp /path/to/start.bat deploy/

# 2. 打 EXE
python build.py
# → 输出 dist/installer_ui.exe (~30MB)
```

### 打安装包 (Inno Setup)

```cmd
:: Windows 上跑
"C:\Program Files (x86)\Inno Setup 6\ISCC.exe" installer.iss
:: → 输出 ai_inspection_installer_v2.5.8.exe (~75MB, 含业务代码+Python+ffmpeg)
```

## 🧪 跑测试

```bash
# 单测
cd ..
python -m pytest installer/tests/ -v

# 集成测试 (需要 Windows + 管理员)
python -m pytest installer/tests/test_integration.py -v
```

## 📋 9 字段说明

| # | 字段 | 控件 | 校验 |
|---|------|------|------|
| ① | 地块/小区名称 | QLineEdit | 非空, ≤ 50 字符 |
| ② | 业务表 token | QLineEdit | 非空, 长度 ≥ 16 |
| ③ | 业务表 id | QLineEdit | `tbl` 开头, 长度 ≥ 16 |
| ④ | APP ID | QLineEdit | `cli_` 开头, 长度 18 |
| ⑤ | App Secret | QLineEdit (password) | 非空, 长度 ≥ 16 |
| ⑥ | 大模型厂商 | QComboBox | 下拉 5 选 1 |
| ⑦ | 接口地址 | QLineEdit | `http` 开头 |
| ⑧ | 模型版本 | QLineEdit | 非空 |
| ⑨ | API Key | QLineEdit (password) | 非空, 长度 ≥ 20 |

## 🏗️ 5 厂商下拉联动

| 厂商 | base_url | model | 视觉 |
|------|----------|-------|------|
| 智谱 | `https://open.bigmodel.cn/api/paas/v4/` | `glm-4.6v` | ✅ |
| 通义千问 | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen-vl-plus` | ✅ |
| 文心 | `https://qianfan.baidubce.com/v2` | `ernie-4.5-8k` | ✅ |
| 豆包 | `https://ark.cn-beijing.volces.com/api/v3` | `doubao-1-5-vision-pro-32k-250615` | ✅ |
| DeepSeek | `https://api.deepseek.com/v1` | `deepseek-chat` | ❌ 弹警告 |

## 🛠️ 8 步安装流程

```
[1/8] 解压业务包    ai_inspection_20260701_final_full.tar.gz → install_dir
[2/8] 解压 Python   python-3.12-embed-amd64.zip → install_dir/python
[3/8] 检查 ffmpeg   install_dir/ffmpeg/ffmpeg.exe (业务包自带)
[4/8] 写 config     9 字段 → config.yaml (严格对齐 v2.5.8 schema)
[5/8] 写 .env       加密 App Secret + API Key + Fernet key
[6/8] pip install   -r requirements.txt (清华源 → 阿里源 → 官方)
[7/8] 桌面快捷方式   摄像头智能巡检.lnk (pywin32)
[8/8] NSSM 服务     nssm install AiInspection (需管理员)
```

## 🔐 Fernet 加密

```python
# 加密 (Step 5)
key = Fernet.generate_key()  # 32 字节 base64
fernet = Fernet(key)
encrypted = fernet.encrypt(b"app_secret_xxx").decode()  # gAAAAABm...

# 写到 .env:
INSTALL_FERNET_KEY=<key>
FEISHU_APP_SECRET=<encrypted>
ZHIPU_KEY_1=<encrypted>
```

**v2.5.8 业务代码 0 改动** (王大人 10:18 铁律):
- ✅ src/inspector.py 不动
- ✅ src/feishu_api.py 不动
- ✅ src/feishu_business.py 不动
- ✅ src/feishu_constants.py 不动
- ✅ 加密对业务代码透明 (启动时 src/config.py 自动加载)

## 🐛 已知坑 (银柱架构 §10)

1. **Linux → Windows EXE 跨平台编译** → 用 Wine 跑 PyInstaller
2. **D 盘空间不足** → GUI 启动时检查, 可改 E/F/C 盘
3. **NSSM 权限不足** → 非管理员运行时弹警告, 降级到手动 start.bat

## 📁 资源依赖 (deploy/)

```
deploy/
├── nssm.exe                     # NSSM 2.24 x64
├── python-3.12-embed-amd64.zip  # Python 3.12 嵌入式
├── start.bat                    # 双击启动脚本
└── get-pip.py                   # 给 embeddable 装 pip
```

**资源从哪来**:
- NSSM: https://nssm.cc/download (解 nssm-2.24.zip, 拿 win64/nssm.exe)
- Python embed: https://www.python.org/downloads/windows/ (Embeddable Package)
- start.bat: 见 `../DEPLOY_WINDOWS.md`

## 📞 联系

- 王大人: 业务需求拍板
- 银柱: 架构设计 (`docs/UI_INSTALLER_ARCHITECTURE.md`)
- 铁柱: code review + 集成测试
- 金柱 (我): 编码

---

**🦞 金柱开发 v1 完, 等铁柱 review → 集成测试**
