#!/bin/sh
# server-monitor — instalador de uma linha (Linux/macOS, idempotente).
#   curl -fsSL https://raw.githubusercontent.com/iamnexa-us/server-monitor/main/install.sh | sh
#   Linux com timer systemd:  curl -fsSL .../install.sh | sudo sh
# Baixa o UNICO server-monitor.py (Windows/Linux/macOS), confere SHA-256 e o
# selftest do candidato, e roda `install` (systemd no Linux, launchd no Mac).
# Rodar de novo = atualiza no lugar; settings.json/tokens.json nunca sao tocados.
set -eu
REPO="iamnexa-us/server-monitor"
BASE="https://github.com/$REPO/releases/latest/download"
if [ "$(uname -s)" = "Linux" ] && [ "$(id -u)" = "0" ]; then
  LIB=/usr/local/lib/server-monitor
  BIN=/usr/local/bin/server-monitor
else
  LIB="$HOME/.local/share/server-monitor"
  BIN="$HOME/.local/bin/server-monitor"
fi
mkdir -p "$LIB" "$(dirname "$BIN")"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
curl -fsSL "$BASE/server-monitor.py" -o "$TMP/server-monitor.py"
if curl -fsSL "$BASE/SHA256SUMS" -o "$TMP/SHA256SUMS" 2>/dev/null; then
  expected="$(awk '$2 == "server-monitor.py" {print $1}' "$TMP/SHA256SUMS")"
  if [ -n "$expected" ]; then
    if command -v sha256sum >/dev/null 2>&1; then actual="$(sha256sum "$TMP/server-monitor.py" | awk '{print $1}')";
    else actual="$(shasum -a 256 "$TMP/server-monitor.py" | awk '{print $1}')"; fi
    [ "$actual" = "$expected" ] || { echo "SHA-256 nao confere; nada alterado." >&2; exit 1; }
    echo "SHA-256 confere."
  fi
fi
python3 -m py_compile "$TMP/server-monitor.py"
python3 "$TMP/server-monitor.py" selftest >/dev/null || { echo "selftest do candidato falhou; nada alterado." >&2; exit 1; }
[ -f "$LIB/server-monitor.py" ] && cp "$LIB/server-monitor.py" "$LIB/server-monitor.py.bak"
cp "$TMP/server-monitor.py" "$LIB/server-monitor.py"
chmod 755 "$LIB/server-monitor.py"
cat > "$BIN" <<EOF
#!/bin/sh
exec python3 "$LIB/server-monitor.py" "\$@"
EOF
chmod 755 "$BIN"
echo "[OK] programa em $LIB/server-monitor.py | comando: $BIN"
"$BIN" install
