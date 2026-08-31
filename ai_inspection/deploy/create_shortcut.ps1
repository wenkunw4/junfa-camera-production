# create_shortcut.ps1 - 王大人 2026-07-06 11:03
# Auto-create desktop shortcuts for AiMonitor
# Called by install_monitor.cmd (with UTF-8 BOM)

$ErrorActionPreference = "Stop"
$desktop = [Environment]::GetFolderPath("Desktop")

# Shortcut 1: AiMonitor web UI
$path1 = Join-Path $desktop "AI视频智能巡检监控.lnk"
if (-not (Test-Path $path1)) {
    $s = New-Object -ComObject WScript.Shell
    $sc = $s.CreateShortcut($path1)
    $sc.TargetPath = "http://127.0.0.1:8765"
    $sc.IconLocation = "C:\Windows\System32\shell32.dll,13"
    $sc.Description = "AI Inspection Service Monitor"
    $sc.Save()
    Write-Host "  [OK] created: $path1"
} else {
    Write-Host "  [SKIP] $path1 already exists"
}

# Shortcut 2: Logs folder
$path2 = Join-Path $desktop "AI视频智能巡检 - 日志目录.lnk"
if (-not (Test-Path $path2)) {
    $s = New-Object -ComObject WScript.Shell
    $sc = $s.CreateShortcut($path2)
    $sc.TargetPath = "D:\ai_inspection\logs"
    $sc.Save()
    Write-Host "  [OK] created: $path2"
} else {
    Write-Host "  [SKIP] $path2 already exists"
}
