@echo off
REM install_monitor.cmd, 2026-07-06
REM Register AiMonitor as Windows service + auto-create desktop shortcut
REM Run as Administrator

set NSSM=D:\build\ai_inspection\installer\deploy\nssm.exe
set PYTHON=D:\ai_inspection\python\python.exe
set SCRIPT=D:\ai_inspection\deploy\service_monitor_web.py
set ROOT=D:\ai_inspection
set LOGS=D:\ai_inspection\logs
set SVCNAME=AiMonitor

echo ====================================
echo Register AiMonitor service
echo ====================================
echo.

if not exist "%NSSM%" (
    echo [ERROR] nssm not found: %NSSM%
    pause
    exit /b 1
)

if not exist "%PYTHON%" (
    echo [ERROR] Python not found: %PYTHON%
    pause
    exit /b 1
)

if not exist "%SCRIPT%" (
    echo [ERROR] script not found: %SCRIPT%
    pause
    exit /b 1
)

if not exist "%LOGS%" mkdir "%LOGS%"

echo [1/7] Stop existing service...
"%NSSM%" stop %SVCNAME% >nul 2>&1
"%NSSM%" remove %SVCNAME% confirm >nul 2>&1

echo [2/7] Install service...
"%NSSM%" install %SVCNAME% "%PYTHON%"
if errorlevel 1 (
    echo [ERROR] install failed
    pause
    exit /b 1
)

echo [3/7] Set parameters...
"%NSSM%" set %SVCNAME% AppParameters "%SCRIPT%"
"%NSSM%" set %SVCNAME% AppDirectory "%ROOT%"
"%NSSM%" set %SVCNAME% DisplayName "AI Inspection Service Monitor"
"%NSSM%" set %SVCNAME% Description "Web UI for AiInspection (http://127.0.0.1:8765)"
"%NSSM%" set %SVCNAME% Start SERVICE_AUTO_START
"%NSSM%" set %SVCNAME% AppStdout "%LOGS%\monitor.out.log"
"%NSSM%" set %SVCNAME% AppStderr "%LOGS%\monitor.err.log"
"%NSSM%" set %SVCNAME% AppStdoutCreationDisposition 4
"%NSSM%" set %SVCNAME% AppStderrCreationDisposition 4
"%NSSM%" set %SVCNAME% AppRotateFiles 1
"%NSSM%" set %SVCNAME% AppRotateBytes 10485760

echo [4/7] Start service...
"%NSSM%" start %SVCNAME%
if errorlevel 1 (
    echo [ERROR] start failed
    pause
    exit /b 1
)

echo [5/7] Wait 3 seconds for startup...
timeout /t 3 /nobreak >nul

echo [6/7] Create desktop shortcuts (via create_shortcut.ps1)...
powershell -NoProfile -ExecutionPolicy Bypass -File "%ROOT%\deploy\create_shortcut.ps1"
if errorlevel 1 (
    echo   [WARN] shortcut creation failed, you can create them manually
)

echo [7/7] Verify status...
"%NSSM%" status %SVCNAME%

echo.
echo ====================================
echo SUCCESS!
echo.
echo   Open browser: http://127.0.0.1:8765
echo   Or double-click desktop: AI-inspection-monitor.lnk
echo.
echo Now you can close the cmd window.
echo The monitor will keep running in background.
echo ====================================
echo.

pause
