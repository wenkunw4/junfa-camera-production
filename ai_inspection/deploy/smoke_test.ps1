# 一键冒烟测试脚本（Windows PowerShell）
# 用途：验证飞书读 + 智谱 AI + RTSP 拉流 + 飞书写 完整链路
# 王大人专用 - 监控室 Windows 电脑部署后第一次跑

$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location "$ScriptDir\.."
$Root = (Get-Location).Path

Write-Host "========================================" -ForegroundColor Cyan
Write-Host "AI 视频智能巡检 - 冒烟测试 (Windows)" -ForegroundColor Cyan
Write-Host "时间: $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')" -ForegroundColor Cyan
Write-Host "工作目录: $Root" -ForegroundColor Cyan
Write-Host "========================================" -ForegroundColor Cyan

# ─── Step 1: 检查环境 ─────────────────────────────
Write-Host ""
Write-Host "[1/5] 检查环境..." -ForegroundColor Yellow

# 检查 Python
try {
    $pyVersion = python --version 2>&1
    Write-Host "  ✅ Python: $pyVersion" -ForegroundColor Green
} catch {
    Write-Host "  ❌ Python 未安装" -ForegroundColor Red
    exit 1
}

# 检查 ffmpeg
try {
    $ffmpegVer = (ffmpeg -version 2>&1 | Select-Object -First 1)
    Write-Host "  ✅ ffmpeg: $ffmpegVer" -ForegroundColor Green
} catch {
    Write-Host "  ❌ ffmpeg 未安装（scoop install ffmpeg）" -ForegroundColor Red
    exit 1
}

# ─── Step 2: 加载 .env ─────────────────────────────
Write-Host ""
Write-Host "[2/5] 加载凭证..." -ForegroundColor Yellow

if (-not (Test-Path ".env")) {
    Write-Host "  ❌ .env 不存在，参考 DEPLOY_WINDOWS.md §2.4 创建" -ForegroundColor Red
    exit 1
}

# 解析 .env 到当前进程
Get-Content .env | ForEach-Object {
    if ($_ -match '^\s*([^#][^=]*)=(.*)$') {
        [System.Environment]::SetEnvironmentVariable($matches[1].Trim(), $matches[2].Trim(), 'Process')
    }
}

Write-Host "  ✅ FEISHU_APP_ID=$env:FEISHU_APP_ID" -ForegroundColor Green
Write-Host "  ✅ ZHIPU_KEY_1 前 8 字符: $($env:ZHIPU_KEY_1.Substring(0, [Math]::Min(8, $env:ZHIPU_KEY_1.Length)))..." -ForegroundColor Green

# ─── Step 3: 飞书连通 ─────────────────────────────
Write-Host ""
Write-Host "[3/5] 飞书连通测试..." -ForegroundColor Yellow

try {
    $tokenResp = Invoke-RestMethod -Method POST -Uri 'https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal' -Body @{
        app_id = $env:FEISHU_APP_ID
        app_secret = $env:FEISHU_APP_SECRET
    }
    if ($tokenResp.tenant_access_token) {
        $token = $tokenResp.tenant_access_token
        Write-Host "  ✅ 飞书 token: $($token.Substring(0, [Math]::Min(20, $token.Length)))..." -ForegroundColor Green

        # 查 base
        $baseName = (Invoke-RestMethod -Uri 'https://open.feishu.cn/open-apis/bitable/v1/apps/U7BCbPxHeaA9ZLsnXU9cPVSanag' `
            -Headers @{"Authorization"="Bearer $token"}).data.app.name
        Write-Host "  ✅ base name: $baseName" -ForegroundColor Green
    } else {
        Write-Host "  ❌ 飞书 token 获取失败" -ForegroundColor Red
        Write-Host "  响应: $($tokenResp | ConvertTo-Json -Depth 3)" -ForegroundColor Red
        exit 1
    }
} catch {
    Write-Host "  ❌ 飞书请求失败: $_" -ForegroundColor Red
    exit 1
}

# 巡检单位
$unitName = (Select-String -Path config.yaml -Pattern '^inspection_unit' | ForEach-Object { $_ -replace '^inspection_unit:\s*"(.*)".*', '$1' }) | Select-Object -First 1
Write-Host "  巡检单位: $unitName" -ForegroundColor Cyan

# ─── Step 4: 智谱连通 ─────────────────────────────
Write-Host ""
Write-Host "[4/5] 智谱 AI 连通测试..." -ForegroundColor Yellow

try {
    $zhipuResp = Invoke-RestMethod -Method POST -Uri 'https://open.bigmodel.cn/api/paas/v4/chat/completions' `
        -Headers @{"Authorization"="Bearer $env:ZHIPU_KEY_1"; "Content-Type"="application/json"} `
        -Body '{"model":"GLM-4.6V","messages":[{"role":"user","content":"说hi"}],"max_tokens":10}'

    if ($zhipuResp.choices) {
        Write-Host "  ✅ 智谱 OK" -ForegroundColor Green
    } else {
        Write-Host "  ❌ 智谱响应异常: $($zhipuResp | ConvertTo-Json -Depth 3)" -ForegroundColor Red
        exit 1
    }
} catch {
    Write-Host "  ❌ 智谱失败: $_" -ForegroundColor Red
    exit 1
}

# ─── Step 5: 跑一次巡检 ─────────────────────────────
Write-Host ""
Write-Host "[5/5] 跑一次完整巡检..." -ForegroundColor Yellow
Write-Host "命令: python main.py --once --inspection-unit '$unitName' --log-level INFO" -ForegroundColor Cyan
Write-Host ""

# 创建 logs 目录
if (-not (Test-Path "logs")) { New-Item -ItemType Directory -Path "logs" | Out-Null }

$logFile = "logs\smoke_test_$(Get-Date -Format 'yyyyMMdd_HHmmss').log"

try {
    python main.py --once --inspection-unit "$unitName" --log-level INFO 2>&1 | Tee-Object -FilePath $logFile
} catch {
    Write-Host "  ❌ 跑失败: $_" -ForegroundColor Red
    exit 1
}

# ─── 总结 ─────────────────────────────
Write-Host ""
Write-Host "========================================" -ForegroundColor Cyan
Write-Host "冒烟测试完成" -ForegroundColor Cyan
Write-Host "日志: $logFile" -ForegroundColor Cyan
Write-Host "========================================" -ForegroundColor Cyan
Write-Host ""
Write-Host "下一步：" -ForegroundColor Yellow
Write-Host "1. 查飞书多维表 -> 巡检记录表 -> 看是否有新记录" -ForegroundColor White
Write-Host "2. 如有 -> 端到端跑通" -ForegroundColor Green
Write-Host "3. 如无 -> 查看上面的错误日志，参考 DEPLOY_WINDOWS.md 4 排查" -ForegroundColor Red
