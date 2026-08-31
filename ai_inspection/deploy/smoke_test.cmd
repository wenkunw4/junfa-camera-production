@echo off
chcp 65001 >nul
cd /d "%~dp0\.."

echo ========================================
echo AI Inspection Smoke Test
echo Time: %date% %time%
echo ========================================

REM [1/5] Check env
echo.
echo [1/5] Check env...
where python >nul 2>&1
if errorlevel 1 (echo   FAIL: Python not found & pause & exit /b 1)
echo   OK Python

REM Check ffmpeg: PATH first, then ./ffmpeg/ffmpeg.exe (v2.4.4+ bundled)
where ffmpeg >nul 2>&1
if not errorlevel 1 goto ffmpeg_ok
if exist "ffmpeg\ffmpeg.exe" goto ffmpeg_ok
echo   FAIL: ffmpeg not found in PATH or ./ffmpeg/ffmpeg.exe & pause & exit /b 1
:ffmpeg_ok
echo   OK ffmpeg

REM [2/5] Load .env
echo.
echo [2/5] Load .env...
if not exist ".env" (echo   FAIL: .env not found & pause & exit /b 1)
for /f "usebackq tokens=1* delims==" %%a in (".env") do (
    if not "%%a"=="" set "%%a=%%b"
)
echo   OK .env loaded

REM [3/5] Feishu ping
echo.
echo [3/5] Feishu ping...
curl -s -X POST "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal" -d "app_id=%FEISHU_APP_ID%&app_secret=%FEISHU_APP_SECRET%" | findstr "tenant_access_token" >nul
if errorlevel 1 (echo   FAIL: Feishu token failed & pause & exit /b 1)
echo   OK Feishu

REM [4/5] Zhipu ping
echo.
echo [4/5] Zhipu ping...
curl -s -X POST "https://open.bigmodel.cn/api/paas/v4/chat/completions" -H "Authorization: Bearer %ZHIPU_KEY_1%" -H "Content-Type: application/json" -d "{\"model\":\"GLM-4.6V\",\"messages\":[{\"role\":\"user\",\"content\":\"hi\"}],\"max_tokens\":5}" | findstr "choices" >nul
if errorlevel 1 (echo   FAIL: Zhipu failed & pause & exit /b 1)
echo   OK Zhipu

REM [5/5] Run inspection
echo.
echo [5/5] Run inspection...
if not exist "logs" mkdir logs
call venv\Scripts\activate.bat
python main.py --once --log-level INFO

echo.
echo ========================================
echo Smoke test done
echo ========================================
pause
