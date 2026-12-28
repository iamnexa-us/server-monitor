# server-monitor — health monitor driven by JSON (IamNexa)

**English** | [Português](README.pt-BR.md) · Version: see [VERSION](VERSION)

A light health monitor for Linux servers, run by a systemd timer. **Nothing about
a machine is hard-coded**: every behaviour comes from `settings.json`, every
credential from `tokens.json` — both in `~/.config/server-monitor/`. The same
program runs on every machine of the fleet; only the two JSON files differ.

## Install / update (one line, idempotent)

```bash
curl -fsSL https://raw.githubusercontent.com/iamnexa-us/server-monitor/main/install.sh | sudo bash
# Windows (PowerShell):
# iwr -useb https://raw.githubusercontent.com/iamnexa-us/server-monitor/main/install.ps1 | iex
# or from a clone (the local files are one candidate: the recorded source and the default
# repository are still consulted and the newest version wins; offline it uses the clone and says so):
git clone https://github.com/iamnexa-us/server-monitor.git && sudo bash server-monitor/install.sh
```

Run it again at any time: with the same version it changes nothing and reports
`[OK] server-monitor vX.YY pronto`. Run it from the user who owns the
configuration (the installer uses that user's `~/.config/server-monitor`), or
point at another folder with `sudo env SERVER_MONITOR_CONFIG_DIR=/path bash` (piped form) or
`sudo env SERVER_MONITOR_CONFIG_DIR=/path bash install.sh` (from a clone); add
`-s -- --source <mirror URL>` to record a mirror for `--update`.
The installer remembers the configuration folder used by the timer: a later
`--update` by another admin keeps using it, never creates an empty template
over an existing install and never changes the folder's owner (only files created in
that run get an owner). It never downgrades: if the repository has an older version
than the installed one, the installed one stays and a warning is printed. Same version with
a different file (a hand edit, or a fix shipped without a new number): the repository's file is
installed and the one that was installed goes to the backup.
`--update`, `--rollback` and `--uninstall` do **not**
accept `--config-dir`; for another folder set `SERVER_MONITOR_CONFIG_DIR` and use
`sudo env SERVER_MONITOR_CONFIG_DIR=/path server-monitor --uninstall`.
Run from a user's shell with `sudo`: a pure root shell (cron, `su -`, the root console) has
no configuration to attach to and the installer exits rc=1 (`sudo -i` still carries `SUDO_USER`).

You need root for the systemd timer, but the **configuration belongs to your user**:
run the installer with `sudo` from that user's shell, not from a root shell.

### Requirements

- Linux with systemd, `python3 >= 3.9` (with `zoneinfo`), `curl`, `sha256sum` — checked by the installer.
- `dig` and `ss` — only for the checks that use them (HTTP with `resolve_public`, `Ports`); the installer warns if missing.
- Python module `pymysql` — only for `checks.Databases`. The timer runs with **root's Python**, so install
  it system-wide: `sudo apt install python3-pymysql` (Debian/Ubuntu) or
  `sudo pip install --break-system-packages pymysql`. A plain `pip install pymysql` as your user is not
  visible to the timer; the installer and `validate` warn when it is missing.

What the installer does, in order:

1. Finds the program (`server-monitor.py`): beside the installer (when the installer
   is a file inside a clone; read from a pipe, the current directory does not count),
   or downloaded from GitHub or a `--source`, **verified by SHA-256** against the
   `SHA256SUMS` of that same source. Only a source that passed that check is recorded
   for `--update`.
2. Compiles it and runs its internal `selftest` **before** touching what is
   installed. A broken candidate is refused and the previous version stays.
3. Installs the program in `/usr/local/lib/server-monitor/` and the command
   `/usr/local/bin/server-monitor`. It only ever replaces files carrying this
   project's mark in the header.
4. Configuration is **never overwritten**. If the folder has no
   `settings.json`, it writes the documented template plus an empty
   `tokens.json` (0600). Then it registers the timer.
5. An invalid configuration does not block the program update: it prints the
   errors and exits with rc=1 so you notice.

