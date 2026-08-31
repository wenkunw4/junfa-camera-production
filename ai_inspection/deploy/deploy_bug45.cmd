@echo off
REM ============================================================
REM BUG 45 v2.5.36: zhipu thinking mode 残缺 JSON 容错解析
REM 王大人 2026-07-14 17:00 拍板
REM
REM 现象: GLM-4.1V-Thinking-Flash 在 thinking 模式下偶发输出残缺
REM       (<|begin_of_box|> 前缀, 缺 {, 缺 "reason" 引号)
REM       报 "返回非 JSON" 警告, AIJSONError, 业务降级为正常
REM 修法: src/ai_provider/base.py 加 _normalize_response +
REM       _extract_fields_fallback, 4 类残缺都容错
REM 测试: 400/400 passed (29 skip)
REM
REM 步骤:
REM   1. 杀 main.py 进程
REM   2. 备份当前 base.py
REM   3. 解压 BUG 45 增量包覆盖
REM   4. 清 __pycache__
REM   5. 启动 main.py
REM   6. 显示前 30 行日志确认
REM ============================================================

setlocal enabledelayedexpansion

cd /d %~dp0\..
set ROOT=%CD%
set BACKUP_DIR=%ROOT%\deploy\backup\bug45_v2.5.36
set PATCH=%~dp0bug45_response_normalize_patch_v2.5.36.tar.gz

echo.
echo ============================================================
echo  BUG 45 v2.5.36 - 容错解析补丁
echo  ROOT: %ROOT%
echo ============================================================
echo.

REM --- 1. 杀 main.py 进程 ---
echo [1/6] 杀 main.py 进程...
set FOUND=0
for /f "tokens=2" %%i in ('tasklist /fi "imagename eq pythonw.exe" /fo csv /nh 2^>nul ^| findstr /i "pythonw"') do (
    set PID=%%i
    set PID=!PID:"=!
    echo       杀 PID !PID!
    taskkill /pid !PID! /f >nul 2>&1
    set FOUND=1
)
if !FOUND!==0 echo       (未发现 pythonw.exe)

REM --- 2. 备份 ---
echo.
echo [2/6] 备份 base.py 到 %BACKUP_DIR%...
if not exist "%BACKUP_DIR%" mkdir "%BACKUP_DIR%"
if exist "src\ai_provider\base.py" copy /Y "src\ai_provider\base.py" "%BACKUP_DIR%\base.py.bak" >nul
echo       完成

REM --- 3. 解压补丁 ---
echo.
echo [3/6] 解压 BUG 45 增量包...
if not exist "%PATCH%" (
    echo  [X] 找不到 %PATCH%
    pause
    exit /b 1
)
tar -xzf "%PATCH%" -C "%ROOT%"
if errorlevel 1 (
    echo  [X] 解压失败
    pause
    exit /b 1
)
echo       完成

REM --- 4. 清 __pycache__ ---
echo.
echo [4/6] 清 __pycache__...
for /d /r "%ROOT%\src" %%d in (__pycache__) do @if exist "%%d" rd /s /q "%%d" 2>nul
for /d /r "%ROOT%\tests" %%d in (__pycache__) do @if exist "%%d" rd /s /q "%%d" 2>nul
echo       完成

REM --- 5. 启动 main.py ---
echo.
echo [5/6] 启动 main.py...
if exist ".venv\Scripts\pythonw.exe" (
    start "" ".venv\Scripts\pythonw.exe" "main.py"
    echo       启动命令: .venv\Scripts\pythonw.exe main.py
) else (
    start "" "pythonw.exe" "main.py"
    echo       启动命令: pythonw.exe main.py
)
echo       完成

REM --- 6. 显示前 30 行日志 ---
echo.
echo [6/6] 等待 8 秒后显示日志...
timeout /t 8 /nobreak >nul
if exist "logs\app.log" (
    echo.
    echo  ---- logs\app.log 前 30 行 ----
    powershell -Command "Get-Content 'logs\app.log' -Tail 30"
) else (
    echo  [!] 找不到 logs\app.log
)

echo.
echo ============================================================
echo  BUG 45 v2.5.36 部署完成
echo  验证: 看到 "BUG 45:" 前缀日志说明补丁生效
echo        看到 "AI 分析成功" 数量比之前多说明容错生效
echo ============================================================
echo.
pause
