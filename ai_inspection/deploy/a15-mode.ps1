[CmdletBinding()]
param([ValidateSet('Relay','Local')][string]$Mode='Relay')
$ErrorActionPreference='Stop'
$service='AiInspection_3_0_18'
$dir=(Get-ItemProperty -LiteralPath "HKLM:\SYSTEM\CurrentControlSet\Services\$service\Parameters").AppDirectory
if (!$dir -or (Get-Content -LiteralPath (Join-Path $dir VERSION) -Raw).Trim() -ne '3.0.18') {throw 'Expected 3.0.18'}
$others=Get-Service -Name 'AiInspection*' | Where-Object { $_.Status -eq 'Running' -and $_.Name -ne $service }
if ($others) {throw 'Stop: another inspection service is running'}
$flag=Join-Path $dir 'A15_RELAY_ONLY'
if ($Mode -eq 'Relay') {
    & (Join-Path $dir 'python\python.exe') -X utf8 (Join-Path $dir 'deploy\set_env.py') --a15-preflight
    if ($LASTEXITCODE -ne 0) {throw 'A15 preflight failed. No changes made.'}
    New-Item -ItemType File -Path $flag -Force | Out-Null
} elseif (Test-Path -LiteralPath $flag -PathType Leaf) {
    Remove-Item -LiteralPath $flag
}
Restart-Service -Name $service
Get-Service -Name $service
