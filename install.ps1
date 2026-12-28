# server-monitor one-line installer (Windows), idempotent, no admin.
# iwr -useb https://raw.githubusercontent.com/iamnexa-us/server-monitor/main/install.ps1 | iex
$ErrorActionPreference = "Stop"
$Raw = "https://raw.githubusercontent.com/iamnexa-us/server-monitor/main/windows"
$Dest = Join-Path $env:LOCALAPPDATA "server-monitor"
$Bin = Join-Path $Dest "bin"
New-Item -ItemType Directory -Force -Path $Bin | Out-Null
foreach ($f in @("server-monitor-win.py","server-monitor.bat","settings.example.json")) {
  Invoke-WebRequest -UseBasicParsing "$Raw/$f" -OutFile (Join-Path $Dest $f)
}
Copy-Item (Join-Path $Dest "server-monitor.bat") (Join-Path $Bin "server-monitor.bat") -Force
$Settings = Join-Path $Dest "settings.json"
if (-not (Test-Path $Settings)) { Copy-Item (Join-Path $Dest "settings.example.json") $Settings }
$Path = [Environment]::GetEnvironmentVariable("Path","User")
if ($Path -notlike "*$Bin*") { [Environment]::SetEnvironmentVariable("Path", "$Path;$Bin", "User") }
Write-Host "[OK] server-monitor installed. Open a new terminal and run: server-monitor status"
