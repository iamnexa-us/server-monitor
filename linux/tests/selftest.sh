#!/bin/bash
# tests/selftest.sh — bateria do instalador do server-monitor, 100% em sandbox (SM_ROOT), sem sudo.
# Uso: bash tests/selftest.sh   (rc 0 = tudo passou). Nunca toca no sistema real: trabalha sobre uma
# CÓPIA do clone, o instalador recusa SM_ROOT sob root/sudo e toda configuração usa systemctl falso.
set -u
ORIG=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
S=$(mktemp -d /tmp/sm-selftest.XXXXXX)
# limpeza mesmo interrompida no meio de um teste de diretório somente-leitura (sem o chmod, o rm falha e o sandbox fica)
trap '[ "${KEEP:-}" = 1 ] || { chmod -R u+rwX -- "$S" 2>/dev/null; rm -rf -- "$S"; }' EXIT
HERE="$S/clone"; mkdir -p "$HERE"
cp "$ORIG"/server-monitor.py "$ORIG"/install.sh "$ORIG"/VERSION "$HERE"/
ROOT="$S/root"; SRC="$S/src"; CFG="$S/cfg"; mkdir -p "$ROOT" "$SRC" "$CFG/units"
W="$ROOT/usr/local/bin/server-monitor"
LIB="$ROOT/usr/local/lib/server-monitor/server-monitor.py"
pass=0; fail=0
t() { if eval "$2" >/dev/null 2>&1; then pass=$((pass+1)); echo "ok   $1"; else fail=$((fail+1)); echo "FAIL $1"; fi; }
serve() { cp "$HERE/server-monitor.py" "$HERE/install.sh" "$HERE/VERSION" "$SRC/"; (cd "$SRC" && sha256sum server-monitor.py install.sh VERSION > SHA256SUMS); }
export SM_ROOT="$ROOT" SERVER_MONITOR_CONFIG_DIR="$CFG" SM_REPO="file://$SRC"
mkdir -p "$S/home"; export HOME="$S/home"
mkdir -p "$S/tmp"; export TMPDIR="$S/tmp"   # temporários do instalador e do comando ficam aqui: sobrou = defeito
mkdir -p "$S/bin"   # sudo e systemctl FALSOS, à frente no PATH: registram a chamada e nunca tocam no systemd de verdade
printf '#!/bin/sh\necho \"$0 $*\" >> %s/sudo-calls.log\nwhile [ \"$#\" -gt 0 ]; do case \"$1\" in -*) shift ;; *) break ;; esac; done\nexec \"$@\"\n' "$S" > "$S/bin/sudo"   # (descarta as opções do sudo)
printf '#!/bin/sh\necho \"systemctl $*\" >> %s/systemctl-calls.log\ncase \"$1\" in\n  is-enabled) echo not-found; exit 4 ;;\n  disable) echo \"Failed to disable unit: Unit file $3 does not exist.\" >&2; exit 1 ;;\n  *) exit 0 ;;\nesac\n' "$S" > "$S/bin/systemctl"
printf '#!/bin/sh\necho wall >> %s/wall-calls.log\n' "$S" > "$S/bin/wall"   # wall falso: registra a chamada e nao incomoda ninguem
printf '#!/bin/sh\necho who >> %s/wall-calls.log\n' "$S" > "$S/bin/who"
chmod +x "$S/bin/sudo" "$S/bin/systemctl" "$S/bin/wall" "$S/bin/who"; export PATH="$S/bin:$PATH"
serve
CFGJSON='{"systemd":{"unit_name":"smtest","unit_dir":"'"$CFG"'/units"},"telegram":{"enabled":false},"terminal_notify":{"enabled":false},"sudo_command":"","paths":{"log_dir":"'"$S"'/log"},"commands":{"systemctl":"/bin/true"},"checks":{"HTTP":{"enabled":false,"items":[]}}}'
printf '%s' "$CFGJSON" > "$CFG/settings.json"; printf '{}' > "$CFG/tokens.json"; chmod 600 "$CFG/tokens.json"
touch "$S/.marker"; sleep 1
# grava_se_mudou isolada (extraída do instalador): só regrava quando muda; alvo-pasta é recusado; arquivo igual reforça o modo 0644
sed -n '/^grava_se_mudou()/,/^}/p' "$HERE/install.sh" > "$S/gsm.sh"
( . "$S/gsm.sh"; printf 'a\n' > "$S/gsm.txt"; chmod 600 "$S/gsm.txt"; touch -d '2020-01-01' "$S/gsm.txt"
  printf 'a\n' | grava_se_mudou "$S/gsm.txt"; r1=$?; m1=$(stat -c %Y "$S/gsm.txt"); o1=$(stat -c %a "$S/gsm.txt")
  printf 'b\n' | grava_se_mudou "$S/gsm.txt"; r2=$?; c2=$(cat "$S/gsm.txt"); o2=$(stat -c %a "$S/gsm.txt")
  mkdir -p "$S/gsm.dir"; printf 'x\n' | grava_se_mudou "$S/gsm.dir"; r3=$?
  printf 'n\n' | grava_se_mudou "$S/gsm.novo"; r4=$?; o4=$(stat -c %a "$S/gsm.novo")
  echo "$r1 $m1 $o1 $r2 $c2 $o2 $r3 $r4 $o4" > "$S/gsm.res" )
# shellcheck disable=SC2034  # usado dentro das strings do eval, abaixo
read -r -a G <<< "$(cat "$S/gsm.res" 2>/dev/null)"
t "grava_se_mudou: arquivo IGUAL não é regravado (data de 2020 preservada) e o modo vira 0644" "[ \"\${G[0]}\" = 0 ] && [ \"\${G[1]}\" = \"\$(date -d '2020-01-01' +%s)\" ] && [ \"\${G[2]}\" = 644 ]"
t "grava_se_mudou: conteúdo diferente regrava, com modo 0644" "[ \"\${G[3]}\" = 0 ] && [ \"\${G[4]}\" = b ] && [ \"\${G[5]}\" = 644 ]"
t "grava_se_mudou: alvo-pasta é recusado (rc=1) sem deixar temporário; arquivo novo nasce 0644" "[ \"\${G[6]}\" = 1 ] && [ \"\${G[7]}\" = 0 ] && [ \"\${G[8]}\" = 644 ] && [ -z \"\$(ls \"\$S\"/gsm.*.novo.* 2>/dev/null)\" ] && [ -z \"\$(ls -d \"\$S\"/gsm.dir.novo.* 2>/dev/null)\" ]"
tmpcount() { find "$S/tmp" -mindepth 1 -maxdepth 1 2>/dev/null | wc -l; }

# ---- instalação limpa e idempotência
t "instalação limpa rc=0" "bash $HERE/install.sh"
t "programa instalado" "[ -s $LIB ]"
t "comando instalado e executável" "[ -x $W ]"
t "--version do comando" "\$W --version | grep -q 'server-monitor v'"
t "timer registrado (unidades no sandbox)" "[ -e $CFG/units/smtest.timer ] && [ -e $CFG/units/smtest.service ]"
t "fonte gravada para --update" "[ -s $ROOT/var/lib/server-monitor/source ]"

# ---- instalação a partir do clone: o clone é um candidato; com as fontes fora do ar ele vence (HB m6)
cp "$SRC/SHA256SUMS" "$HERE/SHA256SUMS"
t "instalação a partir do clone usa os arquivos locais (rc=0)" "SM_REPO=file:///tmp/sm-nao-existe bash \$HERE/install.sh && cmp -s \$HERE/server-monitor.py \$LIB"
t "ao instalar pelo clone diz que usou o candidato local e qual fonte vale para o --update" "bash \$HERE/install.sh | grep -q 'candidato local do clone'"
rm -f "$HERE/SHA256SUMS"
t "repassa subcomando e código de retorno (validate rc=0)" "\$W validate"
BEFORE=$(sha256sum "$LIB" | cut -d' ' -f1)
t "2ª instalação é idempotente (rc=0)" "bash $HERE/install.sh"
t "2ª instalação não troca o arquivo" "[ \"\$(sha256sum $LIB | cut -d' ' -f1)\" = $BEFORE ]"
t "tokens.json preservado (não sobrescrito)" "[ \"\$(cat $CFG/tokens.json)\" = '{}' ]"
t "--update na mesma versão rc=0" "bash \$W --update"
t "--update não deixa resto em /tmp" "[ \$(tmpcount) = 0 ]"

