@echo off
REM Pure ASCII, no Chinese (王大人 2026-07-03 拍板: v2.4.40 教训)

"D:\ai_inspection\deploy\nssm.exe" set AiInspection Application "D:\ai_inspection\python\python.exe"
"D:\ai_inspection\deploy\nssm.exe" set AiInspection AppParameters "D:\ai_inspection\deploy\set_env.py"
"D:\ai_inspection\deploy\nssm.exe" set AiInspection AppDirectory "D:\ai_inspection"
"D:\ai_inspection\deploy\nssm.exe" set AiInspection AppStdout "D:\ai_inspection\logs\service.out.log"
"D:\ai_inspection\deploy\nssm.exe" set AiInspection AppStderr "D:\ai_inspection\logs\service.err.log"
"D:\ai_inspection\deploy\nssm.exe" set AiInspection AppStdoutCreationDisposition 4
"D:\ai_inspection\deploy\nssm.exe" set AiInspection AppStderrCreationDisposition 4

"D:\ai_inspection\deploy\nssm.exe" stop AiInspection
timeout /t 3 /nobreak >nul
"D:\ai_inspection\deploy\nssm.exe" start AiInspection
timeout /t 5 /nobreak >nul

sc query AiInspection
echo.
echo === service.out.log ===
type "D:\ai_inspection\logs\service.out.log" 2>nul
echo.
echo === service.err.log ===
type "D:\ai_inspection\logs\service.err.log" 2>nul
echo.
pause
