# server-monitor — monitor de saúde dirigido por JSON (IamNexa)

[English](README.md) | **Português** · Versão: veja [VERSION](VERSION)

Um monitor de saúde leve para servidores Linux, disparado por um timer do
systemd. **Nada de uma máquina fica no código**: todo comportamento vem do
`settings.json`, toda credencial do `tokens.json` — os dois em
`~/.config/server-monitor/`. O mesmo programa roda em todas as máquinas da
frota; só os dois arquivos JSON mudam.

## Instalar / atualizar (uma linha, idempotente)

```bash
curl -fsSL https://raw.githubusercontent.com/iamnexa-us/server-monitor/main/install.sh | sudo bash
# Windows (PowerShell):
# iwr -useb https://raw.githubusercontent.com/iamnexa-us/server-monitor/main/install.ps1 | iex
# ou a partir de um clone (os arquivos locais são um candidato: a fonte gravada e o repositório
# padrão ainda são consultados e vence a versão mais nova; offline usa o clone e avisa):
git clone https://github.com/iamnexa-us/server-monitor.git && sudo bash server-monitor/install.sh
```

Rode de novo quando quiser: com a mesma versão não muda nada e responde
`[OK] server-monitor vX.YY pronto`. Rode a partir do usuário dono da
configuração (o instalador usa o `~/.config/server-monitor` desse usuário), ou
aponte outra pasta com `sudo env SERVER_MONITOR_CONFIG_DIR=/caminho bash` (forma com pipe) ou
`sudo env SERVER_MONITOR_CONFIG_DIR=/caminho bash install.sh` (a partir de um clone); acrescente
`-s -- --source <URL do espelho>` para gravar um espelho para o `--update`.
O instalador lembra a pasta de configuração que o timer usa: um `--update` feito por outro
administrador continua nela, nunca cria um modelo vazio por cima de uma instalação existente e
nunca muda o dono da pasta (só mudam o dono arquivos criados naquela execução). Nunca rebaixa: se o
repositório tem uma versão mais antiga que a instalada, mantém a instalada e avisa. Mesma versão
com arquivo diferente (edição à mão, ou correção sem novo número): entra o arquivo do repositório e o
que estava instalado vai para o backup.
`--update`, `--rollback` e `--uninstall` **não** aceitam `--config-dir`; para outra pasta, defina
`SERVER_MONITOR_CONFIG_DIR` e use `sudo env SERVER_MONITOR_CONFIG_DIR=/caminho server-monitor --uninstall`.
Rode com `sudo` a partir do shell de um usuário: um shell de root puro (cron, `su -`, console do
root) não tem configuração a associar e o instalador sai com rc=1 (`sudo -i` preserva o `SUDO_USER`).

O timer do systemd exige root, mas a **configuração pertence ao seu usuário**:
rode o instalador com `sudo` a partir do shell desse usuário, não de um shell de root.

### Requisitos

- Linux com systemd, `python3 >= 3.9` (com `zoneinfo`), `curl`, `sha256sum` — conferidos pelo instalador.
- `dig` e `ss` — só para os checks que os usam (HTTP com `resolve_public`, `Ports`); o instalador avisa se faltarem.
- Módulo Python `pymysql` — só para `checks.Databases`. O timer usa o **Python do root**, então instale
  no sistema: `sudo apt install python3-pymysql` (Debian/Ubuntu) ou
  `sudo pip install --break-system-packages pymysql`. Um `pip install pymysql` do seu usuário não é
  visível para o timer; o instalador e o `validate` avisam quando ele falta.

O que o instalador faz, nesta ordem:

1. Localiza o programa (`server-monitor.py`): ao lado do instalador (quando o instalador é um
   arquivo de um clone; lido de um pipe, o diretório corrente não conta) ou baixado do GitHub ou de
   um `--source`, **conferido por SHA-256** contra o `SHA256SUMS` da mesma fonte. Só fica gravada para
   o `--update` uma fonte que passou nessa conferência.
2. Compila e roda o `selftest` interno **antes** de tocar no que está
   instalado. Um candidato quebrado é recusado e a versão anterior segue no ar.
