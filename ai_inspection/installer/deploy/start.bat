# 摄像头智能巡检 v2.5.8 安装器 — 启动脚本
# ============================================
# 双击启动, 后台跑 (关掉 cmd 不杀子进程)
# 银柱架构 §2.3, 修复 v2.4.54 所有 PITFALLS
#
# 用 ASCII 注释 (避免 .cmd 中文乱码)

@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo ========================================
echo  Camera AI Inspection v2.5.8
echo  Starting in background...
echo ========================================

REM [1/4] Check Python (embedded)
if not exist "python\pythonw.exe" (
    echo   FAIL: python\pythonw.exe not found
    echo   Please re-run the installer
    pause
    exit /b 1
)

REM [2/4] Check ffmpeg
if not exist "ffmpeg\ffmpeg.exe" (
    echo   FAIL: ffmpeg\ffmpeg.exe not found
    echo   Please re-run the installer
    pause
    exit /b 1
)

REM [3/4] Check .env
if not exist ".env" (
    echo   FAIL: .env not found
    echo   Please re-run the installer to reconfigure
    pause
    exit /b 1
)

REM [4/4] Start in background (PowerShell single-line, no ^ continuation)
if not exist "logs" mkdir logs
powershell -ExecutionPolicy Bypass -Command "Start-Process -FilePath 'python\pythonw.exe' -ArgumentList 'main.py' -WorkingDirectory '%CD%' -WindowStyle Hidden -RedirectStandardOutput 'logs\app.out.log' -RedirectStandardError 'logs\app.err.log'"

timeout /t 3 /nobreak >nul

echo ========================================
echo  Started! You can close this window.
echo  Log: logs\app.out.log
echo ========================================
timeout /t 3 /nobreak >nul
