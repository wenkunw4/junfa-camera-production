@echo off
chcp 65001 >nul
cd /d "%~dp0\.."

REM ============================================================
REM AI Inspection - Background start script (v2.4.25)
REM Uses PowerShell Start-Process to detach from parent console
REM pythonw.exe runs in its own session - survives cmd close
REM Logs to logs\app.log and logs\app.stdout.log
REM ============================================================

echo ========================================
echo  AI Inspection - Background Start
echo ========================================

REM [1/4] Check Python
echo.
echo [1/4] Check Python...
where python >nul 2>&1
if errorlevel 1 (echo   FAIL: Python not found & exit /b 1)
echo   OK Python

REM [2/4] Check ffmpeg
echo [2/4] Check ffmpeg...
where ffmpeg >nul 2>&1
if not errorlevel 1 goto ffmpeg_ok
if exist "ffmpeg\ffmpeg.exe" goto ffmpeg_ok
echo   FAIL: ffmpeg not found & exit /b 1
:ffmpeg_ok
echo   OK ffmpeg

REM [3/4] Load .env
echo [3/4] Load .env...
if not exist ".env" (echo   FAIL: .env not found & exit /b 1)
for /f "usebackq tokens=1* delims==" %%a in (".env") do (
    if not "%%a"=="" set "%%a=%%b"
)
echo   OK .env loaded

REM [3.5/4] Clear __pycache__ to avoid stale .pyc (v2.4.40+ fix: stale pyc issue)
echo [3.5/4] Clear __pycache__...
powershell -ExecutionPolicy Bypass -Command "Get-ChildItem -Path '.' -Filter '__pycache__' -Recurse -Directory -ErrorAction SilentlyContinue | Remove-Item -Recurse -Force; 'OK __pycache__ cleared' | Out-String | Write-Host"
if errorlevel 1 echo   WARN: __pycache__ clear failed (continuing)

REM [4/4] Start in background (PowerShell Start-Process -WindowStyle Hidden)
echo [4/4] Start in background (detached)...
if not exist "logs" mkdir logs
call venv\Scripts\activate.bat

REM PowerShell single-line command (NO ^ line continuation - that's CMD syntax!)
powershell -ExecutionPolicy Bypass -Command "Start-Process -FilePath 'venv\Scripts\pythonw.exe' -ArgumentList 'main.py','--log-level','INFO' -WorkingDirectory '%CD%' -WindowStyle Hidden -RedirectStandardOutput 'logs\app.stdout.log' -RedirectStandardError 'logs\app.stderr.log'"

REM Wait a moment for startup
timeout /t 3 /nobreak >nul

echo.
echo ========================================
echo  Started in background!
echo ========================================
echo  Process:    pythonw.exe (detached)
echo  Log file:   logs\app.log
echo  Stdout log: logs\app.stdout.log
echo.
echo  Stop:       deploy\stop.cmd
echo  View log:   deploy\tail_log.cmd
echo  Status:     deploy\status.cmd
echo ========================================
echo  You can close this cmd window now.
echo  The process will keep running.
echo ========================================
timeout /t 5 /nobreak >nul
