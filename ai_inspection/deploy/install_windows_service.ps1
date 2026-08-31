# NSSM 安装 AI 巡检为 Windows 服务（管理员 PowerShell）
# 用途：把 main.py 装成 Windows 服务（开机自启 + 自动重启）
# 王大人专用

$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location "$ScriptDir\.."
$Root = (Get-Location).Path
$ServiceName = "AIInspection"
$VenvPython = "$Root\.venv\Scripts\python.exe"
$LogsDir = "$Root\logs"
$LogFile = "$LogsDir\service.log"

# ─── 准备 ─────────────────────────────
Write-Host "========================================" -ForegroundColor Cyan
Write-Host "AI 视频智能巡检 - Windows 服务安装" -ForegroundColor Cyan
Write-Host "========================================" -ForegroundColor Cyan

# 检查管理员权限
$isAdmin = ([Security.Principal.WindowsPrincipal] [Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Write-Host "❌ 需要管理员权限！请右键 PowerShell → 以管理员身份运行" -ForegroundColor Red
    exit 1
}

# 检查 NSSM
$nssm = Get-Command nssm -ErrorAction SilentlyContinue
if (-not $nssm) {
    Write-Host "❌ nssm 未安装" -ForegroundColor Red
    Write-Host "  下载: https://nssm.cc/download" -ForegroundColor Yellow
    Write-Host "  解压到 C:\nssm\, 加到 PATH: `$env:Path += ';C:\nssm\win64'" -ForegroundColor Yellow
    exit 1
}

# 检查 venv
if (-not (Test-Path $VenvPython)) {
    Write-Host "❌ venv Python 不存在: $VenvPython" -ForegroundColor Red
    Write-Host "  先跑: python -m venv .venv ; pip install -r requirements.txt" -ForegroundColor Yellow
    exit 1
}

# 加载 .env 到注册表服务环境（避免服务读不到 env）
$envVars = @{}
Get-Content .env | ForEach-Object {
    if ($_ -match '^\s*([^#][^=]*)=(.*)$') {
        $envVars[$matches[1].Trim()] = $matches[2].Trim()
    }
}

# 创建 logs 目录
if (-not (Test-Path $LogsDir)) { New-Item -ItemType Directory -Path $LogsDir | Out-Null }

# 读 config.yaml 的 inspection_unit
$unitName = (Select-String -Path config.yaml -Pattern '^inspection_unit' | ForEach-Object { $_ -replace '^inspection_unit:\s*"(.*)".*', '$1' }) | Select-Object -First 1
if (-not $unitName) { $unitName = "俊发城" }

# ─── 安装服务 ─────────────────────────────
Write-Host ""
Write-Host "服务名: $ServiceName" -ForegroundColor Cyan
Write-Host "Python: $VenvPython" -ForegroundColor Cyan
Write-Host "参数: main.py --inspection-unit `"$unitName`"" -ForegroundColor Cyan
Write-Host "日志: $LogFile" -ForegroundColor Cyan
Write-Host ""

# 卸载旧服务（如果存在）
if (Get-Service $ServiceName -ErrorAction SilentlyContinue) {
    Write-Host "⚠️  服务 $ServiceName 已存在，先卸载..." -ForegroundColor Yellow
    nssm stop $ServiceName 2>&1 | Out-Null
    nssm remove $ServiceName confirm
}

# 安装
Write-Host "[1/4] 安装服务..." -ForegroundColor Yellow
nssm install $ServiceName $VenvPython "main.py --inspection-unit `"$unitName`""

# 设置工作目录
Write-Host "[2/4] 配置工作目录..." -ForegroundColor Yellow
nssm set $ServiceName AppDirectory $Root

# 设置日志
Write-Host "[3/4] 配置日志..." -ForegroundColor Yellow
nssm set $ServiceName AppStdout $LogFile
nssm set $ServiceName AppStderr $LogFile
nssm set $ServiceName AppRotateFiles 1
nssm set $ServiceName AppRotateBytes 10485760  # 10 MB

# 设置环境变量（从 .env 读）
Write-Host "[4/4] 配置环境变量..." -ForegroundColor Yellow
$nssmSet = nssm set $ServiceName AppEnvironmentExtra
foreach ($key in $envVars.Keys) {
    & nssm set $ServiceName AppEnvironmentExtra "$key=$($envVars[$key])" | Out-Null
}

# 设置自动重启
nssm set $ServiceName AppExit 1 Restart
nssm set $ServiceName AppRestartDelay 5000  # 5 秒后重启

# 设置启动类型为自动
nssm set $ServiceName Start SERVICE_AUTO_START

# ─── 启动 ─────────────────────────────
Write-Host ""
Write-Host "启动服务..." -ForegroundColor Yellow
nssm start $ServiceName

Start-Sleep -Seconds 3

$svc = Get-Service $ServiceName -ErrorAction SilentlyContinue
if ($svc -and $svc.Status -eq "Running") {
    Write-Host ""
    Write-Host "✅ 服务 $ServiceName 已启动！" -ForegroundColor Green
    Write-Host ""
    Write-Host "常用命令：" -ForegroundColor Cyan
    Write-Host "  状态: nssm status $ServiceName" -ForegroundColor White
    Write-Host "  停止: nssm stop $ServiceName" -ForegroundColor White
    Write-Host "  重启: nssm restart $ServiceName" -ForegroundColor White
    Write-Host "  日志: Get-Content $LogFile -Wait" -ForegroundColor White
    Write-Host "  卸载: nssm remove $ServiceName confirm" -ForegroundColor White
} else {
    Write-Host ""
    Write-Host "❌ 启动失败，查看日志:" -ForegroundColor Red
    Write-Host "  Get-Content $LogFile" -ForegroundColor Yellow
    Write-Host "  Get-EventLog -LogName Application -Source nssm -Newest 10" -ForegroundColor Yellow
    exit 1
}
