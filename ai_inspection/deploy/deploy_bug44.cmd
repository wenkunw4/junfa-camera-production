@echo off
chcp 65001 >nul
REM ============================================================
REM BUG 44 (Executor + Misfire Grace) - deploy + restart script
REM v2.5.35-executor-misfire / commit 00460f5
REM
REM Steps:
REM   1) backup current main.py
REM   2) extract tar to project root (preserves subdir)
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
echo  BUG 44 Executor + Misfire Grace - Deploy
echo ========================================

REM [1/6] detect install dir
echo.
echo [1/6] Detect install dir...
if exist "D:\ai_inspection\src\inspector.py" (
    set "INSTALL_DIR=D:\ai_inspection"
) else if exist "D:\ai_inspection_v2.4.4_full\ai_inspection\src\inspector.py" (
    set "INSTALL_DIR=D:\ai_inspection_v2.4.4_full\ai_inspection"
) else if exist "F:\ai_inspection\src\inspector.py" (
    set "INSTALL_DIR=F:\ai_inspection"
) else if exist "E:\ai_inspection\src\inspector.py" (
    set "INSTALL_DIR=E:\ai_inspection"
) else (
    echo   FAIL: install dir not found
    pause
    exit /b 1
)
echo   OK install_dir=%INSTALL_DIR%

REM [2/6] detect source layout
echo [2/6] Detect source layout...
set "TAR_PATH=%~dp0bug44_executor_misfire_patch_v2.5.35.tar.gz"
set "FLAT_DIR=%~dp0"
set "SUBDIR_DIR=%~dp0ai_inspection"
set "SRC_MODE="

if exist "%TAR_PATH%" (
    set "SRC_MODE=TAR"
    echo   OK found tar.gz: %TAR_PATH%
) else if exist "%FLAT_DIR%CHANGELOG.md" (
    set "SRC_MODE=FLAT"
    echo   OK found flattened dir: %FLAT_DIR%
) else if exist "%SUBDIR_DIR%\CHANGELOG.md" (
    set "SRC_MODE=SUBDIR"
    echo   OK found subdir: %SUBDIR_DIR%
) else (
    echo   FAIL: no source layout detected
    echo   expected: %TAR_PATH% OR %FLAT_DIR%CHANGELOG.md OR %SUBDIR_DIR%\CHANGELOG.md
    pause
    exit /b 1
)

REM [3/6] backup + extract
echo.
echo [3/6] Backup + extract...
if exist "%INSTALL_DIR%\main.py" (
    copy /Y "%INSTALL_DIR%\main.py" "%INSTALL_DIR%\main.py.bak" >nul
    echo   OK backed up main.py
)

if "%SRC_MODE%"=="TAR" goto :extract_tar
if "%SRC_MODE%"=="FLAT" goto :extract_flat
if "%SRC_MODE%"=="SUBDIR" goto :extract_subdir
goto :fail

:extract_tar
echo   Extracting tar.gz with Python...
python -c "import tarfile; tarfile.open(r'%TAR_PATH%').extractall(r'%INSTALL_DIR%')"
if errorlevel 1 (
    echo   FAIL: tar extract failed
    pause
    exit /b 1
)
echo   OK tar extracted
goto :after_copy

:extract_flat
copy /Y "%FLAT_DIR%main.py" "%INSTALL_DIR%\main.py" >nul
if exist "%FLAT_DIR%tests" xcopy /Y /E /I "%FLAT_DIR%tests" "%INSTALL_DIR%\tests" >nul
if exist "%FLAT_DIR%deploy" xcopy /Y /E /I "%FLAT_DIR%deploy" "%INSTALL_DIR%\deploy" >nul
echo   OK flattened copy done
goto :after_copy

:extract_subdir
xcopy /Y /E /I "%SUBDIR_DIR%" "%INSTALL_DIR%" >nul
echo   OK subdir copy done
goto :after_copy

:fail
echo   FAIL: unknown SRC_MODE=%SRC_MODE%
pause
exit /b 1

:after_copy

REM [4/6] clean __pycache__
echo [4/6] Clean __pycache__...
if exist "%INSTALL_DIR%\__pycache__" (
    rmdir /S /Q "%INSTALL_DIR%\__pycache__"
    echo   OK cleared __pycache__
)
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
echo  BUG 44 deploy complete
echo  verify: 26 add_job should all trigger in next cycle
echo  watch: tail_log.cmd
echo ========================================
echo.
pause
