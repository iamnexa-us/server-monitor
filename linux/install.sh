#!/bin/bash
# install.sh — server-monitor (IamNexa): instalador idempotente do monitor de saúde dirigido por JSON
#              (settings.json + tokens.json). Instala/atualiza o programa, cria a configuração a partir
#              do modelo quando ela ainda não existe e registra o timer systemd.
#
# Uso em uma linha (Gitea do laboratório):
#   curl -fsSL http://192.168.0.55:3000/Marco/server-monitor/raw/branch/main/install.sh | sudo bash
# Ou a partir de um clone: sudo bash install.sh
# Com um espelho preferido (gravado para o --update depois de passar na conferência):
#   curl -fsSL <endereço do espelho>/install.sh | sudo bash -s -- --source <endereço do espelho>
# Lido de um pipe, o diretório corrente NUNCA é tratado como clone.
# Remover: sudo server-monitor --uninstall    (ou: sudo bash install.sh --uninstall)
# Voltar para a versão anterior: sudo server-monitor --rollback [vX.YY]
#
# O QUE FAZ:
#   1. Recusa ANTES de qualquer download/escrita se /usr/local/bin/server-monitor ou o programa instalado
#      não forem deste projeto (marca no cabeçalho).
#   2. Localiza o programa: ao lado deste instalador (clone) ou nas fontes (--source, a fonte gravada
#      e a padrão), cada arquivo conferido por SHA-256 contra o SHA256SUMS da mesma fonte.
#   3. Compila e roda o selftest ANTES de tocar no instalado; candidato quebrado é recusado. Nunca rebaixa.
#   4. Instala em /usr/local/lib/server-monitor/server-monitor.py (0644) e o comando
#      /usr/local/bin/server-monitor (0755). Guarda a versão anterior em /var/lib/server-monitor/backup.
#   5. Configuração: NUNCA sobrescrita. Usa SERVER_MONITOR_CONFIG_DIR ou ~/.config/server-monitor de quem
#      chamou o sudo. Sem settings.json, cria o modelo documentado + tokens.json vazio (0600). Registra o
#      timer. Config inválida não bloqueia o programa, mas o instalador mostra tudo e retorna rc=1.
#
# Variáveis (sandbox/testes): SM_ROOT (realoca TODOS os caminhos; recusado sob root/sudo), SM_REPO (fonte
#   padrão), SM_SKIP_UNIT=1 (não registra o timer), SERVER_MONITOR_CONFIG_DIR. Sob sudo, SM_REPO, SM_SKIP_UNIT e TMPDIR são ignorados, e SM_ROOT é recusado.
set -u

DEFAULT_REPO="${SM_REPO:-http://192.168.0.55:3000/Marco/server-monitor/raw/branch/main}"
ROOT="${SM_ROOT:-}"
if [ -n "$ROOT" ] && { [ "$(id -u)" = 0 ] || [ -n "${SUDO_UID:-}" ]; }; then
  echo "[ERRO]  SM_ROOT é só para testes sem privilégio: rode como usuário comum, nunca com sudo/root" >&2; exit 1
fi
if [ -n "${SUDO_UID:-}" ] && [ "$SUDO_UID" != 0 ]; then
  unset SM_ROOT SM_REPO SM_SKIP_UNIT TMPDIR
  PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin; export PATH
fi
export PYTHONDONTWRITEBYTECODE=1

LIB_DIR="$ROOT/usr/local/lib/server-monitor"
LIB="$LIB_DIR/server-monitor.py"
BIN="$ROOT/usr/local/bin/server-monitor"
STATE_DIR="$ROOT/var/lib/server-monitor"
SOURCE_FILE="$STATE_DIR/source"
CONFIG_FILE="$STATE_DIR/config-dir"
BACKUP_DIR="$STATE_DIR/backup"
IDENTITY='server-monitor-iamnexa-7c3a91e5'
# BASH_SOURCE é o caminho do script quando ele é um arquivo (bash install.sh). Lido de um pipe (curl | sudo
# bash -s --) não há BASH_SOURCE e o $0 é só "bash": o teste -f abaixo é o que decide se existe um clone ao lado.
SELF="${BASH_SOURCE[0]:-$0}"
HERE=$(cd "$(dirname "$SELF")" 2>/dev/null && pwd) || HERE=''
[ -f "$SELF" ] || HERE=''   # lido de um pipe (curl | sudo bash -s --): o diretório corrente NÃO é clone deste projeto
TMP=(); WARNS=''; CFG_FAIL=0; SRC_TO_SAVE=''; ACCEPTED=()
PYCACHE=''   # o prefixo do cache do Python só é criado no caminho de instalação (adiante): --help e --uninstall não compilam

