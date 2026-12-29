# server-monitor — health monitor driven by JSON (IamNexa)

**English** | [Português](README.pt-BR.md) · Version: see [VERSION](VERSION)

**One Python program for Windows, Linux and macOS** (`server-monitor.py`, stdlib
only, Python ≥ 3.9). The core — configuration, checks, alerts, history — is
identical everywhere; only small platform adapters know the OS:

| | Scheduler | Probes |
|---|---|---|
| Linux | systemd timer | `/proc`, `ss`, journal |
| Windows | Task Scheduler, **hidden** (`pythonw`/VBS — no terminal window flashes) | `ctypes`, `netstat`, `sc`, `wevtutil` |
| macOS | launchd LaunchAgent | `vm_stat`, `sysctl`, `lsof`, `launchctl` |

GPU load/VRAM/temperature via `nvidia-smi` on all three. Nothing about a
machine is hard-coded: behaviour comes from `settings.json`, credentials from
`tokens.json` (same folder). The same program runs on every machine; only the
two JSON files differ.

## Install / update (one line, idempotent)

```powershell
# Windows (PowerShell, no admin):
iwr -useb https://raw.githubusercontent.com/iamnexa-us/server-monitor/main/install.ps1 | iex
```

```bash
# Linux (systemd timer; run from the user who owns the configuration):
curl -fsSL https://raw.githubusercontent.com/iamnexa-us/server-monitor/main/install.sh | sudo sh
# macOS (LaunchAgent, no sudo):
curl -fsSL https://raw.githubusercontent.com/iamnexa-us/server-monitor/main/install.sh | sh
```

Running it again updates in place and never touches `settings.json` /
`tokens.json`. A legacy Windows-port `settings.json` (win-0.2.x) is migrated
automatically, thresholds preserved, original kept as `settings.win-legacy.json`.
The candidate is compiled, SHA-256-checked (where available) and self-tested
before it replaces the installed program.

Config folder: `%LOCALAPPDATA%\server-monitor` (Windows),
`~/Library/Application Support/server-monitor` (macOS),
`~/.config/server-monitor` (Linux), or `--config-dir DIR` /
`$SERVER_MONITOR_CONFIG_DIR` anywhere.

## The command

```bash
server-monitor help        # every command
server-monitor show        # current settings, where to edit, thresholds, pause/retries
                           # before OVER METRIC, per-item overrides, log path, alert
                           # destinations, OK/failure counts, live GPU + ping, full JSON
server-monitor status      # scheduler, last cycle, pause, undelivered alerts (0/1/2)
server-monitor check       # run every check once now (alias: run; 0=OK, 1=fail, 2=config)
server-monitor start       # enable the scheduler and fire one cycle now
server-monitor stop        # pause: disable the scheduler (survives reboot)
server-monitor restart     # one cycle now, in the foreground
server-monitor update      # compare with the latest GitHub release and apply it
server-monitor validate    # validate settings.json + tokens.json
server-monitor install     # create config from the template (if missing) + scheduler + shim
server-monitor uninstall --yes   # remove the scheduler; keep the configuration
server-monitor selftest    # internal tests (never sends a real alert)
```

## Configuration

`settings.json` is the documented template: every key is explained next to
itself, comments (`#`/`//`) and trailing commas are allowed. Checks (all off
by default, enable what you need): `CPU` (OVER METRIC only after `repeat`
samples above `max_percent`, one every `every_seconds` — the pause/retries),
`RAM`, `GPU`, `Disk` (per-path threshold overrides), `Ports`
(`mandatory`/`forbidden`, `strict_listeners`), `HTTP`, `Ping`
(`retries` + `retry_pause_seconds`), `Services`, `SystemD`, `Custom`
(http/ping/path/command), `DuplicateProcesses`, `Uptime`, `Events`,
`UFW`, `RestartLoops`, `FailedUnits`, `Databases`. Any item/rule can be
disabled individually with `"enabled": false`.

Alerts go to Telegram (`tokens.json`: `telegram.token`/`chat_id`;
`alert_min_seconds` = minimum pause between repeats of the same failure;
`send_every` = periodic OK status), to the terminal/local notification, and
always to the history log (`show` prints its exact path and the OK/failure
counts).

## Verify in 2 minutes

```bash
server-monitor validate && server-monitor restart && server-monitor status && server-monitor show
```

## Security

See [SECURITY.md](SECURITY.md). In short: credentials only in `tokens.json`
(0600, masked everywhere except `show --reveal-secrets`), `${ENV:NAME}`
supported, the Windows task runs hidden as your own user (no admin), and
`update` verifies SHA-256 + selftest before swapping the program.

## License

MIT — see [LICENSE](LICENSE).
