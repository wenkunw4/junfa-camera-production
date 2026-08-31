@echo off
chcp 65001 >nul

REM ============================================================
REM AI Inspection - Stop script
REM Kills all pythonw.exe / python.exe processes
REM ============================================================

echo ========================================
echo  Stopping AI Inspection Scheduler...
echo ========================================

set "KILLED=0"

REM [1] Try wmic first (works on Win 10 < 21H1)
for /f "tokens=2 delims=," %%P in ('
    wmic process where "name='pythonw.exe'" get processid 2^>nul
') do (
    if not "%%P"=="" if not "%%P"=="ProcessId" if not "%%P"=="Node" (
        echo   Killing pythonw.exe PID %%P...
        taskkill /F /PID %%P >nul 2>&1
        set "KILLED=1"
    )
)

for /f "tokens=2 delims=," %%P in ('
    wmic process where "name='python.exe'" get processid 2^>nul
') do (
    if not "%%P"=="" if not "%%P"=="ProcessId" if not "%%P"=="Node" (
        echo   Killing python.exe PID %%P...
        taskkill /F /PID %%P >nul 2>&1
        set "KILLED=1"
    )
)

REM [2] Fallback: PowerShell Get-Process (works on Win 10 21H1+)
if "%KILLED%"=="0" (
    echo   Trying PowerShell fallback...
    for /f "delims=" %%P in ('
        powershell -NoProfile -Command "(Get-Process -Name pythonw,python -ErrorAction SilentlyContinue).Id" 2^>nul
    ') do (
        if not "%%P"=="" (
            echo   Killing PID %%P...
            taskkill /F /PID %%P >nul 2>&1
            set "KILLED=1"
        )
    )
)

if "%KILLED%"=="0" (
    echo   No AI Inspection process found.
) else (
    echo.
    echo ========================================
    echo  Stopped.
    echo ========================================
)

timeout /t 3 /nobreak >nul