# ---- --update vindo de outra pasta de config (outro usuário): NÃO cria modelo vazio nem troca de config
mkdir -p "$S/othercfg"
t "--update com outra pasta vazia não cria modelo (rc=1)" "SERVER_MONITOR_CONFIG_DIR=\$S/othercfg bash \$W --update; [ \$? = 1 ]"
t "nenhum settings.json criado na pasta errada" "[ ! -e \$S/othercfg/settings.json ]"
t "configuração usada continua sendo a original" "[ \"\$(head -n 1 \$ROOT/var/lib/server-monitor/config-dir)\" = \"\$CFG\" ]"
t "--update normal depois disso (rc=0)" "bash \$W --update"

# ---- versão mais nova
cp "$HERE/server-monitor.py" "$S/orig.py"; V=$(cat "$HERE/VERSION")
sed -i "s/^APP_VERSION = 'v\([0-9.]*\)'/APP_VERSION = 'v99.1'/" "$HERE/server-monitor.py"; printf 'v99.1\n' > "$HERE/VERSION"; serve
t "--update instala a versão mais nova" "bash \$W --update"
t "versão instalada é a nova" "\$W --version | grep -q 'v99.1'"
t "backup da versão anterior" "[ -s $ROOT/var/lib/server-monitor/backup/server-monitor.v${V#v}.py ]"
t "lembrada a versão que rodava antes do update" "[ \"\$(cat \$ROOT/var/lib/server-monitor/backup/previous)\" = \"$V\" ]"

# ---- candidatos ruins nunca substituem o instalado
printf '\ndef x(:\n' >> "$HERE/server-monitor.py"; sed -i "s/v99.1/v99.2/" "$HERE/VERSION"; serve
t "--update com candidato que não compila falha (rc!=0)" "! bash \$W --update"
t "versão boa continua instalada" "\$W --version | grep -q 'v99.1'"
cp "$S/orig.py" "$HERE/server-monitor.py"; sed -i "s/^APP_VERSION = 'v\([0-9.]*\)'/APP_VERSION = 'v99.3'/" "$HERE/server-monitor.py"; printf 'v99.3\n' > "$HERE/VERSION"; serve
sed -i '1s/^/t /' "$SRC/server-monitor.py"
t "--update com SHA divergente falha (rc!=0)" "! bash \$W --update"
t "versão boa continua instalada (SHA)" "\$W --version | grep -q 'v99.1'"
t "resto em /tmp não cresce com candidatos recusados" "[ \$(tmpcount) = 0 ]"

# ---- candidato que compila mas cujo selftest interno falha (HB m6)
cp "$S/orig.py" "$HERE/server-monitor.py"
sed -i "s/^APP_VERSION = 'v\([0-9.]*\)'/APP_VERSION = 'v99.4'/; s/^    tests = \[\]$/    tests = []\n    import sys; sys.exit(3)/" "$HERE/server-monitor.py"
printf 'v99.4\n' > "$HERE/VERSION"; serve
t "--update com candidato cujo selftest interno falha é recusado (rc!=0)" "! bash \$W --update"
t "versão boa continua instalada (selftest interno)" "\$W --version | grep -q 'v99.1'"

# ---- install.sh baixado com SHA divergente: o comando recusa antes de rodar (HB m6)
cp "$S/orig.py" "$HERE/server-monitor.py"; sed -i "s/^APP_VERSION = 'v\([0-9.]*\)'/APP_VERSION = 'v99.5'/" "$HERE/server-monitor.py"
printf 'v99.5\n' > "$HERE/VERSION"; serve
sed -i 's/^[0-9a-f]\{64\}  install\.sh$/0000000000000000000000000000000000000000000000000000000000000000  install.sh/' "$SRC/SHA256SUMS"
t "--update com install.sh de SHA divergente é recusado (rc!=0)" "! bash \$W --update"
t "versão boa continua instalada (SHA do install.sh)" "\$W --version | grep -q 'v99.1'"

# ---- não rebaixa
cp "$S/orig.py" "$HERE/server-monitor.py"; printf '%s\n' "$V" > "$HERE/VERSION"; serve
t "não rebaixa para $V (rc=0, mantém v99.1)" "bash \$W --update"
t "continua na v99.1 após tentativa de rebaixar" "\$W --version | grep -q 'v99.1'"

# ---- rollback
V2=$(ls "$ROOT/var/lib/server-monitor/backup" | sed -n 's/server-monitor\.\(v[0-9.]*\)\.py/\1/p' | sort -V | tail -n 1)
t "--rollback sem argumento rc=0" "bash \$W --rollback"
t "--rollback restaura a versão do backup ($V2)" "[ -n \"$V2\" ] && \$W --version | grep -q \"$V2\""
t "--rollback para versão inexistente falha (rc!=0)" "! bash \$W --rollback v0.0.1"
t "--rollback para a versão já instalada não muda nada (rc=0)" "bash \$W --rollback \"$V2\" && \$W --version | grep -q \"$V2\""
t "a versão mais nova continua no backup depois do rollback" "[ -s $ROOT/var/lib/server-monitor/backup/server-monitor.v99.1.py ]"
t "sem __pycache__ no clone de quem chama nem no backup" "[ ! -e $HERE/__pycache__ ] && [ ! -e $ROOT/var/lib/server-monitor/backup/__pycache__ ]"
sed -i "s/^APP_VERSION = 'v\([0-9.]*\)'/APP_VERSION = 'v99.1'/" "$HERE/server-monitor.py"; printf 'v99.1\n' > "$HERE/VERSION"; serve
bash "$HERE/install.sh" >/dev/null 2>&1   # repõe a versão mais nova para os testes seguintes

# ---- fonte inacessível
printf 'file:///tmp/sm-nao-existe\n' > "$ROOT/var/lib/server-monitor/source"
t "--update com o espelho fora do ar usa a fonte padrão (rc=0)" "bash \$W --update"
t "versão boa continua instalada (sem fonte)" "\$W --version | grep -q 'v99.1'"
printf 'file://%s\n' "$SRC" > "$ROOT/var/lib/server-monitor/source"

# ---- --source ruim seguida de boa: instala e grava a fonte BOA
t "--source ruim + boa instala (rc=0)" "bash \$HERE/install.sh --source file:///tmp/sm-nao-existe"
t "fonte gravada é a que venceu" "[ \"\$(head -n 1 \$ROOT/var/lib/server-monitor/source)\" = \"file://$SRC\" ]"
mkdir -p "$S/badsrc"; cp "$SRC/VERSION" "$S/badsrc/"; printf 'arquivo corrompido\n' > "$S/badsrc/server-monitor.py"
(cd "$S/badsrc" && sha256sum server-monitor.py > SHA256SUMS); sed -i 's/^[0-9a-f]*/0000000000000000000000000000000000000000000000000000000000000000/' "$S/badsrc/SHA256SUMS"
t "--source corrompida + boa: instala da boa (rc=0)" "bash \$HERE/install.sh --source file://$S/badsrc --source file://$SRC"
t "--source corrompida NÃO é gravada" "[ \"\$(head -n 1 \$ROOT/var/lib/server-monitor/source)\" = \"file://$SRC\" ]"

# ---- forma pipe: o diretório corrente NÃO é tratado como clone (HB P2/P3)
mkdir -p "$S/fakecwd"; sed "s/^APP_VERSION = 'v\([0-9.]*\)'/APP_VERSION = 'v99.9'/" "$S/orig.py" > "$S/fakecwd/server-monitor.py"
(cd "$S/fakecwd" && sha256sum server-monitor.py > SHA256SUMS)
t "pipe com clone falso no diretório corrente instala da fonte indicada" "(cd \$S/fakecwd && bash -s -- --source file://$SRC < \$HERE/install.sh) && \$W --version | grep -q 'v99.1'"
t "o clone falso não foi instalado" "! \$W --version | grep -q 'v99.9'"

