@echo off
chcp 65001 >nul

REM ============================================================
REM AI Inspection - Status check
REM Shows process status + last 10 log lines
REM Uses delayed expansion to avoid %ERRORLEVEL% inside if block
REM ============================================================

setlocal EnableDelayedExpansion

echo ========================================
echo  AI Inspection Status
echo ========================================
echo.

echo [Process]
set "RUNNING=0"

tasklist /FI "IMAGENAME eq pythonw.exe" 2>NUL | findstr /I "pythonw.exe" >nul
if !ERRORLEVEL! EQU 0 (
    echo   Status: RUNNING
    echo.
    echo   pythonw.exe processes:
    tasklist /FI "IMAGENAME eq pythonw.exe" /FO TABLE 2>NUL
    set "RUNNING=1"
) else (
    tasklist /FI "IMAGENAME eq python.exe" 2>NUL | findstr /I "python.exe" >nul
    if !ERRORLEVEL! EQU 0 (
        echo   Status: RUNNING ^(python.exe^)
        echo.
        echo   python.exe processes:
        tasklist /FI "IMAGENAME eq python.exe" /FO TABLE 2>NUL
        set "RUNNING=1"
    )
)

if !RUNNING! EQU 0 (
    echo   Status: STOPPED
    echo   Run deploy\start.cmd to start
)

echo.
echo [Recent log (last 10 lines)]
if exist "%~dp0..\logs\app.log" (
    powershell -NoProfile -Command "Get-Content '%~dp0..\logs\app.log' -Tail 10 -Encoding UTF8"
) else (
    echo   logs\app.log not found
)

echo.
endlocal
timeout /t 5 /nobreak >nul