3. Instala o programa em `/usr/local/lib/server-monitor/` e o comando
   `/usr/local/bin/server-monitor`. Só substitui arquivo que leve a marca deste
   projeto no cabeçalho.
4. A configuração **nunca é sobrescrita**. Se a pasta não tem `settings.json`,
   grava o modelo documentado e um `tokens.json` vazio (0600). Depois registra
   o timer.
5. Configuração inválida não bloqueia a atualização do programa: mostra os
   erros e sai com rc=1 para você perceber.

Três fatos a mais sobre o instalador. `server-monitor --update --source X` pega **o instalador e
o programa de X** e, se X passar na conferência de integridade, grava X como a fonte do próximo
`--update`; se X estiver fora do ar, cai na fonte gravada e depois na padrão, avisando; cada fonte é
tentada uma vez e `--source` vale uma vez (a segunda é erro). O
`install.sh --uninstall` funciona com programa instalado de qualquer versão: `--yes` só é
passado quando aquele programa conhece a flag (até a v0.52 ela era recusada e nada era
removido). E caminhos escritos com `~` são expandidos, dentro do timer, para a home do
**dono da pasta de configuração** — um `--update` feito por outro administrador não muda o
histórico, os arquivos de estado nem o contador do `auto_restart` de casa.

## O comando

```bash
server-monitor --version                       # server-monitor vX.YY
server-monitor --update                        # atualiza a partir da fonte gravada (precisa de sudo; mesma versão = nada muda)
server-monitor --rollback [vX.YY]               # restaura uma versão anterior do programa a partir do backup do instalador
server-monitor --uninstall                     # remove programa, comando e timer; MANTÉM settings.json/tokens.json
server-monitor run [--force-send]              # roda todos os checks uma vez (0=OK, 1=falha, 2=erro de config)
server-monitor restarts                        # reinícios por unidade e janela (lê o journal; não altera nada)
server-monitor status                          # timer, último ciclo, pausa e alertas que não chegaram (0=saudável, 1=atenção, 2=config inválida)
sudo server-monitor pause [--for 2h] [--motivo M]   # (stop) desliga o timer até você voltar; install e --update NÃO religam
sudo server-monitor resume                     # (start) religa o timer depois de um pause
sudo server-monitor restart                    # dispara um ciclo agora
server-monitor help                            # mostra todos os comandos
server-monitor install [--config-only]         # cria a configuração a partir do modelo (se ausente) e o timer
server-monitor uninstall [--yes]              # remove o timer e as unidades, mantém a configuração (sem --yes só lista)
server-monitor validate                        # valida settings.json + tokens.json
server-monitor show [--reveal-secrets]        # configuração efetiva (mascarada; --reveal-secrets mostra os valores reais)
server-monitor ensure                          # move credenciais que estejam em settings.json para tokens.json
server-monitor discover [--write]              # lista (ou grava) regras de Ports a partir das portas abertas
server-monitor migrate [--dry-run] [--force] [--host-label N] [--notify-user U]… [--ack-script S] ANTIGO.json   # --notify-user repete por usuário; converte um server-monitor.json antigo (+ mariadb-restart-state.json ao lado)
server-monitor selftest                        # testes internos das funções puras
```

Todo subcomando do programa aceita `--config-dir PASTA`. Ordem de resolução:
`--config-dir`, depois `$SERVER_MONITOR_CONFIG_DIR`, depois uma busca que pega o
primeiro destes que já tenha `settings.json`: `~/.config/server-monitor` do usuário
do sudo, do `$HOME` atual e do dono do script. Com um `$HOME` inesperado o comando
pode pegar outra configuração em silêncio — use `--config-dir` explícito em scripts
e cron. O timer sempre passa o caminho. Se você instalou numa pasta custom
(`SERVER_MONITOR_CONFIG_DIR`), passe `--config-dir /caminho` em **todo** subcomando do programa
(`validate`, `show`, `migrate`…): a busca não a encontra.

`server-monitor --help` mostra os subcomandos do programa; `--version`, `--update`,
`--rollback` e `--uninstall` são tratados pelo próprio comando (wrapper).

## Configuração