# ---- sinal no meio do download não deixa temporário (HB C2/C3) — porta livre escolhida na hora: duas baterias podem rodar em paralelo
SM_TEST_PORT=$(python3 -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])'); export SM_TEST_PORT
python3 - "$SRC" <<'EOF' &
import http.server, os, sys, time
root = sys.argv[1]
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        path = os.path.join(root, self.path.lstrip('/'))
        if not os.path.isfile(path):
            self.send_response(404); self.end_headers(); return
        time.sleep(6)
        body = open(path, 'rb').read()
        self.send_response(200); self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body)
    def log_message(self, *a): pass
http.server.ThreadingHTTPServer(('127.0.0.1', int(os.environ['SM_TEST_PORT'])), H).serve_forever()
EOF
SLOW=$!; sleep 1
bash "$HERE/install.sh" --source "http://127.0.0.1:$SM_TEST_PORT" >/dev/null 2>&1 & JOB=$!
sleep 3; if [ -d "$S/tmp" ] && [ "$(ls "$S/tmp" | wc -l)" -gt 0 ]; then HAD_TMP=1; else HAD_TMP=0; fi
kill -TERM "$JOB" 2>/dev/null; wait "$JOB" 2>/dev/null
t "havia temporário durante o download lento" "[ $HAD_TMP = 1 ]"
t "SIGTERM no meio do download: nenhum temporário sobra" "[ \$(tmpcount) = 0 ]"
kill "$SLOW" 2>/dev/null; wait "$SLOW" 2>/dev/null

# ---- arquivo de outro projeto nunca é substituído
cp "$S/orig.py" "$HERE/server-monitor.py"; printf '%s\n' "$V" > "$HERE/VERSION"; serve
printf '#!/bin/sh\necho alheio\n' > "$ROOT/usr/local/bin/server-monitor"
t "comando de outro projeto: recusa (rc!=0)" "! bash \$HERE/install.sh"
t "comando de outro projeto intacto" "grep -q alheio \$ROOT/usr/local/bin/server-monitor"
printf '#!/bin/sh\necho alheio\n' > "$LIB"
t "programa de outro projeto: recusa (rc!=0)" "! bash \$HERE/install.sh"
t "programa de outro projeto intacto" "grep -q alheio \$LIB"
rm -f "$LIB" "$ROOT/usr/local/bin/server-monitor"; bash "$HERE/install.sh" >/dev/null 2>&1

# ---- mesma versão com conteúdo diferente (correção sem novo número, ou edição à mão): entra o candidato, com backup
printf '%s\n# editado à mão\n' "$(cat "$LIB")" > "$LIB"
VLIB=$(sed -n "s/^APP_VERSION = 'v\([0-9.]*\)'.*/\1/p" "$LIB" | head -n 1)   # a versão do arquivo instalado: é ela que nomeia o backup
t "mesma versão com conteúdo diferente: o candidato é instalado (rc=0) e avisa o que fez" "bash $HERE/install.sh > \$S/mesma.out 2>&1 && cmp -s \$HERE/server-monitor.py \$LIB && grep -q 'é diferente do candidato' \$S/mesma.out"
t "… o arquivo que estava instalado fica no backup da versão" "[ -s \$ROOT/var/lib/server-monitor/backup/server-monitor.v$VLIB.py ] && grep -q 'editado à mão' \$ROOT/var/lib/server-monitor/backup/server-monitor.v$VLIB.py"
t "… e a instalação seguinte é idempotente de novo (sem aviso de diferença)" "bash \$HERE/install.sh > \$S/mesma2.out 2>&1; ! grep -q 'é diferente do candidato' \$S/mesma2.out"
sed -i '/^APP_VERSION = /d' "$LIB"   # simula um programa muito antigo, sem APP_VERSION
t "programa sem APP_VERSION é substituído (rc=0) e a cópia do que saiu fica fora da lista de versões" "bash \$HERE/install.sh > \$S/semver.out 2>&1 && cmp -s \$HERE/server-monitor.py \$LIB && [ -s \$ROOT/var/lib/server-monitor/backup/server-monitor.sem-versao.py ] && [ ! -e \$ROOT/var/lib/server-monitor/backup/server-monitor.v.py ] && grep -q 'não tem APP_VERSION' \$S/semver.out"

# ---- configuração inválida: programa atualiza, mostra e rc=1
cp "$CFG/settings.json" "$S/settings.good"
printf '{"interval_seconds":"abc","sudo_command":"","telegram":{"enabled":false},"terminal_notify":{"enabled":false},"commands":{"systemctl":"/bin/true"},"systemd":{"unit_name":"smtest","unit_dir":"%s/units"}}' "$CFG" > "$CFG/settings.json"
t "instalação com configuração inválida retorna rc=1" "bash \$HERE/install.sh; [ \$? = 1 ]"
t "mostra o erro da configuração" "bash \$HERE/install.sh | grep -q 'interval_seconds deve ser número'"
t "programa segue instalado e íntegro com config inválida" "\$W --version | grep -q 'server-monitor v'"
cp "$S/settings.good" "$CFG/settings.json"

# ---- desinstalação pelo comando (fonte gravada não normalizada, X/install.sh: uma tentativa só, como no --update)
printf 'file://%s/install.sh\n' "$SRC" > "$ROOT/var/lib/server-monitor/source"
bash $W --uninstall > "$S/uninst-cmd.out" 2>&1; t "--uninstall rc=0" "[ $? = 0 ]"
t "… e normaliza a fonte gravada: baixa o instalador UMA vez, sem aviso de queda" "[ \"\$(grep -c 'usando ' \$S/uninst-cmd.out)\" = 1 ] && ! grep -q 'não respondeu' \$S/uninst-cmd.out"
t "comando removido" "[ ! -e $W ]"
t "programa removido" "[ ! -e $LIB ]"
t "unidades removidas" "[ ! -e $CFG/units/smtest.timer ] && [ ! -e $CFG/units/smtest.service ]"
t "settings.json preservado" "[ -s $CFG/settings.json ]"
t "tokens.json preservado" "[ -s $CFG/tokens.json ]"
t "2º uninstall (pelo instalador) rc=0" "bash $HERE/install.sh --uninstall"
t "uninstall pelo instalador com TMPDIR quebrado: rc=0 (não depende do cache do Python)" "TMPDIR=$S/nao-existe bash $HERE/install.sh --uninstall"
t "--help com TMPDIR quebrado: rc=0, mostra o uso e não fala em cache do Python" "TMPDIR=$S/nao-existe bash $HERE/install.sh --help > \$S/help.out 2>&1 && grep -q 'install.sh' \$S/help.out && ! grep -q 'cache do Python' \$S/help.out"
t "reinstall depois do uninstall (rc=0)" "bash \$HERE/install.sh && \$W --version | grep -q 'server-monitor v'"

t "até aqui nem o instalador nem o programa chamam sudo, systemctl, who ou wall (nem falsos)" "[ ! -e $S/sudo-calls.log ] && [ ! -e $S/systemctl-calls.log ] && [ ! -e $S/wall-calls.log ]"

# ---- idempotência de verdade: rodar o instalador de novo sem nada mudado não regrava NENHUM arquivo (a data de
# modificação só muda quando o conteúdo muda): wrapper, config-dir, source, registro, unidades e estado
sleep 1; touch "$S/.marker2"   # (datas em nanossegundos: o que foi gravado antes do marker é mais antigo, sem espera extra)
t "instalação repetida sem mudanças rc=0" "bash \$HERE/install.sh"
t "instalação repetida não regrava nenhum arquivo da árvore do sandbox (data de modificação igual)" "[ -z \"\$(find \$ROOT \$CFG \$S/home \$S/log -type f -newer \$S/.marker2 2>/dev/null)\" ]"

