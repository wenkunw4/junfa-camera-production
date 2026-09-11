@echo off
REM Pure ASCII, no Chinese (Wang 2026-07-03 19:15 pitfall v2.4.40)
REM v2.5.29b: Simplify PowerShell calls (avoid double-quote parse issues in cmd)
REM v2.6.1: INSTALL_DIR is derived from this script's own location instead of
REM         being hardcoded to D:\ai_inspection. Some field machines have no D
REM         drive and are installed to E: or C:; the hardcoded value left the
REM         real install dir behind, and on a machine that had BOTH D: and E:
REM         it deleted an unrelated D:\ai_inspection.

REM ---------------------------------------------------------------
REM Resolve install dir, then re-launch from TEMP.
REM This script lives in <install_dir>\deploy\, so step [5/6] deletes
REM the script out from under the running cmd.exe; cmd re-opens the
REM batch file between commands and dies mid-run if it is gone.
REM Running the copy in TEMP keeps the tail of the script readable.
REM AI_UNINST_DIR carries the resolved path into the child process.
REM ---------------------------------------------------------------
if defined AI_UNINST_DIR goto main

for %%I in ("%~dp0..") do set "AI_UNINST_DIR=%%~fI"

if not defined AI_UNINST_DIR (
    echo ERROR: cannot resolve install dir from "%~dp0"
    echo Run uninstall.cmd from ^<install_dir^>\deploy\
    pause
    exit /b 1
)
REM %%~fI keeps a trailing backslash only for a drive root (E:\).
REM Deleting a whole drive is never what we want -- refuse loudly.
if "%AI_UNINST_DIR:~-1%"=="\" (
    echo ERROR: install dir resolved to a drive root: %AI_UNINST_DIR%
    echo Refusing to continue. Run uninstall.cmd from ^<install_dir^>\deploy\
    pause
    exit /b 1
)

copy /y "%~f0" "%TEMP%\ai_inspection_uninstall.cmd" >nul 2>&1
if errorlevel 1 goto main
REM Launch + exit must stay on ONE line: cmd re-opens the batch file
REM between lines, and by then the child has deleted this copy of it.
cmd /c ""%TEMP%\ai_inspection_uninstall.cmd"" & exit /b

:main
set "INSTALL_DIR=%AI_UNINST_DIR%"
REM v2.7: service name carries the version; the active one is in
REM deploy\service_name.txt (written by installer/updater). Legacy fallback below.
set SERVICE_NAME=AiInspection
if exist "%~dp0service_name.txt" (
    for /f "usebackq delims=" %%N in ("%~dp0service_name.txt") do set "SERVICE_NAME=%%N"
)

echo ========================================
echo  ai_inspection uninstaller v2.6.3
echo ========================================
echo.
echo Will remove:
echo   - Install dir: %INSTALL_DIR%
echo   - Windows service: %SERVICE_NAME%
echo   - WEBUI monitor (port 8765)
echo   - Desktop shortcuts (English + Chinese names)
echo.
set /p CONFIRM=Confirm uninstall? (yes/no):
if /i not "%CONFIRM%"=="yes" (
    echo Cancelled
    pause
    exit /b 0
)

echo.
echo [1/6] Kill python processes...
taskkill /F /IM python.exe >nul 2>&1
taskkill /F /IM pythonw.exe >nul 2>&1
timeout /t 2 /nobreak >nul
echo   Done

echo.
echo [2/6] Kill WEBUI service_monitor_web process...
powershell -NoProfile -ExecutionPolicy Bypass -Command "Get-Process service_monitor_web -ErrorAction SilentlyContinue | Stop-Process -Force; Write-Host '   Done'"
timeout /t 2 /nobreak >nul

echo.
echo [3/6] Stop + delete service...
sc stop "%SERVICE_NAME%" >nul 2>&1
timeout /t 3 /nobreak >nul
sc delete "%SERVICE_NAME%" >nul 2>&1
echo   Done (or service not exist)

echo.
echo [4/6] Remove desktop shortcuts...
powershell -NoProfile -ExecutionPolicy Bypass -Command "Get-ChildItem $env:USERPROFILE\Desktop -Filter *.lnk -ErrorAction SilentlyContinue | Where-Object { $_.Name -match 'inspection|monitor|cam' } | Remove-Item -Force -ErrorAction SilentlyContinue; Write-Host '   Done'"

echo.
echo [5/6] Remove install dir...
REM Step out of the tree first: cmd holds a handle on its own working
REM directory, and rd /S cannot remove a directory it is sitting in.
cd /d "%SystemDrive%\"
if exist "%INSTALL_DIR%" (
    rd /S /Q "%INSTALL_DIR%" >nul 2>&1
    if exist "%INSTALL_DIR%" (
        echo   rd failed, trying PowerShell Remove-Item...
        powershell -NoProfile -ExecutionPolicy Bypass -Command "Remove-Item '%INSTALL_DIR%' -Recurse -Force -ErrorAction SilentlyContinue; Write-Host '   Done (PowerShell)'"
        if exist "%INSTALL_DIR%" (
            echo   WARNING: install dir still exists, manually delete or check AV lock
        )
    ) else (
        echo   Done (rd)
    )
) else (
    echo   Not exist, skip
)

echo.
echo ========================================
echo  Uninstall complete
echo ========================================
echo Verification:
sc query "%SERVICE_NAME%" >nul 2>&1
if errorlevel 1 (
    echo   - Service: OK, removed (or not exist)
) else (
    echo   - Service: WARNING still exists
)
if exist "%INSTALL_DIR%" (
    echo   - Install dir: STILL EXISTS
) else (
    echo   - Install dir: OK, removed
)
echo.
pause
