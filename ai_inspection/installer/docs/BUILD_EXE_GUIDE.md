# Windows 打 EXE 5 步教程

> 角色: 金柱 (全栈开发)
> 日期: 2026-07-01
> 适用: 摄像头智能巡检 v2.5.8

王大人不爱看长文, 5 步走完能跟。跟着做, 半小时出 EXE。

---

## 前置条件 (5 分钟)

- **系统**: Windows 10/11 (64-bit)
- **Python**: 3.10.2 已装 ([下载](https://www.python.org/ftp/python/3.10.2/python-3.10.2-embed-amd64.zip))
  - 装时勾上 "Add Python to PATH" ⚠️ 别漏
  - 选 3.10.2 是为兼容老 OS 小区电脑 (Win7/8/10/11 全能跑)
- **磁盘剩余**: 500MB+ (EXE 75MB + 临时 250MB + ffmpeg 170MB)
- **杀毒软件**: 暂时关掉 (PyInstaller 会被某些杀软误杀)

打开 PowerShell (Win+X → Windows PowerShell), 验证 Python:

```powershell
python --version
# 应输出: Python 3.10.2
```

---

## Step 1: 下载资源 (3 个文件, 5 分钟)

| 文件 | 大小 | 下载链接 |
|------|------|----------|
| 业务包 | 60MB | `releases/ai_inspection/ai_inspection_20260701_final_full.tar.gz` (金柱已上传) |
| Python embeddable | 8MB | <https://www.python.org/ftp/python/3.10.2/python-3.10.2-embed-amd64.zip> |
| NSSM | 5MB | <https://nssm.cc/release/nssm-2.24.zip> |

**NSSM 解压注意**: 下载后是个 zip, 解压取 `nssm-2.24/win64/nssm.exe` (不要错下成 `win32`)。

---

## Step 2: 解压项目 (1 分钟)

```powershell
# 1. 创建 D:\build\
mkdir D:\build

# 2. 解压业务包到 D:\build\
#    假设 ai_inspection_20260701_final_full.tar.gz 在 Downloads\
tar -xzf $HOME\Downloads\ai_inspection_20260701_final_full.tar.gz -C D:\build\
#    (Windows 10 1803+ 自带 tar, 老系统用 7-Zip)

# 3. 解压 Python embeddable 到 D:\build\python\
Expand-Archive $HOME\Downloads\python-3.10.2-embed-amd64.zip -DestinationPath D:\build\python

# 4. 拷贝 nssm.exe (从解压的 nssm-2.24 目录里)
Copy-Item $HOME\Downloads\nssm-2.24\win64\nssm.exe D:\build\
```

目录应该长这样:
```
D:\build\
├── ai_inspection\           # 业务包解压出来的 (含 installer/, src/, main.py 等)
├── python\                  # Python 3.10.2 embeddable (含 python.exe, python310._pth)
└── nssm.exe                 # NSSM 服务管理工具
```

---

## Step 3: 装依赖 (2 分钟)

```powershell
cd D:\build\ai_inspection

# 1. 创建虚拟环境
python -m venv venv

# 2. 激活
.\venv\Scripts\Activate.ps1
# (如果报 "running scripts is disabled", 先跑:
#   Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned
#   然后再激活)

# 3. 装依赖
pip install -r installer\requirements.txt

# 4. 装 PyInstaller (打包工具)
pip install pyinstaller
```

验证:
```powershell
pip list | Select-String "pyinstaller|pyqt5|cryptography"
# 应看到 pyinstaller, PyQt5, cryptography 三个
```

---

## Step 4: 跑 build.py 打 EXE (5-10 分钟)

```powershell
cd D:\build\ai_inspection
python installer\build.py
```

**会看到**:
```
=================================================
Step 1/5: 检查依赖...
  ✅ PyInstaller 6.x.x
  ✅ PyQt5
  ✅ cryptography
=================================================
Step 2/5: 准备资源路径...
  ✅ 业务包: ...
  ✅ Python embed: ...
  ✅ NSSM: ...
  ✅ Icon: ...
=================================================
Step 4/5: 跑 PyInstaller (1-3 分钟)...
...
🎉 打包完成! D:\build\ai_inspection\dist\installer_ui.exe (75.2 MB)
```

**输出**: `D:\build\ai_inspection\dist\installer_ui.exe` (~75MB)

---

## Step 5: 装 Inno Setup 套壳 (5 分钟)

把 EXE 包成正经安装程序, 桌面有图标, 卸载有入口。

1. **下载 Inno Setup 6.x**: <https://jrsoftware.org/isdl.php>
2. 装好 (一路 Next)
3. 双击 `D:\build\ai_inspection\installer\installer.iss` 打开
4. Inno Setup 会问你 "Compile now?", 点 **是**
5. 等 1-2 分钟, 输出:
   ```
   D:\build\ai_inspection\Output\ai_inspection_installer_v2.5.8.exe  (~80MB)
   ```

这个就是最终交付物 ✅, 可以拷给小区运维装了。

---

## 验证 (5 分钟)

把 `Output\ai_inspection_installer_v2.5.8.exe` 拷到一台干净 Windows 机器, 双击:

1. ✅ 弹 PyQt5 安装向导 (标题: "摄像头智能巡检 v2.5.8 — 安装向导")
2. ✅ 填 9 字段 (可用测试 token)
3. ✅ 选安装目录 `D:\ai_inspection\`
4. ✅ 点"下一步" → 不应报磁盘空间不足
5. ✅ 勾"注册为 Windows 服务"
6. ✅ 点"开始安装"
7. ✅ 8 步进度条跑完 (10% → 100%)
8. ✅ 桌面出现 "摄像头智能巡检.lnk"
9. ✅ 服务列表出现 "AiInspection" 服务
   ```powershell
   sc query AiInspection
   # STATE: RUNNING
   ```

---

## 常见问题

### Q: PyInstaller 报 "Permission denied" 怎么办?
**A**: 关杀毒软件 (Windows Defender 火绒 360 等) 重跑 build.py。

### Q: Inno Setup 报 "File not found" 怎么办?
**A**: 检查 `D:\build\python\` (要有 python.exe) 和 `D:\build\nssm.exe` 路径, 缺哪个补哪个。

### Q: 双击 EXE 后白屏 / 闪退?
**A**:
- 装 [Microsoft Visual C++ Redistributable](https://aka.ms/vs/17/release/vc_redist.x64.exe) (2015-2022)
- 看 `C:\Users\<用户>\AppData\Local\Temp\` 下有没有 `_MEIxxxxx` 目录, 里面的日志有错

### Q: pip install 太慢 / 超时?
**A**: 用清华源:
```powershell
pip install -r installer\requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
```

### Q: 装到一半报 "磁盘空间不足"?
**A**: 装器加了 250MB 预检, 不够会先弹警告。换盘符 E:/F: 或先清 D 盘。

### Q: 5 厂商都能用吗?
**A**: 智谱 / 通义 / 文心 / 豆包 ✅ 有视觉; **DeepSeek ❌ 无视觉** (选它装器会弹警告, 默认 [No] 切回智谱)。

### Q: 装完服务启不来?
**A**:
```powershell
sc query AiInspection          # 看状态
sc qc AiInspection            # 看配置
nssm start AiInspection        # 手动启动 (cd 到 D:\build 后)
# 看 D:\ai_inspection\logs\service.err.log 错误
```

---

## 完整命令速查 (复制粘贴版)

```powershell
# ========== 一键执行 ==========
mkdir D:\build
tar -xzf $HOME\Downloads\ai_inspection_20260701_final_full.tar.gz -C D:\build\
Expand-Archive $HOME\Downloads\python-3.10.2-embed-amd64.zip -DestinationPath D:\build\python
Copy-Item $HOME\Downloads\nssm-2.24\win64\nssm.exe D:\build\

cd D:\build\ai_inspection
python -m venv venv
.\venv\Scripts\Activate.ps1
pip install -r installer\requirements.txt
pip install pyinstaller
python installer\build.py

# 装 Inno Setup 后:
# 双击 installer\installer.iss → Compile
# 输出: Output\ai_inspection_installer_v2.5.8.exe
```

---

## 下一步

把 `Output\ai_inspection_installer_v2.5.8.exe` 拷给王大人, 或者:

```powershell
# 内部测试: 跑 EXE (不开 Inno Setup 套壳, 体验一样)
D:\build\ai_inspection\dist\installer_ui.exe
```

完事 🦞

---

> **金柱留**: 教程跟着做 5 步能跑通。有问题先看"常见问题"那节, 还不行 DM 我。