| Arquivo | Guarda | Permissão |
|---|---|---|
| `~/.config/server-monitor/settings.json` | Tudo de comportamento: intervalo, checks HTTP, alvos de banco, regras de CPU/disco/portas, unidades systemd, mensagens do Telegram | 0644 — pode editar e compartilhar |
| `~/.config/server-monitor/tokens.json` | Só credenciais: senhas, tokens, chat ids — casados pelo `name` com os itens do `settings.json` | 0600 — mascarado em toda parte, exceto no explícito `show --reveal-secrets` |

- Os dois aceitam comentários (`//` ou `#`) e vírgula final. O `settings.json`
  gravado pelo instalador é o **modelo documentado**: cada chave vem explicada
  ao lado.
- Checks disponíveis (todos desligados por padrão, todos no `settings.json`):
  `HTTP`, `Databases`, `CPU`, `Disk`, `Ports`, `UFW`, `SystemD`, `Custom`,
  `DuplicateProcesses`, `RestartLoops`, `FailedUnits`.
- `host.label` é o nome da máquina nas mensagens e no `status` (vazio = o nome curto do host):
  em cada máquina da frota, um rótulo diferente. O `FailedUnits` nunca denuncia as unidades do
  próprio monitor (`server-monitor.service` e a da volta automática do `pause --for`): depois de
  um ciclo com falha ela fica `failed` até o próximo start, e isso não é alerta.
- `${ENV:NOME}` lê uma variável. Ela precisa estar declarada em
  `systemd.environment` ou `systemd.environment_file` (o timer não enxerga o
  seu shell).
- Alertas vão para o Telegram (modelos e intervalo mínimo configuráveis) e/ou
  para o wall do terminal. Os dois são canais de alerta do mesmo caminho: o erro vai
  sempre para o log, e sai para os canais que a configuração ligar, na mesma cadência
  (`alert_min_seconds`). O aviso de terminal para de repetir depois do acknowledge — o arquivo indicado em
  `paths.state_files.ack`, com `"acknowledged": true` (o programa nunca executa o `terminal_notify.ack_script`;
  só imprime esse caminho no aviso, como lembrete) — e, se devia sair e não saiu, o histórico registra
  `wall=não entregue: <motivo>`. O `selftest` e
  a bateria de testes nunca acionam canal real. No modelo os dois canais vêm ligados e
  `terminal_notify.users: []` significa todo usuário logado: desligue ou liste os usuários antes
  de ativar o primeiro check numa máquina com gente logada.
- Exemplo de `tokens.json` (dois itens do `settings.json` recebendo credencial):

  ```jsonc
  {
    "telegram": { "token": "123456:ABC…", "chat_id": "-1001234567890" },
    "checks": {
      "HTTP": { "items": [ { "name": "Minha API", "headers": { "Authorization": "Bearer …" } } ] },
      "Databases": { "targets": [ { "name": "banco-principal", "user": "monitor", "password": "••••" } ] }
    }
  }
  ```
- `ensure` e `discover --write` regravam o `settings.json` **sem os comentários**
  (fica um `.bak` ao lado). `ensure` e `migrate` também deixam um `tokens.json.bak` (0600) com as
  credenciais anteriores — apague quando não precisar mais. Prefira editar o arquivo à mão para
  manter o modelo documentado.
- Para acrescentar uma máquina: instale, edite o `settings.json`, ponha as
  credenciais no `tokens.json` e rode `server-monitor validate`.

## Depois de instalar: confira em 2 minutos

```bash
server-monitor validate                      # rc=0 válida; rc=2 lista o que corrigir; avisos aparecem como "aviso:"
sudo server-monitor restart                    # um ciclo agora (antes do status: logo após instalar ainda não há ciclo)
server-monitor status                          # timer, último ciclo e pendências (rc=0 saudável; rc=1 atenção; rc=2 config inválida)
sudo systemctl list-timers | grep server-monitor        # nome da unidade = systemd.unit_name
sudo journalctl -u server-monitor.service -n 20 --no-pager
sudo server-monitor run --force-send         # envia o status ao Telegram agora, mesmo sendo OK
server-monitor --config-dir /caminho validate  # se você instalou numa pasta custom
```