info() { echo "[INFO]  $*"; }
ok()   { echo "[OK]    $*"; }
warn() { echo "[AVISO] $*"; WARNS="${WARNS:+$WARNS; }$*"; }
die()  { echo "[ERRO]  $*" >&2; exit 1; }
cleanup() { local d; for d in ${TMP[@]+"${TMP[@]}"} "${PYCACHE:-}"; do [ -n "$d" ] && [ "$d" != "$HERE" ] && rm -rf -- "${d:?}"; done
  [ -n "${STATE_DIR:-}" ] && rm -f -- "$STATE_DIR"/*.novo.* 2>/dev/null; return 0; }   # temporário do grava_se_mudou interrompido
trap cleanup EXIT
trap 'exit 130' INT HUP TERM   # interrupção no download: sai pela EXIT trap, que apaga os temporários
grava_se_mudou() {   # grava em $1 o texto que vem na entrada, SÓ se for diferente do que já está: rodar o instalador de
  local tmp rc          # novo sem nada mudado não regrava arquivo igual (a data de modificação fica sendo a da última mudança real)
  tmp=$(mktemp "$1.novo.XXXXXX" 2>/dev/null) || { cat > /dev/null; return 1; }
  if ! cat > "$tmp"; then rm -f -- "$tmp"; return 1; fi
  if [ -d "$1" ]; then rm -f -- "$tmp"; return 1; fi   # alvo tem que ser arquivo
  if [ -e "$1" ] && cmp -s -- "$tmp" "$1"; then rm -f -- "$tmp"; chmod 0644 "$1" 2>/dev/null; return 0; fi   # igual: só reforça o modo
  if [ -e "$1" ]; then chmod --reference="$1" "$tmp" 2>/dev/null || chmod 0644 "$tmp"; else chmod 0644 "$tmp"; fi
  mv -f -- "$tmp" "$1"; rc=$?; rm -f -- "$tmp"; return "$rc"   # rename: nunca um arquivo pela metade
}

need_root() { if [ -z "$ROOT" ] && [ "$(id -u)" != 0 ]; then die "execute como root: sudo bash install.sh $*"; fi; }
usage() {
  cat <<'EOF'
install.sh — server-monitor (IamNexa)

  sudo bash install.sh                     instala ou atualiza o monitor (idempotente)
  sudo bash install.sh --source URL        o mesmo, baixando de URL (repetível aqui; no comando server-monitor --update vale uma só); só fica gravada para o
                                           --update uma fonte que passou na conferência de integridade
  sudo bash install.sh --uninstall         remove programa, comando e timer (mantém a configuração)
  sudo bash install.sh --help              esta ajuda

Por `curl | sudo bash`, passe opções depois de `-s --`:
  curl -fsSL <URL>/install.sh | sudo bash -s -- --source <URL>
  curl -fsSL <URL>/install.sh | sudo env SERVER_MONITOR_CONFIG_DIR=/caminho bash -s --
                                           (forma piped: define a pasta de configuração)
EOF
}
is_ours_app() { [ -f "$1" ] && head -n 3 "$1" 2>/dev/null | grep -q "$IDENTITY"; }
is_ours_wrapper() { [ -f "$1" ] && head -n 2 "$1" 2>/dev/null | grep -q "^# $IDENTITY"; }
fetch() { curl -fsSL --connect-timeout 10 --max-time 120 "$1" -o "$2" 2>/dev/null; }
app_version() { sed -n "s/^APP_VERSION = 'v\([0-9.]*\)'.*/\1/p" "$1" | head -n 1; }
ver_num() { printf '%s' "${1#v}" | awk -F. '{ print $1 * 1000000 + $2 * 1000 + $3 }'; }
ver_gt() { [ "$(ver_num "$1")" -gt "$(ver_num "$2")" ]; }
expand_tilde() {   # "~" ou "~usuário" no INÍCIO (escrito sem o shell expandir) vira caminho absoluto; o resto volta como veio
  local caminho="$1" usuario resto home
  # o "~" entre aspas no case abaixo é literal de propósito: é exatamente o caso que estamos tratando
  # shellcheck disable=SC2088
  case "$caminho" in
    '~'|'~/'*)
      resto="${caminho#\~}"
      if [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != root ]; then home=$(getent passwd "$SUDO_USER" 2>/dev/null | cut -d: -f6); else home="${HOME:-}"; fi ;;
    '~'*)
      caminho="${caminho#\~}"; usuario="${caminho%%/*}"; resto="${caminho#"$usuario"}"
      home=$(getent passwd "$usuario" 2>/dev/null | cut -d: -f6) ;;
    *) printf '%s' "$1"; return ;;
  esac
  if [ -n "$home" ]; then printf '%s' "$home$resto"; else printf '%s' "$1"; fi
}
find_cfg() {   # pasta de configuração alvo (ou vazio)
  local cfg="${SERVER_MONITOR_CONFIG_DIR:-}" rec=''
  cfg=$(expand_tilde "$cfg")   # mesmo "~" do programa: home do usuário do sudo (ou $HOME), nunca uma pasta chamada "~"
  [ -s "$CONFIG_FILE" ] && rec=$(head -n 1 "$CONFIG_FILE" 2>/dev/null)
  if [ -z "$cfg" ] && [ -f "$LIB" ] && [ -n "$rec" ] && [ -d "$rec" ]; then
    cfg="$rec"   # instalação existente: a pasta que o timer já usa (um --update de outro usuário não troca de config)
  elif [ -z "$cfg" ] && [ -z "$ROOT" ] && [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != root ]; then
    cfg=$(getent passwd "$SUDO_USER" | cut -d: -f6)/.config/server-monitor
  fi
  case "$cfg" in ''|/*) ;; *) cfg=$(realpath -m "$cfg") ;; esac
  printf '%s' "$cfg"
}
user_home_dir() {   # home do usuário "dono" da execução: a do sudo quando root via sudo (é lá que o programa grava o registro), senão $HOME
  if [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != root ]; then getent passwd "$SUDO_USER" | cut -d: -f6; else printf '%s' "${HOME:-/root}"; fi
}
unit_dirs_to_check() {   # um unit_dir por linha: o da configuração indicada (ou da pasta registrada) e os registrados pelo install
  python3 - "$1" "$CONFIG_FILE" "$STATE_DIR/units.json" "$(user_home_dir)/.local/state/server-monitor/units.json" <<'PY' 2>/dev/null
import json, os, re, sys

def unit_dir(settings_path):
    try:
        txt = open(settings_path, encoding='utf-8', errors='replace').read()
        txt = re.sub(r'("(?:\\.|[^"\\])*")|//[^\n]*|#[^\n]*', lambda m: m.group(1) or '', txt)
        d = json.loads(txt).get('systemd', {}).get('unit_dir') or ''
        return d if d.startswith('/') else os.path.expanduser(d) if d else ''
    except Exception:
        return ''

out, cfg = [], sys.argv[1]
try:
    if not cfg and os.path.isfile(sys.argv[2]):
        cfg = open(sys.argv[2]).readline().strip()
except Exception:
    cfg = ''
if cfg:
    d = unit_dir(os.path.join(cfg, 'settings.json'))
    if d:
        out.append(d)
for name in sys.argv[3:]:
    try:
        data = json.load(open(name))
        items = data.get('units', []) if isinstance(data, dict) else data
        for item in items or []:
            if isinstance(item, dict) and item.get('unit_dir'):
                out.append(str(item['unit_dir']))
    except Exception:
        pass
for d in dict.fromkeys(out):
    if d and os.path.isdir(d):
        print(d)
PY
}
our_units_left() {   # unidades (timer/service) cujo ExecStart roda o server-monitor.py
  local d f
  while IFS= read -r d; do
    [ -n "$d" ] && [ -d "$d" ] || continue
    for f in "$d"/*.service; do
      if [ -f "$f" ] && grep -qE '^[[:space:]]*ExecStart=.*server-monitor\.py' "$f" 2>/dev/null; then
        printf '%s ' "$(basename "$f")"
        [ -f "${f%.service}.timer" ] && printf '%s ' "$(basename "${f%.service}.timer")"   # o timer ao lado: é ele que o disable --now desliga
      fi
    done
  done < <(unit_dirs_to_check "${1:-}")
  return 0
}

# ---------------------------------------------------------------- desinstalar
# `--yes` só existe a partir da v0.53: nas versões anteriores o uninstall já era imediato e a
# flag era "unrecognized arguments" (rc=1, NADA removido, timer seguia ligado). Passa a flag só
# quando o programa instalado a conhece.
app_uninstall() {   # app_uninstall [--config-dir <pasta>] → o programa instalado remove as unidades
  local yes=()
  if python3 "$LIB" uninstall --help 2>&1 | grep -q -- '--yes'; then yes=(--yes); fi
  python3 "$LIB" "$@" uninstall ${yes[@]+"${yes[@]}"}
}
registered_config_dirs() {   # um config_dir registrado por linha, exceto o de $1: com o programa inteiro saindo, as unidades de TODAS as configurações saem
  python3 - "${1:-}" "$STATE_DIR/units.json" "$(user_home_dir)/.local/state/server-monitor/units.json" <<'PY' 2>/dev/null
import json, os, sys
skip, out = sys.argv[1], []
for name in sys.argv[2:]:
    try:
        data = json.load(open(name))
        items = data.get('units', []) if isinstance(data, dict) else data
        for item in items or []:
            if isinstance(item, dict) and item.get('config_dir') and os.path.isdir(str(item['config_dir'])):
                out.append(str(item['config_dir']))
    except Exception:
        pass
for d in dict.fromkeys(out):
    if os.path.realpath(d) != os.path.realpath(skip):
        print(d)
PY
}
do_uninstall() {
  need_root "--uninstall"
  local cfg rc=0 leftovers='' rec=''
  cfg=$(find_cfg)
  [ -s "$CONFIG_FILE" ] && rec=$(head -n 1 "$CONFIG_FILE" 2>/dev/null)   # o caminho registrado, mesmo que a pasta já não exista
  if [ -e "$LIB" ] && ! is_ours_app "$LIB"; then die "$LIB não é um arquivo deste projeto; não vou apagá-lo (e sem o programa não consigo remover o timer com segurança)"; fi
  if [ ! -f "$LIB" ]; then   # programa já removido: só confirma que não sobrou unidade nossa
    leftovers=$(our_units_left "$cfg")
    if [ -n "$leftovers" ]; then
      die "o programa já foi removido, mas estas unidades ainda executam o server-monitor.py: $leftovers — remova-as à mão (systemctl disable --now <timer>; apague os arquivos; systemctl daemon-reload)"
    fi
    if is_ours_wrapper "$BIN"; then rm -f -- "$BIN"; fi
    rmdir "$LIB_DIR" 2>/dev/null; rm -rf -- "$STATE_DIR"
    if [ -n "$cfg" ]; then ok "já estava removido (configuração mantida em $cfg)"; else ok "já estava removido"; fi
    return 0
  fi
  if [ -n "$cfg" ] && [ -d "$cfg" ]; then
    app_uninstall --config-dir "$cfg"; rc=$?
  elif [ -n "$rec" ]; then   # a pasta registrada sumiu: o caminho segue EXPLÍCITO — o programa usa os registros e nunca cai na configuração padrão (que pode ser a de outro)
    warn "a pasta de configuração registrada ($rec) não existe mais; removendo as unidades registradas para esse caminho"
    app_uninstall --config-dir "$rec"; rc=$?
  else
    warn "pasta de configuração não localizada: o programa NÃO é chamado sem um caminho explícito (ele poderia cair na configuração padrão); só confiro se sobrou unidade nossa"
  fi
  if [ "$rc" = 0 ]; then
    while IFS= read -r outra; do   # outra configuração do mesmo usuário com unidades registradas: sai junto (o programa está saindo inteiro)
      warn "o programa sai inteiro: removendo também as unidades registradas pela configuração $outra"
      app_uninstall --config-dir "$outra" || rc=$?
    done < <(registered_config_dirs "$cfg")
  fi
  if [ "$rc" != 0 ]; then
    die "o programa não removeu as unidades por completo (rc=$rc): veja os avisos acima. Programa, comando e estado NÃO foram removidos — corrija o motivo e repita, ou rode: $LIB --config-dir ${cfg:-${rec:-<config>}} uninstall"
  fi
  leftovers=$(our_units_left "$cfg")
  if [ -n "$leftovers" ]; then
    die "estas unidades ainda executam o server-monitor.py e não foram removidas: $leftovers. Programa, comando e estado NÃO foram removidos — se são de outra configuração, rode o uninstall dela: $LIB --config-dir <pasta> uninstall; senão remova-as à mão (systemctl disable --now <timer>; apague os arquivos; systemctl daemon-reload) e repita"
  fi
  rm -f -- "$LIB"; rmdir "$LIB_DIR" 2>/dev/null
  rm -rf -- "$STATE_DIR"
  if is_ours_wrapper "$BIN"; then rm -f -- "$BIN"; else warn "$BIN não é deste projeto; não removi"; fi
  if [ -n "$cfg" ]; then ok "programa, comando e timer removidos; configuração mantida em $cfg (apague-a à mão se quiser)"
  else ok "programa, comando e timer removidos; nenhuma pasta de configuração localizada"; fi
}

SOURCES=(); UNINST=0
while [ $# -gt 0 ]; do
  case "$1" in
    --uninstall) UNINST=1 ;;
    --source) if [ -z "${2:-}" ]; then die "--source precisa de um endereço"; fi; SOURCES+=("$2"); shift ;;
    --help|-h) usage; exit 0 ;;
    *) die "opção desconhecida: $1 (use --help)"; ;;
  esac
  shift
done
[ "$UNINST" = 1 ] && { do_uninstall; exit $?; }
need_root
command -v python3 >/dev/null 2>&1 || die "python3 >= 3.9 é obrigatório"
if ! python3 -c 'import sys, zoneinfo; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null; then
  die "python3 >= 3.9 com zoneinfo é obrigatório (encontrado: $(python3 -V 2>&1))"
fi
command -v curl >/dev/null 2>&1 || die "curl é obrigatório"
# py_compile escreveria __pycache__ ao lado do arquivo (no clone de quem chama, no backup): manda para um temporário
if PYCACHE=$(mktemp -d "${TMPDIR:-/tmp}/sm-pyc.XXXXXX"); then export PYTHONPYCACHEPREFIX="$PYCACHE"; else
  die "sem espaço temporário para o cache do Python (TMPDIR=${TMPDIR:-/tmp}): o py_compile gravaria __pycache__ no clone; nada foi instalado"; fi
command -v sha256sum >/dev/null 2>&1 || die "sha256sum é obrigatório"
command -v ss >/dev/null 2>&1 || warn "ss não encontrado: o check Ports falhará até instalá-lo (pacote iproute2)"
command -v dig >/dev/null 2>&1 || warn "dig não encontrado: os checks HTTP com resolve_public passam a usar o DNS local em silêncio (pacote bind9-dnsutils)"
python3 -c 'import pymysql' 2>/dev/null || warn "módulo pymysql ausente: checks.Databases falharão (Ubuntu/Debian: sudo apt install python3-pymysql; o timer usa o Python do root)"

# ---- identidade ANTES de qualquer download ou escrita ----
if [ -e "$LIB" ] && ! is_ours_app "$LIB"; then die "$LIB não é um arquivo deste projeto; não vou substituí-lo"; fi
if [ -e "$BIN" ] && ! is_ours_wrapper "$BIN"; then die "$BIN já existe e não é deste projeto; não vou substituí-lo"; fi
mkdir -p "$LIB_DIR" "$STATE_DIR" || die "sem permissão para criar $LIB_DIR"

# selftest de candidato sem canal real: versões <= v0.55 chamavam wall a cada selftest, e este
# instalador roda o selftest de TODO candidato. Um wall mudo à frente no PATH: teste (de versão
# nova ou antiga) nunca vira broadcast para quem está usando a máquina.
sm_selftest() {   # sm_selftest <server-monitor.py> → rc do selftest
  local d rc
  d=$(mktemp -d "${TMPDIR:-/tmp}/sm-nowall.XXXXXX") || return 1
  TMP+=("$d")   # a EXIT trap apaga se um sinal interromper
  printf '#!/bin/sh\nexit 0\n' > "$d/wall"
  chmod 700 "$d/wall"
  PATH="$d:$PATH" python3 "$1" selftest >/dev/null 2>&1; rc=$?
  rm -rf -- "$d"
  return $rc
}

# ---- 1. candidato ----
BEST=''; BEST_VER=''; BEST_DIR=''; BEST_SRC=''
try_dir() {   # diretório com server-monitor.py + SHA256SUMS, rótulo, URL da fonte → 0 se íntegro
  local d="$1" label="$2" src="$3" f="$1/server-monitor.py" exp got v
  [ -s "$f" ] && [ -s "$d/SHA256SUMS" ] || return 1
  head -n 3 "$f" | grep -q "$IDENTITY" || { warn "$label: não é um arquivo deste projeto (falta a marca no cabeçalho)"; return 1; }
  exp=$(awk -v f=server-monitor.py '$2 == f || $2 == "*" f { print $1 }' "$d/SHA256SUMS" | head -n 1)
  got=$(sha256sum "$f" | cut -d' ' -f1)
  [ "${#exp}" = 64 ] && [ "$exp" = "$got" ] || { warn "$label: SHA-256 não confere com o SHA256SUMS"; return 1; }
  python3 -m py_compile "$f" 2>/dev/null || { warn "$label: não compila"; return 1; }
  sm_selftest "$f" || { warn "$label: selftest interno falhou"; return 1; }
  v=$(app_version "$f"); [ -n "$v" ] || { warn "$label: sem APP_VERSION"; return 1; }
  [ "$(sed -n 1p "$d/VERSION" 2>/dev/null | tr -d 'v \r\n')" = "$v" ] || warn "$label: APP_VERSION ($v) difere do arquivo VERSION"
  [ -n "$src" ] && ACCEPTED+=("$src")   # fonte que passou na conferência de integridade
  if [ -z "$BEST_VER" ] || ver_gt "$v" "$BEST_VER"; then
    BEST="$f" BEST_VER="$v" BEST_DIR="$d" BEST_SRC="$src"
  else
    info "$label: versão v$v não é mais nova que v$BEST_VER; ignorada"
  fi
  return 0
}
if [ -s "$HERE/server-monitor.py" ] && [ -s "$HERE/SHA256SUMS" ]; then
  try_dir "$HERE" "clone ($HERE)" "" || warn "o arquivo ao lado do instalador não passou na conferência; vou baixar"
fi
SAVED=''; [ -s "$SOURCE_FILE" ] && SAVED=$(head -n 1 "$SOURCE_FILE" 2>/dev/null)
SEEN=' '
for base in ${SAVED:+"$SAVED"} "${SOURCES[@]}" "$DEFAULT_REPO"; do
  base=${base%/}; base=${base%/install.sh}
  case "$SEEN" in *" $base "*) continue ;; esac   # fonte repetida: baixa uma vez só
  SEEN="$SEEN$base "
  t=$(mktemp -d "${TMPDIR:-/tmp}/sm-install.XXXXXX") || die "sem espaço temporário"
  TMP+=("$t")   # todo diretório baixado fica na lista: a EXIT trap apaga mesmo se um sinal interromper o download
  if fetch "$base/server-monitor.py" "$t/server-monitor.py" && fetch "$base/SHA256SUMS" "$t/SHA256SUMS"; then
    fetch "$base/VERSION" "$t/VERSION" 2>/dev/null || true
    try_dir "$t" "$base" "$base" || { warn "fonte ignorada: $base"; rm -rf -- "$t"; }
  else
    warn "fonte inacessível: $base"; rm -rf -- "$t"
  fi
done
[ -n "$BEST" ] || die "nenhum candidato íntegro (clone local, --source ou $DEFAULT_REPO)"
if [ "$BEST_DIR" = "$HERE" ]; then
  info "instalando o candidato local do clone em $HERE (nenhuma fonte remota passou ou o clone é o mais novo); a fonte do --update é a que passar na conferência de integridade (gravada até aqui: ${SAVED:-$DEFAULT_REPO})"
fi

# ---- 2. versão instalada e troca ----
CUR=''; INSTALLED=0
if [ -f "$LIB" ]; then CUR=$(app_version "$LIB"); INSTALLED=1; fi
if [ "$INSTALLED" = 1 ] && [ "$CUR" = "$BEST_VER" ] && cmp -s "$BEST" "$LIB"; then
  info "programa já está na v$CUR"
else
  if [ "$INSTALLED" = 1 ] && [ -n "$CUR" ] && [ "$BEST_VER" != "$CUR" ] && ! ver_gt "$BEST_VER" "$CUR"; then
    warn "o repositório tem v$BEST_VER e está instalada v$CUR (mais nova); mantendo a instalada"
  else
    if [ "$INSTALLED" = 1 ]; then
      if [ -n "$CUR" ] && [ "$BEST_VER" = "$CUR" ]; then
        warn "mesma versão v$CUR, mas o arquivo instalado é diferente do candidato (editado à mão, ou correção sem novo número): entra o candidato; o que estava instalado fica no backup"
      elif [ -z "$CUR" ]; then
        warn "o programa instalado não tem APP_VERSION (muito antigo): será substituído pela v$BEST_VER; uma cópia dele fica em $BACKUP_DIR/server-monitor.sem-versao.py"
      fi
      mkdir -p "$BACKUP_DIR"
      if [ -n "$CUR" ]; then
        cp -f "$LIB" "$BACKUP_DIR/server-monitor.v$CUR.py"; printf 'v%s\n' "$CUR" > "$BACKUP_DIR/previous"
      else   # sem número de versão não há nome de backup que o --rollback saiba listar
        cp -f "$LIB" "$BACKUP_DIR/server-monitor.sem-versao.py"
      fi
    fi
    install -m 0644 "$BEST" "$LIB_DIR/.server-monitor.py.new" && mv -f "$LIB_DIR/.server-monitor.py.new" "$LIB" \
      || die "não consegui gravar em $LIB_DIR"
    SRC_TO_SAVE="$BEST_SRC"
    ok "programa instalado: $LIB (v$BEST_VER${CUR:+, anterior v$CUR})"
  fi
fi

# ---- 3. comando ----
mkdir -p "$(dirname "$BIN")"
SANDBOX=''
[ -n "$ROOT" ] && SANDBOX="export SM_ROOT='$ROOT'"
{
  printf '#!/bin/bash\n# %s — comando do monitor: repassa subcomandos ao programa e implementa --version/--update/--rollback/--uninstall\nset -u\nexport PYTHONDONTWRITEBYTECODE=1\n%s\n' "$IDENTITY" "$SANDBOX"
  printf 'LIB=%q\nSOURCE_FILE=%q\nBACKUP_DIR=%q\nDEFAULT_REPO=%q\n' "$LIB" "$SOURCE_FILE" "$BACKUP_DIR" "$DEFAULT_REPO"
  cat <<'WRAP'
need_root() { if [ -z "${SM_ROOT:-}" ] && [ "$(id -u)" != 0 ]; then
  if [ -n "${SERVER_MONITOR_CONFIG_DIR:-}" ]; then exec sudo env SERVER_MONITOR_CONFIG_DIR="$SERVER_MONITOR_CONFIG_DIR" "$0" "$@"; fi
  exec sudo "$0" "$@"; fi; }
SRC=''; T=''; PYC=''
# temporários deste comando (T e PYC, criados com mktemp -d AQUI, no processo pai, antes de qualquer download):
# apagados na saída, mesmo se um sinal interromper o download
trap '[ -n "${T:-}" ] && rm -rf -- "${T:?}"; [ -n "${PYC:-}" ] && rm -rf -- "${PYC:?}"' EXIT
trap 'exit 130' INT HUP TERM
new_tmp() { T=$(mktemp -d "${TMPDIR:-/tmp}/sm-run.XXXXXX") || { echo "[ERRO]  sem espaço temporário" >&2 && return 1; }; }
get_installer() {   # baixa e confere o install.sh da fonte $SRC (SHA-256 contra o SHA256SUMS da mesma fonte) para dentro de $1
  echo "[INFO]  usando $SRC" >&2
  local T="$1" exp got
  curl -fsSL --connect-timeout 10 --max-time 120 "$SRC/install.sh" -o "$T/install.sh" || { echo "[ERRO]  install.sh inacessível em $SRC" >&2; rm -rf -- "$T"; return 1; }
  curl -fsSL --connect-timeout 10 --max-time 60 "$SRC/SHA256SUMS" -o "$T/SHA256SUMS" || { echo "[ERRO]  SHA256SUMS inacessível em $SRC" >&2; rm -rf -- "$T"; return 1; }
  exp=$(awk '$2 == "install.sh" || $2 == "*install.sh" { print $1 }' "$T/SHA256SUMS" | head -n 1); got=$(sha256sum "$T/install.sh" | cut -d' ' -f1)
  { [ "${#exp}" = 64 ] && [ "$exp" = "$got" ] && grep -q "^IDENTITY=.server-monitor-iamnexa" "$T/install.sh"; } || { echo "[ERRO]  install.sh não confere com o SHA256SUMS (ou não é deste projeto)" >&2; rm -rf -- "$T"; return 1; }
}
norm() { printf '%s\n' "${1:-}" | sed -e 's#/*$##' -e 's#/install\.sh$##'; }   # fonte sem barra final nem /install.sh
case "${1:-}" in
  --version|-V)
    [ -s "$LIB" ] || { echo "[ERRO]  programa ausente ($LIB); rode o instalador (sudo bash install.sh)" >&2; exit 1; }
    python3 "$LIB" --version; exit $? ;;
  --update)
    [ -f "$LIB" ] || { echo "[ERRO]  programa ausente ($LIB); rode o instalador" >&2; exit 1; }   # antes do sudo: sem o programa não há o que atualizar
    need_root "$@"; command -v sha256sum >/dev/null 2>&1 || { echo "[ERRO]  --update precisa de sha256sum" >&2; exit 1; }
    SRC=$(head -n 1 "$SOURCE_FILE" 2>/dev/null); SRC=${SRC:-$DEFAULT_REPO}
    shift
    # (v0.56) um --source do usuário é a fonte do programa E do instalador (v0.57: dela primeiro) — não entra atrás da
    # fonte gravada (antes: instalava de X mas gravava a antiga; e com gravada e padrão fora do ar
    # nem chegava a tentar X). O restante dos argumentos segue como estava.
    USER_SRC=''; ARGS=()
    while [ $# -gt 0 ]; do
      if [ "$1" = --source ]; then
        [ -n "${2:-}" ] || { echo "[ERRO]  --source precisa de um endereço" >&2; exit 1; }
        [ -z "$USER_SRC" ] || { echo "[ERRO]  --source foi passado duas vezes ($USER_SRC e $2): informe uma fonte só" >&2; exit 1; }
        USER_SRC=$(norm "$2"); shift 2   # mesma normalização do instalador
      else
        ARGS+=("$1"); shift
      fi
    done
    # (v0.57) instalador e programa vêm da MESMA fonte: com --source X, o instalador sai de X
    # primeiro; se X não responder, cai na fonte gravada e depois na padrão (avisando). Sem --source,
    # a ordem continua gravada → padrão. Nunca repete a mesma fonte.
    RECORDED="$(norm "$SRC")"; DEFAULT_REPO="$(norm "$DEFAULT_REPO")"
    TRIED=' '
    tentar() {   # tentar <fonte>: baixa o instalador da fonte; cada fonte é tentada UMA vez só
      [ -n "${1:-}" ] || return 1
      case "$TRIED" in *" $1 "*) return 1 ;; esac
      TRIED="$TRIED$1 "; SRC="$1"; rm -rf -- "$T"; new_tmp || exit 1; get_installer "$T"
    }
    FETCHED=0
    if [ -n "$USER_SRC" ]; then
      if tentar "$USER_SRC"; then FETCHED=1
      elif [ "$RECORDED" = "$USER_SRC" ] && [ "$DEFAULT_REPO" = "$USER_SRC" ]; then
        echo "[AVISO] a fonte passada em --source ($USER_SRC) é a mesma já gravada e a padrão, e não respondeu: não há outra fonte conhecida" >&2
      elif [ "$RECORDED" = "$USER_SRC" ]; then
        echo "[AVISO] a fonte passada em --source ($USER_SRC) é a mesma já gravada e não respondeu; tentando a fonte padrão ($DEFAULT_REPO)" >&2
      else
        echo "[AVISO] a fonte passada em --source ($USER_SRC) não respondeu; tentando a gravada ($RECORDED)" >&2
      fi
    fi
    if [ "$FETCHED" = 0 ] && tentar "$RECORDED"; then FETCHED=1
    elif [ "$FETCHED" = 0 ] && [ "$RECORDED" != "$DEFAULT_REPO" ] && [ "$RECORDED" != "$USER_SRC" ] && [ "$DEFAULT_REPO" != "$USER_SRC" ]; then
      echo "[AVISO] $RECORDED não respondeu; tentando a fonte padrão ($DEFAULT_REPO)" >&2
    fi
    if [ "$FETCHED" = 0 ] && tentar "$DEFAULT_REPO"; then FETCHED=1; fi
    [ "$FETCHED" = 1 ] || exit 1
    bash "$T/install.sh" --source "$SRC" ${ARGS[@]+"${ARGS[@]}"}; rc=$?; rm -rf -- "$T"; exit $rc ;;
  --rollback)
    [ -s "$LIB" ] || { echo "[ERRO]  programa ausente ($LIB); rode o instalador" >&2; exit 1; }   # antes do sudo: sem o programa não há o que restaurar
    ls "$BACKUP_DIR"/server-monitor.v*.py >/dev/null 2>&1 || { echo "[ERRO]  nenhum backup em $BACKUP_DIR" >&2; exit 1; }
    need_root "$@"
    WANT="${2:-}"
    # sem argumento: a versão que rodava antes do último update (arquivo "previous"); sem ele, o backup mais novo
    if [ -z "$WANT" ] && [ -s "$BACKUP_DIR/previous" ]; then
      prev=$(head -n 1 "$BACKUP_DIR/previous" 2>/dev/null); [ -s "$BACKUP_DIR/server-monitor.$prev.py" ] && WANT="$prev"
    fi
    if [ -n "$WANT" ]; then case "$WANT" in v*) ;; *) WANT="v$WANT" ;; esac
      C="$BACKUP_DIR/server-monitor.$WANT.py"
      [ -s "$C" ] || { echo "[ERRO]  backup $WANT não existe (disponíveis: $(ls "$BACKUP_DIR" | sed -n 's/server-monitor\.\(v[0-9.]*\)\.py/\1/p' | tr '\n' ' '))" >&2; exit 1; }
    else C=$(ls -v "$BACKUP_DIR"/server-monitor.v*.py | tail -n 1); fi
    CURR=$(sed -n "s/^APP_VERSION = 'v\\([0-9.]*\\)'.*/\\1/p" "$LIB" | head -n 1)
    NEWV=$(sed -n "s/^APP_VERSION = 'v\\([0-9.]*\\)'.*/\\1/p" "$C" | head -n 1)
    if [ -n "$NEWV" ] && [ "$NEWV" = "$CURR" ]; then
      echo "[INFO]  a versão v$CURR já é a instalada; nada a restaurar (backups: $(ls "$BACKUP_DIR" | sed -n 's/server-monitor\.\(v[0-9.]*\)\.py/\1/p' | tr '\n' ' '))"; exit 0
    fi
    PYC=$(mktemp -d "${TMPDIR:-/tmp}/sm-pyc.XXXXXX") || { echo "[ERRO]  sem espaço temporário" >&2; exit 1; }
    printf '#!/bin/sh\nexit 0\n' > "$PYC/wall"   # selftest sem canal real: backup <= v0.55 fazia wall a cada selftest
    chmod 700 "$PYC/wall"
    { PYTHONPYCACHEPREFIX="$PYC" python3 -m py_compile "$C" && PATH="$PYC:$PATH" python3 "$C" selftest >/dev/null 2>&1; }; rcp=$?; rm -rf -- "$PYC"; PYC=''
    [ "$rcp" = 0 ] || { echo "[ERRO]  o backup não compila ou falha no selftest; nada trocado" >&2; exit 1; }
    # a versão que está saindo nunca se perde: fica guardada por versão (se ainda não estiver) e como a "atual"
    [ -z "$CURR" ] || [ -s "$BACKUP_DIR/server-monitor.v$CURR.py" ] || cp -f "$LIB" "$BACKUP_DIR/server-monitor.v$CURR.py"
    cp -f "$LIB" "$BACKUP_DIR/server-monitor.current.py.bak" 2>/dev/null
    install -m 0644 "$C" "$LIB.new" && mv -f "$LIB.new" "$LIB" || { echo "[ERRO]  não consegui restaurar" >&2; exit 1; }
    echo "[OK]    restaurado $(basename "$C" .py); a versão que estava instalada ficou em $BACKUP_DIR/server-monitor.current.py.bak"
    echo "[INFO]  se o monitor estava pausado (pause), o timer continua desligado: volte com sudo server-monitor resume (versões anteriores à v0.62 não têm resume: sudo systemctl enable --now no timer do monitor)"; exit 0 ;;
  --uninstall)
    need_root "$@"
    SRC=$(head -n 1 "$SOURCE_FILE" 2>/dev/null); SRC=$(norm "${SRC:-$DEFAULT_REPO}"); DEFAULT_REPO=$(norm "$DEFAULT_REPO")   # mesma normalização do --update
    new_tmp || exit 1
    if ! get_installer "$T" && [ "$SRC" != "$DEFAULT_REPO" ]; then
      echo "[AVISO] $SRC não respondeu; tentando a fonte padrão ($DEFAULT_REPO)" >&2
      SRC="$DEFAULT_REPO"; rm -rf -- "$T"; new_tmp || exit 1; get_installer "$T"
    fi
    [ -d "$T" ] && [ -s "$T/install.sh" ] || { echo "[ERRO]  sem o instalador não removo nada (o timer ficaria órfão). Baixe install.sh e rode: sudo bash install.sh --uninstall" >&2; exit 1; }
    bash "$T/install.sh" --uninstall; rc=$?; rm -rf -- "$T"; exit $rc ;;
  *) [ -f "$LIB" ] || { echo "[ERRO]  programa ausente ($LIB); rode o instalador" >&2; exit 1; }
     python3 "$LIB" "$@" ;;
