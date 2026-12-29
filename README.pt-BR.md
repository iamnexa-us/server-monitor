# server-monitor — monitor de saúde dirigido por JSON (IamNexa)

[English](README.md) | **Português** · Versão: veja [VERSION](VERSION)

**Um único programa Python para Windows, Linux e macOS** (`server-monitor.py`,
só stdlib, Python ≥ 3.9). O núcleo — configuração, checks, alertas, histórico —
é idêntico nos três; só adaptadores pequenos conhecem o SO:

| | Agendador | Probes |
|---|---|---|
| Linux | timer systemd | `/proc`, `ss`, journal |
| Windows | Agendador de Tarefas, **oculto** (`pythonw`/VBS — sem janela de terminal piscando) | `ctypes`, `netstat`, `sc`, `wevtutil` |
| macOS | LaunchAgent (launchd) | `vm_stat`, `sysctl`, `lsof`, `launchctl` |

GPU load/VRAM/temperatura via `nvidia-smi` nos três. Nada da máquina fica no
código: comportamento vem de `settings.json`, credenciais de `tokens.json`
(mesma pasta).

## Instalar / atualizar (uma linha, idempotente)

```powershell
# Windows (PowerShell, sem admin):
iwr -useb https://raw.githubusercontent.com/iamnexa-us/server-monitor/main/install.ps1 | iex
```

```bash
# Linux (timer systemd; rode do usuário dono da configuração):
curl -fsSL https://raw.githubusercontent.com/iamnexa-us/server-monitor/main/install.sh | sudo sh
# macOS (LaunchAgent, sem sudo):
curl -fsSL https://raw.githubusercontent.com/iamnexa-us/server-monitor/main/install.sh | sh
```

Rodar de novo atualiza no lugar e nunca toca `settings.json`/`tokens.json`.
Um `settings.json` do porte Windows antigo (win-0.2.x) é migrado sozinho,
thresholds preservados, original guardado em `settings.win-legacy.json`.

Pasta de configuração: `%LOCALAPPDATA%\server-monitor` (Windows),
`~/Library/Application Support/server-monitor` (macOS),
`~/.config/server-monitor` (Linux), ou `--config-dir DIR` em qualquer um.

## O comando

```bash
server-monitor help        # todos os comandos
server-monitor show        # settings atuais, onde alterar, thresholds, pausa/retries
                           # antes do OVER METRIC, overrides, caminho do log, destino
                           # dos alertas, contagem OK/falha, GPU e ping ao vivo + JSON
server-monitor status      # agendador, último ciclo, pausa, alertas não entregues (0/1/2)
server-monitor check       # roda todos os checks uma vez (alias: run; 0=OK, 1=falha, 2=config)
server-monitor start       # habilita o agendador e dispara um ciclo agora
server-monitor stop        # pausa: desabilita o agendador (sobrevive a reboot)
server-monitor restart     # um ciclo agora, em primeiro plano
server-monitor update      # compara com a última release do GitHub e aplica
server-monitor validate    # valida settings.json + tokens.json
server-monitor install     # cria config do modelo (se faltar) + agendador + shim
server-monitor uninstall --yes   # remove o agendador; mantém a configuração
server-monitor selftest    # testes internos (nunca envia alerta real)
```

## Configuração

O `settings.json` é o modelo documentado: cada chave explicada ao lado dela,
comentários (`#`/`//`) permitidos. Checks (desligados por padrão): `CPU`
(OVER METRIC só após `repeat` amostras acima de `max_percent`, uma a cada
`every_seconds` — a pausa/retries), `RAM`, `GPU`, `Disk` (override por
caminho), `Ports` (`mandatory`/`forbidden`, `strict_listeners`), `HTTP`,
`Ping` (`retries` + `retry_pause_seconds`), `Services`, `SystemD`, `Custom`,
`DuplicateProcesses`, `Uptime`, `Events`, `UFW`, `RestartLoops`,
`FailedUnits`, `Databases`. Qualquer item/regra desliga sozinho com
`"enabled": false`.

Alertas: Telegram (`tokens.json`; `alert_min_seconds` = pausa mínima entre
repetições da mesma falha; `send_every` = status OK periódico), terminal/
notificação local, e sempre o log de histórico (o `show` mostra o caminho
exato e a contagem OK/falha).

## Verificar em 2 minutos

```bash
server-monitor validate && server-monitor restart && server-monitor status && server-monitor show
```

## Segurança e licença

Veja [SECURITY.md](SECURITY.md) e [LICENSE](LICENSE) (MIT).
