@echo off
chcp 65001 >nul
REM ============================================================
REM BUG 35 (Cycle Unify) - deploy + restart script
REM v2.5.26-cycle-unify / TBD commit
REM
REM Supports 3 input layouts (王大人飞书下载自动解压, 文件会拍平):
REM   A) tar.gz in same dir (CWD)         -> tar -xzf
REM   B) flattened dir (D:\飞书\bug35_...\) -> xcopy single files
REM   C) preserved subdir (D:\飞书\ai_inspection\) -> xcopy recursive
REM
REM HARD RULES (7/3 14 BUG king rules):
REM   - 100%% pure ASCII (no Chinese)
REM   - no ^ line continuation
REM   - pause at end
REM ============================================================

echo ========================================
echo  BUG 35 Cycle Unify - Deploy
echo ========================================

REM [1/7] detect install dir
echo.
echo [1/7] Detect install dir...
if exist "D:\ai_inspection\src\inspector.py" (
    set "INSTALL_DIR=D:\ai_inspection"
) else if exist "D:\ai_inspection_v2.4.4_full\ai_inspection\src\inspector.py" (
    set "INSTALL_DIR=D:\ai_inspection_v2.4.4_full\ai_inspection"
) else (
    echo   FAIL: install dir not found & pause & exit /b 1
)
echo   OK install_dir=%INSTALL_DIR%

REM [2/7] detect source layout (3 options)
echo [2/7] Detect source layout...
set "TAR_PATH=%~dp0bug35_cycle_unify_patch_v2.5.26.tar.gz"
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
    echo   OK found subdir layout: %SUBDIR_DIR%
) else (
    echo   FAIL: no source found. Expected one of:
    echo     %TAR_PATH%
    echo     %FLAT_DIR%CHANGELOG.md
    echo     %SUBDIR_DIR%\CHANGELOG.md
    pause
    exit /b 1
)

REM [3/7] backup current main.py
echo [3/7] Backup current main.py...
if not exist "%INSTALL_DIR%\deploy\backup" mkdir "%INSTALL_DIR%\deploy\backup"
if exist "%INSTALL_DIR%\main.py" (
    copy /Y "%INSTALL_DIR%\main.py" "%INSTALL_DIR%\deploy\backup\main.py.bug34.%date:~0,4%%date:~5,2%%date:~8,2%%time:~0,2%%time:~3,2%.bak" >nul
    echo   OK backup saved to deploy\backup\
) else (
    echo   WARN main.py not found, skip backup
)

REM [4/7] copy / extract
echo [4/7] Copy/extract source files...
if "%SRC_MODE%"=="TAR" goto :do_tar
if "%SRC_MODE%"=="FLAT" goto :do_flat
if "%SRC_MODE%"=="SUBDIR" goto :do_subdir
goto :fail

:do_tar
echo   extracting tar.gz...
tar -xzf "%TAR_PATH%" -C "%INSTALL_DIR%"
echo   OK tar extract done
goto :after_copy

:do_flat
echo   copying flattened files...
copy /Y "%FLAT_DIR%main.py" "%INSTALL_DIR%\main.py" >nul
if exist "%FLAT_DIR%tests" (
    if not exist "%INSTALL_DIR%\tests" mkdir "%INSTALL_DIR%\tests"
    xcopy /E /Y /I "%FLAT_DIR%tests\*" "%INSTALL_DIR%\tests\"
)
if exist "%FLAT_DIR%CHANGELOG.md" copy /Y "%FLAT_DIR%CHANGELOG.md" "%INSTALL_DIR%\CHANGELOG.md" >nul
echo   OK flat copy done
goto :after_copy

:do_subdir
echo   copying subdir...
xcopy /E /Y /I "%SUBDIR_DIR%\*" "%INSTALL_DIR%\"
echo   OK subdir copy done
goto :after_copy

:fail
echo   FAIL: unknown SRC_MODE=%SRC_MODE%
pause
exit /b 1

:after_copy

REM [5/7] clean __pycache__
echo [5/7] Clean __pycache__...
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

REM [6/7] restart NSSM
echo [6/7] Restart NSSM service...
nssm status AiInspection >nul 2>&1
if errorlevel 1 (
    echo   NSSM service not running, use start.cmd
    call "%INSTALL_DIR%\deploy\start.cmd"
) else (
    nssm restart AiInspection
    echo   OK AiInspection restarted
)

REM [7/7] tail log
echo [7/7] Tail 30s logs...
timeout /T 5 /NOBREAK >nul
if exist "%INSTALL_DIR%\logs\app.log" (
    powershell -NoProfile -Command "Get-Content '%INSTALL_DIR%\logs\app.log' -Tail 50"
) else (
    echo   WARN app.log not found
)

echo.
echo ========================================
echo  BUG 35 deploy complete
echo  verify: per-point cycles should use _inspect_point_phased
echo  watch: tail_log.cmd
echo ========================================
echo.
pause
