@echo off
chcp 65001 >nul
cd /d "%~dp0\.."

REM ============================================================
REM AI Inspection - Quick log check (show last 100 lines, no wait)
REM ============================================================

if not exist "logs\app.log" (
    echo   FAIL: logs\app.log not found
    echo   Run deploy\start.cmd first
    pause
    exit /b 1
)

echo ========================================
echo  Last 100 lines of logs\app.log
echo ========================================
echo.

echo [Process]
tasklist /FI "IMAGENAME eq pythonw.exe" 2>NUL | findstr /I "pythonw.exe" >nul
if %ERRORLEVEL% EQU 0 (
    echo   Status: RUNNING
) else (
    echo   Status: STOPPED
)

echo.
echo [Log file info]
dir logs\app.log | findstr "app.log"

echo.
echo [Last 100 lines]
powershell -ExecutionPolicy Bypass -Command "Get-Content -Path 'logs\app.log' -Tail 100 -Encoding UTF8"

echo.
echo ========================================
echo  (For real-time tail, run deploy\tail_log.cmd)
echo ========================================
timeout /t 5 /nobreak >nul
