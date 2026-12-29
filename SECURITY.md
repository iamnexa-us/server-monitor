# Security

- Credentials live only in `tokens.json` (mode 0600 where the OS supports it),
  never in `settings.json`; they are masked in every output except the
  explicit `show --reveal-secrets`. `${ENV:NAME}` references are supported.
- The Windows scheduled task runs hidden as your own user (no admin,
  least privilege); the macOS LaunchAgent likewise. Linux uses a systemd
  timer (root by default; see `systemd.user` in settings).
- `update` and the one-line installers verify the candidate (SHA-256 when
  published, plus the internal `selftest`) before replacing the program, and
  never overwrite `settings.json`/`tokens.json`.
- Checks that run commands (`Custom type=command`, database auto-restart) run
  exactly what your `settings.json` says — treat that file as code.
- Report issues via GitHub issues on this repository.
