@echo off
chcp 65001 >nul
REM ============================================================
REM BUG 33 (Feishu Filter) - deploy + restart script
REM v2.5.24-feishu-filter / commit 955a5e6
REM
REM Steps:
REM   1) backup current src/feishu_business.py
REM   2) extract tar to project root
REM   3) clean __pycache__
REM   4) restart NSSM service AiInspection
REM   5) tail 30s logs
REM
REM HARD RULES (7/3 14 BUG king rules):
REM   - 100%% pure ASCII (no Chinese)
REM   - no ^ line continuation
REM   - pause at end
REM ============================================================

echo ========================================
echo  BUG 33 Feishu Filter - Deploy
echo ========================================

REM [1/6] detect install dir
echo.
echo [1/6] Detect install dir...
if exist "D:\ai_inspection\src\feishu_business.py" (
    set "INSTALL_DIR=D:\ai_inspection"
) else if exist "D:\ai_inspection_v2.4.4_full\ai_inspection\src\feishu_business.py" (
    set "INSTALL_DIR=D:\ai_inspection_v2.4.4_full\ai_inspection"
) else (
    echo   FAIL: install dir not found & pause & exit /b 1
)
echo   OK install_dir=%INSTALL_DIR%

REM [2/6] backup
echo [2/6] Backup current feishu_business.py...
if not exist "%INSTALL_DIR%\deploy\backup" mkdir "%INSTALL_DIR%\deploy\backup"
if exist "%INSTALL_DIR%\src\feishu_business.py" (
    copy /Y "%INSTALL_DIR%\src\feishu_business.py" "%INSTALL_DIR%\deploy\backup\feishu_business.py.bug32.%date:~0,4%%date:~5,2%%date:~8,2%%time:~0,2%%time:~3,2%.bak" >nul
    echo   OK backup saved to deploy\backup\
) else (
    echo   WARN feishu_business.py not found, skip backup
)

REM [3/6] extract tar
echo [3/6] Extract bug33 tar...
where tar >nul 2>&1
if errorlevel 1 (
    echo   tar not in PATH, use Python tarfile
    where python >nul 2>&1
    if errorlevel 1 (echo   FAIL: tar or python not found & pause & exit /b 1)
    python -c "import tarfile; tarfile.open(r'%~dp0bug33_feishu_filter_patch_v2.5.24.tar.gz','r:gz').extractall(r'%INSTALL_DIR%')"
) else (
    tar -xzf "%~dp0bug33_feishu_filter_patch_v2.5.24.tar.gz" -C "%INSTALL_DIR%"
)
echo   OK extracted

REM [4/6] clean __pycache__
echo [4/6] Clean __pycache__...
if exist "%INSTALL_DIR%\src\__pycache__" (
    rmdir /S /Q "%INSTALL_DIR%\src\__pycache__"
    echo   OK cleared src\__pycache__
)
if exist "%INSTALL_DIR%\tests\__pycache__" (
    rmdir /S /Q "%INSTALL_DIR%\tests\__pycache__"
    echo   OK cleared tests\__pycache__
)

REM [5/6] restart NSSM
echo [5/6] Restart NSSM service...
nssm status AiInspection >nul 2>&1
if errorlevel 1 (
    echo   NSSM service not running, use start.cmd
    call "%INSTALL_DIR%\deploy\start.cmd"
) else (
    nssm restart AiInspection
    echo   OK AiInspection restarted
)

REM [6/6] tail log
echo [6/6] Tail 30s logs...
timeout /T 5 /NOBREAK >nul
if exist "%INSTALL_DIR%\logs\app.log" (
    powershell -NoProfile -Command "Get-Content '%INSTALL_DIR%\logs\app.log' -Tail 50"
) else (
    echo   WARN app.log not found
)

echo.
echo ========================================
echo  BUG 33 deploy complete
echo  verify: get_latest should be ~500ms not 60s timeout
echo  watch: tail_log.cmd
echo ========================================
echo.
pause
