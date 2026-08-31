# fix_ai_inspection.ps1
# 摄像头智能巡检 v2.5.8 — 一键修服务
# 王大人右键 → 用 PowerShell 运行 (管理员)
$ErrorActionPreference = "Stop"

$nssm = "D:\ai_inspection\deploy\nssm.exe"
$py = "D:\ai_inspection\python\python.exe"
$setEnv = "D:\ai_inspection\deploy\set_env.py"
$svc = "AiInspection"

Write-Host "=== 1. 改 NSSM Application ===" -ForegroundColor Cyan
& $nssm set $svc Application $py
if ($LASTEXITCODE -ne 0) { throw "NSSM set Application failed" }
Write-Host "  Application = $py" -ForegroundColor Green

Write-Host "=== 2. 改 NSSM AppParameters ===" -ForegroundColor Cyan
& $nssm set $svc AppParameters $setEnv
if ($LASTEXITCODE -ne 0) { throw "NSSM set AppParameters failed" }
Write-Host "  AppParameters = $setEnv" -ForegroundColor Green

Write-Host "=== 3. 重启服务 ===" -ForegroundColor Cyan
& $nssm restart $svc
Start-Sleep 5

Write-Host "=== 4. 验证服务状态 ===" -ForegroundColor Cyan
Get-Service | Where-Object { $_.Name -like "*AiInspection*" } | Format-Table -AutoSize

Write-Host "=== 完成! ===" -ForegroundColor Green
Write-Host "如果状态是 Running: 完美!" -ForegroundColor Green
Write-Host "如果还是 Paused: 看 D:\ai_inspection\logs\app.log -Tail 30" -ForegroundColor Yellow
