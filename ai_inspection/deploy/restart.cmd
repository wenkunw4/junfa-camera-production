@echo off
REM Pure ASCII, no Chinese (v2.4.40 lesson: Chinese in .cmd breaks under
REM some console code pages). check_config.py prints Chinese, that is fine.
REM
REM Restart the AiInspection service after a manual config edit.
REM
REM Key point: config.yaml is validated FIRST. If it is broken, nothing is
REM restarted and the currently running service keeps working -- a broken
REM config makes the service "start" fine and then loop on
REM "config load failed", which is invisible from sc query.

setlocal
chcp 65001 >nul

REM --- resolve install dir from this script's own location (no hardcoded drive) ---
for %%I in ("%~dp0..") do set "INSTALL_DIR=%%~fI"
if not defined INSTALL_DIR goto :bad_layout
if "%INSTALL_DIR:~-1%"=="\" goto :bad_layout

REM v2.7: the service name now carries the version (AiInspection_2_7_1),
REM because upgrades install side by side into a new directory. The active
REM name is written to deploy\service_name.txt by the installer/updater.
REM Fall back to the legacy flat name for boxes installed before v2.7.
set "SERVICE_NAME=AiInspection"
if exist "%~dp0service_name.txt" (
    for /f "usebackq delims=" %%N in ("%~dp0service_name.txt") do set "SERVICE_NAME=%%N"
)
set "PY=%INSTALL_DIR%\python\python.exe"
set "NSSM=%INSTALL_DIR%\deploy\nssm.exe"
set "CHECK=%INSTALL_DIR%\deploy\check_config.py"

echo ========================================
echo  AI Inspection - restart service
echo  Install dir: %INSTALL_DIR%
echo ========================================
echo.

REM --- need admin: nssm stop/start requires elevation ---
net session >nul 2>&1
if errorlevel 1 (
    echo Requesting administrator privileges...
    powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b 0
)

for %%F in ("%PY%" "%NSSM%" "%CHECK%") do (
    if not exist %%F (
        echo [ERROR] not found: %%F
        echo         Run this from ^<install_dir^>\deploy\
        pause
        exit /b 1
    )
)

echo [1/3] Checking config.yaml ...
echo.
"%PY%" "%CHECK%"
if errorlevel 1 (
    echo.
    echo ========================================
    echo  Config check FAILED - service NOT restarted
    echo  The running service is untouched.
    echo ========================================
    pause
    exit /b 1
)

echo.
echo [2/3] Restarting %SERVICE_NAME% ...
"%NSSM%" stop "%SERVICE_NAME%"
timeout /t 3 /nobreak >nul
"%NSSM%" start "%SERVICE_NAME%"
timeout /t 5 /nobreak >nul

echo.
echo [3/3] Result
sc query "%SERVICE_NAME%" | findstr /C:"STATE"
echo.
echo --- last 20 lines of logs\app.log ---
powershell -NoProfile -ExecutionPolicy Bypass -Command "if (Test-Path '%INSTALL_DIR%\logs\app.log') { Get-Content '%INSTALL_DIR%\logs\app.log' -Tail 20 -Encoding UTF8 } else { Write-Host '(app.log not created yet)' }"
echo.
echo If STATE is RUNNING and the log shows inspection activity, you are done.
echo If it keeps printing errors, the log above says why.
echo.
pause
exit /b 0

:bad_layout
echo [ERROR] cannot resolve install dir from "%~dp0"
echo         Run restart.cmd from ^<install_dir^>\deploy\
pause
exit /b 1