# ---- pause / resume / status / restart / help: a pausa registrada sobrevive a install e --update (o timer NÃO é
# religado no meio de uma manutenção); resume religa; status resume o que precisa de atenção. Config e HOME próprios;
# os systemctl e systemd-run FALSOS de $S/bin2 aceitam disable e registram em systemctl2-calls.log; o sudo é o falso da bateria
CFGX="$S/cfgx"; mkdir -p "$S/bin2" "$S/homex" "$CFGX/units"
printf '#!/bin/sh\necho "systemctl $*" >> %s/systemctl2-calls.log\nexit 0\n' "$S" > "$S/bin2/systemctl"
printf '#!/bin/sh\necho "systemd-run $*" >> %s/systemctl2-calls.log\nexit 0\n' "$S" > "$S/bin2/systemd-run"
chmod +x "$S/bin2/systemctl" "$S/bin2/systemd-run"
printf '{"systemd":{"unit_name":"smcli","unit_dir":"%s/units"},"telegram":{"enabled":false},"terminal_notify":{"enabled":false},"sudo_command":"%s/bin/sudo","paths":{"log_dir":"%s/logx"},"commands":{"systemctl":"%s/bin2/systemctl","systemd-run":"%s/bin2/systemd-run"},"checks":{"HTTP":{"enabled":false,"items":[]}}}' "$CFGX" "$S" "$S" "$S" "$S" > "$CFGX/settings.json"
printf '{}' > "$CFGX/tokens.json"
X() { HOME="$S/homex" SERVER_MONITOR_CONFIG_DIR="$CFGX" bash "$W" --config-dir "$CFGX" "$@"; }
: > "$S/systemctl2-calls.log"
X status > "$S/status.out" 2>&1; RC=$?
t "status antes do install: rc=1 (sem último ciclo = atenção) e só lê (não liga nem desliga nada)" "[ $RC = 1 ] && grep -q 'PRECISA DE ATENÇÃO' \$S/status.out && grep -q 'is-enabled smcli.timer' \$S/systemctl2-calls.log && ! grep -qE 'systemctl (enable|disable|start|stop) ' \$S/systemctl2-calls.log"
X pause --motivo "manutencao do banco" > "$S/pause.out" 2>&1; RC=$?
t "pause rc=0, desliga o timer (disable --now) e registra o motivo" "[ $RC = 0 ] && grep -q 'disable --now smcli.timer' \$S/systemctl2-calls.log && grep -q 'manutencao do banco' \$S/pause.out"
t "pause avisa que --update não religa e como voltar" "grep -q 'NÃO religam' \$S/pause.out && grep -q 'resume' \$S/pause.out"
# shellcheck disable=SC2034  # usado dentro das strings do eval, abaixo
N_EN=$(grep -c 'enable --now smcli.timer' "$S/systemctl2-calls.log")
HOME="$S/homex" SERVER_MONITOR_CONFIG_DIR="$CFGX" bash "$HERE/install.sh" > "$S/inst-pause.out" 2>&1; RC=$?
t "install com o monitor pausado rc=0 e o timer NÃO religado" "[ $RC = 0 ] && [ \"\$(grep -c 'enable --now smcli.timer' \$S/systemctl2-calls.log)\" = \"\$N_EN\" ]"
t "install avisa que manteve a pausa (e o motivo)" "grep -q 'PAUSADO' \$S/inst-pause.out && grep -q 'manutencao do banco' \$S/inst-pause.out"
t "… e o aviso vai no resumo final do instalador (nada de 'pronto' com o timer desligado)" "grep -q 'pronto (avisos: .*PAUSADO' \$S/inst-pause.out"
X status > "$S/status.out" 2>&1; RC=$?
t "status com pausa: rc=1 e diz desde quando e por quê" "[ $RC = 1 ] && grep -q 'pausado desde' \$S/status.out && grep -q 'manutencao do banco' \$S/status.out"
X pause --for 90m > "$S/pause2.out" 2>&1; RC=$?
t "pause --for 90m: só PARA o timer (um reboot encerra a pausa) e agenda a volta automática (systemd-run)" "[ $RC = 0 ] && grep -q 'volta sozinho' \$S/pause2.out && grep -q -- '--on-active 5400s' \$S/systemctl2-calls.log && grep -q 'systemctl stop --now smcli.timer' \$S/systemctl2-calls.log"
: > "$S/systemctl2-calls.log"
X pause --motivo "de novo" > "$S/pause3.out" 2>&1; RC=$?
t "pause sem --for cancela a volta agendada antes (o monitor NÃO volta sozinho no meio da manutenção)" "[ $RC = 0 ] && grep -q 'systemctl stop smcli-resume.timer' \$S/systemctl2-calls.log && ! grep -q 'systemd-run' \$S/systemctl2-calls.log && grep -q 'sem volta automática' \$S/pause3.out"
X resume > "$S/resume.out" 2>&1; RC=$?
t "resume rc=0: cancela a volta automática e religa o timer" "[ $RC = 0 ] && grep -q 'religado' \$S/resume.out && grep -q 'stop smcli-resume.timer' \$S/systemctl2-calls.log && [ \"\$(grep -c 'enable --now smcli.timer' \$S/systemctl2-calls.log)\" -gt \"\$N_EN\" ]"
X restart > "$S/restart.out" 2>&1; RC=$?
t "restart dispara um ciclo agora (start no service)" "[ $RC = 0 ] && grep -q 'start smcli.service' \$S/systemctl2-calls.log"
X help > "$S/help.out" 2>&1; RC=$?
t "help mostra todos os comandos, inclusive os novos" "[ $RC = 0 ] && grep -q ' pause ' \$S/help.out && grep -q ' status ' \$S/help.out"
X pause --motivo "fim" > "$S/pause4.out" 2>&1
: > "$S/systemctl2-calls.log"   # o teste abaixo confere o stop feito pelo UNINSTALL: o log começa limpo
X uninstall --yes > "$S/uninst-cli.out" 2>&1; RC=$?
# shellcheck disable=SC2034  # usado dentro das strings do eval, abaixo
N_EN2=$(grep -c 'enable --now smcli.timer' "$S/systemctl2-calls.log")
HOME="$S/homex" SERVER_MONITOR_CONFIG_DIR="$CFGX" bash "$HERE/install.sh" > "$S/reinst.out" 2>&1; RC2=$?
t "uninstall encerra a pausa (e cancela a volta automática): a reinstalação religa o timer e não herda a pausa" "[ $RC = 0 ] && [ $RC2 = 0 ] && [ \"\$(grep -c 'enable --now smcli.timer' \$S/systemctl2-calls.log)\" -gt \"\$N_EN2\" ] && ! grep -q 'PAUSADO' \$S/reinst.out && grep -q 'systemctl stop smcli-resume.timer' \$S/systemctl2-calls.log"
rm -rf -- "$CFGX" "$S/homex"
SERVER_MONITOR_CONFIG_DIR="$CFG" bash "$HERE/install.sh" > /dev/null 2>&1   # a instalação volta a ser a da bateria ($CFG)
# ---- --uninstall recusa LIB de outro projeto; programa removido à mão com unidade restante (HB m6)
cp "$LIB" "$S/lib.good"; printf '#!/bin/sh\necho alheio\n' > "$LIB"
t "--uninstall com LIB de outro projeto: recusa (rc!=0)" "! bash \$HERE/install.sh --uninstall"
t "LIB alheio intacto depois do --uninstall" "grep -q alheio \$LIB"
cp "$S/lib.good" "$LIB"
rm -f "$LIB"
t "--version sem o programa instalado: rc=1, diz que o programa está ausente e não estoura traceback do python" "\$W --version > \$S/ver.out 2>&1; [ \$? = 1 ] && grep -q 'programa ausente' \$S/ver.out && ! grep -q 'Traceback\|No such file' \$S/ver.out"
t "--update sem o programa instalado: rc=1 e diz que o programa está ausente (antes de qualquer sudo)" "\$W --update > \$S/upd-sem.out 2>&1; [ \$? = 1 ] && grep -q 'programa ausente' \$S/upd-sem.out"
t "--rollback sem o programa instalado: rc=1 e diz que o programa está ausente (antes de qualquer sudo)" "\$W --rollback > \$S/rb-sem.out 2>&1; [ \$? = 1 ] && grep -q 'programa ausente' \$S/rb-sem.out"
t "--uninstall sem o programa e com unidade restante: erro (rc!=0), mesmo sem a variável" "! env -u SERVER_MONITOR_CONFIG_DIR bash \$HERE/install.sh --uninstall"
t "o comando não foi removido e a unidade continua no disco" "[ -x \$W ] && [ -e \$CFG/units/smtest.timer ]"
cp "$S/lib.good" "$LIB"

