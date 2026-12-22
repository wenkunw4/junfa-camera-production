#Requires -RunAsAdministrator
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root 'python\python.exe'
$wrapper = Join-Path $PSScriptRoot 'nssm.exe'
$version = (Get-Content -LiteralPath (Join-Path $root 'VERSION') -Raw).Trim()
if ($version -notmatch '^\d+\.\d+\.\d+$') { throw 'Invalid VERSION' }
$service = 'AiInspection_' + ($version -replace '\.', '_')
if (Get-Service -Name 'AiInspection*' -ErrorAction SilentlyContinue) {
    throw 'An inspection service already exists. Use the management update workflow.'
}
foreach ($file in @($python, $wrapper)) {
    if (!(Test-Path -LiteralPath $file -PathType Leaf)) { throw "Missing runtime file: $file" }
}
Push-Location -LiteralPath $root
try {
    & $python -X utf8 deploy/setup_hub_site.py
    if ($LASTEXITCODE -ne 0) { throw 'Enrollment did not complete' }
    & $python -X utf8 deploy/set_env.py --self-check --config config.yaml
    if ($LASTEXITCODE -ne 0) { throw 'Client self-check failed' }
    & $wrapper install $service $python
    if ($LASTEXITCODE -ne 0) { throw 'Service registration failed' }
    try {
        Set-Service -Name $service -StartupType Manual
        New-Item -ItemType Directory -Path (Join-Path $root 'logs') -Force | Out-Null
        $settings = [ordered]@{
            AppDirectory = $root
            AppParameters = 'deploy\set_env.py --as-service --config config.yaml'
            AppStdout = (Join-Path $root 'logs\service.out.log')
            AppStderr = (Join-Path $root 'logs\service.err.log')
        }
        foreach ($name in $settings.Keys) {
            & $wrapper set $service $name $settings[$name]
            if ($LASTEXITCODE -ne 0) { throw "Service setting failed: $name" }
        }
        Set-Content -LiteralPath (Join-Path $PSScriptRoot "service_name.txt") -Value $service -Encoding ASCII
        Set-Service -Name $service -StartupType Automatic
        Start-Service -Name $service
    } catch {
        if ((Get-Service -Name $service).Status -eq 'Stopped') { & sc.exe delete $service }
        throw
    }
    Get-Service -Name $service
} finally {
    Pop-Location
}
