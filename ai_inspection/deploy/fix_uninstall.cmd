@echo off
REM Pure ASCII, no Chinese (王大人 2026-07-03 19:27 拍板: v2.4.40 坑)
REM Right click -> Run as administrator (cmd window stays open)

set INSTALL_DIR=D:\ai_inspection
REM v2.7: service name carries the version; the active one is in
REM deploy\service_name.txt (written by installer/updater). Legacy fallback below.
set SERVICE_NAME=AiInspection
if exist "%~dp0service_name.txt" (
    for /f "usebackq delims=" %%N in ("%~dp0service_name.txt") do set "SERVICE_NAME=%%N"
)

echo ========================================
echo  ai_inspection full uninstaller
echo ========================================
echo.
echo Will remove:
echo   Install dir : %INSTALL_DIR%
echo   Service     : %SERVICE_NAME%
echo   Shortcut    : Desktop\ai_inspection.lnk
echo.
set /p CONFIRM=Type YES to confirm uninstall:
if /i not "%CONFIRM%"=="YES" (
    echo Cancelled
    pause
    exit /b 0
)

echo.
echo [1/4] Stop service...
powershell -NoProfile -Command "try { Stop-Service -Name '%SERVICE_NAME%' -Force -ErrorAction Stop; Write-Host '  Service stopped' } catch { Write-Host '  Service not running or not exist' }"

echo.
echo [2/4] Delete service...
powershell -NoProfile -Command "& cmd /c 'sc.exe delete %SERVICE_NAME%' 2>$null; Write-Host '  Service deleted (or not exist)'"

echo.
echo [3/4] Remove desktop shortcut...
powershell -NoProfile -Command "Remove-Item '$env:USERPROFILE\Desktop\ai_inspection.lnk' -ErrorAction SilentlyContinue; Remove-Item '$env:USERPROFILE\Desktop\SmartCameraInspection.lnk' -ErrorAction SilentlyContinue; Write-Host '  Done'"

echo.
echo [4/4] Remove install directory...
if exist "%INSTALL_DIR%" (
    powershell -NoProfile -Command "Remove-Item '%INSTALL_DIR%' -Recurse -Force -ErrorAction SilentlyContinue; Write-Host '  Removed'"
) else (
    echo   Not exist, skip
)

echo.
echo ========================================
echo  Uninstall complete!
echo ========================================
echo.
powershell -NoProfile -Command "Get-Service -Name '%SERVICE_NAME%' -ErrorAction SilentlyContinue; if (Test-Path '%INSTALL_DIR%') { Write-Host 'WARNING: install dir still exists' } else { Write-Host 'Verified: clean' }"
echo.
pause