# ---- desinstalação com settings.json quebrado: o timer é removido do mesmo jeito (config ilegível = comandos padrão, aqui falsos)
bash $HERE/install.sh >/dev/null 2>&1
t "registro das unidades gravado (~/.local/state)" "[ -s $S/home/.local/state/server-monitor/units.json ]"
printf '{ oops' > "$CFG/settings.json"
python3 $LIB --config-dir $CFG uninstall --yes > "$S/uninst.out" 2>&1; RC_UN=$?; t "app uninstall com settings.json quebrado remove o timer (rc=0)" "[ $RC_UN = 0 ]"
t "unidades removidas com settings quebrado" "[ ! -e $CFG/units/smtest.timer ] && [ ! -e $CFG/units/smtest.service ]"
cp "$S/settings.good" "$CFG/settings.json"; bash "$HERE/install.sh" >/dev/null 2>&1

# ---- install.sh --uninstall com a pasta de configuração REGISTRADA que já não existe: o caminho segue explícito (IB, rodada 30)
printf '%s\n' "$S/nao-existe/cfg" > "$ROOT/var/lib/server-monitor/config-dir"
env -u SERVER_MONITOR_CONFIG_DIR bash $HERE/install.sh --uninstall > "$S/uninst-sem.out" 2>&1; RC_SEM=$?
printf '%s\n' "$CFG" > "$ROOT/var/lib/server-monitor/config-dir"
t "… rc=0 e o programa nunca é chamado sem caminho (nada de 'configuração padrão')" "[ $RC_SEM = 0 ] && ! grep -q 'configuração padrão' \$S/uninst-sem.out && grep -q 'não existe mais' \$S/uninst-sem.out"
t "… as unidades registradas das outras configurações saem, e o programa também" "[ ! -e \$LIB ] && [ ! -e \$CFG/units/smtest.timer ]"
SERVER_MONITOR_CONFIG_DIR="$CFG" bash $HERE/install.sh >/dev/null 2>&1   # instalado de novo para os testes seguintes
# ---- uninstall em duas rodadas: a 1ª remove os arquivos e FALHA no daemon-reload; a 2ª (nada a remover) repete o reload e limpa os registros
mkdir -p "$S/cfgDR/units"
printf '#!/bin/sh\nif [ "$1" = daemon-reload ] && [ ! -e %s/cfgDR/units/server-monitordr.service ] && [ ! -e %s/dr-ok ]; then touch %s/dr-ok; exit 1; fi\necho "systemctl $*" >> %s/systemctl-calls.log\nexit 0\n' "$S" "$S" "$S" "$S" > "$S/bin/systemctl-dr"; chmod 755 "$S/bin/systemctl-dr"
printf '{"systemd":{"unit_name":"server-monitordr","unit_dir":"%s/cfgDR/units"},"telegram":{"enabled":false},"terminal_notify":{"enabled":false},"sudo_command":"","paths":{"log_dir":"%s/logdr"},"commands":{"systemctl":"%s/bin/systemctl-dr"},"checks":{"HTTP":{"enabled":false,"items":[]}}}' "$S" "$S" "$S" > "$S/cfgDR/settings.json"
printf '{}' > "$S/cfgDR/tokens.json"; chmod 600 "$S/cfgDR/tokens.json"
python3 $LIB --config-dir "$S/cfgDR" install > "$S/dr0.out" 2>&1
python3 $LIB --config-dir "$S/cfgDR" uninstall --yes > "$S/dr1.out" 2>&1; RC_DR1=$?
rm -f "$S/dr-tem1"; grep -q server-monitordr "$S/home/.local/state/server-monitor/units.json" 2>/dev/null && touch "$S/dr-tem1"   # foto logo após a 1ª rodada (a 2ª limpa os registros)
: > "$S/systemctl-calls.log"
python3 $LIB --config-dir "$S/cfgDR" uninstall --yes > "$S/dr2.out" 2>&1; RC_DR2=$?
t "uninstall cujo daemon-reload falha: rc!=0, arquivos removidos e os registros ficam para a próxima" "[ $RC_DR1 != 0 ] && [ ! -e \$S/cfgDR/units/server-monitordr.timer ] && [ -e \$S/dr-tem1 ]"
t "… a 2ª rodada (nada a remover) repete o daemon-reload, dá rc=0 e limpa os registros" "[ $RC_DR2 = 0 ] && [ \"\$(grep -c daemon-reload \$S/systemctl-calls.log)\" -ge 1 ] && ! grep -q server-monitordr \$S/home/.local/state/server-monitor/units.json"
rm -rf "$S/cfgDR"
# ---- uninstall COMPLETO pelo instalador com TMPDIR quebrado (com o programa instalado: não depende do cache do Python)
TMPDIR=$S/nao-existe bash $HERE/install.sh --uninstall > "$S/uninst-tmpdir.out" 2>&1
t "uninstall completo com TMPDIR quebrado: rc=0, unidades e programa removidos" "[ \$? = 0 ] && [ ! -e \$CFG/units/smtest.timer ] && [ ! -e \$LIB ] && ! grep -q 'cache do Python' \$S/uninst-tmpdir.out"
SERVER_MONITOR_CONFIG_DIR="$CFG" bash $HERE/install.sh >/dev/null 2>&1
# ---- --uninstall do comando com a fonte PADRÃO gravada com barra final e a fonte gravada morta: o aviso cita a fonte normalizada
SM_REPO="file://$SRC/" SERVER_MONITOR_CONFIG_DIR="$CFG" bash $HERE/install.sh >/dev/null 2>&1   # comando com a fonte padrão "file://…/src/"
printf 'file://%s/nao-existe\n' "$S" > "$ROOT/var/lib/server-monitor/source"   # gravada morta
bash $W --uninstall > "$S/uninst-norm.out" 2>&1; RC_UNN=$?
t "… cai na fonte padrão (rc=0) e o aviso a cita normalizada, sem barra final" "[ $RC_UNN = 0 ] && grep -q \"tentando a fonte padrão (file://$S/src)\" \$S/uninst-norm.out && ! grep -q \"padrão (file://$S/src/)\" \$S/uninst-norm.out"
SERVER_MONITOR_CONFIG_DIR="$CFG" bash $HERE/install.sh >/dev/null 2>&1   # instalado de novo para os testes seguintes
# ---- máquina nova SEM configuração: modelo + tokens.json vazio (o modelo usa sudo_command padrão: o sudo é falso aqui)
rm -rf "$ROOT"; mkdir -p "$ROOT"; export SERVER_MONITOR_CONFIG_DIR="$S/newcfg"
bash $HERE/install.sh > "$S/newcfg.out" 2>&1; RC_NEWCFG=$?
t "instalação sem config: cria o modelo e avisa (rc=1, sem privilégio p/ /etc)" "[ $RC_NEWCFG = 1 ]"
t "settings.json do modelo existe" "[ -s $S/newcfg/settings.json ]"
t "tokens.json sem credencial (só o esqueleto comentado)" "[ -s $S/newcfg/tokens.json ] && [ \"\$(wc -c < $S/newcfg/tokens.json)\" -lt 400 ] && ! grep -q '\"password\": *\"[^\"]' $S/newcfg/tokens.json"
t "tokens.json com 0600" "[ \"\$(stat -c %a \$S/newcfg/tokens.json)\" = 600 ]"
t "configuração nova: unidade registrada e comando funcionando" "\$W --version | grep -q 'server-monitor v'"
# o modelo usa /etc/systemd/system: sem privilégio o timer NÃO é registrado e o instalador avisa (rc=1)
t "sem privilégio para o unit_dir padrão: rc=1 e aviso" "bash \$HERE/install.sh | grep -q 'NÃO é válida'"
export SERVER_MONITOR_CONFIG_DIR="$CFG"
t "clone de origem não foi alterado" "cmp -s \$ORIG/server-monitor.py \$S/orig.py"

