# server-monitor Windows — instalador idempotente, isolado, delete/purge sem resquício.
# Uso:  powershell -ExecutionPolicy Bypass -File install.ps1 [-Purge]
# Instala em %LOCALAPPDATA%\server-monitor (pasta única, sem admin) + tarefa agendada
# "server-monitor" + shim bin\server-monitor.bat no PATH do usuário (padrão Max:
# status/start/stop/restart/update/check/install/purge de qualquer terminal).
# Rodar de novo = atualiza no lugar, preserva settings.json. -Purge remove tudo.
param([switch]$Purge, [int]$IntervalSeconds = 124)
$ErrorActionPreference = 'Stop'
$Dir = Join-Path $env:LOCALAPPDATA 'server-monitor'
$Bin = Join-Path $Dir 'bin'
$Task = 'server-monitor'

function Get-UserPath { [Environment]::GetEnvironmentVariable('Path', 'User') }
function Set-UserPath($v) { [Environment]::SetEnvironmentVariable('Path', $v, 'User'); $env:Path = "$env:Path;$Bin" }

if ($Purge) {
  Unregister-ScheduledTask -TaskName $Task -Confirm:$false -ErrorAction SilentlyContinue
  $parts = (Get-UserPath) -split ';' | Where-Object { $_ -and $_ -ne $Bin }
  [Environment]::SetEnvironmentVariable('Path', ($parts -join ';'), 'User')
  if (Test-Path $Dir) { Remove-Item $Dir -Recurse -Force }
  Write-Host "[OK] server-monitor removido (tarefa + PATH + $Dir). Sem resquício."
  exit 0
}

New-Item -ItemType Directory -Force -Path $Bin | Out-Null
Copy-Item (Join-Path $PSScriptRoot 'server-monitor-win.py') $Dir -Force
Copy-Item (Join-Path $PSScriptRoot 'install.ps1') $Dir -Force
Copy-Item (Join-Path $PSScriptRoot 'server-monitor.bat') $Bin -Force
$Settings = Join-Path $Dir 'settings.json'
if (-not (Test-Path $Settings)) {
  Copy-Item (Join-Path $PSScriptRoot 'settings.example.json') $Settings
  Write-Host "settings.json criado a partir do exemplo (edite à vontade; updates preservam)."
}
if ((Get-UserPath) -split ';' -notcontains $Bin) {
  Set-UserPath ((Get-UserPath).TrimEnd(';') + ';' + $Bin)
  Write-Host "PATH do usuário: + $Bin (vale p/ terminais novos)."
}
$Py = (Get-Command pythonw -ErrorAction SilentlyContinue).Source
if (-not $Py) { $Py = (Get-Command python).Source }
$Action = New-ScheduledTaskAction -Execute $Py -Argument "`"$Dir\server-monitor-win.py`" check --config `"$Settings`"" -WorkingDirectory $Dir
$Trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
  -RepetitionInterval (New-TimeSpan -Seconds $IntervalSeconds) -RepetitionDuration (New-TimeSpan -Days 3650)
$TaskSettings = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 10)
Register-ScheduledTask -TaskName $Task -Action $Action -Trigger $Trigger -Settings $TaskSettings -Force | Out-Null
Write-Host "[OK] server-monitor pronto. De qualquer terminal: server-monitor status|start|stop|restart|update|check|install|purge"