No modelo intacto, o `validate` imprime um único `aviso:` — `telegram sem token/chat_id
(tokens.json)` — e, antes do `install`, o do timer ainda não registrado. Qualquer outro `aviso:`
(credencial dentro do `settings.json`, chave desconhecida, permissão) é coisa a corrigir antes de
confiar nos alertas. O `validate` também avisa quando o timer do monitor está desabilitado
(pausado), mascarado (`mask`), parado (habilitado mas inativo: só volta no próximo boot) ou não
registrado.

### Pausar durante uma manutenção

```bash
sudo server-monitor pause --motivo "manutenção do banco"   # pausado: sem ciclo, sem restart, sem alerta
sudo server-monitor resume                                 # volta
sudo server-monitor pause --for 2h                         # pausa com volta automática (90s, 45m, 2h, 1d, 1h30m)
```

Faça isso antes de mexer num banco ou num serviço com `auto_restart` ligado, ou o
monitor pode reiniciá-lo na sua mão. `stop` e `start` são sinônimos de `pause` e `resume`;
`server-monitor status` mostra a pausa (desde quando, por quê) e `sudo server-monitor restart`
dispara um ciclo agora.

A pausa feita com `pause` fica registrada: `install`, `--update` e a linha única continuam
atualizando o programa, mas **não religam o timer** (o instalador avisa no resumo final) —
terminou a manutenção, rode `resume`. As duas formas diferem num reboot:

- `pause` **desabilita** o timer: a pausa **sobrevive a reboot**. Só `resume` (ou
  `sudo systemctl enable --now` no timer do monitor (`systemd.unit_name`)) traz o monitor de volta.
- `pause --for 2h` apenas **para** o timer e agenda a volta: **um reboot na máquina encerra a
  pausa** (o monitor volta com ela) e a volta agendada não sobrevive ao reboot. Se a máquina
  reiniciar antes do prazo e você quiser continuar pausado, pause de novo; o `status` explica. Se o
  systemd não conseguir agendar a volta, o `pause --for` avisa e a pausa vira comum (timer
  desabilitado, rc=1).

O Em lote, atenção: `install` e `--update` numa máquina pausada terminam com rc=0 e um
`[AVISO] … PAUSADO` no resumo — o rc não distingue a máquina que continua pausada. Procure `PAUSADO` na
saída de cada máquina ou rode `server-monitor status` nela depois.

O `uninstall` encerra a pausa (o timer dele foi embora). Se você pausou e depois fez `--rollback`
para uma versão anterior à v0.62 (que não conhece `resume`), religue com
`sudo systemctl enable --now` no timer do monitor (`systemd.unit_name`). Se você pausar na mão
(`sudo systemctl disable --now server-monitor.timer`), qualquer instalação religa o timer: pause de
novo. O `validate` avisa quando o timer está desabilitado. Mudar `interval_seconds` ou qualquer
coisa em `systemd` só chega ao timer depois de rodar `sudo server-monitor install` de novo; o
`validate` avisa quando a unidade em disco não corresponde mais à configuração.

### Quando o alerta não chega

O Telegram depende da rede da própria máquina: se ela fica sem rede (ou sem DNS), nenhum
programa consegue avisar — o monitor não é exceção. Para isso não virar silêncio:

- **Alerta não entregue é contado.** Enquanto o envio falha, o monitor tenta de novo a cada
  ciclo e guarda quantos alertas se perderam (de quando a quando, o último erro de envio, o
  último alerta perdido). Na primeira mensagem que sair — o alerta, ou o status OK — vem a linha
  `N alerta(s) NÃO chegaram ao Telegram entre … e …`. O `status` mostra a pendência.
- **Ausência do monitor vira aviso.** Se o monitor fica sem rodar por muito tempo (máquina
  desligada ou suspensa, ou parada e religada — 3× o intervalo, no mínimo 10 minutos), o primeiro
  ciclo depois avisa `monitor ficou 3h09min sem rodar (último ciclo em …)`. O aviso vai na primeira
  mensagem que conseguir sair: se a rede ainda estiver fora, fica guardado e é repetido até
  chegar. Com o Telegram desligado na configuração, a ausência fica só no log (não vira pendência).
  Pausa feita com `pause` é esperada: não gera aviso, só uma linha no log. Um timer que
  segue **parado** não roda ciclo nenhum — ninguém pode avisar; só o `status` e o `validate`, na
  própria máquina, mostram isso.