# ---- sandbox sob sudo/root é recusado (nunca escapa para o sistema)
if [ "$(id -u)" = 0 ]; then
  t "instalador recusa SM_ROOT como root" "! bash $HERE/install.sh"
fi
# ---- candidato/backup ANTIGO (selftest chama wall, como as versões <= v0.55): nem o instalador nem
# o --rollback deixam o broadcast chegar a alguém — wall mudo à frente no PATH do teste (v0.56)
mutar_wall() {   # mutar_wall <origem> <destino> <versão>: cópia cujo selftest chama wall, na versão dada
  python3 - "$1" "$2" "$3" <<'PY'
import pathlib, re, sys
s = pathlib.Path(sys.argv[1]).read_text()
alvo = "def cmd_selftest() -> int:\n"
assert s.count(alvo) == 1 and re.search(r"^APP_VERSION = 'v[0-9.]+'", s, re.M)
s = s.replace(alvo, alvo + "    import subprocess; subprocess.run(['wall', 'broadcast de teste'])\n", 1)
pathlib.Path(sys.argv[2]).write_text(re.sub(r"^APP_VERSION = 'v[0-9.]+'", f"APP_VERSION = '{sys.argv[3]}'", s, count=1, flags=re.M))
PY
}
serve; mutar_wall "$SRC/server-monitor.py" "$SRC/server-monitor.py" v57.0
sed -i '1s/.*/v57.0/' "$SRC/VERSION"; (cd "$SRC" && sha256sum server-monitor.py install.sh VERSION > SHA256SUMS)
: > "$S/wall-calls.log"
t "instalador aceita candidato antigo cujo selftest chama wall (rc=0, vira a versão instalada)" "bash \$HERE/install.sh && \$W --version | grep -q v57.0"
t "… e NÃO vira broadcast: o wall do candidato cai num wall mudo (à frente no PATH do teste)" "[ ! -s \$S/wall-calls.log ]"
mutar_wall "$LIB" "$ROOT/var/lib/server-monitor/backup/server-monitor.v0.9.py" v0.9
: > "$S/wall-calls.log"
t "--rollback de backup antigo cujo selftest chama wall (rc=0)" "bash \$W --rollback v0.9 > \$S/rb.out 2>&1 && \$W --version | grep -q v0.9"
t "… e o rollback avisa que o monitor pausado continua desligado (versão antiga não tem resume)" "grep -q 'continua desligado' \$S/rb.out"
t "… e NÃO vira broadcast: o wall do backup cai num wall mudo" "[ ! -s \$S/wall-calls.log ]"
rm -f "$ROOT/var/lib/server-monitor/backup/server-monitor.v0.9.py"; serve; bash $HERE/install.sh >/dev/null 2>&1

# ---- programa ANTIGO instalado (uninstall sem --yes, como nas versões <= v0.52): a desinstalação não trava
cat > "$S/lib.old" <<'PY'
#!/usr/bin/env python3
# Identidade: server-monitor-iamnexa-7c3a91e5  (programa antigo simulado pela bateria: uninstall sem --yes)
import pathlib, sys
if '--config-dir' not in sys.argv: sys.exit(0)   # --help
if '--yes' in sys.argv: sys.exit(2)   # <= v0.52: "unrecognized arguments: --yes"
cfg = pathlib.Path(sys.argv[sys.argv.index('--config-dir') + 1], 'units')
for n in ('smtest.timer', 'smtest.service'): (cfg / n).unlink(missing_ok=True)
PY
cp "$S/lib.old" "$LIB"
t "install.sh --uninstall com programa antigo (uninstall sem --yes): rc=0" "bash \$HERE/install.sh --uninstall"
t "unidades removidas pelo programa antigo" "[ ! -e \$CFG/units/smtest.timer ] && [ ! -e \$CFG/units/smtest.service ]"

# ---- --update --source X: o instalador E o programa vêm de X, e X é a fonte que fica gravada (v0.56/v0.57)
gerar_versao() { sed "s/^APP_VERSION = 'v[0-9.]*'/APP_VERSION = '$2'/" "$HERE/server-monitor.py" > "$3"; }   # cópia do programa em outra versão
bash $HERE/install.sh >/dev/null 2>&1
mkdir -p "$S/src2"; cp "$HERE/server-monitor.py" "$HERE/install.sh" "$HERE/VERSION" "$S/src2/"
gerar_versao x v99.9 "$S/src2/server-monitor.py"; echo v99.9 > "$S/src2/VERSION"
sed -i '2i echo "[MARCA] instalador veio de X"' "$S/src2/install.sh"   # marca: prova de qual fonte veio o instalador
(cd "$S/src2" && sha256sum server-monitor.py install.sh VERSION > SHA256SUMS)
printf '%s\n' "file://$SRC" > "$ROOT/var/lib/server-monitor/source"   # espelho gravado vivo (v0.56)
OUT_X=$(bash $W --update --source "file://$S/src2" 2>&1); RC_X=$?
printf '%s\n' "$OUT_X" > "$S/upd.out"
t "--update --source X: rc=0 e instala a versão de X (v99.9), não a do espelho gravado" "[ $RC_X = 0 ] && \$W --version | grep -q v99.9"
t "… o INSTALADOR também vem de X (marca no install.sh de X)" "grep -q 'instalador veio de X' \$S/upd.out"
t "… e grava X como a fonte do próximo --update" "[ \"\$(head -n 1 \$ROOT/var/lib/server-monitor/source)\" = \"file://\$S/src2\" ]"
t "--update --source sem endereço: erro (rc!=0), nada muda" "! bash \$W --update --source"
t "--update --source X/install.sh (com o nome do arquivo): aceita e grava a fonte normalizada" "bash \$W --update --source \"file://\$S/src2/install.sh\" && [ \"\$(head -n 1 \$ROOT/var/lib/server-monitor/source)\" = \"file://\$S/src2\" ]"
printf 'file://%s\n' "$S/antiga" > "$ROOT/var/lib/server-monitor/source"   # gravada morta: se X não for usada de primeira, o teste vê
OUT_N=$(bash $W --update --source "file://$S/src2/install.sh" 2>&1); RC_N=$?
printf '%s\n' "$OUT_N" > "$S/updn.out"
t "--update --source X/install.sh com a gravada morta: usa X de primeira (rc=0, sem aviso de queda)" "[ $RC_N = 0 ] && ! grep -q 'não respondeu' \$S/updn.out"
OUT_Q=$(bash $W --update --source "file://$S/nao-existe-x" 2>&1); RC_Q=$?
printf '%s\n' "$OUT_Q" > "$S/updq.out"
t "--update --source X fora do ar: cai na fonte gravada (rc=0) e avisa" "[ $RC_Q = 0 ] && grep -q 'não respondeu; tentando a gravada' \$S/updq.out"
# espelho gravado E fonte padrão fora do ar: X é a única fonte — instalador e programa saem dela
SM_REPO="file://$S/nao-existe" bash $HERE/install.sh >/dev/null 2>&1   # comando com a fonte padrão morta
printf '%s\n' "file://$S/tambem-nao-existe" > "$ROOT/var/lib/server-monitor/source"   # e espelho gravado morto
OUT_UPD=$(bash $W --update --source "file://$S/src2" 2>&1); RC_UPD=$?
printf '%s\n' "$OUT_UPD" > "$S/upd.out"
t "--update --source X com gravada e padrão fora do ar: rc=0" "[ $RC_UPD = 0 ]"
t "… e a saída do --update não tem caminho de diretório temporário" "! grep -q 'sm-run\.' \$S/upd.out"
# ---- sem espelho (gravada == padrão) e fonte fora do ar: uma tentativa só, sem curl repetido
mkdir -p "$S/fakecurl"; printf '#!/bin/sh\necho "curl $*" >> "${CURL_LOG:-%s/curl-fail.log}"\nexit 22\n' "$S" > "$S/fakecurl/curl"; chmod 755 "$S/fakecurl/curl"
SM_REPO="file://$S/nao-existe" bash $HERE/install.sh >/dev/null 2>&1   # comando com a fonte padrão morta
printf '%s\n' "file://$S/nao-existe" > "$ROOT/var/lib/server-monitor/source"   # e a gravada é essa mesma
: > "$S/curl-fail.log"; PATH="$S/fakecurl:$PATH" bash $W --update > "$S/upd-dead.out" 2>&1; RC_DEAD=$?
t "--update sem espelho e com a fonte fora do ar: rc=1" "[ $RC_DEAD = 1 ]"
t "… tenta a fonte UMA vez só (1 curl do instalador, 1 linha 'usando')" "[ \"\$(grep -c '/install.sh' \$S/curl-fail.log)\" = 1 ] && [ \"\$(grep -c 'usando ' \$S/upd-dead.out)\" = 1 ]"
: > "$S/curl-fail.log"; PATH="$S/fakecurl:$PATH" bash $W --update --source "file://$S/nao-existe" > "$S/upd-dead2.out" 2>&1; RC_DEAD2=$?
CURL_LOG="$S/curl-dup.log" PATH="$S/fakecurl:$PATH" bash $W --update --source "file://$S/nao-existe" --source "file://$S/outro" > "$S/upd-dup.out" 2>&1; RC_DUP=$?
t "--update --source igual à gravada e à padrão, tudo fora do ar: rc=1, uma tentativa, e o aviso diz que não há outra fonte" "[ $RC_DEAD2 = 1 ] && [ \"\$(grep -c '/install.sh' $S/curl-fail.log)\" = 1 ] && grep -q 'não há outra fonte conhecida' \$S/upd-dead2.out"
printf 'file://%s/nao-existe2\n' "$S" > "$ROOT/var/lib/server-monitor/source"; : > "$S/curl-fail.log"   # gravada é OUTRA fonte, também morta
PATH="$S/fakecurl:$PATH" bash $W --update --source "file://$S/nao-existe" > "$S/upd-xdef.out" 2>&1; RC_XDEF=$?
printf '%s\n' "file://$S/nao-existe" > "$ROOT/var/lib/server-monitor/source"
t "--update --source igual à padrão e gravada diferente, tudo fora do ar: duas tentativas e não promete tentar de novo a que já caiu" "[ $RC_XDEF = 1 ] && [ \"\$(grep -c '/install.sh' $S/curl-fail.log)\" = 2 ] && grep -q 'tentando a gravada' \$S/upd-xdef.out && ! grep -q 'tentando a fonte padrão' \$S/upd-xdef.out"
t "--update com --source duas vezes: recusa (rc!=0), diz o motivo e não baixa nada (log próprio)" "[ $RC_DUP != 0 ] && grep -q 'duas vezes' \$S/upd-dup.out && [ ! -e \$S/curl-dup.log ]"
bash $HERE/install.sh >/dev/null 2>&1   # comando de volta com a fonte padrão do sandbox

