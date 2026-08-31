@echo off
REM service_monitor_web.cmd, 2026-07-06

if not exist "D:\ai_inspection\python\python.exe" (
    echo [ERROR] Python not found
    pause
    exit /b 1
)

if not exist "D:\ai_inspection\deploy\service_monitor_web.py" (
    echo [ERROR] service_monitor_web.py not found
    pause
    exit /b 1
)

echo ====================================
echo AI Inspection Service Monitor (Web)
echo Open browser: http://127.0.0.1:8765
echo Press Ctrl+C to stop
echo ====================================
echo.

cd /d D:\ai_inspection\deploy
"D:\ai_inspection\python\python.exe" -u "D:\ai_inspection\deploy\service_monitor_web.py"

echo.
echo [EXIT] code=%errorlevel%
pause
