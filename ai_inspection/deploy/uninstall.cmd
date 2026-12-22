@echo off
REM Pure ASCII, no Chinese (Wang 2026-07-03 19:15 pitfall v2.4.40)
REM v2.5.29b: Simplify PowerShell calls (avoid double-quote parse issues in cmd)
REM v2.6.1: INSTALL_DIR is derived from this script's own location instead of
REM         being hardcoded to D:\ai_inspection. Some field machines have no D
REM         drive and are installed to E: or C:; the hardcoded value left the
REM         real install dir behind, and on a machine that had BOTH D: and E:
REM         it deleted an unrelated D:\ai_inspection.

REM ---------------------------------------------------------------
REM Resolve install dir, then re-launch from TEMP.
REM This script lives in <install_dir>\deploy\, so step [5/6] deletes
REM the script out from under the running cmd.exe; cmd re-opens the
REM batch file between commands and dies mid-run if it is gone.
REM Running the copy in TEMP keeps the tail of the script readable.
REM AI_UNINST_DIR carries the resolved path into the child process.
REM ---------------------------------------------------------------
if defined AI_UNINST_DIR goto main

for %%I in ("%~dp0..") do set "AI_UNINST_DIR=%%~fI"

if not defined AI_UNINST_DIR (
    echo ERROR: cannot resolve install dir from "%~dp0"
    echo Run uninstall.cmd from ^<install_dir^>\deploy\
    pause
    exit /b 1
)
REM %%~fI keeps a trailing backslash only for a drive root (E:\).
REM Deleting a whole drive is never what we want -- refuse loudly.
if "%AI_UNINST_DIR:~-1%"=="\" (
    echo ERROR: install dir resolved to a drive root: %AI_UNINST_DIR%
    echo Refusing to continue. Run uninstall.cmd from ^<install_dir^>\deploy\
    pause
    exit /b 1
)

copy /y "%~f0" "%TEMP%\ai_inspection_uninstall.cmd" >nul 2>&1
if errorlevel 1 exit /b 1
REM Launch + exit must stay on ONE line: cmd re-opens the batch file
REM between lines, and by then the child has deleted this copy of it.
cmd /c ""%TEMP%\ai_inspection_uninstall.cmd"" & exit /b

:main
set "INSTALL_DIR=%AI_UNINST_DIR%"
if "%INSTALL_DIR:~-1%"=="\" exit /b 1
echo ========================================
echo  ai_inspection uninstaller
echo ========================================
echo.
echo Will remove:
echo   - Install dir: %INSTALL_DIR%
echo   - Windows services belonging to this install directory
echo.
set /p CONFIRM=Confirm uninstall? (yes/no):
if /i not "%CONFIRM%"=="yes" (
    echo Cancelled
    pause
    exit /b 0
)

echo.
echo [1/2] Stop and remove Windows services for this install...
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%INSTALL_DIR%\deploy\uninstall_services.ps1" -InstallDir "%INSTALL_DIR%"
if errorlevel 1 (
    echo ERROR: service removal failed. Install files have been retained.
    pause
    exit /b 1
)

echo.
echo [2/2] Remove install dir...
cd /d "%SystemDrive%\"
if exist "%INSTALL_DIR%" rd /S /Q "%INSTALL_DIR%"
if exist "%INSTALL_DIR%" (
    echo ERROR: install directory still exists.
    pause
    exit /b 1
)

echo.
echo ========================================
echo  Uninstall complete
echo ========================================
echo.
pause