# ---- TMPDIR inexistente: o instalador falha fechado em vez de deixar __pycache__ no clone
t "TMPDIR inexistente: rc!=0, avisa do cache do Python e não suja o clone" "! TMPDIR=$S/nao-existe bash \$HERE/install.sh > \$S/tmpdir.out 2>&1 && grep -q 'cache do Python' \$S/tmpdir.out && [ ! -e \$HERE/__pycache__ ]"

# ---- --rollback sem argumento volta para a versão do "previous", mesmo havendo backup mais novo (M9)
gerar_versao x v0.8 "$ROOT/var/lib/server-monitor/backup/server-monitor.v0.8.py"
gerar_versao x v0.9 "$ROOT/var/lib/server-monitor/backup/server-monitor.v0.9.py"
printf '%s\n' "v0.8" > "$ROOT/var/lib/server-monitor/backup/previous"
t "--rollback sem argumento volta para o 'previous' (v0.8), não para o backup mais novo (v0.9)" "bash \$W --rollback && \$W --version | grep -q 'v0.8'"
rm -f "$ROOT/var/lib/server-monitor/backup/server-monitor.v0.8.py" "$ROOT/var/lib/server-monitor/backup/server-monitor.v0.9.py"

# ---- instalação com config inválida: o programa atualiza e a fonte que venceu fica gravada (M11)
mkdir -p "$S/src3"; cp "$S/src2/server-monitor.py" "$S/src2/install.sh" "$S/src2/VERSION" "$S/src3/"
sed -i "s/^APP_VERSION = 'v[0-9.]*'/APP_VERSION = 'v99.95'/" "$S/src3/server-monitor.py"; echo v99.95 > "$S/src3/VERSION"
(cd "$S/src3" && sha256sum server-monitor.py install.sh VERSION > SHA256SUMS)
printf 'file://%s\n' "$S/antiga" > "$ROOT/var/lib/server-monitor/source"
cp "$CFG/settings.json" "$S/settings.ok"; printf '{ oops' > "$CFG/settings.json"
SM_REPO="file://$S/nao-existe" bash $HERE/install.sh --source "file://$S/src3" > /dev/null 2>&1; RC_BAD=$?
t "instalação com config inválida: o programa atualiza (v99.95) e rc=1" "[ $RC_BAD = 1 ] && \$W --version | grep -q v99.95"
t "… e a fonte que venceu fica gravada mesmo assim" "[ \"\$(head -n 1 \$ROOT/var/lib/server-monitor/source)\" = \"file://\$S/src3\" ]"
cp "$S/settings.ok" "$CFG/settings.json"

