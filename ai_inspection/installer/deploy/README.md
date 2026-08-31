# Installer Resources (deploy/)

> 角色: 金柱 (全栈开发)
> 日期: 2026-07-01
> 适用: 摄像头智能巡检 v2.5.8 Windows 安装器打包

`deploy/` 目录放 PyInstaller 打包时要 `--add-data` 加进 EXE 的资源文件。
`build.py` 会自动扫描这里。

---

## 需要放的文件 (2 个)

### 1. nssm.exe (5MB)

**作用**: 把 Python 脚本注册成 Windows 服务 (24/7 后台运行)

**下载**:
- 官网: <https://nssm.cc/release/nssm-2.24.zip>
- 解压后取 `nssm-2.24/win64/nssm.exe` (注意是 **win64**, 不是 win32)

**放到**:
```
deploy/
└── nssm.exe       ← 5MB
```

**验证**:
```powershell
.\nssm.exe
# 应输出 nssm 2.24 的用法
```

---

### 2. python-3.10.2-embed-amd64.zip (8MB)

**作用**: 免安装的 Python 3.10.2, 装到 `D:\ai_inspection\python\`

> **3.10.2 兼容 Win7/8/10/11**, 适合老 OS 小区电脑 (3.12 装不上 64-bit XP/2003, 部分 Win7 老环境也有问题)。

**下载**:
- 官网: <https://www.python.org/ftp/python/3.10.2/python-3.10.2-embed-amd64.zip>

**放到**:
```
deploy/
└── python-3.10.2-embed-amd64.zip   ← 8MB
```

**验证**:
```powershell
# 解压看一下, 应有 python.exe 和 python310._pth
Expand-Archive python-3.10.2-embed-amd64.zip -DestinationPath test_extract
ls test_extract\python.exe
ls test_extract\python310._pth
```

---

## 完整目录结构 (打完包后)

```
deploy/
├── nssm.exe                         ← 你下载
├── python-3.10.2-embed-amd64.zip    ← 你下载
├── start.bat                        ← 启动脚本 (已有)
├── service_install.cmd              (可选, 手动注册服务)
└── README.md                        ← 本文件
```

---

## build.py 自动处理

`installer/build.py` 会自动 `--add-data` 加进 EXE, 不用手动改命令:

```python
# installer/build.py 已写好:
py_embed = HERE / "deploy" / "python-3.10.2-embed-amd64.zip"
if py_embed.exists():
    add_data.append(f"{py_embed}{sep}python")
    print(f"  ✅ Python embed: {py_embed}")

nssm = HERE / "deploy" / "nssm.exe"
if nssm.exists():
    add_data.append(f"{nssm}{sep}.")
    print(f"  ✅ NSSM: {nssm}")
```

---

## 验证清单

打包前确认 2 个文件都在:

- [ ] `deploy/nssm.exe` (5MB)
- [ ] `deploy/python-3.10.2-embed-amd64.zip` (8MB)

跑 `python installer/build.py` 时, 应看到:
```
Step 2/5: 准备资源路径...
  ✅ Python embed: .../deploy/python-3.10.2-embed-amd64.zip
  ✅ NSSM: .../deploy/nssm.exe
```

如果其中一行说 "⚠️ 不存在", 说明该资源没下, 装器会回退到开发模式 (没 NSSM 也能跑, 但不能注册 Windows 服务)。

---

## 金柱留

王大人有空了把这两个文件丢 `deploy/` 就行, build.py 不用改。
丢完跑 `python installer/build.py` 一键打 EXE。

完整打 EXE 流程看 `docs/BUILD_EXE_GUIDE.md`。 🦞
