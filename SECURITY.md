# Política de segurança / Security Policy

## Reportar / Reporting

Found a security issue? Report it privately to **security@iamnexa.us** — do
not open a public issue for vulnerabilities.
Encontrou um problema de segurança? Reporte em privacidade para
**security@iamnexa.us** — não abra uma issue pública para vulnerabilidades.

## What you can rely on / No que você pode confiar

- **Credentials isolated.** They live only in `tokens.json` (0600). `show`
  masks them (the explicit `show --reveal-secrets` prints them on purpose); logs
  and Telegram messages pass through the same masking. The installer itself never opens
  `tokens.json`: it only calls the program's `install` and `validate`, which read it
  and never print a credential unmasked.
  **Credenciais isoladas.** Vivem só no `tokens.json` (0600). O `show` mascara
  tudo (o explícito `show --reveal-secrets` imprime de propósito); logs e mensagens
  do Telegram passam pela mesma máscara. O instalador em si não abre o `tokens.json`: só chama
  os comandos `install` e `validate` do programa, que o leem e nunca imprimem credencial sem máscara.
- **State files carry no credentials.** The files under `paths.state_files` (acknowledge record,
  OK counter, CPU and restart counters, last-run record, undelivered-alert record, pause record,
  among others) hold only status text, timestamps and counters; any failure text they keep goes
  through the same masking as the logs. They are written with mode 0644 inside the state folder.
  The free text of `pause --motivo` is stored and shown exactly as typed: do not put a secret in it.
  **Arquivos de estado não guardam credenciais.** Os arquivos de `paths.state_files` (registro de
  acknowledge, contador do status OK, contadores de CPU e de restart, último ciclo, alertas não
  entregues, pausa, entre outros) guardam só texto de status, horários e contadores; qualquer texto
  de falha que guardam passa pela mesma máscara dos logs. São gravados com modo 0644 dentro da pasta
  de estado. O texto livre do `pause --motivo` é guardado e mostrado exatamente como digitado: não
  escreva segredo nele.
- **Integrity of updates.** `install.sh`, `--update` and `--uninstall` verify every download they
  run (the program and the installer itself; `VERSION` is only read, to compare versions)
  by SHA-256 against `SHA256SUMS` from the same source, require the project
  mark in the file header, compile the candidate and run its `selftest`
  **before** replacing the installed program. A failed candidate leaves the
  previous version in place.
  **Integridade das atualizações.** O `install.sh`, o `--update` e o `--uninstall`
  conferem cada download (programa e o próprio `install.sh`) por SHA-256 contra o
  `SHA256SUMS` da mesma fonte, exigem a marca do projeto no cabeçalho, compilam o
  candidato e rodam o `selftest` **antes** de substituir o programa instalado.
- **Generated systemd units.** Every `systemd.*` text field is validated to be
  a single line, so a value in `settings.json` cannot inject directives into
  the unit.
  **Unidades systemd geradas.** Todo campo de texto de `systemd.*` é validado
  como linha única; um valor no `settings.json` não injeta diretivas na unidade.
- **RestartLoops cannot be forged.** Only journal messages written by PID 1
  (systemd) are counted, so no local user can trigger `stop`/`disable` of a
  service with `logger`.
  **RestartLoops não é forjável.** Só mensagens do journal escritas pelo PID 1
  (systemd) contam; nenhum usuário local dispara `stop`/`disable` com `logger`.
- **Config validation is a gate.** `validate` and `run` refuse unknown keys in
  active sections, out-of-range numbers, malformed commands and `${ENV:}`
  variables that are not declared — instead of failing silently later.
  **Validação de configuração como barreira.** `validate` e `run` recusam chaves
  desconhecidas em seções ativas, números fora de faixa, comandos malformados e
  variáveis `${ENV:}` não declaradas — em vez de falhar em silêncio depois.

## Known limits / Limites conhecidos

- The service usually runs as root (it needs `systemctl`, `journalctl` and
  database restarts). Whoever can write the configuration folder controls the
  monitor; the installer shows the program's warning when that folder belongs to
  a non-root user (that is the normal setup: run the installer with `sudo` from
  the user's shell).
- **The terminal notice (`wall`) is a broadcast.** With `terminal_notify.enabled` (the model ships
  it on, and `users: []` means every logged-in user) the alert text reaches every terminal. The
  text goes through the same secret mask as the Telegram message, but host, database, service and
  URL names are still information: list the users in `terminal_notify.users`, or disable the
  channel on machines where other people are logged in.
- `http.insecure: true` disables TLS verification **for every** HTTPS check of
  that machine. Use it only where you accept that.
- The `install.sh` of the one-liner itself (`curl … | sudo bash`) runs **before**
  any verification and is not checked: it is the same trust level as running any
  script from the network as root. After that first run, `--update` and
  `--uninstall` verify the downloaded `install.sh` by SHA-256 before running it.
  `--rollback` downloads nothing: it only compiles and runs the `selftest` of a backup
  kept on the machine.
- SHA-256 is verified against the `SHA256SUMS` of the **same** source: it
  protects against corruption and broken builds, not against a compromised
  repository (the internal Gitea is plain HTTP on the LAN). For that, compare the source's `SHA256SUMS` with a second, trusted copy — inside a trusted clone:
  `curl -fsSL <URL>/SHA256SUMS | diff - SHA256SUMS && echo confere`. Equal files mean a trustworthy
  program, because the installer only installs what matches that file.

Em português:
- O serviço normalmente roda como root (precisa de `systemctl`, `journalctl` e
  restarts de banco). Quem pode escrever na pasta de configuração controla o
  monitor; o instalador mostra o aviso do programa quando essa pasta pertence a um
  usuário não-root (é o arranjo normal: rode o instalador com `sudo` a partir do
  shell desse usuário).
- `http.insecure: true` desliga a verificação de TLS para **todos** os checks HTTPS
  da máquina. Use só onde isso é aceitável.
- **O aviso de terminal (`wall`) é um broadcast.** Com `terminal_notify.enabled` (o modelo vem
  ligado, e `users: []` significa todo usuário logado) o texto do alerta vai para todos os
  terminais. O texto passa pela mesma máscara de segredos da mensagem do Telegram, mas nomes de
  host, banco, serviço e URL continuam sendo informação: liste os usuários em
  `terminal_notify.users`, ou desligue o canal em máquinas onde outras pessoas estão logadas.
- O `install.sh` da própria linha única (`curl … | sudo bash`) roda **antes** de
  qualquer conferência e não é verificado: é o mesmo nível de confiança de rodar
  qualquer script da rede como root. Depois dessa primeira vez, `--update` e
  `--uninstall` conferem o `install.sh` baixado por SHA-256 antes de executá-lo. O
  `--rollback` não baixa nada: só compila e roda o `selftest` de um backup guardado na
  própria máquina.
- SHA-256 é conferido contra o `SHA256SUMS` da **mesma** fonte: protege contra
  corrupção e build quebrado, não contra repositório comprometido (o Gitea interno
  é HTTP puro na LAN). Para isso, compare o `SHA256SUMS` da fonte com uma segunda cópia confiável — dentro de um clone confiável:
  `curl -fsSL <URL>/SHA256SUMS | diff - SHA256SUMS && echo confere`. Arquivos iguais significam
  programa confiável, porque o instalador só instala o que bate com esse arquivo.

## Scope / Escopo

This policy covers `install.sh`, `server-monitor.py` and the generated command
`/usr/local/bin/server-monitor` from this repository.
