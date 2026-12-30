# Changelog

## v0.63.0 — one code for Windows/Linux/macOS

- **Unified**: the Linux program (v0.62.x) and the Windows port (win-0.2.x)
  are now a single `server-monitor.py`. Same core everywhere; only platform
  adapters differ (scheduler: systemd / hidden schtasks / launchd; probes:
  /proc / ctypes+netstat+sc+wevtutil / vm_stat+sysctl+lsof).
- **Windows flashing fixed**: the scheduled task now runs hidden via
  `pythonw.exe` (VBS hidden launcher as fallback), `Hidden=true` in the task
  XML, and every child process uses `CREATE_NO_WINDOW`. No terminal windows.
- **Flags**: `help`, `show`, `status`, `start`, `stop`, `restart`, `update`,
  `check` (= `run`), plus `validate`, `install`, `uninstall`, `selftest`.
- **`show`** now prints current settings, where to edit them, every check's
  possibilities/thresholds, pause/retries before OVER METRIC, per-item
  overrides, log path, alert destinations, OK/failure counts, live GPU
  load+VRAM and ping results, then the effective JSON (`--json` for JSON only).
- **New checks on all OSes**: `RAM`, `GPU` (load/VRAM/temp), `Services`,
  `Uptime`, `Events`, `Ping` (retries + pause). `Ports` gained `forbidden`
  rules and `strict_listeners`.
- **`update`** checks the latest GitHub release, verifies SHA-256, runs the
  candidate's selftest, then swaps the program and reinstalls the scheduler.
- Legacy Windows `settings.json` is migrated on `install` (backup kept,
  thresholds preserved). One-line installers for Windows and Linux/macOS.

## Earlier

- v0.62.x — Linux/systemd line (idempotent installer, pause/resume/status,
  undelivered-alert accounting, restart-loop windows).
- win-0.2.x — Windows port (schtasks + shim), superseded by v0.63.0.

## v0.63.1 — selftest fix (found by the first real Windows install)

- The internal `selftest` no longer touches the real scheduler on
  Windows/macOS (it mocks the Linux/systemd paths), and Linux-only tests
  are skipped with a note instead of failing. The v0.63.0 installer
  correctly refused to install when the candidate selftest failed.

## v0.63.2 — Windows selftest green

- `validate` no longer rejects the (inert, Linux-only) `systemd.unit_dir`
  POSIX path on Windows; command-not-found warnings ignore other-OS tools;
  selftest uses the original template defaults and skips the remaining
  Linux-only tests off Linux. Installers download from the release asset
  (no raw CDN cache).

## v0.63.3 — Windows selftest 28/28

- Last two Windows selftest failures fixed (`os.geteuid` in a test, the
  Linux-only `wall` channel test skipped off Linux).

## v0.63.4

- `need_privilege` behaves as Linux inside the selftest (mocked systemd).

## v0.63.5

- Windows cp1252 console no longer crashes `show` JSON (stdout/stderr
  reconfigured to UTF-8 with replacement).