# ---- uninstall: se o programa NÃO consegue desabilitar o timer, nada é apagado — e o texto diz isso (M6)
cat > "$S/lib.refuse" <<'PY'
#!/usr/bin/env python3
# Identidade: server-monitor-iamnexa-7c3a91e5  (programa simulado pela bateria: uninstall que falha de verdade)
import sys
if '--config-dir' not in sys.argv: sys.exit(0)
print('ERRO: disable falhou', file=sys.stderr); sys.exit(1)
PY
cp "$LIB" "$S/lib.good"; cp "$S/lib.refuse" "$LIB"
bash $HERE/install.sh --uninstall > "$S/uninst2.out" 2>&1; RC_REF=$?
t "uninstall com programa que falha: rc!=0 e diz que NÃO foram removidos" "[ $RC_REF != 0 ] && grep -q 'NÃO foram removidos' \$S/uninst2.out"
t "… e quem segura é a 1ª barreira (rc≠0 do programa): o texto exclusivo dela aparece" "grep -q 'não removeu as unidades por completo (rc=1)' \$S/uninst2.out"
t "… programa, comando e estado continuam no lugar" "[ -s \$LIB ] && [ -x \$W ] && [ -d \$ROOT/var/lib/server-monitor ]"
cp "$S/lib.good" "$LIB"
cat > "$S/lib.vazio" <<'PY'
#!/usr/bin/env python3
# Identidade: server-monitor-iamnexa-7c3a91e5  (programa simulado pela bateria: devolve 0 e não remove nada)
import sys
sys.exit(0)
PY
cp "$S/lib.refuse" "$S/lib.good2"; cp "$S/lib.vazio" "$LIB"
bash $HERE/install.sh --uninstall > "$S/uninst3.out" 2>&1; RC_VAZIO=$?
t "uninstall com programa que devolve 0 e não remove nada: rc!=0, avisa e NADA é apagado" "[ $RC_VAZIO != 0 ] && grep -q 'NÃO foram removidos' \$S/uninst3.out && [ -s \$LIB ] && [ -x \$W ] && [ -e \$CFG/units/smtest.timer ]"
cp "$S/lib.good" "$LIB"; rm -f "$S/lib.good2"
# ---- duas configurações do mesmo usuário, unidades na MESMA pasta: o uninstall de uma NÃO toca as da outra
mkdir -p "$S/cfgB"
printf '{"systemd":{"unit_name":"server-monitorb","unit_dir":"%s/units"},"telegram":{"enabled":false},"terminal_notify":{"enabled":false},"sudo_command":"","paths":{"log_dir":"%s/logb"},"commands":{"systemctl":"/bin/true"},"checks":{"HTTP":{"enabled":false,"items":[]}}}' "$CFG" "$S" > "$S/cfgB/settings.json"
printf '{}' > "$S/cfgB/tokens.json"; chmod 600 "$S/cfgB/tokens.json"
SERVER_MONITOR_CONFIG_DIR="$CFG" bash $HERE/install.sh >/dev/null 2>&1   # config A instalada de novo (smtest em $CFG/units)
SERVER_MONITOR_CONFIG_DIR="$S/cfgB" bash $HERE/install.sh >/dev/null 2>&1   # config B: server-monitorb na MESMA pasta
t "duas configs do mesmo usuário: as duas unidades existem" "[ -e $CFG/units/smtest.timer ] && [ -e $CFG/units/server-monitorb.timer ]"
t "o registro guarda as duas, cada uma com a sua configuração" "[ \"\$(grep -o '\"config_dir\"' $S/home/.local/state/server-monitor/units.json | wc -l)\" = 2 ]"
python3 $LIB --config-dir "$CFG" uninstall --yes > "$S/unA.out" 2>&1; RC_UNA=$?
t "uninstall da config A: rc=0" "[ $RC_UNA = 0 ]"
t "unidade da config A removida" "[ ! -e $CFG/units/smtest.timer ] && [ ! -e $CFG/units/smtest.service ]"
t "unidade da config B (mesma pasta) INTACTA" "[ -e $CFG/units/server-monitorb.timer ] && [ -e $CFG/units/server-monitorb.service ]"
t "a saída diz que a unidade da outra configuração não foi tocada" "grep -q 'Não tocadas' \$S/unA.out"
t "o registro continua com a unidade da config B e já sem a da A" "grep -q server-monitorb \$S/home/.local/state/server-monitor/units.json && ! grep -q '\"smtest\"' \$S/home/.local/state/server-monitor/units.json"
python3 $LIB --config-dir "$S/cfgB" uninstall --yes > "$S/unB.out" 2>&1
t "uninstall da config B: rc=0 e unidade removida" "[ $? = 0 ] && [ ! -e $CFG/units/server-monitorb.timer ]"
t "sem unidades nos registros, o espelho units.json sai" "[ ! -e $S/home/.local/state/server-monitor/units.json ]"
rm -rf "$S/cfgB"; SERVER_MONITOR_CONFIG_DIR="$CFG" bash $HERE/install.sh >/dev/null 2>&1   # config A instalada de novo, como o resto da bateria espera
# ---- "~" em SERVER_MONITOR_CONFIG_DIR escrito entre aspas (o shell não expande): o instalador expande para a home
mkdir -p "$S/home/cfgtil/units"
printf '{"systemd":{"unit_name":"server-monitortil","unit_dir":"%s/units"},"telegram":{"enabled":false},"terminal_notify":{"enabled":false},"sudo_command":"","paths":{"log_dir":"%s/logtil"},"commands":{"systemctl":"/bin/true"},"checks":{"HTTP":{"enabled":false,"items":[]}}}' "$S/home/cfgtil" "$S/home/cfgtil" > "$S/home/cfgtil/settings.json"
printf '{}' > "$S/home/cfgtil/tokens.json"; chmod 600 "$S/home/cfgtil/tokens.json"
# shellcheck disable=SC2088
(cd "$S" && SERVER_MONITOR_CONFIG_DIR='~/cfgtil' bash $HERE/install.sh > "$S/til.out" 2>&1)
t "… a configuração vai para a home (expandida), não para uma pasta literal '~'" "[ -e \$S/home/cfgtil/units/server-monitortil.timer ] && [ ! -e \$S/~/cfgtil ] && [ \"\$(head -n 1 \$ROOT/var/lib/server-monitor/config-dir)\" = \"\$S/home/cfgtil\" ]"
mkdir -p "$S/leftcfg" "$S/leftunits" "$S/vazia"
printf '{"systemd":{"unit_name":"x","unit_dir":"%s"}}' "$S/leftunits" > "$S/leftcfg/settings.json"
printf '[Service]\nExecStart=/usr/bin/python3 /opt/server-monitor/server-monitor.py run\n' > "$S/leftunits/x.service"
printf '[Timer]\nOnCalendar=hourly\n' > "$S/leftunits/x.timer"
printf '[Service]\nExecStart=/usr/bin/sleep 1\n' > "$S/leftunits/alheio.service"; printf '[Timer]\nOnCalendar=hourly\n' > "$S/leftunits/alheio.timer"
printf '#!/bin/bash\nROOT=; STATE_DIR=/nao-existe; CONFIG_FILE=/nao-existe\nsource <(sed -n "/^user_home_dir()/,/^}/p; /^unit_dirs_to_check()/,/^}/p; /^our_units_left()/,/^}/p" "%s/install.sh")\n[ "$(our_units_left "%s")" = "x.service x.timer " ] || { echo "sobras: $(our_units_left "%s")"; exit 1; }\n' "$HERE" "$S/leftcfg" "$S/leftcfg" > "$S/funcs.sh"
t "sobras do instalador: citam o service e o timer ao lado (é o timer que o disable desliga); serviço alheio não entra" "HOME=\$S/vazia bash \$S/funcs.sh"
printf '#!/bin/bash\nsource <(sed -n "/^expand_tilde()/,/^}/p" "%s/install.sh")\nu=$(id -un); h=$(getent passwd "$u" | cut -d: -f6)\n[ "$(expand_tilde "~$u/cfg")" = "$h/cfg" ] && [ "$(expand_tilde "~/cfg")" = "$HOME/cfg" ] && [ "$(expand_tilde "/abs/~x")" = "/abs/~x" ] && [ "$(expand_tilde "~naoexiste/x")" = "~naoexiste/x" ]\n' "$HERE" > "$S/til.sh"
t "expand_tilde do instalador: ~usuário vira a home do usuário, ~ vira \$HOME, o resto volta como veio" "HOME=\$S/home bash \$S/til.sh"
SERVER_MONITOR_CONFIG_DIR="$CFG" bash $HERE/install.sh >/dev/null 2>&1   # config A instalada de novo, como o resto da bateria espera
# ---- duas configurações e o uninstall PELO INSTALADOR: o programa sai inteiro, as unidades das duas saem juntas (rodada 29, IB)
mkdir -p "$S/cfgB"
printf '{"systemd":{"unit_name":"server-monitorb","unit_dir":"%s/units"},"telegram":{"enabled":false},"terminal_notify":{"enabled":false},"sudo_command":"","paths":{"log_dir":"%s/logb"},"commands":{"systemctl":"/bin/true"},"checks":{"HTTP":{"enabled":false,"items":[]}}}' "$CFG" "$S" > "$S/cfgB/settings.json"
printf '{}' > "$S/cfgB/tokens.json"; chmod 600 "$S/cfgB/tokens.json"
SERVER_MONITOR_CONFIG_DIR="$CFG" bash $HERE/install.sh >/dev/null 2>&1
SERVER_MONITOR_CONFIG_DIR="$S/cfgB" bash $HERE/install.sh >/dev/null 2>&1
SERVER_MONITOR_CONFIG_DIR="$S/cfgB" bash $HERE/install.sh --uninstall > "$S/uninst-2cfg.out" 2>&1; RC_2CFG=$?
t "uninstall pelo instalador com duas configs: rc=0, as unidades das duas saem e nada manda remover à mão" "[ $RC_2CFG = 0 ] && [ ! -e \$CFG/units/smtest.timer ] && [ ! -e \$CFG/units/server-monitorb.timer ] && ! grep -q 'remova-as à mão' \$S/uninst-2cfg.out"
t "… programa, comando e estado saem juntos" "[ ! -e \$LIB ] && [ ! -e \$W ] && [ ! -d \$ROOT/var/lib/server-monitor ]"
t "… e disse que removeu também as unidades da outra configuração" "grep -q 'unidades registradas pela configuração' \$S/uninst-2cfg.out"
rm -rf "$S/cfgB"
t "sem restos em /tmp criados pela bateria" "[ \$(tmpcount) = 0 ]"
echo "----"; echo "selftest do instalador: $pass ok, $fail falhas"
[ "$fail" = 0 ]