esac
WRAP
} > "$BIN.tmp" || die "não consegui gerar $BIN"
if [ -e "$BIN" ] && cmp -s -- "$BIN.tmp" "$BIN"; then rm -f -- "$BIN.tmp"; chmod 0755 "$BIN"   # idêntico ao instalado: não regrava, só reforça o modo
else chmod 0755 "$BIN.tmp" && mv -f "$BIN.tmp" "$BIN" || die "não consegui gravar $BIN"; fi
ok "comando instalado: $BIN"

# ---- 4. configuração + timer ----
if [ "${SM_SKIP_UNIT:-0}" != 1 ]; then
  CFG=$(find_cfg)
  OWNER="${SUDO_UID:-}"   # sob sudo a pasta pertence a quem chamou; como root direto não se mexe no dono
  if [ -z "$CFG" ]; then
    warn "não sei qual configuração usar: rode com sudo a partir do usuário do monitor, ou defina SERVER_MONITOR_CONFIG_DIR (sudo env SERVER_MONITOR_CONFIG_DIR=/caminho bash install.sh)"
    CFG_FAIL=1
  elif [ ! -e "$CFG/settings.json" ] && [ "$INSTALLED" = 1 ]; then
    rec=''; [ -s "$CONFIG_FILE" ] && rec=$(head -n 1 "$CONFIG_FILE" 2>/dev/null)
    warn "já existe uma instalação e a pasta $CFG não tem settings.json; NÃO criei um modelo vazio por cima dela"
    warn "a configuração usada pelo timer é: ${rec:-desconhecida}. Para usar outra pasta, ela precisa ter um settings.json próprio: sudo env SERVER_MONITOR_CONFIG_DIR=<pasta> bash install.sh"
    CFG_FAIL=1
  else
    CFG_EXISTED=0; [ -d "$CFG" ] && CFG_EXISTED=1
    mkdir -p "$CFG" || { warn "não consegui criar $CFG"; CFG_FAIL=1; }
    # Dono e modo da pasta só mudam quando ela foi criada AGORA. Uma pasta que JÁ existia nunca muda de dono —
    # nem a de outro usuário (--update feito por outro administrador), nem uma do root: o serviço roda como root
    # e funciona; se o dono da configuração precisar ler/editar, o aviso diz o comando.
    if [ -n "$OWNER" ]; then
      cur_owner=$(stat -c %u "$CFG" 2>/dev/null || echo '')
      if [ "$CFG_EXISTED" = 0 ]; then
        chown "${OWNER}:${SUDO_GID:-$OWNER}" "$CFG" 2>/dev/null; chmod 750 "$CFG"
      elif [ "$cur_owner" = 0 ]; then
        dono_nome=$(id -nu "$OWNER" 2>/dev/null || echo '<usuário>')
        warn "a pasta de configuração $CFG já existia e é do root: não mudei o dono. Para $dono_nome poder ler e editar a configuração: sudo chown $dono_nome: $CFG"
      fi
    fi
    if [ ! -e "$CFG/settings.json" ]; then
      if out=$(python3 "$LIB" --config-dir "$CFG" install --config-only 2>&1); then
        ok "configuração criada a partir do modelo em $CFG (edite settings.json; credenciais em tokens.json)"
        # só o que foi criado AGORA muda de dono; nunca um chown -R sobre uma configuração já existente
        if [ -n "$OWNER" ]; then chown "${OWNER}:${SUDO_GID:-$OWNER}" "$CFG/settings.json" "$CFG/tokens.json" 2>/dev/null; fi
      else
        warn "não consegui criar a configuração em $CFG:"; printf '%s\n' "$out" | sed 's/^/[AVISO]   /'; CFG_FAIL=1
      fi
    fi
    chmod 600 "$CFG/tokens.json" 2>/dev/null
    if out=$(python3 "$LIB" --config-dir "$CFG" install 2>&1); then
      ok "timer registrado (config: $CFG)"
    else
      warn "configuração em $CFG NÃO é válida; o programa foi atualizado, mas o timer não foi regenerado:"; CFG_FAIL=1
    fi
    printf '%s\n' "$out" | grep -v '^Criado:' | sed 's/^/       /'
    if printf '%s\n' "$out" | grep -q 'monitor está PAUSADO'; then warn "o monitor está PAUSADO: programa atualizado, mas o timer NÃO foi religado — para voltar: sudo server-monitor resume"; fi
    vout=$(python3 "$LIB" --config-dir "$CFG" validate 2>&1) || CFG_FAIL=1
    printf '%s\n' "$vout" | grep '^aviso:' | sed 's/^aviso: /       aviso: /'
    [ "$CFG_FAIL" = 1 ] && warn "rode 'server-monitor --config-dir $CFG validate' e corrija settings.json antes de confiar nos alertas"
    printf '%s\n' "$CFG" | grava_se_mudou "$CONFIG_FILE" 2>/dev/null || warn "não consegui gravar a pasta de configuração em $CONFIG_FILE"
  fi
