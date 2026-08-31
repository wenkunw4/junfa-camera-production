@echo off
REM Pure ASCII, no Chinese (Wang 2026-07-03 19:15 pitfall v2.4.40)
REM v2.5.29b: Simplify PowerShell calls (avoid double-quote parse issues in cmd)

set INSTALL_DIR=D:\ai_inspection
set SERVICE_NAME=AiInspection

echo ========================================
echo  ai_inspection uninstaller v2.5.29b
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