Three more facts about the installer. `server-monitor --update --source X` takes the
**installer and the program from X** and, if X passes the integrity check, records it as the
source of the next `--update`; if X is down, it falls back to the recorded source and then to
the default one, saying so; each source is tried once and `--source` is accepted once (a second
one is an error). `install.sh --uninstall` works with an installed program of any version: `--yes` is
passed only when that program knows the flag (versions up to v0.52 refused it and nothing was
removed). And paths written with `~` are expanded, inside the timer, to the home of the
**owner of the configuration folder** — an `--update` run by another admin does not move the
history, the state files or the `auto_restart` counter to another home.

## The command

```bash
server-monitor --version                       # server-monitor vX.YY
server-monitor --update                        # updates from the recorded source (needs sudo; same version = no-op)
server-monitor --rollback [vX.YY]               # restores a previous program version from the installer's backup
server-monitor --uninstall                     # removes program, command and timer; KEEPS settings.json/tokens.json
server-monitor run [--force-send]              # runs every check once (0=OK, 1=failure, 2=config error)
server-monitor restarts                        # restarts per unit and window (reads the journal; changes nothing)
server-monitor status                          # timer, last cycle, pause and alerts that never arrived (0=healthy, 1=attention, 2=invalid config)
sudo server-monitor pause [--for 2h] [--motivo M]   # (stop) turns the timer off until you come back; install and --update do NOT re-enable it
sudo server-monitor resume                     # (start) re-enables the timer after a pause
sudo server-monitor restart                    # runs one cycle now
server-monitor help                            # shows every command
server-monitor install [--config-only]         # creates the config from the template (if missing) and the timer
server-monitor uninstall [--yes]              # removes the timer and units, keeps the configuration (dry-run without --yes)
server-monitor validate                        # validates settings.json + tokens.json
server-monitor show [--reveal-secrets]         # effective configuration (masked; --reveal-secrets prints the real values)
server-monitor ensure                          # moves credentials found in settings.json into tokens.json
server-monitor discover [--write]              # lists (or writes) Ports rules from the listening ports
server-monitor migrate [--dry-run] [--force] [--host-label N] [--notify-user U]… [--ack-script S] OLD.json   # --notify-user repeats per user; converts an old server-monitor.json (+ mariadb-restart-state.json next to it)
server-monitor selftest                        # internal tests of the pure functions
```

Every subcommand of the program accepts `--config-dir DIR`. Resolution order:
`--config-dir`, then `$SERVER_MONITOR_CONFIG_DIR`, then a search that takes the
first of these folders that already has a `settings.json`: `~/.config/server-monitor`
of the sudo user, of the current `$HOME`, and of the owner of the script. With an
unexpected `$HOME` the command may pick another configuration silently — use an
explicit `--config-dir` in scripts and cron. The timer always passes it. If you
installed into a custom folder (`SERVER_MONITOR_CONFIG_DIR`), pass `--config-dir /path`
to **every** subcommand of the program (`validate`, `show`, `migrate`…): the search
does not find it.

`server-monitor --help` shows the program's subcommands; `--version`, `--update`,
`--rollback` and `--uninstall` are handled by the command wrapper itself.

## Configuration

| File | Holds | Permissions |
|---|---|---|
| `~/.config/server-monitor/settings.json` | Everything about behaviour: interval, HTTP checks, database targets, CPU/disk/ports rules, systemd units, Telegram messages | 0644 — safe to edit and share |
| `~/.config/server-monitor/tokens.json` | Credentials only: passwords, tokens, chat ids — matched by `name` to items of `settings.json` | 0600 — masked everywhere except the explicit `show --reveal-secrets` |

- Both files accept comments (`//` or `#`) and trailing commas. `settings.json`
  written by the installer is the **documented template**: every key is
  explained next to itself.
- Checks available (all off by default, all in `settings.json`): `HTTP`,
  `Databases`, `CPU`, `Disk`, `Ports`, `UFW`, `SystemD`, `Custom`,
  `DuplicateProcesses`, `RestartLoops`, `FailedUnits`.
- `host.label` is the machine's name in the messages and in `status` (empty = the short host
  name): in a fleet, a different label per machine. `FailedUnits` never reports the monitor's own
  units (`server-monitor.service` and the automatic come-back of `pause --for`): after a failing
  cycle it stays `failed` until the next start, and that is not an alert.