fi

# ---- 5. fonte vencedora: só agora, com tudo dado certo ----
if [ ${#SOURCES[@]} -gt 0 ]; then   # --source explícito: só fica gravada uma fonte que passou na conferência de integridade
  SRC_TO_SAVE=''
  for cand in "${SOURCES[@]}"; do
    cand=${cand%/}; cand=${cand%/install.sh}
    for good in ${ACCEPTED[@]+"${ACCEPTED[@]}"}; do
      [ "$cand" = "$good" ] && { SRC_TO_SAVE="$cand"; break 2; }
    done
  done
fi
[ -n "$SRC_TO_SAVE" ] || SRC_TO_SAVE="$BEST_SRC"
if [ -n "$SRC_TO_SAVE" ]; then
  if printf '%s\n' "$SRC_TO_SAVE" | grava_se_mudou "$SOURCE_FILE" 2>/dev/null; then info "fonte gravada para o --update: $SRC_TO_SAVE"; else warn "não consegui gravar a fonte em $SOURCE_FILE"; fi
fi

if [ "$CFG_FAIL" = 1 ]; then echo "[ERRO]  instalação concluída, mas a configuração/timer precisam de atenção (rc=1)" >&2; exit 1; fi
ok "server-monitor v$(app_version "$LIB") pronto${WARNS:+ (avisos: $WARNS)}"
