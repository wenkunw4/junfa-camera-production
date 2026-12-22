#Requires -RunAsAdministrator
param([Parameter(Mandatory=$true)][string]$InstallDir)
$ErrorActionPreference = 'Stop'
$root = [IO.Path]::GetFullPath($InstallDir).TrimEnd('\')
if (-not (Test-Path -LiteralPath (Join-Path $root 'VERSION') -PathType Leaf) -or
    -not (Test-Path -LiteralPath (Join-Path $root 'main.py') -PathType Leaf)) {
    throw "Not an inspection install directory: $root"
}
if ((Get-Item -LiteralPath $root).Attributes -band [IO.FileAttributes]::ReparsePoint) {
    throw "Install directory is a reparse point: $root"
}
$wrapper = Join-Path $root 'deploy\nssm.exe'
$services = Get-CimInstance Win32_Service -Filter "Name LIKE 'AiInspection%'"
foreach ($service in $services) {
    if ($service.Name -notmatch '^AiInspection(?:_\d+_\d+_\d+)?$') { continue }
    $parameters = Get-ItemProperty -LiteralPath "HKLM:\SYSTEM\CurrentControlSet\Services\$($service.Name)\Parameters" -ErrorAction SilentlyContinue
    $directory = $parameters.AppDirectory
    if ($directory) {
        $belongs = [IO.Path]::GetFullPath($directory).TrimEnd('\') -eq $root
    } else {
        $belongs = $service.PathName.Trim('"') -eq $wrapper
    }
    if (-not $belongs) { continue }
    $handle = Get-Service -Name $service.Name
    try {
        if ($handle.Status -ne 'Stopped') {
            Stop-Service -InputObject $handle -ErrorAction Stop
            $handle.WaitForStatus('Stopped', [TimeSpan]::FromSeconds(30))
        }
    } finally {
        $handle.Dispose()
    }
    & sc.exe delete $service.Name
    if ($LASTEXITCODE -ne 0) { throw "Could not delete service $($service.Name)" }
    if (Get-CimInstance Win32_Service -Filter "Name='$($service.Name)'") {
        throw "Windows has not finished deleting $($service.Name). Restart and run uninstall again."
    }
}
