# server-monitor — instalador Windows de uma linha (idempotente, sem admin).
#   iwr -useb https://raw.githubusercontent.com/iamnexa-us/server-monitor/main/install.ps1 | iex
# Baixa o UNICO server-monitor.py (Windows/Linux/macOS) para
# %LOCALAPPDATA%\server-monitor e roda `install`: settings preservado
# (formato Windows antigo e migrado com backup), tarefa agendada OCULTA
# (pythonw/VBS, sem janela de terminal) + shim no PATH do usuario.
# Rodar de novo = atualiza no lugar. Desinstalar: server-monitor uninstall --yes
$ErrorActionPreference = 'Stop'
$Repo = 'iamnexa-us/server-monitor'
$Dir = Join-Path $env:LOCALAPPDATA 'server-monitor'
New-Item -ItemType Directory -Force -Path $Dir | Out-Null
$Target = Join-Path $Dir 'server-monitor.py'
$Tmp = Join-Path $Dir 'server-monitor.py.new'
Invoke-WebRequest -UseBasicParsing "https://github.com/$Repo/releases/latest/download/server-monitor.py" -OutFile $Tmp
# candidato precisa compilar e passar no selftest antes de trocar o atual
$Py = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $Py) { $Py = (Get-Command py).Source }
& $Py -m py_compile $Tmp
if ($LASTEXITCODE -ne 0) { Remove-Item $Tmp -Force; throw 'server-monitor.py baixado nao compila; nada alterado.' }
& $Py $Tmp selftest | Select-Object -Last 1
if ($LASTEXITCODE -ne 0) { Remove-Item $Tmp -Force; throw 'selftest do candidato falhou; nada alterado.' }
if (Test-Path $Target) { Copy-Item $Target "$Target.bak" -Force }
Move-Item $Tmp $Target -Force
# porte Windows antigo sai de cena (backup, nunca apaga settings)
$Old = Join-Path $Dir 'server-monitor-win.py'
if (Test-Path $Old) { Move-Item $Old "$Old.bak" -Force }
& $Py $Target --config-dir $Dir install
exit $LASTEXITCODE