- `${ENV:NAME}` reads a variable. It must be declared in
  `systemd.environment` or `systemd.environment_file` (the timer does not see
  your shell).
- Alerts go to Telegram (templates and minimum interval configurable) and/or to
  the terminal wall. Both are alert channels on the same path: the error always goes to
  the log and goes out on the channels the configuration enables, at the same cadence
  (`alert_min_seconds`). The terminal notice stops repeating after the acknowledge — the file named
  in `paths.state_files.ack`, with `"acknowledged": true` (the program never runs `terminal_notify.ack_script`;
  it only prints that path in the notice as a reminder) — and, when it was due and did not go out, the
  history records `wall=não entregue: <reason>`.
  The `selftest` and the test battery never trigger a real channel. In the model both channels
  are enabled and `terminal_notify.users: []` means every logged-in user: disable them, or list
  the users, before enabling the first check on a machine with people logged in.
- Example of `tokens.json` (two items of `settings.json` receiving credentials):

  ```jsonc
  {
    "telegram": { "token": "123456:ABC…", "chat_id": "-1001234567890" },
    "checks": {
      "HTTP": { "items": [ { "name": "My API", "headers": { "Authorization": "Bearer …" } } ] },
      "Databases": { "targets": [ { "name": "main-db", "user": "monitor", "password": "••••" } ] }
    }
  }
  ```
- `ensure` and `discover --write` rewrite `settings.json` **without its comments**
  (a `.bak` copy is kept next to it). `ensure` and `migrate` also leave a
  `tokens.json.bak` (0600) with the previous credentials — delete it when you no
  longer need it. Prefer editing the file by hand to keep the documented template.
- To add a machine: install, edit `settings.json`, put credentials in
  `tokens.json`, run `server-monitor validate`.

## After installing: verify in 2 minutes

```bash
server-monitor validate                      # rc=0 valid; rc=2 lists what to fix; warnings are printed as "aviso:"
sudo server-monitor restart                    # one cycle now (before status: right after installing there is no cycle yet)
server-monitor status                          # timer, last cycle and pending items (rc=0 healthy; rc=1 attention; rc=2 invalid config)
sudo systemctl list-timers | grep server-monitor        # unit name = systemd.unit_name
sudo journalctl -u server-monitor.service -n 20 --no-pager
sudo server-monitor run --force-send         # sends the status to Telegram now, even if it is OK
server-monitor --config-dir /path validate    # if you installed into a custom folder
```

On the untouched model, `validate` prints one `aviso:` — `telegram sem token/chat_id
(tokens.json)` — and, before `install`, the one about the timer not being registered. Any other
`aviso:` (a credential inside `settings.json`, an unknown key, a permission) is something to fix
before trusting the alerts. `validate` also warns when the monitor's timer is disabled (paused),
masked, stopped (enabled but inactive: it only comes back at the next boot) or not registered.

### Pause during maintenance

```bash
sudo server-monitor pause --motivo "database maintenance"   # paused: no cycle, no restart, no alert
sudo server-monitor resume                                 # back
sudo server-monitor pause --for 2h                         # pause with an automatic come-back (90s, 45m, 2h, 1d, 1h30m)
```

Do this before working on a database or a service with `auto_restart` on, or the
monitor may restart it under your hands. `stop` and `start` are synonyms of `pause` and
`resume`; `server-monitor status` shows the pause (since when, why) and
`sudo server-monitor restart` runs one cycle now.

A pause made with `pause` is recorded: `install`, `--update` and the one-liner keep updating
the program but **do not re-enable the timer** (the installer repeats it in its final line) —
when the maintenance is over, run `resume`. The two forms differ across a reboot:

- `pause` **disables** the timer: the pause **survives a reboot**. Only `resume` (or
  `sudo systemctl enable --now` on the monitor's timer (`systemd.unit_name`)) brings the monitor back.
- `pause --for 2h` only **stops** the timer and schedules the come-back: **a reboot ends the
  pause** (the monitor comes back with the machine) and the scheduled come-back does not survive
  the reboot. If the machine reboots before the deadline and you still want it paused, pause
  again; `status` explains it. If systemd cannot schedule the come-back, `pause --for` says so and
  the pause becomes a plain one (timer disabled, rc=1).

In a batch, note: `install` and `--update` on a paused machine end with rc=0 and an
`[AVISO] … PAUSADO` line in the summary — the exit code does not tell a machine that is still paused
apart. Look for `PAUSADO` in each machine's output or run `server-monitor status` on it afterwards.

`uninstall` ends the pause (its timer is gone). If you paused and then ran `--rollback` to a
version older than v0.62 (which does not know `resume`), re-enable it with
`sudo systemctl enable --now` on the monitor's timer (`systemd.unit_name`). If you pause by hand
(`sudo systemctl disable --now server-monitor.timer`), any install re-enables the timer: pause it
again. `validate` warns when the timer is disabled. Changing `interval_seconds` or anything under
`systemd` only reaches the timer after `sudo server-monitor install` is run again; `validate`
warns when the unit on disk no longer matches the configuration.

### When the alert does not arrive

Telegram depends on the machine's own network: if the machine loses network (or DNS), no
program can get the word out — the monitor is no exception. So that it does not turn into silence:

- **An undelivered alert is counted.** While sending fails, the monitor tries again every cycle
  and keeps how many alerts were lost (from when to when, the last delivery error, the last lost
  alert). The first message that gets out — the alert, or the OK status — carries the line
  `N alerta(s) NÃO chegaram ao Telegram entre … e …`. `status` shows the pending count.
- **The monitor's absence becomes a warning.** If the monitor does not run for a long time
  (machine off or suspended, or stopped and started again — 3× the interval, 10 minutes at
  least), the first cycle afterwards warns `monitor ficou 3h09min sem rodar (último ciclo em …)`.
  The warning goes out with the first message that gets through: if the network is still down,
  it is kept and repeated until it arrives. With Telegram disabled in the configuration, the absence
  goes to the log only (it never becomes a pending notice). A pause made with `pause` is expected: no warning,
  just a log line. A timer that stays **stopped** runs no cycle at all — nobody can warn; only
  `status` and `validate`, on the machine itself, show it.

A machine that goes offline cannot report its own fall: the notices above appear when it
**comes back**. To learn about the fall as it happens, in a fleet, you need a watcher from
outside (a heartbeat on a second machine) — not part of the product yet.

### Restart loops: several windows, a checkbox per unit and a report

`checks.RestartLoops` counts, per service, the restarts that systemd logs
(`Scheduled restart job`). With the default single window (`lookback_minutes`/`threshold`)
only the fast loop is caught. To catch the **slow** loop too — a service that has been
restarting every few minutes for months — add `windows`:

```json
"RestartLoops": {
  "enabled": true,
  "windows": [{"every": "5m", "threshold": 5}, {"every": "1h", "threshold": 20}, {"every": "24h", "threshold": 100}],
  "monitored": ["all", {"name": "lightdm.service", "enabled": false}],
  "max_restarts": 15,
  "auto_disable": false
}
```

- Each window alerts with its own count, and the alert also shows the other windows:
  `RESTART LOOP: api has 31 restarts in 1h (0.5/min) | Total: 4210 | other windows: 5m=0, 24h=88`
  (the name comes without `.service`; only `.service` units are counted).
- `auto_disable` (stop + disable) only looks at the **shortest** window: a slow loop is
  reported, never disabled.
- With `windows` set, `lookback_minutes` and `threshold` have no effect (each window has its
  own threshold); `validate` warns if they were changed.
- `monitored` takes `"all"`, unit names, or objects — the per-unit checkbox:
  `{"name": "lightdm.service", "enabled": false}` stops alerting about that unit.
- The journal is read once per cycle, back to the longest window, and only messages from
  PID 1 count (a local user cannot forge a restart with `logger`).

The report lists every unit that restarted, per window, with the systemd counter and
whether the unit is watched:

```bash
server-monitor restarts        # reads the journal once; changes nothing (needs journal read permission: use sudo if needed)
```

```
UNIT          5m       1h      24h  SYSTEMD  WATCHED
lightdm        0        0       17        7       no
limiares de alerta: 5m>=5  1h>=20  24h>=100  |  check ligado  |  contagem = reinícios dentro de cada janela; SYSTEMD = contador do systemd
```

### Units in `failed` state

`checks.FailedUnits` alerts about **any** systemd unit in `failed` state, even the ones in
no list: `FAILED UNIT: foo.service (load=loaded active=failed)`. `ignore` lists the units
that may stay that way on purpose. To clear an old `failed` state:
`sudo systemctl reset-failed <unit>`.

### Migrate from the old (hard-coded) server-monitor

```bash
server-monitor migrate /path/to/old/server-monitor.json --dry-run   # shows the result, writes nothing
server-monitor migrate /path/to/old/server-monitor.json             # writes settings.json (0644) + tokens.json (0600)
server-monitor validate
sudo server-monitor install          # registers the timer for the converted configuration
```

Before `sudo server-monitor install`, decide who sees the terminal notices: the converted
configuration keeps the old checks enabled and comes with `terminal_notify.enabled: true` and
`users: []` (every logged-in user) — list the users or disable the channel first.

`migrate` converts the old JSON. The restart cooldown state
(`mariadb-restart-state.json`) is looked up first next to the old JSON and then in the
old log folder (`full_path`); when found it becomes `db-restart-state.json` in
`paths.log_dir` — or in the model's default `log_dir` when the old JSON had no `full_path` —
and the old file is removed. Without it, the `auto_restart` retry counter starts from zero.
Without write permission on the target folder (owned by root, for example) nothing is
converted, the old file is kept and a warning says so; run with sudo. `--dry-run` tells which
case it is (not found, will be converted, or blocked by permissions), in the `restart_state`
field, and the real run returns rc≠0 when the conversion fails.

If `settings.json` already exists (for example because you installed first), add `--force`
to overwrite it — the previous files are kept as `.bak`. Review `settings.json`
afterwards: the old program had hard-coded behaviour that becomes explicit configuration.
The generated `settings.json` has no comments; the documented template is the one from
`server-monitor --config-dir /tmp/modelo install --config-only` in an empty folder (then
`cat /tmp/modelo/settings.json`) — the same model that lives inside `server-monitor.py` (there is
no separate example file in the repository). When converting with `migrate`, `--host-label <name>`,
`--notify-user <user>` and `--ack-script <script>` already fill the host and terminal-notice fields.

### What lives where

| Path | What | Written by |
|---|---|---|
| `~/.config/server-monitor/settings.json` | behaviour (documented template) | you / installer (first install only) |
| `~/.config/server-monitor/tokens.json` | credentials (0600) | you |
| `*.bak` next to them | previous copy before `ensure`, `discover --write` or `migrate --force` | the program |
| `.last-config-error` in the config folder | marker: the configuration became invalid under the timer | the program |
| `paths.log_dir` of `settings.json` | history (`history_file`), per-check state, `db-restart-state.json` | the timer |
| `~/.local/state/server-monitor/units.json` | which systemd units were installed (used by `uninstall`) | `install`, in the home of the owner of the configuration folder |
| `/var/lib/server-monitor/units.json` | the same record, as root | `install` |
| `/usr/local/lib/server-monitor/server-monitor.py` | the program | installer |
| `/usr/local/bin/server-monitor` | the command wrapper | installer |
| `/var/lib/server-monitor/source`, `config-dir` | source of `--update`, configuration folder in use | installer (root) |
| `/var/lib/server-monitor/backup/` | `server-monitor.vX.YY.py`, `previous` (version before the last update), `current.py.bak` | installer / `--rollback` |
| `systemd.unit_dir` (default `/etc/systemd/system`) | `<unit_name>.service` / `.timer` | `install` |
| `.server-monitor.lock` in `paths.log_dir` | marker that a cycle is running (overlapping runs are skipped) | the timer |
| `/tmp/server-monitor-last-config-error-<hash>` | alternative marker when the configuration folder is read-only | the program |

History and state live in the `paths.log_dir` / `paths.state_files` of
`settings.json`. When copying a configuration folder from another machine, run
`chmod 600 tokens.json` (the copy usually arrives 0644; `validate` warns, `run` continues).

The history file is newest-first. When Telegram does not receive a message (periodic OK or
alert), that line ends with ` | telegram=não entregue: <reason>` — so an unreachable Telegram
never looks like a plain `OK` in the report. If the configuration becomes invalid
under the timer, the program tries to alert through Telegram and leaves the
`.last-config-error` marker.

## Rollback

Every upgrade keeps the previous program as
`/var/lib/server-monitor/backup/server-monitor.vX.YY.py` (one per version the
machine went through — a fresh install has none, and `CHANGELOG.md` tells what
each version changed).

```bash
sudo server-monitor --rollback          # back to the version that ran before the last update
sudo server-monitor --rollback v0.51   # back to a specific version: ls /var/lib/server-monitor/backup
```

`--rollback` only swaps the program; the configuration is never touched. Before
restoring it compiles and runs the backup's `selftest`; a broken backup is not
installed. Asking for the version that is already installed changes nothing. The
version that left is kept as `server-monitor.vX.YY.py` (if not there yet) and in
`server-monitor.current.py.bak` — the latter only holds the last rollback, but with
one file per version nothing is lost. The next `--update` or install **goes forward
again** to the newest version in the repository (it is not a downgrade lock).

## Uninstall

```bash
sudo server-monitor --uninstall          # or: sudo bash install.sh --uninstall
server-monitor uninstall                 # the program's own command: dry-run; add --yes to remove
```

Removes the timer, the systemd units, the program, the command and
`/var/lib/server-monitor` (backups included). History and state in `paths.log_dir`
stay. It needs the network to fetch `install.sh`; offline, run
`sudo bash install.sh --uninstall` from a clone. The configuration folder is kept
(it holds your credentials); delete it by hand if you really want to.

If the timer's `disable --now` fails (no privilege, for example), the units of that
target are **not** deleted, the records stay for the next attempt and the warnings say
why. The program's `uninstall` only removes files whose `ExecStart` runs
`server-monitor.py`. With more than one configuration of the same user (each with its own
`--config-dir`), it removes only the units recorded by **that** configuration and says which
ones it left untouched.

## For maintainers

- `VERSION` and `APP_VERSION` (in `server-monitor.py`) must match; the
  installer warns otherwise. Bump 0.01 per change (including review rounds).
- After any change: `bash tests/selftest.sh` (installer battery, all in a sandbox
  on a copy of the clone — never touches the real system) and
  `python3 server-monitor.py selftest`. The battery takes about four minutes and is
  CPU-bound: run it with `timeout -k 5 300`, one at a time. It also checks that running the
  installer again with nothing changed rewrites no file (it compares the modification time of
  every file in the sandbox tree).
- Do not write the version by hand in the READMEs: it lives in `VERSION`.
- `SHA256SUMS` covers every tracked file except itself. Regenerate it with
  `sha256sum server-monitor.py install.sh VERSION README.md README.pt-BR.md SECURITY.md CHANGELOG.md LICENSE LocalAccessOnly.txt .gitignore tests/selftest.sh > SHA256SUMS`
  as the last step before committing; add new files to that list.

## Security

See [SECURITY.md](SECURITY.md). Short version: credentials live only in
`tokens.json` (0600); `show` masks them; the installer verifies SHA-256 and
runs the selftest before replacing anything. The one-liner (`curl … | sudo bash`)
runs before any verification and the source is fetched over HTTPS from GitHub —
see the limits in [SECURITY.md](SECURITY.md); `RestartLoops` only counts
messages written by PID 1 (systemd), so no local user can forge a restart
loop.

## License

[MIT](LICENSE)


## Windows port (win-0.2.1) — by Lucia

Windows portability added by **Lucia**. The Windows edition lives in `windows/`:

- CLI: `server-monitor status|start|stop|restart|update|check|install|purge`
- `server-monitor.bat` shim placed on the user PATH by `install.ps1` (no admin, idempotent, `-Purge` removes everything)
- Checks: disk, RAM, CPU, services, listening ports, GPU (nvidia-smi), uptime, Windows events, duplicate/restart-loop processes, HTTP
- `update` checks the GitHub releases and never downgrades

Install: run `windows\install.ps1`, then use `server-monitor status` from any terminal.
