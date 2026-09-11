@echo off
REM Pure ASCII, no Chinese (v2.4.40 lesson: Chinese in .cmd breaks under
REM some console code pages). Python scripts print Chinese, that is fine.
REM
REM Manual upgrade: apply a local package zip without waiting for the
REM Feishu release table. This is the FIRST-HOP tool -- v2.6 boxes have no
REM upgrade poller, so v2.6 -> v2.7 must be delivered by hand, either by
REM re-running the installer EXE or with this script.
REM
REM Usage:  apply_update.cmd <path-to-pkg.zip> <version>
REM Example: apply_update.cmd D:\pkg\ai_inspection_2.7.1.zip 2.7.1
REM
REM It unpacks into <install_dir>\updates\<version>\payload then hands off
REM to apply_update.py, which does the real work (gates, service swap,
REM rollback). Everything is logged to logs\update.log.

setlocal
chcp 65001 >nul

if "%~2"=="" goto :usage

for %%I in ("%~dp0..") do set "INSTALL_DIR=%%~fI"
if not defined INSTALL_DIR goto :bad_layout

set "PKG=%~f1"
set "VER=%~2"
set "PY=%INSTALL_DIR%\python\python.exe"
set "WORK=%INSTALL_DIR%\updates\%VER%"

if not exist "%PKG%" (
    echo [ERROR] package not found: %PKG%
    pause
    exit /b 1
)
if not exist "%PY%" (
    echo [ERROR] not found: %PY%
    echo         Run this from ^<install_dir^>\deploy\
    pause
    exit /b 1
)

REM --- need admin: nssm stop/start/remove requires elevation ---
net session >nul 2>&1
if errorlevel 1 (
    echo Requesting administrator privileges...
    powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath '%~f0' -ArgumentList '%PKG%','%VER%' -Verb RunAs"
    exit /b 0
)

echo ========================================
echo  AI Inspection - manual upgrade
echo  Install dir: %INSTALL_DIR%
echo  Package    : %PKG%
echo  Version    : %VER%
echo ========================================
echo.

echo [1/2] Unpacking ...
if exist "%WORK%\payload" rd /s /q "%WORK%\payload"
mkdir "%WORK%\payload" 2>nul
"%PY%" -c "import zipfile,sys; zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])" "%PKG%" "%WORK%\payload"
if errorlevel 1 (
    echo [ERROR] unpack failed
    pause
    exit /b 1
)

REM The updater must live OUTSIDE the tree it is about to replace.
copy /y "%WORK%\payload\deploy\apply_update.py" "%WORK%\apply_update.py" >nul 2>&1
if not exist "%WORK%\apply_update.py" (
    for /d %%D in ("%WORK%\payload\*") do (
        if exist "%%D\deploy\apply_update.py" copy /y "%%D\deploy\apply_update.py" "%WORK%\apply_update.py" >nul
    )
)
if not exist "%WORK%\apply_update.py" (
    echo [ERROR] apply_update.py not found inside the package
    pause
    exit /b 1
)

echo.
echo [2/2] Running updater ...
echo.
"%PY%" "%WORK%\apply_update.py" --install-dir "%INSTALL_DIR%" --version "%VER%"
set "RC=%ERRORLEVEL%"

echo.
if "%RC%"=="0" (
    echo ========================================
    echo  Upgrade OK. Old service removed, old dir kept for rollback.
    echo ========================================
) else (
    echo ========================================
    echo  Upgrade FAILED - see logs\update.log
    echo  The old service was rolled back if it had been stopped.
    echo ========================================
)
pause
exit /b %RC%

:usage
echo Usage: apply_update.cmd ^<path-to-pkg.zip^> ^<version^>
echo Example: apply_update.cmd D:\pkg\ai_inspection_2.7.1.zip 2.7.1
pause
exit /b 1

:bad_layout
echo [ERROR] cannot resolve install dir from "%~dp0"
echo         Run apply_update.cmd from ^<install_dir^>\deploy\
pause
exit /b 1