Uma máquina que fica offline não consegue contar a própria queda: os avisos acima aparecem
quando ela **volta**. Para saber da queda na hora, numa frota, é preciso um vigia de fora
(heartbeat numa segunda máquina) — ainda não faz parte do produto.

### Laços de restart: várias janelas, checkbox por unidade e relatório

`checks.RestartLoops` conta, por serviço, os reinícios que o systemd registra no journal
(`Scheduled restart job`). Com a janela única padrão (`lookback_minutes`/`threshold`) só o
laço rápido é pego. Para pegar também o laço **lento** — o serviço que reinicia a cada
poucos minutos, há meses — acrescente `windows`:

```json
"RestartLoops": {
  "enabled": true,
  "windows": [{"every": "5m", "threshold": 5}, {"every": "1h", "threshold": 20}, {"every": "24h", "threshold": 100}],
  "monitored": ["all", {"name": "lightdm.service", "enabled": false}],
  "max_restarts": 15,
  "auto_disable": false
}
```

- Cada janela alerta com a sua contagem, e o alerta traz também as outras:
  `RESTART LOOP: api has 31 restarts in 1h (0.5/min) | Total: 4210 | other windows: 5m=0, 24h=88`
  (o nome vem sem `.service`; só contam unidades `.service`).
- `auto_disable` (stop + disable) só olha a janela **mais curta**: o laço lento é reportado, nunca desabilitado.
- Com `windows` definido, `lookback_minutes` e `threshold` não têm efeito (cada janela tem o seu
  limiar); o `validate` avisa se eles foram alterados.
- `monitored` aceita `"all"`, nomes de unidades ou objetos — o checkbox de cada unidade:
  `{"name": "lightdm.service", "enabled": false}` deixa de alertar sobre ela.
- O journal é lido uma vez por ciclo, até a janela mais longa, e só contam mensagens do
  PID 1 (um usuário local não forja um restart com `logger`).

O relatório lista cada unidade que reiniciou, por janela, com o contador do systemd e se ela
está vigiada:

```bash
server-monitor restarts        # lê o journal uma vez; não altera nada (exige permissão de leitura do journal: use sudo se precisar)
```

```
UNIT          5m       1h      24h  SYSTEMD  WATCHED
lightdm        0        0       17        7       no
limiares de alerta: 5m>=5  1h>=20  24h>=100  |  check ligado  |  contagem = reinícios dentro de cada janela; SYSTEMD = contador do systemd
```

### Unidades em estado `failed`

`checks.FailedUnits` alerta sobre **qualquer** unidade do systemd em estado `failed`, mesmo
as que não estão em lista nenhuma: `FAILED UNIT: foo.service (load=loaded active=failed)`.
`ignore` lista as que podem ficar assim de propósito. Para limpar um estado `failed` antigo:
`sudo systemctl reset-failed <unidade>`.

### Migrar do server-monitor antigo (hard-coded)

```bash
server-monitor migrate /caminho/antigo/server-monitor.json --dry-run   # mostra o resultado, não grava
server-monitor migrate /caminho/antigo/server-monitor.json             # grava settings.json (0644) + tokens.json (0600)
server-monitor validate
sudo server-monitor install          # registra o timer para a configuração convertida
```

Antes do `sudo server-monitor install`, decida quem vê os avisos de terminal: a configuração
convertida mantém os checks antigos ligados e vem com `terminal_notify.enabled: true` e `users: []`
(todo usuário logado) — liste os usuários ou desligue o canal antes.

