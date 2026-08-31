@echo off
chcp 65001 >nul
cd /d "%~dp0\.."

REM ============================================================
REM AI Inspection - Real-time log viewer
REM Tails logs\app.log using PowerShell Get-Content -Wait
REM ============================================================

if not exist "logs\app.log" (
    echo   FAIL: logs\app.log not found
    echo   Run deploy\start.cmd first
    echo.
    echo   Log location: %CD%\logs\app.log
    pause
    exit /b 1
)

echo ========================================
echo  Tailing logs\app.log (Ctrl+C to stop)
echo  File: %CD%\logs\app.log
echo ========================================
echo.

powershell -ExecutionPolicy Bypass -Command "Get-Content -Path 'logs\app.log' -Tail 30 -Wait -Encoding UTF8"
