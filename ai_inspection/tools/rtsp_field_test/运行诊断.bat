@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "FIELD_PY="
if exist "python\python.exe" set "FIELD_PY=%CD%\python\python.exe"
if exist "..\python\python.exe" set "FIELD_PY=%CD%\..\python\python.exe"
if defined FIELD_PY goto run
where python >nul 2>nul
if not errorlevel 1 (
  set "FIELD_PY=python"
  goto run
)
echo 请把本文件夹放到巡检安装目录中，与 python、ffmpeg 文件夹同级。
echo 或输入 Python 可执行文件的完整路径：
set /p "FIELD_PY=> "
:run
"%FIELD_PY%" "%~dp0rtsp_field_test.py"
echo.
pause