O `migrate` converte o JSON antigo. O estado de cooldown de restart
(`mariadb-restart-state.json`) é procurado primeiro ao lado do JSON antigo e depois na pasta do
log antigo (`full_path`); quando encontrado, vira `db-restart-state.json` em `paths.log_dir` — ou no
`log_dir` padrão do modelo, quando o JSON antigo não tinha `full_path` — e o arquivo antigo é removido.
Sem ele, o contador de retries do `auto_restart` recomeça em zero. Sem permissão de escrita na pasta de
destino (dona do root, por exemplo), nada é convertido, o arquivo antigo fica e um aviso diz isso; rode
com sudo. O `--dry-run` diz qual é o caso (não encontrado, será convertido, ou bloqueado por permissão), no
campo `restart_state`, e a execução real devolve rc≠0 quando a conversão falha.

Se já existe `settings.json` (por exemplo porque você instalou antes), acrescente `--force` para
sobrescrever — os arquivos anteriores ficam como `.bak`. Revise o `settings.json` depois: o
programa antigo tinha comportamento hard-coded que vira configuração explícita. O `settings.json`
gerado vem sem comentários; o modelo documentado é o de um
`server-monitor --config-dir /tmp/modelo install --config-only` numa pasta vazia (depois,
`cat /tmp/modelo/settings.json`) — o mesmo modelo que vive dentro do `server-monitor.py` (não há
arquivo de exemplo separado no repositório). Na conversão com o `migrate`, `--host-label`,
`--notify-user` e `--ack-script` preenchem os campos de host/terminal.

### O que fica onde

| Caminho | O quê | Quem grava |
|---|---|---|
| `~/.config/server-monitor/settings.json` | comportamento (modelo documentado) | você / instalador (só na 1ª instalação) |
| `~/.config/server-monitor/tokens.json` | credenciais (0600) | você |
| `*.bak` ao lado deles | cópia anterior antes de `ensure`, `discover --write` ou `migrate --force` | o programa |
| `.last-config-error` na pasta de config | marcador: a configuração ficou inválida sob o timer | o programa |
| `paths.log_dir` do `settings.json` | histórico (`history_file`), estado por check, `db-restart-state.json` | o timer |
| `~/.local/state/server-monitor/units.json` | quais unidades systemd foram instaladas (usado pelo `uninstall`) | `install`, na home do dono da pasta de configuração |
| `/var/lib/server-monitor/units.json` | o mesmo registro, como root | `install` |
| `/usr/local/lib/server-monitor/server-monitor.py` | o programa | instalador |
| `/usr/local/bin/server-monitor` | o comando (wrapper) | instalador |
| `/var/lib/server-monitor/source`, `config-dir` | fonte do `--update`, pasta de config em uso | instalador (root) |
| `/var/lib/server-monitor/backup/` | `server-monitor.vX.YY.py`, `previous` (versão de antes do último update), `current.py.bak` | instalador / `--rollback` |
| `systemd.unit_dir` (padrão `/etc/systemd/system`) | `<unit_name>.service` / `.timer` | `install` |
| `.server-monitor.lock` em `paths.log_dir` | marcador de que um ciclo está rodando (execuções sobrepostas são puladas) | o timer |
| `/tmp/server-monitor-last-config-error-<hash>` | marcador alternativo quando a pasta de configuração é somente leitura | o programa |

Histórico e estado ficam no `paths.log_dir` / `paths.state_files` do
`settings.json`. Ao copiar a pasta de configuração de outra máquina, rode
`chmod 600 tokens.json` (a cópia costuma chegar 0644; o `validate` avisa, o `run` segue).

O arquivo de histórico é escrito do mais novo para o mais antigo. Quando o Telegram não recebe uma
mensagem (OK periódico ou alerta), a linha termina com ` | telegram=não entregue: <motivo>` — um
Telegram inacessível nunca aparece como `OK` simples no relatório. Se a configuração fica
inválida sob o timer, o programa tenta avisar pelo Telegram e deixa o marcador `.last-config-error`.

## Rollback

Toda atualização guarda o programa anterior em
`/var/lib/server-monitor/backup/server-monitor.vX.YY.py` (um por versão pela qual a
máquina passou — instalação nova não tem nenhum, e o `CHANGELOG.md` diz o que mudou
em cada versão).

```bash
sudo server-monitor --rollback          # volta para a versão que rodava antes do último update
sudo server-monitor --rollback v0.51   # volta para uma versão específica: ls /var/lib/server-monitor/backup
```

