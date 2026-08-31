@echo off
chcp 65001 >nul
REM ============================================================
REM BUG 34 (Simplify Write) - deploy + restart script
REM v2.5.25-simplify-write / commit d05d241
REM
REM Supports 3 input layouts (王大人飞书下载自动解压, 文件会拍平):
REM   A) tar.gz in same dir (CWD)         -> tar -xzf
REM   B) flattened dir (D:\飞书\bug34_...\) -> xcopy single files
REM   C) preserved subdir (D:\飞书\ai_inspection\) -> xcopy recursive
REM
REM HARD RULES (7/3 14 BUG king rules):
REM   - 100%% pure ASCII (no Chinese)
REM   - no ^ line continuation
REM   - pause at end
REM ============================================================

echo ========================================
echo  BUG 34 Simplify Write - Deploy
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
REM %~dp0 is the dir where this cmd lives
REM 1) TAR     = %~dp0bug34_simplify_write_patch_v2.5.25.tar.gz
REM 2) FLAT    = %~dp0  contains CHANGELOG.md, inspector.py, test_*.py, deploy_bug34.cmd
REM                (王大人飞书自动解压拍平, cmd 也在拍平目录里)
REM 3) SUBDIR  = %~dp0ai_inspection\  contains preserved subdir structure
echo [2/7] Detect source layout...
set "TAR_PATH=%~dp0bug34_simplify_write_patch_v2.5.25.tar.gz"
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

REM [3/7] backup
echo [3/7] Backup current inspector.py...
if not exist "%INSTALL_DIR%\deploy\backup" mkdir "%INSTALL_DIR%\deploy\backup"
if exist "%INSTALL_DIR%\src\inspector.py" (
    copy /Y "%INSTALL_DIR%\src\inspector.py" "%INSTALL_DIR%\deploy\backup\inspector.py.bug33.%date:~0,4%%date:~5,2%%date:~8,2%%time:~0,2%%time:~3,2%.bak" >nul
    echo   OK backup saved to deploy\backup\
) else (
    echo   WARN inspector.py not found, skip backup
)

REM [4/7] copy / extract
echo [4/7] Copy/extract source files...
if "%SRC_MODE%"=="TAR" goto :do_tar
if "%SRC_MODE%"=="FLAT" goto :do_flat
if "%SRC_MODE%"=="SUBDIR" goto :do_subdir
goto :fail

:do_tar
where tar >nul 2>&1
if errorlevel 1 goto :do_tar_python
tar -xzf "%TAR_PATH%" -C "%INSTALL_DIR%"
if errorlevel 1 (
    echo   tar -xzf failed, try Python tarfile
    goto :do_tar_python
)
echo   OK tar -xzf extracted to %INSTALL_DIR%
goto :after_copy

:do_tar_python
where python >nul 2>&1
if errorlevel 1 (
    echo   FAIL: tar and python both missing
    pause
    exit /b 1
)
python -c "import tarfile; t=tarfile.open(r'%TAR_PATH%','r:gz'); t.extractall(r'%INSTALL_DIR%')"
echo   OK python tarfile extracted
goto :after_copy

:do_flat
echo   copy CHANGELOG.md ...
copy /Y "%FLAT_DIR%CHANGELOG.md" "%INSTALL_DIR%\CHANGELOG.md" >nul
echo   copy src\inspector.py ...
if not exist "%INSTALL_DIR%\src" mkdir "%INSTALL_DIR%\src"
copy /Y "%FLAT_DIR%inspector.py" "%INSTALL_DIR%\src\inspector.py" >nul
echo   copy tests\test_bug34_simplify_write.py ...
if not exist "%INSTALL_DIR%\tests" mkdir "%INSTALL_DIR%\tests"
copy /Y "%FLAT_DIR%test_bug34_simplify_write.py" "%INSTALL_DIR%\tests\test_bug34_simplify_write.py" >nul
echo   copy tests\test_bug27_phased_concurrent.py ...
copy /Y "%FLAT_DIR%test_bug27_phased_concurrent.py" "%INSTALL_DIR%\tests\test_bug27_phased_concurrent.py" >nul
echo   copy deploy\deploy_bug34.cmd ...
if not exist "%INSTALL_DIR%\deploy" mkdir "%INSTALL_DIR%\deploy"
copy /Y "%FLAT_DIR%deploy_bug34.cmd" "%INSTALL_DIR%\deploy\deploy_bug34.cmd" >nul
echo   OK flat-dir copy done
goto :after_copy

:do_subdir
echo   xcopy recursive from %SUBDIR_DIR% to %INSTALL_DIR% ...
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
echo  BUG 34 deploy complete
echo  verify: stage 3 should NOT call get_latest / decide / _execute_action
echo  watch: tail_log.cmd
echo ========================================
echo.
pause