O `--rollback` só troca o programa; a configuração nunca é tocada. Antes de restaurar, ele compila e
roda o `selftest` do backup; um backup quebrado não é instalado. Pedir a versão que já está
instalada não muda nada. A versão que saiu fica guardada como `server-monitor.vX.YY.py` (se ainda
não existia) e em `server-monitor.current.py.bak` — este último guarda só a do último rollback, mas
com o arquivo por versão nenhuma se perde. O próximo `--update` ou instalação **avança de novo**
para a versão mais nova do repositório (não é um bloqueio de downgrade).

## Desinstalar

```bash
sudo server-monitor --uninstall          # ou: sudo bash install.sh --uninstall
server-monitor uninstall                 # o próprio programa: só lista; acrescente --yes para remover
```

Remove o timer, as unidades systemd, o programa, o comando e `/var/lib/server-monitor` (inclusive
os backups). O histórico e os estados em `paths.log_dir` ficam. Precisa de rede para baixar o
`install.sh`; offline, rode `sudo bash install.sh --uninstall` a partir de um clone. A pasta de
configuração é mantida (tem suas credenciais); apague à mão se quiser mesmo.

Se o `disable --now` do timer falha (por exemplo sem privilégio), as unidades daquele alvo **não**
são apagadas, os registros ficam para a próxima tentativa e os avisos dizem o motivo. O `uninstall`
do programa só remove arquivos cujo `ExecStart` executa o `server-monitor.py`. Com mais de uma
configuração do mesmo usuário (cada uma com o seu `--config-dir`), só remove as unidades registradas
por **aquela** configuração e diz quais não tocou.

## Para mantenedores

- `VERSION` e `APP_VERSION` (em `server-monitor.py`) precisam bater; o
  instalador avisa se não baterem. Incremente 0,01 a cada mudança (incluindo
  rodadas de revisão).
- Depois de qualquer mudança: `bash tests/selftest.sh` (bateria do instalador,
  tudo em sandbox sobre uma cópia do clone — nunca toca o sistema real) e
  `python3 server-monitor.py selftest`. A bateria leva uns quatro minutos e é limitada
  por CPU: rode com `timeout -k 5 300`, uma de cada vez. Ela também confere que rodar o
  instalador de novo sem nada mudado não regrava nenhum arquivo (compara a data de modificação
  de toda a árvore do sandbox).
- Não escreva a versão à mão nos READMEs: ela vive em `VERSION`.
- O `SHA256SUMS` cobre todos os arquivos rastreados, exceto ele mesmo. Regenere com
  `sha256sum server-monitor.py install.sh VERSION README.md README.pt-BR.md SECURITY.md CHANGELOG.md LICENSE LocalAccessOnly.txt .gitignore tests/selftest.sh > SHA256SUMS`
  como último passo antes do commit; acrescente arquivos novos à lista.

## Segurança

Veja [SECURITY.md](SECURITY.md). Resumo: credenciais só no `tokens.json`
(0600); `show` mascara tudo; o instalador confere SHA-256 e roda o selftest
antes de substituir qualquer coisa. A linha única (`curl … | sudo bash`) roda antes de qualquer
conferência e a fonte é HTTPS do GitHub — os limites estão em [SECURITY.md](SECURITY.md); o `RestartLoops` só conta mensagens
escritas pelo PID 1 (systemd), então nenhum usuário local forja um loop de
restart.

## Licença

[MIT](LICENSE)


## Porte Windows (win-0.2.1) — por Lucia

Portabilidade Windows adicionada por **Lucia**. A edição Windows fica em `windows/`:

- CLI: `server-monitor status|start|stop|restart|update|check|install|purge`
- Shim `server-monitor.bat` no PATH do usuário via `install.ps1` (sem admin, idempotente, `-Purge` remove tudo)
- Checks: disco, RAM, CPU, serviços, portas de escuta, GPU (nvidia-smi), uptime, eventos do Windows, processos duplicados/em loop de restart, HTTP
- `update` consulta o releases do GitHub e nunca rebaixa versão

Instalar: rode `windows\install.ps1` e use `server-monitor status` de qualquer terminal.
