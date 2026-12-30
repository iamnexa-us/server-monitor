#!/usr/bin/env python3
# Identidade: server-monitor-iamnexa-7c3a91e5  (marca do projeto; o instalador só troca arquivos com esta linha)
"""server-monitor — motor de health-check dirigido por arquivos JSON (Windows/Linux/macOS, um só código).

Nada de específico da máquina fica no código. Todo comportamento vem de
``settings.json`` e todas as credenciais de ``tokens.json``, ambos na pasta
``~/.config/server-monitor/`` (ou em ``--config-dir`` / $SERVER_MONITOR_CONFIG_DIR).

Comandos:
  run / check  executa todos os checks uma vez  (0=OK, 1=falha, 2=erro de config)
  update       compara com a última release do GitHub e aplica se houver versão nova
  install      cria a configuração a partir do modelo (se não existir) e o timer systemd
  validate     valida settings.json + tokens.json
  show         settings atuais, onde alterar, thresholds, pausa/retries, overrides, log,
               destino dos alertas, contagem OK/falha, GPU e ping + JSON efetivo (--json = só JSON)
  ensure       move credenciais que estejam em settings.json para tokens.json
  discover     lista (ou grava com --write) regras de Ports a partir das portas atuais
  uninstall    remove o timer e as unidades systemd (--yes confirma; mantém a configuração)
  restarts     relatório de reinícios por unidade e por janela (lê o journal; não altera nada)
  status       situação: timer, último ciclo, pausa e alertas que não chegaram (0=saudável, 1=atenção, 2=config inválida)
  pause        (stop) desliga o timer até você voltar: sem ciclo, restart ou alerta; --for 2h volta sozinho
               (um reboot na máquina também encerra a pausa);
               install e --update NÃO religam o timer enquanto estiver pausado
  resume       (start) religa o timer depois de um pause
  restart      dispara um ciclo agora
  help         mostra esta ajuda
  selftest     testes internos (usam uma pasta temporária; nunca enviam wall nem Telegram)
  migrate      converte um server-monitor.json antigo em settings.json + tokens.json
               (usage: migrate [--dry-run] [--force] [--host-label N] [--notify-user U] [--ack-script S] OLD.json)

Os subcomandos acima são do programa. O comando instalado (server-monitor) também
aceita --version, --update, --rollback [vX.YY] e --uninstall, tratados por ele mesmo.

Os dois arquivos aceitam comentários (# ou //) e vírgula final.
Valores escritos como ``${ENV:NOME}`` são lidos da variável de ambiente NOME.
"""

import argparse
import contextlib
import copy
import errno
import hashlib
import io
import ipaddress
import json
import math
import os
import platform
import re
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse
from urllib.error import HTTPError
from urllib.request import Request, urlopen

try:
    import fcntl
except ImportError:  # plataformas sem flock (Windows): segue sem lock
    fcntl = None

try:
    import pwd
except ImportError:  # plataformas sem passwd (não-POSIX)
    pwd = None

try:
    from zoneinfo import ZoneInfo
except ImportError:  # Python < 3.9
    ZoneInfo = None

SCRIPT_PATH = Path(__file__).resolve()
APP_VERSION = 'v0.63.5'  # sincronizado com o arquivo VERSION do repositório (install.sh confere)
# UM código para Windows/Linux/macOS: o núcleo é idêntico; só os adaptadores
# (seção ADAPTADORES DE PLATAFORMA, no fim) conhecem o SO.
OS_NAME = platform.system()  # 'Windows' | 'Linux' | 'Darwin'
IS_WINDOWS = OS_NAME == 'Windows'
IS_MACOS = OS_NAME == 'Darwin'
IS_LINUX = OS_NAME == 'Linux'
TOOL_NAME = SCRIPT_PATH.stem
TOOL_DIR_NAME = 'server-monitor'
ENV_CONFIG_DIR = 'SERVER_MONITOR_CONFIG_DIR'
ENV_FORCE_SEND = 'SERVER_MONITOR_FORCE_SEND'
_SELFTEST_MODE = False   # Verdadeiro durante o selftest interno: teste não aciona canal real (nem wall, nem Telegram)
ENV_REF_RE = re.compile(r'\$\{ENV:([A-Za-z_][A-Za-z0-9_]*)\}')
SETTINGS_FILE = 'settings.json'
TOKENS_FILE = 'tokens.json'
FILE_MODE = 0o644
SECRET_MODE = 0o600
DIR_MODE = 0o700
ANSI_RESET = '\033[0m'
TELEGRAM_MAX_CHARS = 4096
MAX_PAUSE_SECONDS = 365 * 86400   # teto do "pause --for": acima disto a data da volta nem cabe no calendário
BODY_LIMIT = 262144  # bytes lidos do corpo quando o item usa "contains"

# Chaves com estes nomes/sufixos são credenciais: pertencem a tokens.json.
SECRET_KEYS = {'token', 'chat_id', 'password', 'passwd', 'pass', 'secret', 'api_key', 'apikey',
               'private_key', 'privatekey', 'ssh_key', 'secret_key', 'access_key', 'auth_key', 'ssh_password',
               'passphrase', 'pwd', 'credentials', 'credential', 'signing_key', 'authorization', 'proxy_authorization',
               'cookie', 'set_cookie', 'bearer', 'pgpassword', 'sshpass', 'mysql_pwd'}
SECRET_SUFFIXES = ('_token', '_password', '_secret', '_passwd', '_pass', '_api_key', '_secret_key', '_access_key',
                   '_auth_key', '_private_key', '_passphrase', '_pwd', '_cookie', '_authorization', '_bearer',
                   '_credentials', '_credential', '_signing_key')
# Headers HTTP que carregam credencial (dentro de "headers")
SECRET_HEADERS = {'authorization', 'proxy-authorization', 'cookie', 'set-cookie', 'x-api-key',
                  'x-auth-token', 'x-access-token', 'x-auth'}
URL_USERINFO_RE = re.compile(r'(://[^/\s:@]*:)[^@\s/]+@')

TRUE_WORDS = {'1', 'true', 'yes', 'y', 'on', 'enabled'}
FALSE_WORDS = {'0', 'false', 'no', 'n', 'off', 'disabled', 'inactive'}

EXIT_OK, EXIT_FAIL, EXIT_CONFIG = 0, 1, 2
MIN_INTERVAL_SECONDS = 30.0


def euid() -> int:
    """UID efetivo; -1 em plataformas sem o conceito (Windows)."""
    get = getattr(os, 'geteuid', None)
    return get() if get else -1


def _valid_name(value) -> bool:
    return isinstance(value, (str, int)) and not isinstance(value, bool) and str(value) != ''


class ConfigError(Exception):
    """Erro de configuração: a mensagem é mostrada ao usuário e nada é executado."""


class MissingDependency(Exception):
    """Módulo/biblioteca opcional não instalado (ex.: pymysql)."""


CHECK_REGISTRY = {}


def register(name):
    """Registra um método como check (checks.<name> em settings.json)."""
    def decorator(func):
        CHECK_REGISTRY[name] = func.__name__
        return func
    return decorator


# ============================================================================
# MODELO PADRÃO — usado apenas para criar settings.json quando ele não existe
# e para preencher, em memória, chaves que o usuário omitiu.
# ============================================================================
TEMPLATE = r'''{
  # =========================================================================
  # server-monitor — settings.json
  # Comportamento e definição dos checks. Credenciais NÃO vão aqui: use
  # tokens.json (mesma pasta). Comentários (# ou //) são permitidos.
  # =========================================================================

  # Identificação da máquina. label = prefixo das mensagens (vazio = hostname curto).
  # timezone: "local", deslocamento ("-3", "-03:00") ou nome IANA ("America/Sao_Paulo")
  "host": {
    "label": "",
    "timezone": "local"
  },

  # Intervalo entre execuções; usado pelo `install` para gerar o timer systemd
  "interval_seconds": 124,

  # Timeout padrão de cada comando externo (evita que o monitor trave)
  "command_timeout_seconds": 60,

  # Onde ficam histórico e arquivos de estado ("~" é expandido)
  "paths": {
    "log_dir": "~/.local/state/server-monitor",
    # Caminho absoluto, ou relativo a log_dir
    "history_file": "server-monitor-history.log",
    "state_files": {
      "ack": "server-monitor-ack.json",
      "ok_state": "server-monitor-ok-state.json",
      "cpu": "cpu-state.json",
      "log_lines": "server-monitor-log-lines-check.json",
      "install": "server-monitor-install-state.json",
      "rotate": ".server-monitor-history-rotate",
      "db_restart": "db-restart-state.json",
      "last_run": "server-monitor-last-run.json",
      "undelivered": "server-monitor-undelivered.json",
      "pause": "server-monitor-pause.json"
    }
  },

  "history": {
    # 1x por dia: se o histórico passar de max_lines, remove trim_lines do final
    "max_lines": 250,
    "trim_lines": 50,
    "rotate_daily": true
  },

  # Métricas da linha de status. Variáveis: cpu ram disk avail_gb interval
  # send_every counter status
  "metrics": {
    "sample_seconds": 0.2,
    "disk_path": "/",
    "words": { "ok": "OK", "fail": "FAIL" },
    # Console e Telegram
    "status_line": "CPU {cpu:.2f}% RAM {ram:.2f}% DS {disk:.2f}% AS {avail_gb:.3f}GB {interval}s {send_every}x {status}",
    # Histórico (valores alinhados por log_padding)
    "log_line_ok": "CPU {cpu}% RAM {ram}% DS {disk}% AS {avail_gb}GB {interval}s {counter} {status}",
    "log_line_fail": "CPU {cpu}% RAM {ram}% DS {disk}% AS {avail_gb}GB {interval}s {send_every}x {status}",
    "log_padding": { "cpu": 2, "ram": 2, "disk": 2, "avail_gb": 3 }
  },

  # Formatos strftime
  "timestamps": {
    "stamp": "%Y-%m-%d %H:%M:%S %z",
    "history": "%Y-%m-%d %H:%M:%S"
  },

  # Cores ANSI do console/histórico ("" desativa)
  "colors": { "ok": "\u001b[34m", "fail": "\u001b[31m", "reset": "\u001b[0m" },

  # Binários externos (string ou lista). Altere aqui se algo tiver outro nome/caminho.
  "commands": {
    "curl": "curl", "dig": "dig", "ss": "ss", "systemctl": "systemctl",
    "journalctl": "journalctl", "pgrep": "pgrep", "ps": "ps", "ping": "ping",
    "ufw": "ufw", "wall": "wall", "who": "who", "ssh": "ssh", "sshpass": "sshpass", "systemd-run": "systemd-run",
    "netstat": "netstat", "sc": "sc", "wevtutil": "wevtutil", "nvidia-smi": "nvidia-smi",
    "launchctl": "launchctl", "schtasks": "schtasks", "tasklist": "tasklist"
  },
  # Prefixo usado quando o comando exige root e o monitor não roda como root.
  # "-n" = nunca pedir senha (exige sudo sem senha para os comandos privilegiados).
  "sudo_command": "sudo -n",

  # Cliente HTTP (curl) usado pelos checks HTTP e Custom
  "http": {
    "user_agent": "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0",
    "timeout_seconds": 10,
    # Códigos aceitos quando o item não define ok_codes
    "ok_codes": ["2xx", "3xx"],
    # Bytes lidos do corpo quando o item usa "contains"
    "body_limit_bytes": 262144,
    "insecure": false,
    "follow_redirects": true,
    "compressed": true,
    "headers": {
      "accept": "text/html",
      "accept-language": "en-US,en;q=0.9",
      "upgrade-insecure-requests": "1"
    },
    # Resolver o host via DNS público e testar cada IP (contorna DNS local)
    "resolve_public": true,
    "public_dns": "1.1.1.1",
    "dns_timeout_seconds": 5
  },

  # =========================================================================
  # CHECKS — cada seção tem "enabled". A ordem de execução é a ordem daqui.
  # =========================================================================
  "checks": {
    # Serviços systemd e o estado esperado (active | inactive | failed | *).
    # "*" = nunca falha (apenas registra). Um item com "enabled": false é ignorado.
    "SystemD": {
      "enabled": false,
      "units": [
        # { "name": "ssh.service", "expected": "active" }
      ]
    },

    # Portas/processos permitidos escutando. Formatos aceitos:
    #   [proto, porta, escopo, processo, obrigatorio]  ou
    #   { "proto": "tcp", "port": 80, "scope": "net", "process": "caddy", "mandatory": true }
    # proto: tcp|udp|*   porta: número|*   escopo: net|local|private|public|IP|*
    # processo: nome|*  obrigatorio: true = deve existir; false = apenas permitido
    "Ports": {
      "enabled": false,
      # true = listener fora das regras também falha (padrão Linux); false = só
      # mandatory ausente / forbidden presente (padrão Windows/macOS)
      "strict_listeners": true,
      "rules": []
      # regra: { "proto": "tcp", "port": 3389, "scope": "net", "mandatory": false, "forbidden": false }
    },

    # %CPU acima de max_percent em "repeat" amostras consecutivas (a cada every_seconds)
    "CPU": {
      "enabled": false,
      "rules": [
        # { "max_percent": 20, "repeat": 3, "every_seconds": 10 }
      ]
    },

    # Espaço livre mínimo em disco (0 = ignora a métrica)
    "Disk": {
      "enabled": false,
      "min_free_gb": 50,
      "min_free_percent": 20,
      "paths": ["/"]
    },

    # Verificações HTTP(S). ok_codes aceita códigos e faixas ("2xx").
    "HTTP": {
      "enabled": false,
      "items": [
        # { "name": "site", "url": "https://example.com/", "ok_codes": [200],
        #   "skip_unless_active": "caddy.service", "timeout_seconds": 10,
        #   "method": "GET", "headers": {}, "http_version": "1.1",
        #   "default_headers": true, "resolve_public": true,
        #   "contains": "texto ou regex esperado no corpo" }
      ]
    },

    # Regras que devem estar presentes em `ufw status` (tokens separados por espaço)
    "UFW": {
      "enabled": false,
      "expected_rules": []
    },

    # Checks avulsos. type = http | ping | path | command
    "Custom": {
      "enabled": false,
      "items": [
        # { "name": "gateway", "type": "ping", "target": "192.0.2.1", "timeout_seconds": 1 }
        # { "name": "app.conf", "type": "path", "target": "/etc/app/app.conf" }
        # { "name": "gpu", "type": "command",
        #   "target": "nvidia-smi --query-gpu=utilization.gpu --format=csv,noheader,nounits",
        #   "max_output": 90 }
        # command também aceita: "exit_code", "output_matches", "output_not_matches"
      ]
    },

    # Processos que não podem passar do máximo de instâncias
    "DuplicateProcesses": {
      "enabled": false,
      # Regexes de linha de comando ignoradas na contagem
      "exclude_patterns": ["pgrep"],
      "processes": {
        # "nome-do-processo": 1
      }
    },

    # Serviços systemd em restart loop (via journal). threshold = alerta;
    # max_restarts = com auto_disable faz stop + disable do serviço (use com cuidado!).
    "RestartLoops": {
      "enabled": false,
      "lookback_minutes": 2,
      "threshold": 5,
      "max_restarts": 15,
      "auto_disable": false,
      # O que vigiar: "all", nomes de unidades, ou objetos com "checkbox":
      #   "monitored": ["all", {"name": "lightdm.service", "enabled": false}]
      "monitored": ["all"],
      # VÁRIAS JANELAS (opcional) — pega também o laço LENTO: o serviço que reinicia devagar, por
      # meses, e nunca chegaria a 5 reinícios em 2 minutos. Cada janela alerta com a sua contagem
      # (o alerta traz também as outras); auto_disable só olha a janela mais curta. Exemplo:
      #   "windows": [{"every": "5m", "threshold": 5}, {"every": "1h", "threshold": 20}, {"every": "24h", "threshold": 100}]
      # Relatório por unidade e por janela: "server-monitor restarts"
      # Com "windows" definido, lookback_minutes e threshold NÃO têm efeito (cada janela tem o seu limiar).
      # Padrões do journal do systemd (normalmente não precisam mudar)
      "journal_pattern": "Scheduled restart job",
      "parse_pattern": "([\\w\\-\\.@]+)\\.service:.*restart counter.*?at\\s+(\\d+)\\."
    },

    # Unidades systemd em estado "failed" — mesmo as que não estão em lista nenhuma.
    "FailedUnits": {
      "enabled": false,
      # unidades que podem ficar em failed sem alertar (ex.: as desativadas de propósito)
      "ignore": []
    },

    # Bancos MySQL/MariaDB: conectividade, queries com limites e auto-restart via SSH.
    # Em tokens.json use a mesma estrutura para user/password (mescla por "name").
    "Databases": {
      "enabled": false,
      "connect_timeout_seconds": 5,
      # Tempo máximo de uma query (0 = sem limite, como no legado)
      "read_timeout_seconds": 0,
      # Códigos de erro do MySQL/MariaDB que disparam auto_restart (servidor fora/indisponível).
      # Lista vazia = nunca reinicia. Erros de credencial/banco/SQL nunca reiniciam.
      "restart_on_error_codes": [2002, 2003, 2006, 2013, 1040, 1053],
      "targets": [
        # { "name": "db1", "host": "192.0.2.5", "port": 3306, "user": "app",
        #   "database": "prod", "tcp_check": true,
        #   "queries": [
        #     { "sql": "SELECT COUNT(*) FROM inbox WHERE processed_at IS NULL",
        #       "max": 0, "message": "{name}: {value} pendentes (max {max})" }
        #   ],
        #   "auto_restart": {
        #     "enabled": true, "max_retries": 2, "retry_delay_seconds": 60,
        #     "command": "systemctl restart mariadb",
        #     "ssh": { "host": "192.0.2.5", "user": "root", "port": 22, "auth": "password",
        #              "options": ["StrictHostKeyChecking=accept-new", "ConnectTimeout=5"] } } }
      ]
    },

    # RAM usada acima de max_percent = OVER METRIC (Windows/Linux/macOS)
    "RAM": { "enabled": false, "max_percent": 95 },

    # GPU NVIDIA via nvidia-smi: load, VRAM e temperatura (0 = ignora a métrica)
    "GPU": { "enabled": false, "max_temp_c": 90, "max_util_percent": 0, "max_vram_percent": 0 },

    # Serviços do SO: Windows (sc), macOS (launchctl), Linux (systemctl).
    # expected: running | stopped | * ; override individual: "enabled": false no item
    "Services": {
      "enabled": false,
      "items": [
        # { "name": "Spooler", "expected": "running" }
      ]
    },

    # Uptime acima de max_days alerta (reboot pendente)
    "Uptime": { "enabled": false, "max_days": 60 },

    # Eventos críticos/erro recentes: Windows = log System, Linux = journal
    "Events": { "enabled": false, "hours": 1, "max": 50 },

    # Ping com pausa/retries antes de declarar falha; override por item
    "Ping": {
      "enabled": false,
      "items": [
        # { "name": "gateway", "target": "192.0.2.1", "timeout_seconds": 2, "retries": 3, "retry_pause_seconds": 2 }
      ]
    }
  },

  # Agendador por SO: Linux=systemd, Windows=schtasks (oculto, pythonw/VBS),
  # macOS=launchd. hidden só vale no Windows (tarefa sem janela de terminal).
  "scheduler": { "task_name": "server-monitor", "label": "com.iamnexa.server-monitor", "hidden": true },

  # De onde o comando `update` busca releases
  "update": { "repo": "iamnexa-us/server-monitor" },

  # =========================================================================
  # NOTIFICAÇÕES
  # =========================================================================
  "telegram": {
    "enabled": true,
    "api_url": "https://api.telegram.org",
    "timeout_seconds": 10,
    # Prefixo de toda mensagem. {host} = host.label
    "message_prefix": "",
    # {host} = host.label
    "titles": {
      "alert": "⚠️ *{host} alerta*",
      "ok": "✅ *{host} OK*",
      "warning": "⚠️ *{host} aviso*",
      "log_lines": "ℹ️ *{host} log lines check*"
    },
    # Intervalo mínimo (segundos) entre dois alertas da MESMA falha; 0 = a cada ciclo (legado).
    # Durante a janela, alertas repetidos não vão ao Telegram nem ao wall; o envio OK (ou a
    # desativação do Telegram) encerra a falha e abre uma nova janela.
    "alert_min_seconds": 0,
    # Status OK periódico. send_every: 0 = desativado | N = a cada N execuções |
    #   -1 = só quando um check emitir avisos (ou com "run --force-send").
    # send_ok: true com send_every ausente/0 equivale a send_every = 1.
    "send_ok": false,
    "send_every": 0,
    # Trimming periódico do histórico (roda quando hora % interval_hours == starting_at; 0 = desligado)
    "log_lines_check": {
      "interval_hours": 24,
      "starting_at": 3,
      "max_lines": 15000,
      "cut_lines": 5000
    }
  },

  # Aviso (wall) aos usuários logados quando há falha. É um canal de alerta como o Telegram: sai
  # na mesma cadência dos alertas (telegram.alert_min_seconds) e para de repetir depois do
  # acknowledge. Quando devia sair e não saiu, o histórico registra "wall=não entregue: <motivo>".
  "terminal_notify": {
    "enabled": true,
    # Lista vazia = todos os usuários logados
    "users": [],
    "ack_script": ""
  },

  # Unidades systemd geradas pelo comando `install`
  "systemd": {
    "unit_name": "server-monitor",
    "unit_dir": "/etc/systemd/system",
    "description": "server-monitor health check",
    "exec_args": "run",
    # Vazio = root
    "user": "",
    "on_boot_sec": "5min",
    "accuracy_sec": "1min",
    # Tempo máximo de uma execução antes do systemd matá-la
    "timeout_start_sec": "30min",
    "environment": {},
    # Arquivo (0600) com variáveis para o serviço — é assim que ${ENV:NOME} chega ao timer.
    # Opcional: se o arquivo não existir, o serviço inicia mesmo assim.
    "environment_file": ""
  }
}
'''

_DEFAULTS = None


def get_defaults() -> dict:
    global _DEFAULTS
    if _DEFAULTS is None:
        _DEFAULTS = json.loads(strip_jsonc(TEMPLATE))
        if IS_WINDOWS and not _SELFTEST_MODE:  # adaptador: caminhos e canais padrão do Windows
            _DEFAULTS['paths']['log_dir'] = '~/AppData/Local/server-monitor/logs'
            _DEFAULTS['metrics']['disk_path'] = 'C:\\'
            _DEFAULTS['checks']['Disk']['paths'] = ['C:\\']
            _DEFAULTS['checks']['Ports']['strict_listeners'] = False
            _DEFAULTS['telegram']['enabled'] = False
            _DEFAULTS['terminal_notify']['enabled'] = False
        elif IS_MACOS and not _SELFTEST_MODE:  # adaptador: caminhos e canais padrão do macOS
            _DEFAULTS['paths']['log_dir'] = '~/Library/Logs/server-monitor'
            _DEFAULTS['checks']['Ports']['strict_listeners'] = False
            _DEFAULTS['telegram']['enabled'] = False
            _DEFAULTS['terminal_notify']['enabled'] = False
    return copy.deepcopy(_DEFAULTS)


# ============================================================================
# UTILITÁRIOS
# ============================================================================
def strip_jsonc(text: str) -> str:
    """Remove comentários (# e //) e vírgula final, respeitando strings."""
    out = []
    i, n = 0, len(text)
    in_str = False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if ch == '\\' and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == '#' or (ch == '/' and i + 1 < n and text[i + 1] == '/'):
            while i < n and text[i] != '\n':
                i += 1
            continue
        if ch in '}]':
            j = len(out) - 1
            while j >= 0 and out[j] in ' \t\r\n':
                j -= 1
            if j >= 0 and out[j] == ',':
                del out[j:]
        out.append(ch)
        i += 1
    return ''.join(out)


def read_json_file(path: Path) -> object:
    try:
        text = path.read_text(encoding='utf-8', errors='replace')
    except OSError as exc:
        raise ConfigError(f'{path}: não foi possível ler: {exc}') from exc
    try:
        return json.loads(strip_jsonc(text))
    except json.JSONDecodeError as exc:
        raise ConfigError(
            f'{path}: JSON inválido (linha {exc.lineno}, coluna {exc.colno}): {exc.msg}'
        ) from exc


def _named_dicts(items) -> bool:
    return bool(items) and all(isinstance(x, dict) and isinstance(x.get('name'), (str, int)) and x.get('name') for x in items)


def deep_merge(base, over, append_new=True):
    """Mescla `over` sobre `base`. Objetos: recursivo (chaves de `over` primeiro).
    Listas: se `over` é uma lista de dicts com "name", cada item é mesclado com o
    item de mesmo nome em `base` (itens sem correspondência só são anexados com
    append_new=True; itens de `base` sem nome são preservados). Caso contrário,
    `over` substitui `base`."""
    if isinstance(base, dict) and isinstance(over, dict):
        result = {}
        for key, value in over.items():
            result[key] = deep_merge(base[key], value, append_new) if key in base else copy.deepcopy(value)
        for key, value in base.items():
            if key not in result:
                result[key] = copy.deepcopy(value)
        return result
    if isinstance(base, list) and isinstance(over, list) and _named_dicts(over):
        result = [copy.deepcopy(x) for x in base]
        index = {}
        for i, item in enumerate(result):
            if isinstance(item, dict) and isinstance(item.get('name'), (str, int)) and not isinstance(item.get('name'), bool):
                index.setdefault(item['name'], i)
        for item in over:
            i = index.get(item['name'])
            if i is not None:
                result[i] = deep_merge(result[i], item, append_new)
            elif append_new:
                result.append(copy.deepcopy(item))
        return result
    return copy.deepcopy(over)


_ENV_EXTRA = {}  # valores de systemd.environment_file / systemd.environment (o shell tem precedência)


def resolve_env_refs(value):
    if isinstance(value, dict):
        return {k: resolve_env_refs(v) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve_env_refs(v) for v in value]
    if isinstance(value, str) and '${ENV:' in value:
        whole = ENV_REF_RE.fullmatch(value.strip())
        if whole:  # "${ENV:N}" sozinho em campo numérico vira número
            raw = os.environ.get(whole.group(1)) or _ENV_EXTRA.get(whole.group(1), '')
            if re.fullmatch(r'[+-]?\d+', raw):
                return int(raw)
            if re.fullmatch(r'[+-]?(\d+\.\d*|\.\d+)', raw):
                return float(raw)
        return ENV_REF_RE.sub(lambda m: os.environ.get(m.group(1)) or _ENV_EXTRA.get(m.group(1), ''), value)
    return value


def env_ref_paths(value, path='') -> list:
    """[(caminho, {NOME,...})] de cada valor com ${ENV:NOME}; listas são marcadas pelo name/label do item."""
    found = []
    if isinstance(value, dict):
        for k, v in value.items():
            found += env_ref_paths(v, f'{path}.{k}' if path else str(k))
    elif isinstance(value, list):
        for index, v in enumerate(value):
            tag = next((str(v[k]) for k in ('name', 'label') if isinstance(v.get(k), str) and v[k]), '') if isinstance(v, dict) else ''
            found += env_ref_paths(v, f'{path}[{tag or index}]')
    elif isinstance(value, str):
        names = set(ENV_REF_RE.findall(value))
        if names:
            found.append((path, names))
    return found


def unresolved_env_refs(value, path='', available=None) -> list:
    """Caminhos de valores com ${ENV:X} cuja variável NÃO está disponível (ambiente ou `available`)."""
    available = set(available) if available is not None else set()
    return [p for p, names in env_ref_paths(value, path) if any(os.environ.get(n) is None and n not in available and not _ENV_EXTRA.get(n) for n in names)]


HEADER_SECRET_RE = re.compile(r'auth|token|credential|sign|cookie|bearer|api[_-]?key|secret|pass', re.IGNORECASE)


def in_commands(path) -> bool:
    """(puro) O caminho está dentro de "commands"? Ali os nomes são PROGRAMAS (systemctl, ufw, sshpass…), nunca
    credenciais: a regra por palavra inteira não pode valer para eles (o próprio modelo tem commands.sshpass)."""
    return str(path) == 'commands' or str(path).startswith('commands.')


def is_secret_key(key, parent='', path='') -> bool:
    """Nome de chave é credencial? Dentro de um objeto "headers", qualquer header com
    cara de autenticação (X-Auth, X-Signature, Api-Key...) também é. Dentro de "commands", não."""
    if in_commands(path):
        return False
    text = str(key).strip().lower().replace('-', '_')
    if str(parent).lower() == 'headers':
        return bool(HEADER_SECRET_RE.search(str(key)))
    if text in SECRET_KEYS or text.endswith(SECRET_SUFFIXES):
        return True
    return text.replace('_', '-') in SECRET_HEADERS or text.endswith(('_token', '_api_key'))


def split_secrets(node, path='', skipped=None, parent=''):
    """Separa `node` em (limpo, segredos). Os segredos preservam a estrutura
    (inclusive o "name" dos elementos de listas) para serem remesclados.
    Segredos em itens de lista sem "name" não podem ser movidos sem quebrar a
    mesclagem: ficam onde estão e o caminho é registrado em `skipped`."""
    if isinstance(node, dict):
        clean, secrets = {}, {}
        for key, value in node.items():
            child_path = f'{path}.{key}' if path else str(key)
            if is_secret_key(key, parent, path):
                secrets[key] = copy.deepcopy(value)
            else:
                child_clean, child_secrets = split_secrets(value, child_path, skipped, key)
                clean[key] = child_clean
                if child_secrets:
                    secrets[key] = child_secrets
        return clean, (secrets or None)
    if isinstance(node, list):
        clean, secrets = [], []
        for item in node:
            child_clean, child_secrets = split_secrets(item, f'{path}[]', skipped)
            if child_secrets and not (isinstance(item, dict) and item.get('name')):
                if skipped is not None:
                    skipped.append(f'{path}[]')
                clean.append(copy.deepcopy(item))
                continue
            clean.append(child_clean)
            if child_secrets:
                if isinstance(child_secrets, dict):
                    child_secrets = {'name': item['name'], **child_secrets}
                secrets.append(child_secrets)
        return clean, (secrets or None)
    return node, None


SECRET_IN_STRING_RE = re.compile(
    r'(?P<pre>(?:\bpass(?:word)?\b|(?<!\w)[\w-]*(?:token|password|passwd|pwd|secret|private[_-]?key|access[_-]?key|api[_-]?key|credentials?)\b|(?-i:\bSSHPASS\b|\bPGPASSWORD\b|\bMYSQL_PWD\b)|[\w-]*auth\b|\bbearer\b)\s*[=:]\s*)(?P<val>(?!\*\*\*)(?!(?:YES|NO)\b)[^\s&]+)'
    r'|(?P<pre8>\b(?:set-)?cookie\b\s*:\s*)(?P<val8>(?!\*\*\*).+)'
    r'|(?P<pre5>(?:authorization\s*:\s*|\bbearer\s+|--(?:secret(?:-access)?-key|token|password|passwd|pwd|pass)[= ]))(?P<val5>(?:(?:Basic|Bearer)\s+)?(?!\*\*\*)(?:\'[^\']*\'|"[^"]*"|[^\s&]+))'
    r'|(?P<pre2>(?:\bsshpass|\bmysql|\bmysqldump)\b(?:\s+(?!(?-i:-p)\b)\S+)*?\s+(?-i:-p))(?P<val2>(?=\S)(?!-)\S+)'
    r'|(?P<pre3>(?:\bsshpass|\bmysql|\bmysqldump)\b(?:\s+(?!(?-i:-p)\b)\S+)*?\s+(?-i:-p)\s+)(?P<val3>(?!-)(?!\*\*\*)(?:\'[^\']*\'|"[^"]*"|\S+))'
    r'|(?P<pre4>(?:^|\s)(?-i:(?:-u|--user(?:name)?[= ]|curl\s+-u))\s*)(?P<val4>(?!\*\*\*)[^\s]+:[^\s@]+(?=@|\s|$))'
    r'|(?P<pre7>\b[a-z][a-z0-9+.-]*://)(?P<val7>[^/\s:@*]+:[^/\s@*]+@)'
    r'|(?P<pre6>(?:\s(?-i:-{1,2}[a-z-]+)\s+)+?(?-i:-p)\s+)(?P<val6>(?!\d)(?!-)(?!\*\*\*)\S+)',
    re.IGNORECASE)

# Nome de variável que já diz que o valor é credencial (systemd.environment vai para uma unidade legível por
# todos): a MESMA regra do resto do programa (is_secret_key: palavra inteira da lista, ou sufixo) mais os nomes
# clássicos de variável de ambiente. Substring não conta: SSH_AUTH_SOCK, AUTH_URL, PASS_MAX_DAYS e PASSENGER
# são configuração, não segredo.
ENV_SECRET_EXTRA = {'signing', 'auth'}


def env_name_is_secret(name) -> bool:
    """(puro) O NOME da variável já denuncia credencial? Caixa e separadores (-, ., espaço) são ignorados."""
    text = re.sub(r'[^a-z0-9]+', '_', str(name).strip().lower()).strip('_')
    return is_secret_key(text) or text in ENV_SECRET_EXTRA or text.endswith(('_signing', '_auth'))


def _has_password_tool(items, index) -> bool:
    return any(isinstance(x, str) and re.search(r'(?:^|/)(?:sshpass|mysql|mysqldump)\Z', x) for x in items[:index])


def _password_in_list(items, index) -> bool:
    """True quando items[index] é a senha após a flag -p de sshpass/mysql/mysqldump
    (o executável pode estar alguns elementos antes: mysql -u root -p SENHA)."""
    if index == 0 or items[index - 1] != '-p':
        return False
    return any(isinstance(x, str) and re.search(r'(?:^|/)(?:sshpass|mysql|mysqldump)\Z', x) for x in items[:index - 1])


def mask_secrets(node, parent='', path=''):
    """Cópia de `node` com credenciais substituídas: valores de chaves de credencial
    por ***, a senha em URLs user:pass@ e segredos embutidos em strings de comando."""
    if isinstance(node, dict):
        return {
            k: ('***' if is_secret_key(k, parent, path) and v not in (None, '')
                else mask_secrets(v, k, f'{path}.{k}' if path else str(k)))
            for k, v in node.items()
        }
    if isinstance(node, list):
        out, skip_next = [], False
        for i, item in enumerate(node):
            if skip_next:
                out.append('***' if isinstance(item, str) else mask_secrets(item, path=path))
                skip_next = False
            elif isinstance(item, str) and _password_in_list(node, i):
                out.append('***')
            elif isinstance(item, str) and (re.match(r'^--password=\S+', item) or (
                    item.startswith('-p') and not item.startswith('-print') and _has_password_tool(node, i))):
                out.append(re.sub(r'(^-(?-i:p)|^--password=)\S+', r'\1***', item))
            else:
                out.append(mask_secrets(item, path=path))
            skip_next = isinstance(item, str) and bool(re.fullmatch(
                r'--user(?:name)?|--password|--passwd|--pass|--token|--secret|--secret(?:-access)?-key|--api-key|--auth|-u', item)) \
                and (item != '-u' or any(isinstance(x, str) and x.endswith('curl') for x in node[:i])) \
                and (not item.startswith('--user') or (i + 1 < len(node) and isinstance(node[i + 1], str) and (':' in node[i + 1] or '@' in node[i + 1])))
        return out
    if isinstance(node, str):
        masked = URL_USERINFO_RE.sub(r'\1***@', node)
        return SECRET_IN_STRING_RE.sub(lambda m: (m.group('pre') or m.group('pre2') or m.group('pre3') or m.group('pre4')
                                                  or m.group('pre5') or m.group('pre6') or m.group('pre7') or m.group('pre8')) + '***', masked)
    return node


def to_bool(value, default=False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in TRUE_WORDS:
        return True
    if text in FALSE_WORDS:
        return False
    return default


def to_int(value, default):
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError, AttributeError, OverflowError):
        return default


def to_float(value, default):
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError, AttributeError, OverflowError):
        return default
    return number if math.isfinite(number) else default


def _sudo_user_entry():
    """Entrada de passwd do usuário do sudo, quando o processo roda como root via sudo."""
    sudo_user = os.environ.get('SUDO_USER')
    if sudo_user and sudo_user != 'root' and euid() == 0 and pwd is not None:
        try:
            return pwd.getpwnam(sudo_user)
        except (KeyError, OSError):
            return None
    return None


def user_home() -> Path:
    """Home do usuário "dono" da execução: o do sudo quando root via sudo, senão o atual."""
    entry = _sudo_user_entry()
    return Path(entry.pw_dir) if entry else Path.home()


def expand_path(value) -> Path:
    text = str(value)
    try:
        if text == '~':
            return user_home()
        if text.startswith('~/'):
            return (user_home() / text[2:]).resolve()
        return Path(text).expanduser().resolve()
    except (RuntimeError, OSError) as exc:  # ~usuário-inexistente
        raise ConfigError(f'caminho inválido {text!r}: {exc}') from exc


def resolve_under(value, base: Path) -> Path:
    text = str(value)
    if text.startswith('~'):
        return expand_path(text)
    path = Path(text)
    return path if path.is_absolute() else base / path


def _home_of(uid):
    if pwd is None:
        return None
    try:
        return Path(pwd.getpwuid(uid).pw_dir)
    except (KeyError, OSError):
        return None


def resolve_timezone(value, strict=False):
    """Aceita "local", deslocamento ("-3", "-03:00") ou nome IANA.
    Com strict=True retorna None quando o valor não é reconhecível."""
    text = str(value if value is not None else 'local').strip()
    local = datetime.now().astimezone().tzinfo
    if text.lower() in ('', 'local'):
        return local
    is_offset = re.fullmatch(r'[+-]?\d+(\.\d+)?|[+-]?\d{1,2}:\d{2}', text) is not None
    if not is_offset:
        if ZoneInfo is None:
            return None if strict else local
        try:
            return ZoneInfo(text)
        except Exception:
            return None if strict else local
    try:
        if ':' in text:
            sign = -1 if text.startswith('-') else 1
            hours, _, minutes = text.lstrip('+-').partition(':')
            return timezone(timedelta(hours=int(hours) * sign, minutes=int(minutes) * sign))
        return timezone(timedelta(hours=float(text)))
    except (ValueError, OverflowError):
        return None if strict else local


def parse_codes(spec) -> list:
    if spec is None:
        return []
    if not isinstance(spec, (list, tuple, int, str)) or isinstance(spec, bool):
        return []
    if isinstance(spec, (int, str)):
        spec = [spec]
    result = []
    for item in spec:
        text = str(item).strip().lower()
        if not text:
            continue
        result.append(text if re.fullmatch(r'[1-5]xx', text) else to_int(text, text))
    return result


def code_allowed(code: int, specs) -> bool:
    for spec in specs:
        if isinstance(spec, int):
            if code == spec:
                return True
        elif isinstance(spec, str) and re.fullmatch(r'[1-5]xx', spec):
            if str(code).startswith(spec[0]):
                return True
        elif str(code) == str(spec):
            return True
    return False


def pad_int_part(text: str, width: int) -> str:
    neg = text.startswith('-')
    int_part, _, frac = (text[1:] if neg else text).partition('.')
    return ('-' if neg else '') + int_part.zfill(max(0, width)) + ('.' + frac if frac else '')


def render_template(template, values, fallback) -> str:
    try:
        return str(template).format(**values)
    except (KeyError, IndexError, ValueError):
        return str(fallback).format(**values)


def compile_pattern(value):
    """Padrão de Ports: casa o valor INTEIRO (âncoras implícitas); * vira curinga."""
    if value is None or str(value) in ('*', ''):
        return re.compile('.*', re.IGNORECASE)
    return re.compile(r'\A(?:' + str(value).replace('*', '.*') + r')\Z', re.IGNORECASE)


def parse_rule_flag(value) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return True
    text = str(value).strip().lower()
    if text in FALSE_WORDS:
        return False
    if text in TRUE_WORDS:
        return True
    return bool(text)


def split_local_address(local_addr):
    local_addr = re.sub(r'(%[^\]]*)(?=:\d+$)', '', local_addr or '')  # zona fora dos colchetes: [fe80::1]%eth0:546
    if not local_addr or local_addr == '*':
        return '*', '*'
    host, port = local_addr, '*'
    if local_addr.startswith('['):
        closing = local_addr.find(']')
        if closing != -1:
            host = re.sub(r'%[^\]]*\Z', '', local_addr[1:closing])  # remove a zona IPv6 (%ifname)
            if len(local_addr) > closing + 2:
                port = local_addr[closing + 2:]
    elif ':' in local_addr:
        host, port = local_addr.rsplit(':', 1)
    return (host or '*'), (port or '*')


def scope_label(host):
    if host in ('*', '0.0.0.0', '[::]', '::', ''):
        return 'net'
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return 'other'
    if ip.is_loopback:
        return 'local'
    if ip.is_private:
        return 'private'
    if ip.is_link_local:
        return 'link'
    if ip.is_multicast:
        return 'multicast'
    if ip.is_global:
        return 'public'
    return 'other'


def telegram_clip(text: str, limit: int = TELEGRAM_MAX_CHARS - 600) -> str:
    """Corta o texto no último \n antes do limite e indica quantas linhas foram omitidas."""
    if len(text) <= limit:
        return text
    head = text[:limit]
    cut = head.rfind('\n')
    head = head[:cut] if cut > 0 else head
    rest = text[len(head):].strip()
    return f'{head}\n[+{rest.count(chr(10)) + 1} linhas omitidas]' if rest else head


def systemd_quote(text) -> str:
    text = str(text)
    if re.fullmatch(r'[A-Za-z0-9@:_.=/+-]+', text):
        return text
    return '"' + text.replace('\\', '\\\\').replace('"', '\\"') + '"'


# ============================================================================
# CARREGAMENTO E VALIDAÇÃO DA CONFIGURAÇÃO
# ============================================================================
def plain_is_file(path) -> bool:
    """Path.is_file() sem traceback: pasta ilegível (EACCES) conta como "não existe" — quem chama responde com
    a mensagem de configuração, em vez de estourar PermissionError."""
    try:
        return Path(path).is_file()
    except OSError:
        return False


def plain_exists(path) -> bool:
    """Path.exists() sem traceback: pasta ilegível (EACCES) conta como "não existe"."""
    try:
        return Path(path).exists()
    except OSError:
        return False


def settings_problem(settings_path: Path) -> str:
    """(puro) Vazio = settings.json pode ser lido. Senão, o problema em uma frase: pasta sem permissão de
    acesso é dita como tal (antes virava traceback de PermissionError) e arquivo ausente pede o install."""
    try:
        found = Path(settings_path).is_file()
    except PermissionError:
        return (f'{Path(settings_path).parent}: sem permissão de leitura (o dono ou o modo da pasta não deixam); '
                'use a conta do dono da configuração')
    except OSError:
        found = False
    return '' if found else f'{settings_path} não encontrado. Rode "{TOOL_NAME} install"'


def heuristic_config_dirs() -> list:
    """Ordem: home do usuário do sudo (se root via sudo), ~/.config do usuário
    atual, home do dono do script (só quando o programa roda como root). Todos em .config/server-monitor."""
    candidates = []

    def add(path):
        if path is not None and path not in candidates:
            candidates.append(path)

    if IS_WINDOWS:  # adaptador: %LOCALAPPDATA%\server-monitor (onde o porte Windows já vivia)
        local = os.environ.get('LOCALAPPDATA')
        add((Path(local) if local else Path.home() / 'AppData' / 'Local') / TOOL_DIR_NAME)
        add(Path.home() / '.config' / TOOL_DIR_NAME)
        return candidates
    if IS_MACOS:  # adaptador: ~/Library/Application Support/server-monitor
        add(Path.home() / 'Library' / 'Application Support' / TOOL_DIR_NAME)
        add(Path.home() / '.config' / TOOL_DIR_NAME)
        return candidates
    add(user_home() / '.config' / TOOL_DIR_NAME)
    add(Path.home() / '.config' / TOOL_DIR_NAME)   # o $HOME atual: sob sudo é outro diretório, não uma cópia do de cima
    if euid() == 0:   # dono do script só quando roda como root (serviço, sudo): sem privilégio, uma cópia do programa numa
        owner_home = _home_of(SCRIPT_PATH.stat().st_uid)   # sandbox não pode "achar" a configuração real do dono do arquivo
        if owner_home:
            add(owner_home / '.config' / TOOL_DIR_NAME)
    return candidates


def resolve_config_dir(cli_dir=None) -> Path:
    """--config-dir > $SERVER_MONITOR_CONFIG_DIR > procura heurística.
    Na heurística vence o primeiro diretório que já contenha settings.json."""
    explicit = cli_dir or os.environ.get(ENV_CONFIG_DIR)
    if explicit:
        return expand_path(explicit)
    candidates = heuristic_config_dirs()
    for candidate in candidates:
        with contextlib.suppress(OSError):  # pasta de outro usuário (ex.: /root) pode ser inacessível
            if (candidate / SETTINGS_FILE).is_file():
                return candidate
    return candidates[0]


def _is_num(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _valid_code(code) -> bool:
    return (isinstance(code, int) and not isinstance(code, bool) and 100 <= code <= 599) or (isinstance(code, str) and re.fullmatch(r'[1-5]xx', code) is not None)


def _is_flag(value) -> bool:
    return isinstance(value, bool) or str(value).strip().lower() in TRUE_WORDS | FALSE_WORDS


def _regex_ok(value) -> bool:
    try:
        re.compile(str(value))
        return True
    except re.error:
        return False


def _unknown_keys(section, allowed, report, label):
    """Chave desconhecida: `report` é err (o que está ativo) ou warn (o que está desativado)."""
    for key in section:
        if key not in allowed:
            report(f'{label}: chave desconhecida "{key}" (erro de digitação?)')


def _url(value, label, err, warn):
    try:
        parsed = urlparse(str(value))
        parsed.port  # força ValueError em porta inválida
    except ValueError as exc:
        err(f'{label}: url inválida ({exc})')
        return
    if parsed.scheme not in ('http', 'https'):
        err(f'{label}: url deve começar com http:// ou https://')
    if parsed.password:
        warn(f'{label}: url contém usuário/senha; prefira ${{ENV:NOME}} com o valor em tokens.json')


# Chaves reconhecidas em cada seção de check (para detectar erros de digitação)
CHECK_KEYS = {
    'SystemD': {'enabled', 'units'},
    'Ports': {'enabled', 'rules', 'strict_listeners'},
    'RAM': {'enabled', 'max_percent'},
    'GPU': {'enabled', 'max_temp_c', 'max_util_percent', 'max_vram_percent'},
    'Services': {'enabled', 'items'},
    'Uptime': {'enabled', 'max_days'},
    'Events': {'enabled', 'hours', 'max'},
    'Ping': {'enabled', 'items'},
    'CPU': {'enabled', 'rules'},
    'Disk': {'enabled', 'min_free_gb', 'min_free_percent', 'paths'},
    'HTTP': {'enabled', 'items'},
    'UFW': {'enabled', 'expected_rules'},
    'Custom': {'enabled', 'items'},
    'DuplicateProcesses': {'enabled', 'processes', 'exclude_patterns'},
    'RestartLoops': {'enabled', 'lookback_minutes', 'threshold', 'max_restarts', 'auto_disable', 'monitored', 'windows',
                     'journal_pattern', 'parse_pattern'},
    'FailedUnits': {'enabled', 'ignore'},
    'Databases': {'enabled', 'connect_timeout_seconds', 'read_timeout_seconds', 'restart_on_error_codes', 'targets'},
}
HTTP_ITEM_KEYS = {'enabled', 'name', 'url', 'ok_codes', 'compressed', 'body_limit_bytes', 'user_agent', 'skip_unless_active', 'requires_systemd_unit', 'timeout_seconds',
                  'method', 'headers', 'http_version', 'insecure', 'follow_redirects', 'resolve_public',
                  'default_headers', 'contains'}
CUSTOM_ITEM_KEYS = HTTP_ITEM_KEYS | {'label', 'type', 'target', 'count', 'exit_code', 'output_matches', 'output_not_matches', 'max_output'}
SYSTEMD_EXPECTED = {'active', 'inactive', 'failed', 'activating', 'deactivating', 'reloading', '*', ''}
TARGET_KEYS = {'enabled', 'name', 'host', 'port', 'user', 'password', 'database', 'tcp_check', 'tcp_timeout_seconds',
               'queries', 'auto_restart'}


_VALIDATION_RUNTIME = False


def _pymysql_available() -> bool:
    try:
        import pymysql  # noqa: F401
        return True
    except Exception:
        return False


def validate_config(config, tokens_path=None, declared=None, runtime=False) -> tuple:
    """Retorna (erros, avisos). Erros impedem a execução; avisos são informativos."""
    errors, warnings = [], []
    defaults = get_defaults()
    # chaves "desconhecidas" são avaliadas só no que o usuário declarou em settings.json
    declared = config if declared is None else declared
    global _VALIDATION_RUNTIME
    _VALIDATION_RUNTIME = runtime

    def err(msg):
        errors.append(msg)

    def warn(msg):
        warnings.append(msg)

    def check_dict(key):
        if not isinstance(config.get(key), dict):
            err(f'seção "{key}" deve ser um objeto')
            return False
        return True

    def num(path, getter, minimum=None):
        value = getter()
        if not _is_num(value):
            err(f'{path} deve ser número')
        elif minimum is not None and value < minimum:
            err(f'{path} deve ser >= {minimum}')

    def text(path, getter):
        if not isinstance(getter(), str):
            err(f'{path} deve ser texto')

    for key in config:
        if key not in defaults:
            err(f'chave desconhecida no topo: "{key}"')
    for key, default in defaults.items():
        if not isinstance(default, dict):
            continue
        if isinstance(declared.get(key), dict):
            # commands e http.headers são extensões livres; nas demais seções, typo é erro
            _unknown_keys(declared[key], set(default) | ({'token', 'chat_id'} if key == 'telegram' else set()),
                          warn if key == 'commands' else err, key)
    for parent, child in (('paths', 'state_files'), ('metrics', 'words'), ('metrics', 'log_padding'),
                          ('telegram', 'titles')):
        if isinstance(declared.get(parent), dict) and isinstance(declared[parent].get(child), dict) and isinstance(defaults[parent].get(child), dict):
            _unknown_keys(declared[parent][child], set(defaults[parent][child]), warn, f'{parent}.{child}')

    if check_dict('host'):
        text('host.label', lambda: config['host'].get('label'))
        rotulo = str(config['host'].get('label') or '')
        if len(rotulo) > 100:
            warn(f'host.label tem {len(rotulo)} caracteres (até 100): vai em toda mensagem e pode fazer um alerta longo passar do limite do Telegram')
        if resolve_timezone(config['host'].get('timezone'), strict=True) is None:
            err(f'host.timezone não reconhecido: {config["host"].get("timezone")!r} (use "local", "-3", "-03:00" ou nome IANA)')
    num('interval_seconds', lambda: config.get('interval_seconds'), MIN_INTERVAL_SECONDS)
    if check_dict('checks') and isinstance(config['checks'].get('CPU'), dict) and to_bool(config['checks']['CPU'].get('enabled'), False):
        rules = config['checks']['CPU'].get('rules')
        window = max((max(1, to_int(r.get('repeat'), 1)) * max(1, to_int(r.get('every_seconds'), 10))
                      for r in (rules if isinstance(rules, list) else []) if isinstance(r, dict) and to_bool(r.get('enabled'), True)), default=0)
        if _is_num(config.get('interval_seconds')) and window > config['interval_seconds'] + 10:
            err(f'checks.CPU: janela de amostragem ({window}s) maior que interval_seconds ({config["interval_seconds"]}); '
                'aumente interval_seconds ou reduza repeat/every_seconds')
    num('command_timeout_seconds', lambda: config.get('command_timeout_seconds'), 1)
    if _is_num(config.get('command_timeout_seconds')) and config['command_timeout_seconds'] > 86400:
        err('command_timeout_seconds deve ser <= 86400')
    for section_name in ('http', 'telegram'):
        section = config.get(section_name)
        if isinstance(section, dict) and _is_num(section.get('timeout_seconds')) and section['timeout_seconds'] > 86400:
            err(f'{section_name}.timeout_seconds deve ser <= 86400')

    if check_dict('paths'):
        paths = config['paths']
        text('paths.log_dir', lambda: paths.get('log_dir'))
        if isinstance(paths.get('log_dir'), str) and paths['log_dir'].strip():
            try:
                expand_path(paths['log_dir'])
            except (ConfigError, OSError, RuntimeError) as exc:
                err(f'paths.log_dir: {exc}')
        if isinstance(paths.get('log_dir'), str) and not paths['log_dir'].strip():
            err('paths.log_dir não pode ser vazio')
        if isinstance(paths.get('log_dir'), str) and paths['log_dir'].strip() and not (
                paths['log_dir'].strip().startswith('~/') or paths['log_dir'].strip() == '~' or os.path.isabs(paths['log_dir'])):
            err('paths.log_dir deve ser um caminho absoluto ou começar com ~/ (relativo dependeria do diretório corrente)')
        text('paths.history_file', lambda: paths.get('history_file'))
        if isinstance(paths.get('history_file'), str) and paths['history_file'].strip() in ('', '.'):
            err('paths.history_file não pode ser vazio')
        if not isinstance(paths.get('state_files'), dict) or not set(defaults['paths']['state_files']) <= set(paths['state_files']):
            err('paths.state_files deve conter todas as chaves do modelo')
        elif not all(isinstance(v, str) and v for v in paths['state_files'].values()):
            err('paths.state_files deve ter apenas textos')

    if check_dict('history'):
        for key in ('max_lines', 'trim_lines'):
            num(f'history.{key}', lambda k=key: config['history'].get(k), 0)
        if to_int(config['history'].get('trim_lines'), 0) > to_int(config['history'].get('max_lines'), 0):
            err('history.trim_lines não pode ser maior que history.max_lines (apagaria todo o histórico)')

    if check_dict('metrics'):
        metrics = config['metrics']
        num('metrics.sample_seconds', lambda: metrics.get('sample_seconds'), 0)
        if _is_num(metrics.get('sample_seconds')) and metrics['sample_seconds'] > 60:
            err('metrics.sample_seconds deve ser <= 60')
        text('metrics.disk_path', lambda: metrics.get('disk_path'))
        if not isinstance(metrics.get('words'), dict) or not all(isinstance(metrics['words'].get(k), str) for k in ('ok', 'fail')):
            err('metrics.words deve ter "ok" e "fail" em texto')
        sample = {'cpu': 1.0, 'ram': 2.0, 'disk': 3.0, 'avail_gb': 4.0, 'interval': 60,
                  'send_every': 1, 'counter': '1/1', 'status': 'OK'}
        for key in ('status_line', 'log_line_ok', 'log_line_fail'):
            try:
                str(metrics.get(key)).format(**sample)
            except (KeyError, IndexError, ValueError, AttributeError) as exc:
                err(f'metrics.{key}: template inválido ({exc})')
        padding = metrics.get('log_padding')
        if not isinstance(padding, dict) or not all(to_int(v, None) is not None for v in padding.values()):
            err('metrics.log_padding deve ser objeto de números inteiros entre 0 e 20')
        elif any(not 0 <= to_int(v, -1) <= 20 for v in padding.values()):
            err('metrics.log_padding deve ser objeto de números inteiros entre 0 e 20')

    if check_dict('timestamps'):
        for key in ('stamp', 'history'):
            text(f'timestamps.{key}', lambda k=key: config['timestamps'].get(k))
            try:
                datetime.now().strftime(str(config['timestamps'].get(key)))
            except (TypeError, ValueError) as exc:
                err(f'timestamps.{key}: formato inválido ({exc})')

    if check_dict('colors'):
        for key in ('ok', 'fail', 'reset'):
            text(f'colors.{key}', lambda k=key: config['colors'].get(k))

    if check_dict('commands'):
        for name, spec in config['commands'].items():
            try:
                parts = shlex.split(spec) if isinstance(spec, str) else [str(x) for x in spec] if isinstance(spec, list) else []
            except ValueError:
                parts = []
                err(f'commands.{name}: aspas desbalanceadas')
            if not parts and f'commands.{name}: aspas desbalanceadas' not in errors:
                err(f'commands.{name} deve ser texto ou lista')
            elif parts and not runtime and shutil.which(parts[0]) is None:
                # adaptador: comando de outro SO não é aviso (schtasks no Linux etc.)
                other_os = {'schtasks', 'sc', 'wevtutil', 'tasklist', 'netstat'} if not IS_WINDOWS else \
                    {'systemctl', 'journalctl', 'ss', 'ufw', 'wall', 'dig', 'sshpass', 'systemd-run', 'pgrep', 'ps', 'who', 'launchctl'}
                if IS_MACOS:
                    other_os = {'schtasks', 'sc', 'wevtutil', 'tasklist', 'systemctl', 'journalctl', 'ss', 'ufw', 'wall', 'systemd-run'}
                elif IS_LINUX:
                    other_os |= {'launchctl'}
                if name not in other_os:
                    warn(f'commands.{name}: "{parts[0]}" não encontrado no PATH')
    text('sudo_command', lambda: config.get('sudo_command'))
    if isinstance(config.get('sudo_command'), str) and config['sudo_command'].strip():
        try:
            sudo_parts = shlex.split(config['sudo_command'])
        except ValueError:
            sudo_parts = None
            err('sudo_command: aspas desbalanceadas')
        if sudo_parts is not None and not sudo_parts:
            err('sudo_command deve ser texto ou lista')

    if check_dict('http'):
        http = config['http']
        text('http.user_agent', lambda: http.get('user_agent'))
        if isinstance(http.get('user_agent'), str) and re.search(r'[\r\n\0]', http['user_agent']):
            err('http.user_agent não pode conter quebras de linha')
        text('http.public_dns', lambda: http.get('public_dns'))
        num('http.timeout_seconds', lambda: http.get('timeout_seconds'), 1)
        num('http.body_limit_bytes', lambda: http.get('body_limit_bytes'), 1024)
        if isinstance(http.get('body_limit_bytes'), float):
            err('http.body_limit_bytes deve ser inteiro')
        if not parse_codes(http.get('ok_codes')) or not all(_valid_code(c) for c in parse_codes(http.get('ok_codes'))):
            err('http.ok_codes deve conter códigos 100-599 ou faixas como "2xx"')
        num('http.dns_timeout_seconds', lambda: http.get('dns_timeout_seconds'), 1)
        for key in ('insecure', 'follow_redirects', 'compressed', 'resolve_public'):
            if http.get(key) is not None and not isinstance(http[key], bool):
                err(f'http.{key} deve ser true/false')
        if not isinstance(http.get('headers'), dict):
            err('http.headers deve ser um objeto')
        elif any(re.search(r'[\r\n\0]', f'{k}: {v}') for k, v in http['headers'].items()):
            err('http.headers não pode conter quebras de linha')

    if check_dict('telegram'):
        tg = config['telegram']
        text('telegram.api_url', lambda: tg.get('api_url'))
        if isinstance(tg.get('api_url'), str) and not tg['api_url'].lower().startswith(('http://', 'https://')):
            err('telegram.api_url deve começar com http:// ou https://')
        text('telegram.message_prefix', lambda: tg.get('message_prefix'))
        num('telegram.timeout_seconds', lambda: tg.get('timeout_seconds'), 1)
        if tg.get('token') and not re.fullmatch(r'[A-Za-z0-9_:\-]+', str(tg['token'])):
            err('telegram.token contém caracteres inválidos (apenas letras, dígitos, _: -)')
        send_every = to_int(tg.get('send_every'), None)
        if to_int(tg.get('alert_min_seconds', 0), -1) < 0:
            err('telegram.alert_min_seconds deve ser >= 0')
        if send_every is None or send_every < -1 or send_every != to_float(tg.get('send_every'), -9):
            err('telegram.send_every deve ser -1, 0 ou um inteiro positivo')
        titles = tg.get('titles')
        if not isinstance(titles, dict) or not all(isinstance(titles.get(k), str) for k in ('alert', 'ok', 'warning', 'log_lines')):
            err('telegram.titles deve ter alert, ok, warning e log_lines em texto')
        if to_bool(tg.get('enabled'), True) and not (tg.get('token') and tg.get('chat_id')):
            warn('telegram sem token/chat_id (tokens.json): nenhum alerta seria enviado')
        prefixo = str(tg.get('message_prefix') or '')
        if len(prefixo) > 300:   # vai no início de toda mensagem: longo demais, um alerta longo estoura o limite e não sai
            warn(f'telegram.message_prefix tem {len(prefixo)} caracteres (até 300): num alerta longo a mensagem pode passar do limite do Telegram ({TELEGRAM_MAX_CHARS})')
        if not _is_flag(tg.get('enabled', True)):
            err('telegram.enabled deve ser true/false')
        llc = tg.get('log_lines_check')
        if not isinstance(llc, dict):
            err('telegram.log_lines_check deve ser um objeto')
        else:
            _unknown_keys((declared.get('telegram') or {}).get('log_lines_check') or {}, set(defaults['telegram']['log_lines_check']), warn, 'telegram.log_lines_check')
            for key in defaults['telegram']['log_lines_check']:
                num(f'telegram.log_lines_check.{key}', lambda k=key: llc.get(k), 0)
            if not 0 <= to_int(llc.get('interval_hours'), 24) <= 24:
                err('telegram.log_lines_check.interval_hours deve estar entre 0 (desligado) e 24')
    if not runtime and tokens_path is not None:
        for candidate, ideal in ((tokens_path, '0600'), (tokens_path.with_name(SETTINGS_FILE), '0644')):
            try:
                if candidate.is_file() and candidate.stat().st_mode & (0o077 if candidate == tokens_path else 0o022):
                    warn(f'{candidate.name} com permissão além do ideal {ideal}')
            except OSError:
                pass

    if check_dict('terminal_notify'):
        notify = config['terminal_notify']
        if not _is_flag(notify.get('enabled', True)):
            err('terminal_notify.enabled deve ser true/false')
        if not isinstance(notify.get('users'), list):
            err('terminal_notify.users deve ser lista')
        if not runtime and str(notify.get('ack_script') or '').strip() and not os.access(str(notify['ack_script']), os.X_OK):
            warn(f'terminal_notify.ack_script não existe ou não é executável: {notify["ack_script"]}')
        if not to_bool(notify.get('enabled'), True) and (notify.get('users') or notify.get('ack_script')):
            warn('terminal_notify desligado com users/ack_script configurados: o wall não será enviado')
        text('terminal_notify.ack_script', lambda: notify.get('ack_script'))

    try:
        state_dir = expand_path(config['paths']['log_dir'])
    except (ConfigError, KeyError, TypeError):
        state_dir = None
    state_files = config['paths'].get('state_files') if isinstance(config.get('paths'), dict) else None
    install_file = resolve_under(state_files['install'], state_dir) if state_dir and isinstance(state_files, dict) and isinstance(state_files.get('install'), str) else None
    if install_file is not None and os.path.isfile(install_file):
        try:
            state = json.loads(install_file.read_text(encoding='utf-8'))
            if not isinstance(state, dict):
                raise ValueError
            installed = to_float(state.get('interval_seconds'), None)
            if installed is not None and abs(installed - to_float(config.get('interval_seconds'), 0)) > 0.5:
                warn(f'interval_seconds ({config.get("interval_seconds")}) difere do timer instalado ({installed}); rode "install"')
            if state.get('systemd_hash') and state['systemd_hash'] != systemd_hash(config.get('systemd')):
                warn('systemd.* mudou depois do install; rode "install" para regenerar as unidades')
        except (OSError, ValueError, AttributeError):
            pass
    if check_dict('systemd'):
        sd = config['systemd']
        for key in ('unit_name', 'unit_dir', 'description', 'exec_args', 'on_boot_sec', 'accuracy_sec', 'timeout_start_sec', 'user',
                    'environment_file'):
            text(f'systemd.{key}', lambda k=key: sd.get(k))
            if isinstance(sd.get(key), str) and re.search(r'[\r\n\0]', sd[key]):
                err(f'systemd.{key} não pode conter quebras de linha (campo de uma linha só)')
        for key in ('on_boot_sec', 'accuracy_sec', 'timeout_start_sec'):
            value = str(sd.get(key) or '').strip()
            terms = r'(?:\d+(?:\.\d+)?\s*(?:ns|us|ms|min|minutes?|m|s|sec(?:onds?)?|hr|hours?|h|d|days?|w|weeks?|month|months|y|years?)?)'
            if value and not re.fullmatch(r'(?:' + terms + r'\s*)+' + r'|infinity|on', value, re.IGNORECASE) \
                    and not (key == 'on_boot_sec' and re.fullmatch(r'\d{4}-\d\d-\d\d([ T]\d\d:\d\d(:\d\d)?)?', value)):
                err(f'systemd.{key} inválido ({value!r}): use segundos ou N com unidade (s, m, h), ex.: "2min"')
        if not str(sd.get('unit_name') or '').strip() or not re.fullmatch(r'[A-Za-z0-9@][A-Za-z0-9_.@-]*', str(sd.get('unit_name') or '')) or '..' in str(sd.get('unit_name')):
            err('systemd.unit_name deve ser um nome de unidade simples (letras, dígitos, _ . @ -)')
        raw_dir = str(sd.get('unit_dir') or '').strip()
        if not raw_dir or not (raw_dir.startswith('~/') or raw_dir == '~' or raw_dir.startswith('/') or os.path.isabs(raw_dir)):  # '/' = caminho POSIX da seção systemd (inerte fora do Linux)
            err('systemd.unit_dir deve ser um caminho absoluto (ex.: /etc/systemd/system)')
        environment = sd.get('environment')
        if not isinstance(environment, dict):
            err('systemd.environment deve ser um objeto')
        else:
            for key, value in environment.items():
                label = f'systemd.environment.{key}'
                if isinstance(value, bool) or isinstance(value, (int, float, str)):
                    if re.search(r'[\r\n\0]', f'{key}={value}'):
                        err(f'{label} não pode conter quebras de linha')
                    elif (env_name_is_secret(key)
                          or (isinstance(value, str) and SECRET_IN_STRING_RE.search(value))):
                        err(f'{label} parece uma credencial: systemd.environment não pode conter credenciais '
                            '(a unidade é legível por todos); use systemd.environment_file (0600) com ${ENV:NOME}')
                else:
                    err(f'{label} deve ser texto, número ou booleano (vai para a unidade como uma linha simples)')
        if str(sd.get('environment_file') or '').strip():
            raw_env = str(sd['environment_file']).strip()
            if not (raw_env.startswith('~/') or raw_env == '~' or os.path.isabs(raw_env)):
                err('systemd.environment_file deve ser um caminho absoluto ou começar com ~/ (o systemd ignora caminho relativo)')
            env_file = expand_path(sd['environment_file'])
            if not env_file.is_file():
                warn(f'systemd.environment_file não existe: {env_file}')
            elif env_file.stat().st_mode & 0o077:
                warn(f'systemd.environment_file com permissão para grupo/outros; o ideal é 0600')
    if check_dict('checks'):
        checks = config['checks']
        for name, section in checks.items():
            if name not in CHECK_REGISTRY:
                err(f'checks: seção desconhecida "{name}" (válidas: {", ".join(CHECK_REGISTRY)})')
                continue
            if not isinstance(section, dict):
                err(f'checks.{name} deve ser um objeto')
                continue
            if not _is_flag(section.get('enabled')):
                err(f'checks.{name}.enabled deve ser true/false')
            _unknown_keys(((declared.get('checks') or {}).get(name) or {}), CHECK_KEYS[name], err, f'checks.{name}')
            getattr(_CheckValidators, name)(section, err, warn, ((declared.get('checks') or {}).get(name)) or {})


    if check_dict('checks') and isinstance(config['checks'].get('Databases'), dict) and to_bool(config['checks']['Databases'].get('enabled'), False) \
            and config['checks']['Databases'].get('targets') and not _pymysql_available():
        warn('módulo pymysql ausente: checks.Databases falhará em cada ciclo (Ubuntu/Debian: sudo apt install python3-pymysql; o timer usa o Python do root)')
    return list(dict.fromkeys(errors)), list(dict.fromkeys(warnings))


def _declared_items(declared, key):
    """Itens declarados em settings.json indexados por name (ou label)."""
    items = {}
    for item in ((declared.get(key) or []) if isinstance(declared, dict) else []):
        if isinstance(item, dict):
            for n in {n for n in (item.get('name'), item.get('label')) if _valid_name(n)}:
                items.setdefault(n, item)
    return items


def _item_active(section, item, default=True) -> bool:
    """False quando a seção ou o item está desativado (então não bloqueia o monitor)."""
    return to_bool(section.get('enabled'), False) and to_bool(item.get('enabled'), default)



class _CheckValidators:
    """Validação de cada seção de check. Erros apenas no que está ATIVO; o que está
    desativado só gera aviso (ex.: alvo de banco sem credencial ainda em tokens.json)."""

    @staticmethod
    def _http_like(item, label, err, warn):
        if not isinstance(item.get('headers', {}), dict):
            err(f'{label}: headers deve ser um objeto')
        if item.get('contains') is not None and not _regex_ok(item['contains']):
            err(f'{label}: contains não é uma regex válida')
        codes = parse_codes(item.get('ok_codes'))
        if 'ok_codes' in item and (not codes or not all(_valid_code(c) for c in codes)):
            err(f'{label}: ok_codes vazio ou com código fora de 100-599 (o check sempre falharia)')
        for key in ('insecure', 'follow_redirects', 'resolve_public', 'default_headers', 'compressed'):
            if key in item and not isinstance(item[key], bool):
                err(f'{label}: {key} deve ser true/false')
        if item.get('timeout_seconds') is not None and (not _is_num(item['timeout_seconds']) or not 1 <= item['timeout_seconds'] <= 86400):
            err(f'{label}: timeout_seconds deve ser número entre 1 e 86400')
        if item.get('user_agent') is not None and not isinstance(item['user_agent'], str):
            err(f'{label}: user_agent deve ser texto')
        if item.get('body_limit_bytes') is not None and (not isinstance(item['body_limit_bytes'], int) or isinstance(item['body_limit_bytes'], bool) or item['body_limit_bytes'] < 1024):
            err(f'{label}: body_limit_bytes deve ser inteiro >= 1024')
        if isinstance(item.get('headers'), dict) and any(re.search(r'[\r\n\0]', f'{k}: {v}') for k, v in item['headers'].items()):
            err(f'{label}: headers não pode conter quebras de linha')
        if item.get('http_version') is not None and not re.fullmatch(r'\d(?:\.\d)?|3', str(item['http_version'])):
            err(f'{label}: http_version deve ser 1.1, 2 ou 3')
        if item.get('method') is not None and not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z]+", str(item['method'])):
            err(f'{label}: method deve ser um token HTTP (GET, POST, HEAD...)')
        for key in ('user_agent',):
            if item.get(key) is not None and re.search(r'[\r\n\0]', str(item[key])):
                err(f'{label}: {key} não pode conter quebras de linha')

    @staticmethod
    def SystemD(section, err, warn, declared):
        units = section.get('units')
        if not isinstance(units, list) or not all(isinstance(u, dict) and isinstance(u.get('name'), (str, int)) and u.get('name') for u in units):
            err('checks.SystemD.units deve ser lista de { "name": ..., "expected": ... } com name em texto')
            return
        declared_units = _declared_items(declared, 'units')
        active = [u['name'] for u in units if _item_active(section, u)]
        if len(active) != len(set(active)):
            err('checks.SystemD.units: "name" duplicado')
        for unit in units:
            label = f'checks.SystemD.units[{unit["name"]}]'
            if unit['name'] in declared_units:
                _unknown_keys(declared_units[unit['name']], {'name', 'expected', 'enabled'}, (err if _item_active(section, unit) else warn), label)
            if 'enabled' in unit and not _is_flag(unit['enabled']):
                err(f'{label}: enabled deve ser true/false')
            if _item_active(section, unit) and str(unit.get('expected', 'active')).strip().lower() not in SYSTEMD_EXPECTED:
                err(f'{label}: expected inválido {unit.get("expected")!r} (use active, inactive, failed ou *)')

    @staticmethod
    def Ports(section, err, warn, declared):
        rules = section.get('rules')
        if not isinstance(rules, list):
            err('checks.Ports.rules deve ser lista')
            return
        for idx, rule in enumerate(rules):
            if isinstance(rule, dict):
                _unknown_keys(rule, {'proto', 'port', 'scope', 'process', 'mandatory', 'forbidden', 'enabled'}, err, f'checks.Ports.rules[{idx}]')
                values = [rule.get(k, '*') for k in ('proto', 'port', 'scope', 'process')]
            else:
                values = list(rule[:4]) if isinstance(rule, list) and 4 <= len(rule) <= 5 else None
            if values is None:
                err(f'checks.Ports.rules[{idx}]: use lista com 4-5 itens ou objeto')
                continue
            for value in values:
                if str(value) not in ('*', '', 'None') and not _regex_ok(value):
                    err(f'checks.Ports.rules[{idx}]: padrão regex inválido {value!r}')

    @staticmethod
    def CPU(section, err, warn, declared):
        rules = section.get('rules')
        if not isinstance(rules, list) or not all(isinstance(r, dict) and _is_num(r.get('max_percent', r.get('maxCPU', 20))) for r in rules):
            err('checks.CPU.rules deve ser lista de { "max_percent": N, "repeat": N, "every_seconds": N }')
            return
        for rule, declared_rule in zip(rules, (declared.get('rules') or []) if isinstance(declared, dict) else []):
            if isinstance(declared_rule, dict):
                _unknown_keys(declared_rule, {'max_percent', 'repeat', 'every_seconds', 'enabled'}, (err if _item_active(section, rule) else warn), 'checks.CPU.rules')
            for key in ('repeat', 'every_seconds'):
                if _item_active(section, rule) and rule.get(key) is not None and to_int(rule[key], None) is None:
                    err(f'checks.CPU.rules: {key} deve ser inteiro')
            limit = rule.get('max_percent', rule.get('maxCPU', 20))
            if _item_active(section, rule) and _is_num(limit) and not 0 < limit <= 100:
                err('checks.CPU.rules: max_percent deve ser > 0 e <= 100 (senão a regra nunca dispara ou fica desligada)')

    @staticmethod
    def Disk(section, err, warn, declared):
        paths = section.get('paths')
        if not isinstance(paths, list) or not all(isinstance(p, (str, dict)) and (isinstance(p, str) or p.get('path')) for p in paths):
            err('checks.Disk.paths deve ser lista de caminhos')
        for p in paths if isinstance(paths, list) else []:
            if isinstance(p, dict):
                _unknown_keys(p, {'path', 'min_free_gb', 'min_free_percent'}, err, f'checks.Disk.paths[{p.get("path")}]')
                if to_bool(section.get('enabled'), False):
                    if p.get('min_free_gb') is not None and (not _is_num(p['min_free_gb']) or p['min_free_gb'] < 0):
                        err(f'checks.Disk.paths[{p.get("path")}].min_free_gb deve ser número >= 0')
                    if p.get('min_free_percent') is not None and (not _is_num(p['min_free_percent']) or not 0 <= p['min_free_percent'] <= 100):
                        err(f'checks.Disk.paths[{p.get("path")}].min_free_percent deve ser número entre 0 e 100')
        if to_bool(section.get('enabled'), False):
            for key, low, high in (('min_free_gb', 0, None), ('min_free_percent', 0, 100)):
                if not _is_num(section.get(key)) or section[key] < low or (high is not None and section[key] > high):
                    err(f'checks.Disk.{key} deve ser número' + (f' entre {low} e {high}' if high is not None else f' >= {low}'))

    @staticmethod
    def HTTP(section, err, warn, declared):
        items = section.get('items')
        if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
            err('checks.HTTP.items deve ser lista de objetos')
            return
        declared_items = _declared_items(declared, 'items')
        names = [i['name'] for i in items if _item_active(section, i) and _valid_name(i.get('name'))]
        if len(names) != len(set(names)):
            err('checks.HTTP.items: "name" duplicado')
        for item in items:
            label = f'checks.HTTP.items[{item.get("name", "?")}]'
            if item.get('name') is not None and not _valid_name(item.get('name')):
                err(f'{label}: name deve ser texto')
            elif item.get('name') in declared_items:
                _unknown_keys(declared_items[item['name']], HTTP_ITEM_KEYS, (err if _item_active(section, item) else warn), label)
            if 'enabled' in item and not _is_flag(item['enabled']):
                err(f'{label}: enabled deve ser true/false')
            if not _item_active(section, item):
                continue
            if not str(item.get('url') or '').strip():
                err(f'{label}: url ausente')
            else:
                _url(item['url'], label, err, warn)
            _CheckValidators._http_like(item, label, err, warn)

    @staticmethod
    def UFW(section, err, warn, declared):
        rules = section.get('expected_rules')
        if not isinstance(rules, list) or not all(isinstance(r, str) for r in rules):
            err('checks.UFW.expected_rules deve ser lista de textos')

    @staticmethod
    def Custom(section, err, warn, declared):
        items = section.get('items')
        if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
            err('checks.Custom.items deve ser lista de objetos')
            return
        declared_items = _declared_items(declared, 'items')
        active = [n for i in items if _item_active(section, i) for n in [i.get('name', i.get('label'))] if _valid_name(n)]
        if len(active) != len(set(active)):
            err('checks.Custom.items: "name" duplicado')
        for item in items:
            name = item.get('name', item.get('label', '?'))
            label = f'checks.Custom.items[{name}]'
            if any(v is not None and not _valid_name(v) for v in (item.get('name'), item.get('label'))):
                err(f'{label}: name/label deve ser texto')
            elif name in declared_items:
                _unknown_keys(declared_items[name], CUSTOM_ITEM_KEYS, (err if _item_active(section, item) else warn), label)
            if 'enabled' in item and not _is_flag(item['enabled']):
                err(f'{label}: enabled deve ser true/false')
            if not _item_active(section, item):
                continue
            ctype = str(item.get('type') or '').strip().lower()
            if ctype and ctype not in ('http', 'https', 'url', 'ping', 'path', 'command'):
                err(f'{label}: type desconhecido "{ctype}"')
            target = item.get('target', item.get('url'))
            if not target or (isinstance(target, list) and not target):
                err(f'{label}: target ausente')
                continue
            target_text = ' '.join(str(x) for x in target) if isinstance(target, list) else str(target)
            if SECRET_IN_STRING_RE.search(target_text) or re.search(r'(^|\s)-p\S+', target_text):
                warn(f'{label}: target parece conter credencial; use ${{ENV:NOME}} com o valor em tokens.json')
            if ctype in ('http', 'https', 'url') or (not ctype and target_text.lower().startswith(('http://', 'https://'))):
                _url(target_text, label, err, warn)
            for key in ('output_matches', 'output_not_matches'):
                if item.get(key) is not None and not _regex_ok(item[key]):
                    err(f'{label}: {key} não é uma regex válida')
            for key in ('max_output', 'count', 'exit_code'):
                if item.get(key) is not None and not _is_num(item[key]):
                    err(f'{label}: {key} deve ser número')
            _CheckValidators._http_like(item, label, err, warn)

    @staticmethod
    def DuplicateProcesses(section, err, warn, declared):
        procs = section.get('processes')
        if isinstance(procs, dict):
            if not all(to_int(v, None) is not None for v in procs.values()):
                err('checks.DuplicateProcesses.processes: valores devem ser inteiros')
        elif isinstance(procs, list):
            if not all(isinstance(p, dict) and p.get('name') and to_int(p.get('max', 1), None) is not None for p in procs):
                err('checks.DuplicateProcesses.processes: lista deve ter { "name": ..., "max": N }')
        else:
            err('checks.DuplicateProcesses.processes deve ser objeto ou lista')
        patterns = section.get('exclude_patterns', [])
        if not isinstance(patterns, list):
            err('checks.DuplicateProcesses.exclude_patterns deve ser lista')
        else:
            for p in patterns:
                if not _regex_ok(p):
                    err(f'checks.DuplicateProcesses.exclude_patterns: regex inválida ({p!r})')

    @staticmethod
    def RestartLoops(section, err, warn, declared):
        for key in ('lookback_minutes', 'threshold', 'max_restarts'):
            if not _is_num(section.get(key)):
                err(f'checks.RestartLoops.{key} deve ser número')
            elif section[key] < 1:
                err(f'checks.RestartLoops.{key} deve ser >= 1')
        menor = parse_windows(section)[0]['threshold']   # com "windows", vale o limiar da janela mais curta
        if _is_num(section.get('max_restarts')) and section['max_restarts'] >= 1 and section['max_restarts'] < menor:
            err(f'checks.RestartLoops.max_restarts deve ser >= threshold (o da janela mais curta: {menor})')
        if not isinstance(section.get('monitored'), list):
            err('checks.RestartLoops.monitored deve ser lista')
        for key in ('journal_pattern', 'parse_pattern'):
            if section.get(key) is not None and not _regex_ok(section[key]):
                err(f'checks.RestartLoops.{key} não é uma regex válida')
        if section.get('parse_pattern') is not None:
            try:
                if re.compile(str(section['parse_pattern'])).groups < 2:
                    err('checks.RestartLoops.parse_pattern precisa de 2 grupos de captura (serviço, contador)')
            except re.error:
                pass
        windows = section.get('windows')
        validas = 0
        if windows is not None:
            if not isinstance(windows, list) or not windows:
                err('checks.RestartLoops.windows deve ser uma lista não vazia (ou ficar ausente, para valer a janela única)')
            for i, item in enumerate(windows if isinstance(windows, list) else []):
                if not isinstance(item, dict):
                    err(f'checks.RestartLoops.windows[{i}] deve ser um objeto com "every" e "threshold"')
                    continue
                if parse_minutes(item.get('every')) is None:
                    err(f'checks.RestartLoops.windows[{i}].every inválido (use "5m", "1h", "2d" ou o número de minutos)')
                else:
                    validas += 1
                if not _is_num(item.get('threshold')) or item['threshold'] < 1:
                    err(f'checks.RestartLoops.windows[{i}].threshold deve ser >= 1')
            if isinstance(windows, list) and windows and validas == 0:
                err('checks.RestartLoops.windows: nenhuma janela válida')
        padrao = get_defaults()['checks']['RestartLoops']
        # vale com AO MENOS uma janela válida (as chaves legadas são ignoradas mesmo quando a janela é igual à
        # padrão); sem janela válida o erro acima já disse o problema e é o legado que roda
        if validas and any(
                not _is_num(section.get(k, padrao[k])) or section.get(k, padrao[k]) != padrao[k]
                for k in ('lookback_minutes', 'threshold')):
            warn('checks.RestartLoops: com "windows" definido, lookback_minutes e threshold não têm efeito (valem os limiares de cada janela)')
        if isinstance(section.get('monitored'), list):
            for i, item in enumerate(section['monitored']):
                if isinstance(item, dict):
                    if not str(item.get('name') or '').strip():
                        err(f'checks.RestartLoops.monitored[{i}]: o objeto precisa de "name"')
                    elif not _is_flag(item.get('enabled', True)):
                        err(f'checks.RestartLoops.monitored[{i}].enabled deve ser true/false')
                elif not isinstance(item, str) or not item.strip():
                    err(f'checks.RestartLoops.monitored[{i}] deve ser um texto ou um objeto {{"name": ..., "enabled": ...}}')
        if not _VALIDATION_RUNTIME and to_bool(section.get('enabled')) and to_bool(section.get('auto_disable'), False):
            warn('checks.RestartLoops.auto_disable ligado: serviços em loop serão PARADOS e DESABILITADOS automaticamente')

    @staticmethod
    def FailedUnits(section, err, warn, declared):
        if not isinstance(section.get('ignore'), list):
            err('checks.FailedUnits.ignore deve ser lista')


    @staticmethod
    def Databases(section, err, warn, declared):
        for key in ('connect_timeout_seconds', 'read_timeout_seconds'):
            if section.get(key) is not None and (not _is_num(section[key]) or section[key] < 0 or section[key] > 86400):
                err(f'checks.Databases.{key} deve ser número entre 0 (sem limite) e 86400')
        codes = section.get('restart_on_error_codes')
        if not isinstance(codes, list) or not all(isinstance(c, int) and not isinstance(c, bool) for c in codes):
            err('checks.Databases.restart_on_error_codes deve ser lista de inteiros')
        elif any(c in (1044, 1045, 1049, 1146, 1142, 1046, 1054, 1064) for c in codes):
            err('checks.Databases.restart_on_error_codes inclui códigos de credencial/banco/SQL: '
                 'o restart dispararia por erro de senha ou SQL, não por servidor fora')
        targets = section.get('targets')
        if not isinstance(targets, list):
            err('checks.Databases.targets deve ser lista')
            return
        names = [t['name'] for t in targets if isinstance(t, dict) and isinstance(t.get('name'), (str, int))]
        if len(names) != len(set(names)):
            err('checks.Databases.targets: "name" duplicado')
        declared_targets = _declared_items(declared, 'targets')
        for target in targets:
            if not isinstance(target, dict) or not isinstance(target.get('name'), (str, int)) or not target.get('name'):
                err('checks.Databases.targets: cada item precisa de "name" (texto)')
                continue
            label = f'checks.Databases.targets[{target["name"]}]'
            if target['name'] in declared_targets:
                _unknown_keys(declared_targets[target['name']], TARGET_KEYS, (err if _item_active(section, target) else warn), label)
            if 'enabled' in target and not _is_flag(target['enabled']):
                err(f'{label}: enabled deve ser true/false')
            declared_target = declared_targets.get(target['name'])
            if not _item_active(section, target):
                continue
            if not all(target.get(k) for k in ('host', 'user', 'database')):
                err(f'{label}: precisa de host, user (tokens.json) e database')
                continue
            port = to_int(target.get('port'), 3306) if target.get('port') is not None else 3306
            if not 1 <= port <= 65535:
                err(f'{label}: port deve ser inteiro entre 1 e 65535')
            if target.get('queries') is not None and not isinstance(target['queries'], list):
                err(f'{label}: queries deve ser lista')
            for query in (target['queries'] if isinstance(target.get('queries'), list) else []):
                if not isinstance(query, dict) or not query.get('sql'):
                    err(f'{label}.queries: cada item precisa de "sql"')
                    continue
                try:
                    str(query.get('message') or '{name} {label} {value} {min} {max}').format(name='n', label='l', value=1, min=0, max=1)
                except (KeyError, IndexError, ValueError, AttributeError) as exc:
                    err(f'{label}.queries[{query.get("name", "?")}].message: placeholder inválido ({exc})')
                if isinstance(declared_target, dict):
                    for declared_query in declared_target.get('queries') or []:
                        if isinstance(declared_query, dict) and (declared_query.get('name') or declared_query.get('sql')) == (query.get('name') or query.get('sql')):
                            _unknown_keys(declared_query, {'name', 'sql', 'max', 'min', 'message'}, err, f'{label}.queries')
                for key in ('max', 'min'):
                    if query.get(key) is not None and not _is_num(query[key]):
                        err(f'{label}.queries: {key} deve ser número')
            if isinstance(declared_target, dict) and isinstance(declared_target.get('auto_restart'), dict):
                _unknown_keys(declared_target['auto_restart'], {'enabled', 'max_retries', 'retry_delay_seconds', 'command', 'timeout_seconds', 'ssh'},
                              err, f'{label}.auto_restart')
                if isinstance(declared_target['auto_restart'].get('ssh'), dict):
                    _unknown_keys(declared_target['auto_restart']['ssh'], {'host', 'user', 'port', 'auth', 'password', 'options'}, err, f'{label}.auto_restart.ssh')
                for key in ('max_retries', 'retry_delay_seconds'):
                    if declared_target['auto_restart'].get(key) is not None and to_int(declared_target['auto_restart'][key], None) is None:
                        err(f'{label}.auto_restart.{key} deve ser inteiro')
                declared_ssh = declared_target['auto_restart'].get('ssh')
                if isinstance(declared_ssh, dict):
                    if declared_ssh.get('auth') is not None and str(declared_ssh['auth']).lower() not in ('password', 'key'):
                        err(f'{label}.auto_restart.ssh.auth deve ser password ou key')
                    if declared_ssh.get('options') is not None and not (isinstance(declared_ssh['options'], list) and all(isinstance(o, str) for o in declared_ssh['options'])):
                        err(f'{label}.auto_restart.ssh.options deve ser lista de textos')
            if target.get('tcp_timeout_seconds') is not None and not _is_num(target['tcp_timeout_seconds']):
                err(f'{label}: tcp_timeout_seconds deve ser número')
            restart = target.get('auto_restart')
            if restart is not None and not isinstance(restart, dict):
                err(f'{label}: auto_restart deve ser um objeto')
            elif isinstance(restart, dict) and to_bool(restart.get('enabled')):
                ssh = restart.get('ssh')
                if not str(restart.get('command') or '').strip():
                    err(f'{label}.auto_restart: command é obrigatório')
                if not isinstance(ssh, dict) or not str(ssh.get('host') or '').strip():
                    err(f'{label}.auto_restart.ssh.host é obrigatório')
                elif ssh.get('port') is not None and not 1 <= to_int(ssh.get('port'), 0) <= 65535:
                    err(f'{label}.auto_restart.ssh.port inválido')
                if restart.get('timeout_seconds') is not None and to_int(restart['timeout_seconds'], 0) <= 0:
                    err(f'{label}.auto_restart.timeout_seconds deve ser > 0')
                if isinstance(ssh, dict) and str(ssh.get('auth') or '').lower() == 'password' and not ssh.get('password'):
                    err(f'{label}.auto_restart.ssh.password ausente (tokens.json) com auth=password')


def _validate_simple_checks():
    """Validadores dos checks multiplataforma (RAM/GPU/Services/Uptime/Events/Ping)."""
    def num_section(name, keys):
        def validate(section, err, warn, declared):
            if to_bool(section.get('enabled'), False):
                for key in keys:
                    if not _is_num(section.get(key)) or section[key] < 0:
                        err(f'checks.{name}.{key} deve ser número >= 0')
        return validate
    def items_section(name, required):
        def validate(section, err, warn, declared):
            items = section.get('items')
            if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
                err(f'checks.{name}.items deve ser lista de objetos')
                return
            for item in items:
                if _item_active(section, item) and not any(item.get(k) for k in required):
                    err(f'checks.{name}.items: item ativo sem {" ou ".join(required)}')
        return validate
    _CheckValidators.RAM = staticmethod(num_section('RAM', ('max_percent',)))
    _CheckValidators.GPU = staticmethod(num_section('GPU', ('max_temp_c', 'max_util_percent', 'max_vram_percent')))
    _CheckValidators.Uptime = staticmethod(num_section('Uptime', ('max_days',)))
    _CheckValidators.Events = staticmethod(num_section('Events', ('hours', 'max')))
    _CheckValidators.Services = staticmethod(items_section('Services', ('name',)))
    _CheckValidators.Ping = staticmethod(items_section('Ping', ('target', 'host')))


_validate_simple_checks()


def build_config(config_dir: Path, strict=True):
    """Retorna (config efetiva, settings⊕modelo, avisos). Nada é gravado.
    Do tokens.json só entram ramos que contêm credencial; outras chaves são
    ignoradas (avisadas) para que tokens.json nunca altere comportamento."""
    settings_path = config_dir / SETTINGS_FILE
    tokens_path = config_dir / TOKENS_FILE
    problem = settings_problem(settings_path)
    if problem:
        raise ConfigError(problem if 'sem permissão' in problem else problem + ' para criá-lo a partir do modelo.')
    settings = read_json_file(settings_path)
    if not isinstance(settings, dict):
        raise ConfigError(f'{settings_path}: deve conter um objeto JSON')
    tokens = read_json_file(tokens_path) if tokens_path.is_file() else {}
    if not isinstance(tokens, dict):
        raise ConfigError(f'{tokens_path}: deve conter um objeto JSON')
    skipped = []
    _, embedded = split_secrets(settings, skipped=skipped)
    sd_raw = settings.get('systemd') if isinstance(settings.get('systemd'), dict) else {}
    env_file_raw = str(sd_raw.get('environment_file') or '').strip()
    file_values, file_names, file_error = {}, set(), None
    if env_file_raw:
        try:
            for line in expand_path(env_file_raw).read_text(encoding='utf-8', errors='replace').splitlines():
                m = re.match(r'\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$', line)
                if m:
                    file_values[m.group(1)] = m.group(2).strip().strip('"\'')
            file_names = set(file_values)
        except OSError as exc:
            file_error = str(exc)
    declared_values = {str(k): str(v) for k, v in (sd_raw.get('environment') or {}).items()} if isinstance(sd_raw.get('environment'), dict) else {}
    unit_names = file_names | set(declared_values)
    provided = {n for n in unit_names if (os.environ.get(n) or _ENV_EXTRA.get(n))}  # declarada E com valor
    global _ENV_EXTRA
    _ENV_EXTRA = {**file_values, **declared_values}
    warnings = [f'credenciais dentro de settings.json (rode "{TOOL_NAME} ensure"): {", ".join(_secret_paths(embedded))}'] if embedded else []
    if file_error:
        warnings.append(f'systemd.environment_file não pôde ser lido ({file_error}); ${{ENV:}} dele ficará vazio fora do timer')
    warnings += [f'credencial em item sem "name" não pode ser movida: {p}' for p in skipped]
    warnings += [f'variável de ambiente não definida em settings.json {p}' for p in unresolved_env_refs(settings, available=provided)
                if not p.startswith('checks.')]
    warnings += [f'variável de ambiente não definida em tokens.json {p}' for p in unresolved_env_refs(tokens, available=provided)
                 if not p.startswith('checks.')]
    warnings += [f'variável de ambiente não definida em {src} {p} (item desativado ou sem par: só vira erro se for ativado)'
                 for src, tree in (('settings.json', settings), ('tokens.json', tokens))
                 for p in unresolved_env_refs(tree, available=provided)
                 if p.startswith('checks.') and not _path_is_active(settings, p, orphan_inactive=True)]
    undeclared = sorted({n for tree in (settings, tokens) for p, names in env_ref_paths(tree)
                      if _path_is_active(settings, p, orphan_inactive=True) for n in names if n not in unit_names})
    if undeclared:
        raise ConfigError('${ENV:' + ', '.join(undeclared) + '} usado em settings/tokens mas não declarado em systemd.environment '
                          'nem em systemd.environment_file: o timer não recebe a variável (defina um dos dois e rode "install")')
    missing_env = [p for tree in (settings, tokens) for p in unresolved_env_refs(tree, available=provided)]
    fatal_env = [p for p in missing_env if p.startswith(('checks.', 'telegram.')) and _path_is_active(settings, p, orphan_inactive=True)]
    if fatal_env and strict:
        raise ConfigError('variável de ambiente não definida em ' + ', '.join(fatal_env)
                          + f' (o ambiente atual, systemd.environment e {env_file_raw or "environment_file (vazio)"} não a fornecem; '
                          'em checks um valor vazio pode desarmar um auto-restart ou um alerta)')
    tokens_core, dropped = secrets_only(resolve_env_refs(tokens))
    declared = deep_merge(get_defaults(), resolve_env_refs(settings))
    warnings += [f'tokens.json: chave ignorada (não é credencial): {p}' for p in dropped]
    warnings += [f'tokens.json: "name" sem item correspondente em settings.json: {p}' for p in orphan_token_names(declared, tokens_core, '')]
    warnings += [f'settings.json: texto parece conter credencial em {p} (use tokens.json ou ${{ENV:NOME}})' for p in embedded_secret_paths(settings)]
    config = deep_merge(declared, tokens_core, append_new=False)
    if not isinstance(config.get('checks'), dict):
        raise ConfigError('checks deve ser um objeto de seções (veja o modelo em settings.json)')
    declared_checks = declared.get('checks') if isinstance(declared.get('checks'), dict) else {}
    config['checks'] = {**{k: config['checks'][k] for k in declared_checks if k in config['checks']},
                        **{k: v for k, v in config['checks'].items() if k not in declared_checks}}
    return config, declared, warnings


def all_env_names(value) -> set:
    """Nomes NOME de todas as ${ENV:NOME} (resolvidas ou não)."""
    found = set()
    if isinstance(value, dict):
        for v in value.values():
            found |= all_env_names(v)
    elif isinstance(value, list):
        for v in value:
            found |= all_env_names(v)
    elif isinstance(value, str):
        found |= set(ENV_REF_RE.findall(value))
    return found


def systemd_hash(section) -> str:
    """Assinatura estável da seção systemd (detecta mudança depois do install)."""
    return hashlib.sha256(json.dumps(section or {}, sort_keys=True, default=str).encode('utf-8')).hexdigest()[:16]


def _path_is_active(settings, path, orphan_inactive=False) -> bool:
    """${ENV:} faltando só é fatal em seção/item ativo; no que está desativado é aviso.
    Caminhos: checks.<Secção>.<lista>[<índice>]... , itens identificados pela posição na lista."""
    parts = path.split('.')
    if parts[0] != 'checks' or len(parts) < 2:
        return parts[0] != 'telegram' or to_bool((settings.get('telegram') or {}).get('enabled'), True)
    checks = settings.get('checks') if isinstance(settings, dict) else None
    section = checks.get(parts[1]) if isinstance(checks, dict) else None
    if not isinstance(section, dict):
        return not orphan_inactive
    if not to_bool(section.get('enabled'), False):
        return False
    match = re.fullmatch(r'(\w+)\[(.*)\]', parts[2], re.DOTALL)
    if not match:
        return True
    items = section.get(match.group(1))
    tag = match.group(2)
    if not isinstance(items, list):
        return not orphan_inactive
    if tag.isdigit() and (int(tag) < len(items) and not any(
            isinstance(it, dict) and any(str(it.get(k)) == tag for k in ('name', 'label')) for it in items)):
        item = items[int(tag)]  # item sem name/label: identificado pela posição
    else:  # item com name/label: localizado pelo nome (ordem pode diferir entre settings e tokens)
        item = next((it for it in items if isinstance(it, dict) and any(str(it.get(k)) == tag for k in ('name', 'label'))), None)
        if item is None:
            return not orphan_inactive
    return to_bool(item.get('enabled'), True) if isinstance(item, dict) else True


def embedded_secret_paths(node, path='') -> list:
    """Caminhos de strings de settings.json com cara de credencial (senha em comando, token em URL...)."""
    found = []
    if in_commands(path):   # comandos são programas, com os seus próprios argumentos
        return found
    if isinstance(node, dict):
        for k, v in node.items():
            if is_secret_key(k, path=path):
                continue
            found += embedded_secret_paths(v, f'{path}.{k}' if path else str(k))
    elif isinstance(node, list):
        for v in node:
            found += embedded_secret_paths(v, path + '[]')
    elif isinstance(node, str) and len(node) > 3 and '${ENV:' not in node \
            and not re.search(r'(^|\s)-u\s+\d+:\d+', node) and (URL_USERINFO_RE.search(node) or SECRET_IN_STRING_RE.search(node)):
        found.append(path)
    return found


def orphan_token_names(declared, tokens_core, path='') -> list:
    """names em tokens_core sem par em declared (percorre listas nomeadas)."""
    found = []
    if isinstance(tokens_core, dict) and isinstance(declared, dict):
        for key, value in tokens_core.items():
            found += orphan_token_names(declared.get(key), value, f'{path}.{key}' if path else str(key))
    elif isinstance(tokens_core, list) and isinstance(declared, list):
        names = {i['name'] for i in declared if isinstance(i, dict) and _valid_name(i.get('name'))}
        found += [f'{path}[] {i["name"]}' for i in tokens_core if isinstance(i, dict) and isinstance(i.get('name'), (str, int)) and i.get('name') not in names]
    return found


def secrets_only(node, path='', parent=''):
    """Separa tokens.json em (ramos com credencial, caminhos não-credencial)."""
    if isinstance(node, dict):
        core, dropped = {}, []
        for key, value in node.items():
            child_path = f'{path}.{key}' if path else str(key)
            if key == 'name':
                continue  # identificador estrutural da mescla, não é aviso nem segredo
            if path.startswith('systemd'):
                dropped.append(child_path)  # variáveis de unidade (0644) nunca carregam segredo; use environment_file
                continue
            if is_secret_key(key, parent, path) or (key in ('user', 'username') and path.startswith('checks.Databases.targets[')
                                               and isinstance(node.get('password'), str) and node['password']):
                core[key] = copy.deepcopy(value)  # login acompanha a senha
            else:
                child_core, child_dropped = secrets_only(value, child_path, key)
                dropped += child_dropped or ([] if child_core else [child_path])
                if child_core:
                    core[key] = child_core
        return core, dropped
    if isinstance(node, list):
        core, dropped = [], []
        for item in node:
            if not isinstance(item, dict):
                continue  # lista de escalares (ex.: ssh.options): nada a extrair
            child_core, child_dropped = secrets_only(item, path + '[]')
            if isinstance(item, dict) and item.get('name'):
                dropped += child_dropped or ([] if child_core else [f'{path}[] {item["name"]}'])
                if isinstance(child_core, dict):
                    core.append({'name': item['name'], **child_core})
            else:
                dropped.append(f'{path}[] (item sem "name": ignorado)')
        return core, dropped
    return None, [path]


def load_config(config_dir: Path, *, checked=True, with_warnings=False):
    """settings.json ⊕ tokens.json ⊕ modelo (em memória; nada é gravado).
    Com checked=False não valida (usado por `validate`, que reporta tudo)."""
    config, declared, warnings = build_config(config_dir)
    if checked:
        errors, more = validate_config(config, config_dir / TOKENS_FILE, declared, runtime=True)
        if errors:
            raise ConfigError('Configuração inválida:\n  - ' + '\n  - '.join(errors))
        warnings += more
    return (config, warnings) if with_warnings else config


# ============================================================================
# MOTOR
# ============================================================================

def telegram_error_detail(text) -> str:
    """Do erro devolvido pela API do Telegram tira o que importa: a "description" do JSON; se não for JSON,
    o próprio texto (curto). Ex.: '{"ok": false, "description": "Bad Request: chat not found"}'."""
    text = str(text or '').strip()
    try:
        return str(json.loads(text).get('description') or '').strip()
    except (ValueError, AttributeError):
        return text[:160]

class Monitor:
    def __init__(self, config: dict, config_dir: Path):
        self.config = config
        self.config_dir = config_dir
        paths = config['paths']
        self.log_dir = expand_path(paths['log_dir'])
        self.history_file = resolve_under(paths['history_file'], self.log_dir)
        self.state_files = {k: resolve_under(v, self.log_dir) for k, v in paths['state_files'].items()}
        self.timezone = resolve_timezone(config['host'].get('timezone'))
        label = str(config['host'].get('label') or '').strip()
        self.host_label = label or socket.gethostname().split('.')[0]
        self.warnings = []
        self.write_errors = []

    # ------------------------------------------------------------------ tempo
    def now(self) -> datetime:
        return datetime.now(self.timezone)

    def stamp(self) -> str:
        return self.now().strftime(self.config['timestamps']['stamp'])

    def log(self, message: str) -> None:
        print(f'[{self.now().isoformat()}] {message}')

    def host_text(self, text) -> str:
        return str(text).replace('{host}', self.host_label)

    # --------------------------------------------------------------- comandos
    @staticmethod
    def run_raw(cmd, *, timeout=None, env=None):
        try:
            result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                                    text=True, encoding='utf-8', errors='replace',
                                    timeout=timeout, env=env, check=False, **_win_no_window_kwargs())
        except FileNotFoundError:
            return 127, '', f'{cmd[0]}: comando não encontrado'
        except subprocess.TimeoutExpired:
            return 124, '', f'{cmd[0]}: timeout após {timeout}s'
        except OSError as exc:
            return 126, '', f'{cmd[0]}: {exc}'
        return result.returncode, result.stdout.strip(), result.stderr.strip()

    def cmd(self, name, args=(), *, privileged=False, timeout=None, env=None):
        """Executa commands.<name> + args. privileged=True prefixa sudo_command
        quando o monitor não roda como root."""
        base = self.config['commands'].get(name, name)
        cmd = (shlex.split(base) if isinstance(base, str) else [str(x) for x in base]) + [str(a) for a in args]
        if privileged and IS_LINUX and euid() != 0 and self.config.get('sudo_command'):
            cmd = shlex.split(self.config['sudo_command']) + cmd
        if timeout is None:
            timeout = to_float(self.config.get('command_timeout_seconds'), 60)
        return self.run_raw(cmd, timeout=timeout, env=env)

    def ssh_run(self, ssh, command, *, timeout):
        """ssh [user@]host command via commands.ssh; auth=password usa sshpass -e."""
        ssh = ssh if isinstance(ssh, dict) else {}
        command = str(command or '').strip()
        host = str(ssh.get('host') or '').strip()
        if not command or not host:
            return 2, '', 'auto_restart.command e auto_restart.ssh.host são obrigatórios'
        auth = str(ssh.get('auth') or ('password' if ssh.get('password') else 'key')).lower()
        cmd, env = [], None
        if auth == 'password':
            cmd = self._base('sshpass') + ['-e']
            env = {**os.environ, 'SSHPASS': str(ssh.get('password') or '')}
        options = [str(o) for o in (ssh.get('options') or [])]
        lower = [o.lower() for o in options]
        if auth == 'password':
            # sem prompt de teclado, mas com o prompt de senha que o sshpass preenche
            for option in ('PreferredAuthentications=password', 'PubkeyAuthentication=no', 'NumberOfPasswordPrompts=1'):
                if not any(o.startswith(option.lower().split('=')[0]) for o in lower):
                    options.append(option)
        elif not any(o.startswith('batchmode') for o in lower):
            options.append('BatchMode=yes')  # chave: nunca esperar frase interativamente
        cmd += self._base('ssh') + ['-p', str(to_int(ssh.get('port'), 22))]
        cmd += [f'-o={option}' for option in options]
        cmd.append(f"{ssh.get('user') or 'root'}@{host}")
        cmd.append(command)
        return self.run_raw(cmd, timeout=timeout, env=env)

    def _base(self, name):
        base = self.config['commands'].get(name, name)
        return shlex.split(base) if isinstance(base, str) else [str(x) for x in base]

    # ----------------------------------------------------------------- arquivos
    def ensure_dir(self, path: Path) -> None:
        ensure_dir(path)

    def write_text(self, path: Path, text: str, mode: int = FILE_MODE, *, only_if_changed: bool = False) -> bool:
        """Escrita atômica (temp + fsync + rename). Devolve False e avisa se não gravou.
        only_if_changed: conteúdo e modo já iguais aos do arquivo = não toca (rodar de novo não regrava o que já está certo)."""
        if only_if_changed:
            try:
                if path.read_text(encoding='utf-8') == text and stat.S_IMODE(path.stat().st_mode) == mode:
                    return True
            except (OSError, UnicodeDecodeError, ValueError):
                pass
        tmp = None
        try:
            try:
                self.ensure_dir(path.parent)
                fd, tmp_name = tempfile.mkstemp(prefix=f'.{path.name}.', dir=path.parent)  # nome aleatório, O_EXCL
                tmp = Path(tmp_name)
                with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                    handle.write(text)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.chmod(tmp, mode)
                os.replace(tmp, path)
                tmp = None
            except (OSError, ConfigError) as exc:
                self.write_errors.append(f'{path}: {exc}')
                print(f'aviso: não foi possível gravar {path}: {exc}', file=sys.stderr)
                return False
        finally:
            if tmp is not None:
                self.remove(tmp)
        fix_owner(path)
        return True

    def write_json(self, path: Path, data, mode: int = FILE_MODE, *, only_if_changed: bool = False) -> bool:
        return self.write_text(path, json.dumps(data, indent=2, ensure_ascii=False) + '\n', mode, only_if_changed=only_if_changed)

    @staticmethod
    def read_json(path: Path, default):
        try:
            if path.is_file():
                data = json.loads(path.read_text(encoding='utf-8', errors='replace'))
                if isinstance(data, dict):
                    return data
        except (OSError, ValueError) as exc:
            print(f'aviso: {path.name} ilegível ou corrompido ({exc}); usando estado vazio', file=sys.stderr)
        return default

    @staticmethod
    def remove(path: Path) -> None:
        try:
            path.unlink()
        except OSError:
            pass

    @staticmethod
    def read_lines(path: Path) -> list:
        try:
            with path.open('r', encoding='utf-8', errors='replace') as handle:
                return handle.readlines()
        except OSError:
            return []

    def write_lines(self, path: Path, lines) -> bool:
        return self.write_text(path, ''.join(lines))

    # --------------------------------------------------------------- histórico
    def record_history(self, text: str, *, failed: bool) -> None:
        colors = self.config['colors']
        stamp = self.now().strftime(self.config['timestamps']['history'])
        lines = self.read_lines(self.history_file)
        lines.insert(0, f"{stamp} {colors['fail'] if failed else colors['ok']}{text}{colors['reset']}\n")
        if not self.write_lines(self.history_file, lines):
            return
        history = self.config['history']
        if not to_bool(history.get('rotate_daily'), True):
            return
        rotate = self.state_files['rotate']
        today = self.now().strftime('%Y%m%d')
        try:
            if rotate.is_file() and rotate.read_text(encoding='utf-8').strip() == today:
                return
        except OSError:
            pass
        max_lines, trim = to_int(history.get('max_lines'), 250), to_int(history.get('trim_lines'), 50)
        if len(lines) > max_lines and trim > 0:
            self.write_lines(self.history_file, lines[:-trim])
        self.write_text(rotate, today + '\n')

    # ---------------------------------------------------------------- métricas
    @staticmethod
    def read_cpu_times():
        if IS_WINDOWS:  # adaptador: GetSystemTimes (idle, kernel+user) em ticks de 100ns
            import ctypes
            class _FT(ctypes.Structure):
                _fields_ = [('lo', ctypes.c_ulong), ('hi', ctypes.c_ulong)]
            idle, kern, user = _FT(), _FT(), _FT()
            ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user))
            value = lambda f: (f.hi << 32) | f.lo
            return value(kern) + value(user), value(idle)
        if IS_MACOS:  # adaptador: sem /proc; tempos acumulados via ps (%cpu somado vira o delta)
            rc, out, _ = Monitor.run_raw(['ps', '-A', '-o', '%cpu='], timeout=15)
            total = sum(float(x) for x in out.split()) if rc == 0 else 0.0
            cpus = os.cpu_count() or 1
            return int(total * 1000), int(max(0.0, cpus * 100.0 - total) * 1000)
        with open('/proc/stat', encoding='utf-8') as handle:
            values = [int(x) for x in handle.readline().split()[1:]]
        idle = (values[3] if len(values) > 3 else 0) + (values[4] if len(values) > 4 else 0)
        return sum(values), idle

    def gather_metrics(self) -> dict:
        try:
            return self._collect_metrics()
        except Exception as exc:  # ex.: /proc ausente — o status sai com zeros, mas o run continua
            print(f'aviso: métricas indisponíveis: {exc}', file=sys.stderr)
            return {'cpu': 0.0, 'ram': 0.0, 'disk': 0.0, 'avail_gb': 0.0}

    def _collect_metrics(self) -> dict:
        sample = max(0.0, to_float(self.config['metrics'].get('sample_seconds'), 0.2))
        total1, idle1 = self.read_cpu_times()
        time.sleep(sample)
        total2, idle2 = self.read_cpu_times()
        delta = total2 - total1
        cpu = max(0.0, min(100.0 * (delta - (idle2 - idle1)) / delta, 100.0)) if delta > 0 else 0.0
        if not IS_LINUX:  # adaptador: RAM via probe_ram (ctypes/vm_stat)
            ram_info = probe_ram()
            try:
                total, used, free = shutil.disk_usage(self.config['metrics']['disk_path'])
            except OSError:
                total, used, free = 0, 0, 0
            return {'cpu': cpu, 'ram': ram_info['used_pct'] or 0.0,
                    'disk': 100.0 * used / total if total else 0.0, 'avail_gb': free / (1024 ** 3)}
        mem_total = mem_available = None
        try:
            with open('/proc/meminfo', encoding='utf-8') as handle:
                for line in handle:
                    if line.startswith('MemTotal:'):
                        mem_total = float(line.split()[1])
                    elif line.startswith('MemAvailable:'):
                        mem_available = float(line.split()[1])
                    if mem_total is not None and mem_available is not None:
                        break
        except OSError:
            pass
        ram = max(0.0, min(100.0 * (mem_total - (mem_available or 0.0)) / mem_total, 100.0)) if mem_total else 0.0
        try:
            total, used, free = shutil.disk_usage(self.config['metrics']['disk_path'])
        except OSError:
            total, used, free = 0, 0, 0
        return {'cpu': cpu, 'ram': ram, 'disk': 100.0 * used / total if total else 0.0,
                'avail_gb': free / (1024 ** 3)}


    # =================================================================== CHECKS
    # Cada método recebe a seção de settings.json e retorna lista de falhas.
    @register('SystemD')
    def check_systemd(self, section) -> list:
        if not IS_LINUX and not _SELFTEST_MODE:  # adaptador: mesma intenção, serviço do SO
            return _check_services(self, {'items': [
                {'name': u.get('name'), 'enabled': u.get('enabled', True),
                 'expected': {'active': 'running', 'inactive': 'stopped'}.get(
                     str(u.get('expected', 'active')).strip().lower(), u.get('expected', 'running'))}
                for u in section.get('units') or [] if isinstance(u, dict)]})
        failures = []
        for unit in section.get('units') or []:
            if not isinstance(unit, dict) or not unit.get('name') or not to_bool(unit.get('enabled'), True):
                continue
            name = str(unit['name'])
            expected = str(unit.get('expected', 'active')).strip().lower()
            try:
                rc, out, err = self.cmd('systemctl', ['is-active', name])
                status = (out or err or 'unknown').strip() or 'unknown'
                if expected and expected != '*' and status != expected:
                    failures.append(f'Service {name} expected {expected} but is {status}')
            except Exception as exc:
                failures.append(f'Service {name}: erro {type(exc).__name__}: {exc}')
        return failures

    def public_resolve(self, host: str) -> list:
        if not host:
            return []
        try:
            ipaddress.ip_address(host)
            return [host]
        except ValueError:
            pass
        http = self.config['http']
        dns = str(http.get('public_dns') or '').strip()
        if not dns:
            return []
        timeout = max(1, to_int(http.get('dns_timeout_seconds'), 5))
        rc, out, _ = self.cmd('dig', [f'@{dns}', '+short', host, f'+time={timeout}', '+tries=1'], timeout=timeout + 2)
        ips = []
        for line in out.splitlines():
            try:
                ips.append(str(ipaddress.ip_address(line.strip())))
            except ValueError:
                continue
        return ips

    def http_request(self, url: str, ok_codes: list, item: dict):
        """Requisição em `url` testando cada IP público e, por fim, o DNS local.
        Retorna (ok, http_code, nota, corpo, tentativas)."""
        opts = deep_merge(self.config['http'], {k: v for k, v in item.items()
                                                if k in ('timeout_seconds', 'headers', 'method', 'http_version',
                                                         'insecure', 'follow_redirects', 'resolve_public', 'compressed', 'user_agent', 'body_limit_bytes') and v is not None})
        item_headers = {str(k).lower(): v for k, v in (item.get('headers') or {}).items()}
        if not to_bool(item.get('default_headers'), True):
            opts['headers'] = item_headers
        else:  # header do item substitui o padrão de mesmo nome (sem diferenciar maiúsculas)
            opts['headers'] = {k: v for k, v in (opts.get('headers') or {}).items() if str(k).lower() not in item_headers}
            opts['headers'].update(item_headers)
        parsed = urlparse(url)
        host = parsed.hostname or ''
        port = parsed.port or (443 if parsed.scheme.lower() == 'https' else 80)
        timeout = max(1, to_int(opts.get('timeout_seconds'), 10))
        contains = str(item.get('contains') or '').strip()
        body_limit = max(1024, to_int(item.get('body_limit_bytes', opts.get('body_limit_bytes')), BODY_LIMIT))
        curl = self._base('curl')
        resolve_host = f'[{host}]' if ':' in host else host  # literal IPv6 precisa de colchetes

        def build(ip, out_path, headers_path):
            cmd = list(curl)
            if to_bool(opts.get('insecure'), False):
                cmd.append('-k')
            cmd.append('-sS')
            if to_bool(opts.get('compressed'), True):
                cmd.append('--compressed')
            if to_bool(opts.get('follow_redirects'), True):
                cmd.append('-L')
            version = str(opts.get('http_version') or '').strip()
            if version:
                cmd.append('--http' + version)
            cmd += ['-A', str(opts.get('user_agent') or '')]
            if headers_path:
                cmd += ['-H', f'@{headers_path}']  # headers em arquivo: nada sensível na linha de comando
            method = str(opts.get('method') or 'GET').upper()
            if method != 'GET':
                cmd += ['-X', method]
            if ip:
                cmd += ['--resolve', f'{resolve_host}:{port}:{ip}']
            if out_path:  # contains: não baixar mais que o limite lido
                cmd.append('--max-filesize')
                cmd.append(str(body_limit))
            return cmd + ['-m', str(timeout), '-o', str(out_path) if out_path else os.devnull, '-w', '%{http_code}', url]

        last_code, last_note, body = None, '', ''
        attempts_seen = []  # (fonte, código ou erro) de cada tentativa, para o diagnóstico
        with tempfile.TemporaryDirectory() as tmp:
            headers = opts.get('headers') or {}
            headers_path = Path(tmp) / 'headers'
            if headers:
                headers_path.write_text(''.join(f'{k}: {v}\n' for k, v in headers.items()), encoding='utf-8')
            ips = self.public_resolve(host) if to_bool(opts.get('resolve_public'), True) else []
            for ip in ips + [None]:
                out_path = Path(tmp) / 'body' if contains else None
                cmd = build(ip, out_path, headers_path if headers else None)
                rc, out, err = self.run_raw(cmd, timeout=timeout + 5)
                ranged = False
                if rc == 63 and contains and out_path:
                    # Content-Length acima do limite: curl nem baixou. Tenta só o prefixo via Range (206).
                    ranged, body = True, ''
                    rc, out, err = self.run_raw(cmd[:cmd.index('-o')] + ['-r', f'0-{body_limit - 1}'] + cmd[cmd.index('-o'):],
                                                 timeout=timeout + 5)
                if out_path and out_path.exists():
                    with out_path.open('rb') as handle:  # só o prefixo entra em memória
                        body = handle.read(body_limit).decode('utf-8', 'replace')
                code = to_int(out, None)
                source = f'IP {ip}' if ip else 'DNS local'
                # curl em erro só é aceito para 101 (Switching Protocols, onde ele espera e estoura o timeout)
                if rc == 63 and contains and code_allowed(code, ok_codes + [206]) and re.search(contains, body, re.IGNORECASE | re.DOTALL):
                    return True, code, f'corpo maior que {body_limit // 1024}KB; texto encontrado no trecho lido', body, attempts_seen + [f'{source}: {code} (corpo grande)']
                if rc == 63:  # corpo maior que o limite e o texto não apareceu no trecho lido
                    last_note = (f'corpo maior que {body_limit // 1024}KB e o servidor não aceita Range; '
                                  'aumente http.body_limit_bytes)' if code in (None, 200, 206) else f'status {code} no retry com Range')
                    attempts_seen.append(f'{source}: corpo grande')
                    continue
                if rc != 0 and not (code == 101 and code_allowed(code, ok_codes)):
                    last_note = ' '.join((err or out or f'curl exit {rc}').split())[:120]
                    attempts_seen.append(f'{source}: {last_note[:60]}')
                    continue
                if code is None:
                    last_note = f"non-numeric code '{out}'"
                    attempts_seen.append(f'{source}: {last_note}')
                    continue
                last_code = code
                attempts_seen.append(f'{source}: {code}' + (' (prefixo via Range)' if ranged else ''))
                if not code_allowed(code, ok_codes + ([206] if ranged else [])):
                    last_note = f'status {code}'
                elif contains and not re.search(contains, body, re.IGNORECASE | re.DOTALL):
                    last_note = 'corpo sem o texto esperado' + (' no prefixo lido' if ranged else '')
                else:
                    return True, code, '', body, attempts_seen
        return False, (last_code or None), last_note or 'curl error', body, attempts_seen

    def skipped_by_unit(self, item) -> bool:
        """skip_unless_active: só pula quando o systemctl responde com um estado conhecido
        e ele não é 'active'. Falha do próprio systemctl vira erro, não silêncio."""
        unit = str(item.get('skip_unless_active') or item.get('requires_systemd_unit') or '').strip()
        if not unit:
            return False
        rc, out, err = self.cmd('systemctl', ['is-active', unit])
        status = (out or err or '').strip()
        if status in ('active', 'inactive', 'failed', 'activating', 'deactivating', 'reloading', 'unknown'):
            rc_show, load, _ = self.cmd('systemctl', ['show', '-p', 'LoadState', '--value', unit])
            if not load.strip() and rc_show != 0:
                raise RuntimeError(f'skip_unless_active: systemctl show {unit} falhou (rc={rc_show})')
            if load.strip() in ('not-found', 'masked', 'error'):
                self.warnings.append(f'skip_unless_active: unidade {unit} está {load.strip()}; check pulado')
                return True
            return status != 'active'
        raise RuntimeError(f'systemctl is-active {unit} falhou (rc={rc}): {status or "sem saída"}')

    @register('HTTP')
    def check_http(self, section) -> list:
        failures = []
        for idx, item in enumerate(section.get('items') or []):
            if not isinstance(item, dict):
                failures.append(f'HTTP item {idx} inválido (não é objeto)')
                continue
            if not to_bool(item.get('enabled'), True):
                continue
            name = str(item.get('name') or f'http-{idx}')
            url = str(item.get('url') or '').strip()
            opts_ok = self.config['http'].get('ok_codes', ['2xx', '3xx'])
            if not url:
                failures.append(f'HTTP check {name}: url ausente')
                continue
            try:
                if self.skipped_by_unit(item):
                    continue
                ok, code, note, _, seen = self.http_request(url, parse_codes(item.get('ok_codes', opts_ok)), item)
            except Exception as exc:
                failures.append(f'HTTP check {name}: erro {type(exc).__name__}: {exc}')
                continue
            if not ok:
                if note.startswith('corpo'):
                    failures.append(f'HTTP check {name} returned status {code} ({note})' if code else f'HTTP check {name} failed: {note}')
                elif code is None:
                    failures.append(f"HTTP check {name} failed: {note or 'curl error'} [" + '; '.join(s for s in seen if not (note and note in s)) + ']')
                elif note and note != f'status {code}':
                    failures.append(f'HTTP check {name} returned status {code} [' + '; '.join(seen) + ']')
                else:
                    failures.append(f'HTTP check {name} returned status {code}')
        return failures

    def gather_listening_sockets(self) -> list:
        if IS_WINDOWS:  # adaptador: netstat -ano (sem janela; processo = pid)
            rc, out, err = self.cmd('netstat', ['-ano'])
            if rc != 0:
                raise RuntimeError(f'netstat command failed: {err or out or rc}')
            return _parse_netstat_win(out)
        if IS_MACOS:  # adaptador: lsof (processo conhecido, sem sudo p/ os próprios)
            rc, out, err = Monitor.run_raw(['lsof', '-nP', '-iTCP', '-sTCP:LISTEN'], timeout=30)
            entries = []
            for line in out.splitlines()[1:]:
                parts = line.split()
                if len(parts) < 9:
                    continue
                host, port = split_local_address(parts[8])
                entries.append({'proto': 'tcp', 'local_addr': parts[8], 'host': host, 'port': port,
                                'scope': scope_label(host), 'processes': [parts[0]]})
            return entries
        rc, out, err = self.cmd('ss', ['-tulpnH'], privileged=True)
        if rc != 0:
            raise RuntimeError(f'ss command failed: {err or out or rc}')
        entries = []
        for line in out.splitlines():
            parts = line.split(None, 6)
            if len(parts) < 6 or not line.strip():
                continue
            proc_field = parts[6] if len(parts) >= 7 else ''
            host, port = split_local_address(parts[4])
            entries.append({'proto': parts[0].lower(), 'local_addr': parts[4], 'host': host, 'port': port,
                            'scope': scope_label(host),
                            'processes': re.findall(r'\("([^"]+)"', proc_field) or ['unknown']})
        if IS_LINUX and entries and any('unknown' in e['processes'] for e in entries):
            raise RuntimeError('ss sem permissão para ver processos (rode como root ou configure sudo_command sem senha)')
        return entries

    @register('Ports')
    def check_ports(self, section) -> list:
        failures = []
        compiled = []
        for idx, rule in enumerate(section.get('rules') or []):
            if isinstance(rule, dict):
                if not to_bool(rule.get('enabled'), True):
                    continue
                values = [rule.get('proto', '*'), rule.get('port', '*'), rule.get('scope', '*'), rule.get('process', '*')]
                mandatory = parse_rule_flag(rule.get('mandatory', True))
                forbidden = parse_rule_flag(rule.get('forbidden', False))
            elif isinstance(rule, (list, tuple)) and len(rule) >= 4:
                values = list(rule[:4])
                mandatory = parse_rule_flag(rule[4]) if len(rule) >= 5 else True
                forbidden = False
            else:
                failures.append(f'Invalid port rule at index {idx}')
                continue
            proto, port, scope, process = (str(v) for v in values)
            compiled.append({'proto': compile_pattern(proto), 'port': compile_pattern(port), 'scope': compile_pattern(scope),
                             'process': compile_pattern(process), 'raw': (proto, port, scope, process),
                             'mandatory': mandatory, 'forbidden': forbidden, 'hits': 0})
        try:
            sockets = self.gather_listening_sockets()
        except Exception as exc:
            failures.append(f'Failed to list sockets: {exc}')
            return failures
        for entry in sockets:
            for rule in compiled:
                if (rule['proto'].search(entry['proto']) and rule['port'].search(entry['port'])
                        and (rule['scope'].search(entry['scope']) or rule['scope'].search(entry['host'])
                             or rule['scope'].search(entry['local_addr']))
                        and any(rule['process'].search(proc) for proc in entry['processes'])):
                    rule['hits'] += 1
                    break
            else:
                if to_bool(section.get('strict_listeners'), True):
                    failures.append(f"Unexpected listener: {entry['proto']} {entry['local_addr']} ({','.join(entry['processes'])})")
        for rule in compiled:
            if rule.get('forbidden') and rule['hits'] > 0:
                proto, port, scope, process = rule['raw']
                failures.append(f'Forbidden listener present for rule proto={proto} port={port} scope={scope} process={process}')
            if rule['mandatory'] and rule['hits'] == 0:
                proto, port, scope, process = rule['raw']
                failures.append(f'Missing expected listener for rule proto={proto} port={port} scope={scope} process={process}')
        return failures

    @register('CPU')
    def check_cpu(self, section) -> list:
        failures = []
        state_path = self.state_files['cpu']
        for idx, rule in enumerate(section.get('rules') or []):
            if not isinstance(rule, dict):
                failures.append(f'CheckCPU entrada {idx} inválida')
                continue
            if not to_bool(rule.get('enabled'), True):
                continue
            try:
                failures.extend(self._cpu_rule(rule, idx, state_path))
            except Exception as exc:
                failures.append(f'CheckCPU entrada {idx}: erro {type(exc).__name__}: {exc}')
        return failures

    def _cpu_rule(self, rule, idx, state_path) -> list:
        try:
            max_cpu = float(rule.get('max_percent', rule.get('maxCPU', 20)))
            repeat = max(1, int(rule.get('repeat', 3)))
            interval = max(1, int(rule.get('every_seconds', rule.get('every', 10))))
        except (TypeError, ValueError):
            return [f'CheckCPU entrada {idx} possui valores inválidos']
        if max_cpu <= 0:
            return []
        state = self.read_json(state_path, {})
        try:
            total_prev, idle_prev = int(state['total']), int(state['idle'])
        except (KeyError, TypeError, ValueError):
            total_prev, idle_prev = self.read_cpu_times()
            time.sleep(interval)
        consecutive, last_usage = 0, 0.0
        total_cur = idle_cur = 0
        for _ in range(repeat):
            total_cur, idle_cur = self.read_cpu_times()
            delta = total_cur - total_prev
            last_usage = 100.0 * (delta - (idle_cur - idle_prev)) / delta if delta > 0 else 0.0
            total_prev, idle_prev = total_cur, idle_cur
            if last_usage > max_cpu:
                consecutive += 1
                if consecutive < repeat:
                    time.sleep(interval)
            else:
                break
        self.write_json(state_path, {'total': total_cur, 'idle': idle_cur, 'updated': self.now().isoformat()})
        if consecutive >= repeat:
            return [f'CPU usage {last_usage:.1f}% exceeded limit {max_cpu}% ({repeat} samples every {interval}s)']
        return []

    @register('Disk')
    def check_disk(self, section) -> list:
        failures = []
        min_gb = to_float(section.get('min_free_gb', section.get('Absolute')), 0.0)
        min_pct = to_float(section.get('min_free_percent', section.get('Relative')), 0.0)
        for entry in section.get('paths') or ['/']:
            path, limit_gb, limit_pct = (entry, min_gb, min_pct) if isinstance(entry, str) else (
                str(entry.get('path')), to_float(entry.get('min_free_gb', min_gb), min_gb), to_float(entry.get('min_free_percent', min_pct), min_pct))
            try:
                total, _, free = shutil.disk_usage(path)
            except OSError as exc:
                failures.append(f'Disk path {path}: {exc.strerror or exc}')
                continue
            free_gb, free_pct = free / (1024 ** 3), (100.0 * free / total if total else 0.0)
            if limit_gb > 0 and free_gb < limit_gb:
                failures.append(f'Disk free space {free_gb:.2f}GB below absolute limit {limit_gb}GB ({path})')
            if limit_pct > 0 and free_pct < limit_pct:
                failures.append(f'Disk free space {free_pct:.1f}% below relative limit {limit_pct}% ({path})')
        return failures

    @register('UFW')
    def check_ufw(self, section) -> list:
        if not IS_LINUX and not _SELFTEST_MODE:
            return []  # adaptador: ufw é Linux; Windows/macOS usam Ports/Services
        failures = []
        rc, out, err = self.cmd('ufw', ['status'], privileged=True)
        if rc != 0:
            return [f'ufw status failed: {err or out}']
        lines = [line.strip() for line in out.splitlines() if line.strip() and not line.startswith(('Status', '--'))]
        for rule in section.get('expected_rules') or []:
            pattern = r'(?<!\S)' + r'\s+'.join(re.escape(token) for token in str(rule).split()) + r'(?!\S)'
            if not any(re.search(pattern, line) for line in lines):
                failures.append(f'Missing expected UFW rule: {rule}')
        return failures


    @register('Custom')
    def check_custom(self, section) -> list:
        failures = []
        default_timeout = max(1, to_int(self.config.get('command_timeout_seconds'), 60))
        for idx, item in enumerate(section.get('items') or []):
            if not isinstance(item, dict):
                failures.append(f'checks[{idx}] inválido (não é objeto)')
                continue
            if not to_bool(item.get('enabled'), True):
                continue
            label = str(item.get('name') or item.get('label') or f'check-{idx}')
            try:
                failures.extend(self._custom_item(item, label, default_timeout))
            except Exception as exc:
                failures.append(f'{label}: erro {type(exc).__name__}: {exc}')
        return failures

    def _custom_item(self, item, label, default_timeout) -> list:
        target = item.get('target', item.get('url'))
        target_text = ' '.join(str(x) for x in target) if isinstance(target, list) else str(target or '').strip()
        ctype = str(item.get('type') or '').strip().lower()
        if not target_text:
            return [f'{label}: alvo/target ausente']
        timeout = max(1, to_int(item.get('timeout_seconds'), default_timeout))
        is_http = ctype in ('http', 'https', 'url') or (not ctype and target_text.lower().startswith(('http://', 'https://')))
        if is_http:
            if self.skipped_by_unit(item):
                return []
            ok, code, note = self.http_request(target_text, parse_codes(item.get('ok_codes', self.config['http'].get('ok_codes', ['2xx', '3xx']))), item)[:3]
            if ok:
                return []
            reason = note if note.startswith('corpo') or code is None else f'status {code}'
            return [f'{label}: HTTP check falhou ({reason or "erro desconhecido"})']
        if ctype == 'ping':
            count, wait = max(1, to_int(item.get('count'), 1)), max(1, to_int(item.get('timeout_seconds'), 1))
            ok, detail = ping_once(target_text, wait)  # adaptador: flags de ping por SO
            for _ in range(count - 1):
                if ok:
                    break
                ok, detail = ping_once(target_text, wait)
            return [] if ok else [f'{label}: ping falhou ({detail})']
        if ctype in ('', 'path'):
            return [] if Path(target_text).exists() else [f'{label}: caminho não encontrado {target_text}']
        if ctype == 'command':
            cmd = [str(x) for x in target] if isinstance(target, list) else shlex.split(target_text)
            rc, out, err = self.run_raw(cmd, timeout=timeout)
            text = f'{out}\n{err}'.strip()
            expected_rc = to_int(item.get('exit_code'), 0)
            found = []
            if rc != expected_rc:
                detail = ' '.join((err or out).split())
                found.append(f'{label}: comando retornou {rc} (esperado {expected_rc})' + (f': {mask_secrets(detail)[:80]}' if detail else ''))
            if item.get('output_matches') and not re.search(str(item['output_matches']), text, re.IGNORECASE | re.MULTILINE):
                found.append(f'{label}: saída não corresponde a output_matches')
            if item.get('output_not_matches') and re.search(str(item['output_not_matches']), text, re.IGNORECASE | re.MULTILINE):
                found.append(f'{label}: saída corresponde a output_not_matches')
            if item.get('max_output') is not None:
                match = re.search(r'-?\d+(?:\.\d+)?', out)
                if not match:
                    found.append(f'{label}: nenhum número na saída para comparar com max_output')
                elif float(match.group()) > to_float(item['max_output'], 0.0):
                    found.append(f'{label}: valor {match.group()} acima de max_output {item["max_output"]}')
            return found
        return [f'{label}: type desconhecido "{ctype}"']

    @staticmethod
    def _process_limits(section) -> list:
        """Normaliza checks.DuplicateProcesses.processes em [(nome, máximo)]."""
        procs = section.get('processes')
        if isinstance(procs, dict):
            return [(str(name), max(1, to_int(limit, 1))) for name, limit in procs.items()]
        if isinstance(procs, list):
            return [(str(p['name']), max(1, to_int(p.get('max', 1), 1))) for p in procs if isinstance(p, dict) and p.get('name')]
        return []

    @register('DuplicateProcesses')
    def check_duplicate_processes(self, section) -> list:
        failures = []
        excludes = [re.compile(str(p), re.IGNORECASE) for p in section.get('exclude_patterns', [])]
        excludes.append(re.compile(re.escape(SCRIPT_PATH.name), re.IGNORECASE))
        if not IS_LINUX and not _SELFTEST_MODE:  # adaptador: tasklist (Windows) / ps (macOS), contagem por nome
            if IS_WINDOWS:
                rc, out, _ = self.cmd('tasklist', ['/fo', 'csv', '/nh'])
                names = [line.split('","')[0].strip('"') for line in out.splitlines() if line.strip()] if rc == 0 else []
            else:
                rc, out, _ = Monitor.run_raw(['ps', '-A', '-o', 'comm='], timeout=20)
                names = [Path(line.strip()).name for line in out.splitlines() if line.strip()] if rc == 0 else []
            counts = {}
            for n in names:
                counts[n.lower()] = counts.get(n.lower(), 0) + 1
            return [f'DUPLICATE PROCESS: {name} has {counts.get(name.lower(), 0)} instances (max: {limit})'
                    for name, limit in self._process_limits(section)
                    if counts.get(name.lower(), 0) > limit
                    and not any(p.search(name) for p in excludes)]
        for proc_name, max_instances in self._process_limits(section):
            rc, out, _ = self.cmd('pgrep', ['-f', proc_name])
            count = 0
            for pid in (out.splitlines() if rc == 0 and out.strip() else []):
                if pid.strip() == str(os.getpid()):
                    continue
                _, cmdline, _ = self.cmd('ps', ['-p', pid.strip(), '-o', 'cmd='])
                cmdline = cmdline.strip()
                if cmdline and proc_name in cmdline and not any(pattern.search(cmdline) for pattern in excludes):
                    count += 1
            if count > max_instances:
                failures.append(f'DUPLICATE PROCESS: {proc_name} has {count} instances (max: {max_instances})')
        return failures

    def restart_events(self, section):
        if not IS_LINUX and not _SELFTEST_MODE:
            return [], ''  # adaptador: journal é Linux; Windows usa Events
        """Reinícios registrados pelo PID 1 no journal, dentro da janela mais longa da configuração
        (uma leitura só). Devolve ([(carimbo_em_microssegundos, nome, contador)], erro). Só leitura."""
        lookback = parse_windows(section)[-1]['minutes']
        grep = str(section.get('journal_pattern') or 'Scheduled restart job')
        rc, out, err = self.cmd('journalctl', ['--since', f'{lookback} minutes ago', '--grep', grep,
                                               '--output', 'json', '--no-pager'], privileged=True)
        # só mensagens do PID 1 (systemd) contam: qualquer usuário local pode forjar linhas no journal
        # (logger -t x "svc.service: Scheduled restart job ...") e disparar stop/disable como root
        entries = []
        for line in out.splitlines():
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if str(entry.get('_PID')) == '1' and isinstance(entry.get('MESSAGE'), str):
                try:
                    stamp = int(entry.get('__REALTIME_TIMESTAMP'))
                except (TypeError, ValueError):
                    stamp = int(time.time() * 1_000_000)
                entries.append((stamp, entry['MESSAGE']))
        out = '\n'.join(message for _, message in entries)
        # journalctl --grep sai com 1 quando nada casa (stderr vazio): não é erro
        # sem permissão, o journalctl manda apenas a dica "Hints:" no stderr
        err_l = err.lower()
        had_hints = any(h in err_l for h in ('hint:', 'dica:', 'insufficient permission', 'no journal files', 'not seeing messages', 'permiss'))
        err = '\n'.join(line for line in err.splitlines() if not line.lstrip().lower().startswith(('hint', 'dica', 'see ', 'veja'))).strip()
        journal_present = any(os.path.isdir(d) and any(os.scandir(d)) for d in ('/var/log/journal', '/run/journal', '/run/log/journal') if os.path.exists(d))\
            or os.path.exists('/var/log/syslog') or os.path.exists('/var/log/messages')
        if had_hints or (not out.strip() and not err and not journal_present):
            return [], 'sem permissão para ler o journal (rode como root ou configure sudo_command sem senha)'
        if rc != 0 and not (rc == 1 and not err):
            detalhe = (err or out).strip()[:60]
            return [], f'journalctl falhou (rc={rc}): {detalhe}' if detalhe else f'journalctl falhou (rc={rc})'
        pattern = str(section.get('parse_pattern') or r'([\w\-\.@]+)\.service:.*restart counter.*?at\s+(\d+)\.')
        # ancorado no começo da linha do journal (identificador[pid]: opcional): linhas de auditoria
        # do sudo (COMMAND=... --grep ...) não contam como restart
        pattern = r'(?:^|^[^\s\[]+\[\d+\]:\s*)' + (pattern[1:] if pattern.startswith('^') else pattern)
        events = []
        for stamp, message in entries:
            match = re.search(pattern, message)
            if match:
                try:
                    counter = int(match.group(2))
                except (ValueError, TypeError):
                    counter = 0
                events.append((stamp, match.group(1), counter))
        return events, ''

    @register('RestartLoops')
    def check_restart_loops(self, section) -> list:
        windows = parse_windows(section)
        max_restarts = max(1, to_int(section.get('max_restarts'), 15))
        auto_disable = to_bool(section.get('auto_disable'), False)
        watch_all, flags = monitored_units(section)
        events, error = self.restart_events(section)
        if error:
            return [f'RESTART LOOP CHECK: {error}']
        failures = []
        for name, info in bucket_restarts(events, windows).items():
            if not unit_watched(name, watch_all, flags):
                continue
            # a janela mais curta cujo limiar foi atingido abre o alerta; as outras vão no texto
            hit = next((i for i, w in enumerate(windows) if info['counts'][i] >= w['threshold']), None)
            if hit is None:
                continue
            window, count = windows[hit], info['counts'][hit]
            others = ', '.join(f"{w['label']}={info['counts'][i]}" for i, w in enumerate(windows) if i != hit)
            message = (f'RESTART LOOP: {name} has {count} restarts in {window["label"]} '
                       f'({count / window["minutes"]:.1f}/min) | Total: {info["counter"]}')
            if others:
                message += f' | other windows: {others}'
            # auto_disable só na janela mais curta (laço rápido): o laço lento é reportado, nunca desabilitado
            if hit == 0 and auto_disable and count >= max_restarts:
                unit = f'{name}.service' if re.fullmatch(r'[A-Za-z0-9@:_.\-]+', name) else None
                if unit is None:
                    rc_stop = rc_disable = 1
                    message += ' | NOME INVÁLIDO NO JOURNAL, não desabilitado'
                else:
                    rc_stop, _, _ = self.cmd('systemctl', ['stop', '--', unit], privileged=True)
                    rc_disable, _, _ = self.cmd('systemctl', ['disable', '--', unit], privileged=True)
                message += ' | DISABLED' if rc_stop == 0 and rc_disable == 0 else ' | FAILED TO DISABLE'
            elif hit == 0 and auto_disable:
                message += f' | Will DISABLE at {max_restarts}'
            failures.append(message)
        return failures

    @register('FailedUnits')
    def check_failed_units(self, section) -> list:
        if not IS_LINUX and not _SELFTEST_MODE:
            return []  # adaptador: unidades failed são systemd
        ignore = {str(u).strip().lower() for u in (section.get('ignore') or []) if str(u).strip()}
        ignore.discard('')
        # a unidade DO monitor não é alerta: depois de um ciclo com falha (rc=1) ela fica "failed" até o próximo start
        propria = str(self.config['systemd'].get('unit_name') or '').strip().lower()
        if propria:   # o systemctl lista a unidade com o sufixo; a unidade da volta automática do pause também é nossa
            ignore.update({propria, f'{propria}.service', f'{propria}.timer', f'{propria}-resume.service', f'{propria}-resume.timer'})
        rc, out, err = self.cmd('systemctl', ['--failed', '--no-legend', '--plain', '--no-pager'])
        if rc != 0:
            return [f'FAILED UNIT CHECK: systemctl --failed falhou (rc={rc}): {(err or out)[:60]}']
        failures = []
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 3 and parts[0].lower() not in ignore:
                failures.append(f'FAILED UNIT: {parts[0]} (load={parts[1]} active={parts[2]})')
        return failures

    @staticmethod
    def _import_pymysql():
        try:
            import pymysql
        except ImportError as exc:
            raise MissingDependency('pymysql não instalado (Ubuntu/Debian: sudo apt install python3-pymysql; o timer usa o Python do root)') from exc
        return pymysql

    @staticmethod
    def _threshold_messages(target_name, query_name, value, query) -> list:
        template = str(query.get('message') or '{name}: {label} = {value} (min={min} max={max})')
        try:
            number = float(value)
        except (TypeError, ValueError):
            return [f'{target_name}: {query_name}: valor não numérico {value!r}']
        context = {'name': target_name, 'label': query_name, 'value': value, 'min': query.get('min'), 'max': query.get('max')}
        messages = []
        if query.get('max') is not None and number > to_float(query['max'], float('inf')):
            messages.append(template.format(**context))
        if query.get('min') is not None and number < to_float(query['min'], float('-inf')):
            messages.append(template.format(**context))
        return messages

    def _db_try_restart(self, name, host, port, database, restart, state, state_path) -> list:
        if not to_bool(restart.get('enabled'), False):
            return []
        max_retries = max(1, to_int(restart.get('max_retries'), 2))
        delay = max(0, to_int(restart.get('retry_delay_seconds'), 60))
        key = f'{host}:{port}/{database}'
        entry = state.get(key) or {}
        count = to_int(entry.get('count'), 0)
        if count >= max_retries:
            return [f'{name} ({host}): MAX RETRIES EXCEDIDO, reset manual necessário em {state_path.name}']
        if int(time.time()) - to_int(entry.get('last_restart'), 0) <= delay:
            self.warnings.append(f'{name} ({host}): restart em cooldown ({delay}s)')
            return []
        # registra o cooldown ANTES do ssh; sem conseguir gravar, não reinicia (perderia o limite)
        state[key] = {'last_restart': int(time.time()), 'count': count, 'last_result': ''}
        if not self.write_json(state_path, state):
            return [f'{name} ({host}): estado de restart não gravável ({state_path.name}); restart NÃO executado']
        rc, out, err = self.ssh_run(restart.get('ssh'), restart.get('command'),
                                    timeout=to_int(restart.get('timeout_seconds'), self.config['command_timeout_seconds']))
        # ssh ausente (127) ou não executável (126) não consome tentativa; timeout (124) pode ter reiniciado
        if rc in (0, 124):  # comando executou (124 = timeout, pode ter reiniciado)
            state[key]['count'] = count + 1
        state[key]['last_result'] = mask_secrets(' '.join((out or err or '').split()))[:500]
        self.write_json(state_path, state)
        if rc == 0:
            return [f'{name} ({host}): RESTART SOLICITADO']
        return [f'{name} ({host}): FALHA RESTART: {(err or out or "erro")[:60]}']

    @register('Databases')
    def check_databases(self, section) -> list:
        failures = []
        state_path = self.state_files['db_restart']
        connect_timeout = max(1, to_int(section.get('connect_timeout_seconds'), 5))
        for idx, target in enumerate(section.get('targets') or []):
            if not isinstance(target, dict):
                failures.append(f'Databases target {idx} inválido (não é objeto)')
                continue
            if not to_bool(target.get('enabled'), True):
                continue
            try:
                failures.extend(self._database_target(target, idx, state_path, connect_timeout, section))
            except MissingDependency as exc:
                failures.append(f'{target.get("name", f"db-{idx}")}: {exc}')
            except Exception as exc:
                failures.append(f'{target.get("name", f"db-{idx}")}: erro {type(exc).__name__}: {exc}')
        return failures

    def _database_target(self, target, idx, state_path, connect_timeout, section) -> list:
        name = str(target.get('name') or f'db-{idx}')
        host, port, database = str(target.get('host') or '').strip(), to_int(target.get('port'), 3306), str(target.get('database') or '')
        if not host:
            return [f'{name}: host ausente']
        restart = target.get('auto_restart') if isinstance(target.get('auto_restart'), dict) else {}
        # reinicia só nos códigos configurados (padrão: servidor fora/indisponível; nunca credencial ou SQL); [] = nunca
        codes = {to_int(c, None) for c in (section.get('restart_on_error_codes') or [])}
        state = self.read_json(state_path, {})
        if to_bool(target.get('tcp_check'), True):
            try:
                with socket.create_connection((host, port), timeout=max(1, to_int(target.get('tcp_timeout_seconds'), 3))):
                    pass
            except OSError as exc:
                return ([f'{name} ({host}): TCP {str(exc)[:40].upper()}']
                        + ([] if not codes else self._db_try_restart(name, host, port, database, restart, state, state_path)))
        pymysql = self._import_pymysql()
        try:
            conn = pymysql.connect(host=host, port=port, user=str(target.get('user') or ''),
                                   password=str(target.get('password') or ''), database=database,
                                   connect_timeout=connect_timeout,
                                   read_timeout=(to_int(section.get('read_timeout_seconds'), 0) or None))  # 0 = sem limite
        except Exception as exc:
            # reinicia só em erro operacional de conexão/servidor (nunca por credencial, banco inexistente, SQL)
            code = to_int(exc.args[0], None) if exc.args else None
            # reinicia só nos códigos configurados (padrão: servidor fora/indisponível; nunca credencial ou SQL)
            auth_failure = not codes or type(exc).__name__ != 'OperationalError' or code not in codes
            return ([f'{name} ({host}): {str(exc)[:60].upper()}']
                    + ([] if auth_failure else self._db_try_restart(name, host, port, database, restart, state, state_path)))
        failures = []
        try:
            with conn.cursor() as cur:
                for query in target.get('queries') or []:
                    sql = str((query or {}).get('sql') or '').strip() if isinstance(query, dict) else ''
                    if not sql:
                        continue
                    try:
                        cur.execute(sql)
                        row = cur.fetchone()
                        if query.get('max') is not None or query.get('min') is not None:
                            failures.extend(self._threshold_messages(name, str(query.get('name') or 'query'), row[0] if row else None, query))
                    except Exception as exc:
                        failures.append(f'{name} ({host}): QUERY {str(exc)[:50].upper()}')
        finally:
            conn.close()
        if to_int((state.get(f'{host}:{port}/{database}') or {}).get('count'), 0) > 0:
            state[f'{host}:{port}/{database}'] = {'last_restart': 0, 'count': 0}
            self.write_json(state_path, state)
        return failures



    # =========================================================== NOTIFICAÇÕES
    def send_telegram(self, message: str):
        """Envia texto via Bot API. Retorna (ok, erro)."""
        tg = self.config['telegram']
        token, chat_id = str(tg.get('token') or ''), str(tg.get('chat_id') or '')
        if not to_bool(tg.get('enabled'), True):
            return False, 'telegram desativado'
        if not token or not chat_id:
            return False, 'missing token or chat_id'
        url = f"{str(tg['api_url']).rstrip('/')}/bot{token}/sendMessage"
        payload = json.dumps({'chat_id': chat_id, 'text': self.host_text(tg.get('message_prefix')) + message}).encode('utf-8')
        try:
            request = Request(url, data=payload, headers={'Content-Type': 'application/json'}, method='POST')
            with urlopen(request, timeout=max(1, to_int(tg.get('timeout_seconds'), 10))) as response:
                body = response.read().decode('utf-8', 'replace')
        except HTTPError as exc:  # 4xx/5xx: o motivo útil vem no corpo ({"ok": false, "description": ...})
            raw = b''
            with contextlib.suppress(Exception):
                raw = exc.read()
            detail = telegram_error_detail(raw.decode('utf-8', 'replace'))
            return False, re.sub(r'bot[^/\s]+', 'bot***', f'{exc}{": " + detail if detail else ""}')  # nunca registrar o token
        except Exception as exc:
            return False, re.sub(r'bot[^/\s]+', 'bot***', str(exc))  # nunca registrar o token
        try:
            parsed = json.loads(body)
        except ValueError:
            return False, re.sub(r'bot[^/\s]+', 'bot***', f'invalid telegram response: {body[:120]}')   # nunca registrar o token
        if parsed.get('ok'):
            return True, ''
        return False, re.sub(r'bot[^/\s]+', 'bot***', json.dumps(parsed))   # nunca registrar o token

    def _fmt_counter(self, remaining: int, total: int) -> str:
        return f'{str(max(0, remaining)).zfill(max(1, len(str(total))))}/{total}'

    @staticmethod
    def telegram_history_note(sent: bool, error: str) -> str:
        """Sufixo do histórico quando o Telegram NÃO recebeu a mensagem. O journal já tem o detalhe; o
        histórico é o relatório que o operador lê — sem isto, horas sem entrega aparecem só como 'OK'."""
        if sent or str(error or '') in ('', 'telegram desativado'):
            return ''
        return f' | telegram=não entregue: {mask_secrets(telegram_error_detail(error))[:110]}'

    def telegram_credentials(self) -> tuple:
        tg = self.config['telegram']
        return str(tg.get('token') or ''), str(tg.get('chat_id') or '')

    def maybe_send_ok(self, status_plain: str, *, force_send: bool) -> tuple:
        """Status OK periódico (telegram.send_every). Retorna (status_log, enviado, contador).
        O estado só é persistido depois de um envio bem-sucedido; um aviso novo é
        enviado quando aparece (não a cada ciclo) e o contador só zera quando o
        envio veio do contador ou foi forçado."""
        tg = self.config['telegram']
        titles = tg['titles']
        token, chat_id = self.telegram_credentials()
        ok_path = self.state_files['ok_state']
        send_every = to_int(tg.get('send_every'), 0)
        if send_every == 0 and to_bool(tg.get('send_ok'), False):
            send_every = 1
        if not to_bool(tg.get('enabled'), True) or (send_every == 0 and not force_send):
            self.remove(ok_path)
            return 'disabled', False, ''
        if not token or not chat_id:
            self.remove(ok_path)
            return 'missing token/chat_id', False, ''
        message = telegram_clip('\n'.join([self.host_text(titles['warning'] if self.warnings else titles['ok']),
                                           f'`{self.stamp()}`', *(f'- {w}' for w in self.warnings), status_plain]))
        warnings_hash = hashlib.sha256('\n'.join(self.warnings).encode('utf-8')).hexdigest()[:16]
        state = self.read_json(ok_path, {'since': 0})

        def deliver(new_state, counter):
            ok, err = self.send_telegram(message)
            if ok:
                new_state['last_sent'] = self.now().isoformat()
                self.write_json(ok_path, new_state)
            return ('sent' if ok else f'error: {err or "unknown"}'), ok, counter

        if send_every == 0:  # envio único forçado
            return deliver({'since': 0, 'warnings_hash': warnings_hash}, '1/1')
        if send_every == -1:  # só avisos (quando mudam) ou envio forçado
            changed = bool(self.warnings) and state.get('warnings_hash') != warnings_hash
            if not changed and not force_send:
                if not self.warnings:
                    self.write_json(ok_path, {'since': 0, 'warnings_hash': warnings_hash})
                return 'skipped', False, '-1/-1'
            return deliver({'since': 0, 'warnings_hash': warnings_hash}, '-1/-1')
        if force_send:
            return deliver({'since': 0, 'warnings_hash': warnings_hash}, self._fmt_counter(send_every, send_every))
        since = to_int(state.get('since'), 0) + 1
        state['since'] = since
        changed = bool(self.warnings) and state.get('warnings_hash') != warnings_hash
        by_counter = since >= max(1, send_every)
        if not (changed or by_counter):
            self.write_json(ok_path, state)
            return f'waiting ({since}/{send_every})', False, self._fmt_counter(send_every - since, send_every)
        state['warnings_hash'] = warnings_hash
        if by_counter:
            state['since'] = 0
        return deliver(state, self._fmt_counter(send_every, send_every))

    def undelivered_notice(self, pending) -> str:
        """Alertas anteriores que o Telegram NÃO recebeu. Vazio sem pendência ou com o canal desligado."""
        count = to_int(pending.get('count'), 0) if isinstance(pending, dict) else 0
        if count <= 0 or not to_bool(self.config['telegram'].get('enabled'), True):
            return ''
        return (f'{count} alerta(s) NÃO chegaram ao Telegram entre {pending.get("first") or "?"} e {pending.get("last") or "?"} '
                f'(último erro de envio: {str(pending.get("error") or "?")[:90]}; último alerta perdido: {str(pending.get("alert") or "?")[:90]})')

    def settle_undelivered(self, pending, delivered: bool, error: str, summary: str, gap: str = '') -> None:
        """Depois de tentar mandar um alerta: entregou = a pendência acaba (ela foi dita na mensagem); não entregou =
        soma 1. O aviso de ausência que ainda não chegou fica guardado em qualquer caso (alerta suprimido, Telegram
        desligado). Alerta suprimido (ainda é cedo para repetir) não conta como perdido nem apaga nada; com o Telegram
        desligado a pendência fica como rastro (não some em silêncio)."""
        base = dict(pending) if isinstance(pending, dict) else {}
        antigo = str(base.get('gap') or '')
        # suprimido / Telegram desligado vem PRIMEIRO: no suprimido o _run chama com delivered=True, mas nada saiu —
        # a contagem não pode ser apagada. Só o aviso de ausência novo (se houver) fica guardado para a próxima.
        if str(error).startswith('suprimido') or error == 'telegram desativado':
            if gap and gap != antigo:
                base['gap'] = gap
                self.write_json(self.state_files['undelivered'], base)
            return
        if delivered:
            if to_int(base.get('count'), 0) > 0 or antigo:
                self.remove(self.state_files['undelivered'])
            return
        if gap and gap != antigo:
            base['gap'] = gap
        now_text = self.now().isoformat()
        base.update({'count': to_int(base.get('count'), 0) + 1, 'first': base.get('first') or now_text, 'last': now_text,
                     'error': mask_secrets(str(error))[:160], 'alert': mask_secrets(summary)[:160]})
        self.write_json(self.state_files['undelivered'], base)

    def gap_note(self, pendente=None) -> str:
        """O monitor ficou sem rodar por muito tempo (máquina desligada ou suspensa, timer parado e religado): quem
        só olha o Telegram não fica sabendo. Pausa feita com "server-monitor pause" é esperada: vai só no log. Um
        aviso de ausência que ainda não chegou (pendente['gap']) é repetido até ser entregue."""
        herdado = str(pendente.get('gap') or '') if isinstance(pendente, dict) else ''
        if not to_bool(self.config['telegram'].get('enabled'), True):
            herdado = ''   # sem canal não há como entregar um aviso de ausência: ele vira só linha de log (no fim)
        last = self.read_json(self.state_files['last_run'], {})
        ended_ts = to_int(last.get('ended_ts'), 0) if isinstance(last, dict) else 0
        interval = max(1, to_int(self.config.get('interval_seconds'), 0))
        agora = int(time.time())
        if not ended_ts:
            return herdado
        pausa = self.read_json(self.state_files['pause'], {})
        pausa = pausa if isinstance(pausa, dict) else {}
        if to_int(pausa.get('since_ts'), 0) and not to_int(pausa.get('resumed_ts'), 0):
            # pausa aberta e um ciclo rodando: só é fim de pausa se o TIMER voltou (religado à mão ou por reboot).
            # Um "run" manual durante a pausa (timer desligado ou parado) não acaba com ela — nem depois de um reboot
            # em que o timer não voltou (paused_state segue dizendo "pausado", e o install não religa nada).
            fatos = timer_facts(self)
            if fatos['enabled'] == 'enabled' and fatos['active'] == 'yes':
                por_reboot = bool(to_int(pausa.get('until_ts'), 0) and boot_time() > to_int(pausa.get('since_ts'), 0))
                pausa = dict(pausa, resumed_ts=agora, resumed=self.now().isoformat(),
                             resumed_by='reboot da máquina (pausa com volta automática não sobrevive a reboot)' if por_reboot
                             else 'timer religado à mão (sem resume)')
                self.write_json(self.state_files['pause'], pausa)
                self.log(f'note  pausa encerrada: {pausa["resumed_by"]}')
        if agora - ended_ts < max(3 * interval, 600):   # medido do FIM do ciclo anterior: ciclo longo legítimo não é ausência
            return herdado
        # a ausência é explicada quando a pausa começou junto do último ciclo (até 3 intervalos antes do fim dele) e
        # terminou depois dele — mesmo com ciclos lentos (rede fora, checks estourando timeout)
        if to_int(pausa.get('since_ts'), 0) >= ended_ts - 3 * interval and to_int(pausa.get('resumed_ts'), 0) >= ended_ts:
            self.log(f'note  monitor pausado de {pausa.get("since")} a {pausa.get("resumed")}: ausência esperada')
            return herdado
        aviso = f'monitor ficou {human_seconds(agora - ended_ts)} sem rodar (último ciclo em {last.get("ended") or "?"})'
        if not to_bool(self.config['telegram'].get('enabled'), True):
            # Telegram desligado na configuração (a frota começa assim): guardado, este aviso seria pendência para sempre
            self.log(f'note  {aviso} — Telegram desligado na configuração: fica só aqui, não vira pendência')
            return ''
        return aviso

    def save_run(self, started, status: str, failures: list, telegram: str) -> None:
        """Registro do último ciclo (lido por status e por gap_note)."""
        self.write_json(self.state_files['last_run'], {'started': started.isoformat(), 'started_ts': int(started.timestamp()),
                                                       'ended': self.now().isoformat(), 'ended_ts': int(time.time()),
                                                       'status': status, 'failures': len(failures),
                                                       'first_failure': str(failures[0])[:160] if failures else '',
                                                       'telegram': str(telegram)[:80]})
    def maybe_log_lines_check(self, status_line: str, *, color: str) -> None:
        llc = self.config['telegram']['log_lines_check']
        interval_hours = to_int(llc.get('interval_hours'), 0)
        start_hour = to_int(llc.get('starting_at'), 0) % 24
        if interval_hours <= 0 or (self.now().hour - start_hour) % interval_hours != 0:
            return
        now_dt = self.now()
        slot = now_dt.strftime('%Y-%m-%dT%H')
        path = self.state_files['log_lines']
        state = self.read_json(path, {})
        if state.get('last_slot') == slot:
            return
        max_lines, cut = max(0, to_int(llc.get('max_lines'), 0)), max(0, to_int(llc.get('cut_lines'), 0))
        lines = self.read_lines(self.history_file)
        if not lines:
            self.write_json(path, {**state, 'last_slot': slot, 'last_status': 'NODATA', 'last_total': 0,
                                   'last_time': now_dt.isoformat(), 'last_cut': 0})
            self.log(f'log-lines-check skipped (no data) slot={slot}')
            return
        total, applied = len(lines), 0
        if max_lines > 0 and total > max_lines and cut > 0:
            applied, lines, total = min(cut, total), lines[:-min(cut, total)], total - min(cut, total)
        status_word = 'CUT' if applied else 'NOCUT'
        note = f'[{status_word}] {cut} Remain {total} freq {interval_hours} at {start_hour} max {max_lines}'
        lines.insert(1 if len(lines) >= 1 else 0, f"{' ' * 20}{color}{note}{self.config['colors']['reset']}\n")
        if not self.write_lines(self.history_file, lines):
            return
        self.write_json(path, {**state, 'last_slot': slot, 'last_status': status_word, 'last_total': total,
                               'last_time': now_dt.isoformat(), 'last_cut': applied})
        ok, err = self.send_telegram('\n'.join([self.host_text(self.config['telegram']['titles']['log_lines']),
                                                f'`{self.stamp()}`', status_line, note]))
        suffix = '' if ok or err == 'telegram desativado' else f' telegram_error={err or "unknown"}'
        self.log(f'log-lines-check {status_word.lower()} remain={total} removed={applied} slot={slot}' + suffix)
        if suffix:
            print(f'telegram warning - log lines check {err}')

    @staticmethod
    def wall_due(ack: dict, *, suppressed: bool, now: int, min_gap: int) -> bool:
        """(puro) O aviso de terminal (wall) é um canal de alerta como o Telegram e segue o MESMO
        relógio: nunca dentro de alert_min_seconds do aviso anterior, nunca depois do acknowledge,
        nunca quando o alerta está suprimido. O contador é próprio (last_wall): se o Telegram não
        consegue entregar, o wall NÃO passa a repetir a cada ciclo."""
        if suppressed or to_bool(ack.get('acknowledged'), False):
            return False
        return now - to_int(ack.get('last_wall'), 0) >= max(0, min_gap)

    def notify_terminal(self, summary: str) -> tuple:
        """Aviso (wall) aos usuários logados — o canal que a configuração definir (terminal_notify).
        Devolve (tentou, motivo): tentou=False quando não havia o que entregar (desligado, ninguém
        da lista logado); motivo='' quando entregou; motivo preenchido quando devia e não entregou."""
        notify = self.config['terminal_notify']
        if not to_bool(notify.get('enabled'), True):
            return False, ''
        users = [str(u) for u in (notify.get('users') or [])]
        if users:
            rc, out, err = self.cmd('who')
            if rc != 0:   # sem saber quem está logado não se filtra: é falha de entrega, não "ninguém logado"
                motivo = (err or out or '').strip()
                return True, (f'wall: who falhou (rc={rc})' + (f': {motivo}' if motivo else ''))[:200]
            active = {line.split()[0] for line in out.splitlines() if line.split()}
            if not any(user in active for user in users):
                return False, ''
        lines = [f'[{TOOL_NAME}] {self.now().isoformat()}', summary, f'Histórico: {self.history_file}']
        if str(notify.get('ack_script') or '').strip() and os.access(str(notify['ack_script']), os.X_OK):
            lines.append(f"Execute {notify['ack_script']} após revisar.")
        if _SELFTEST_MODE:   # o teste interno nunca chama o wall de verdade: conta como entregue
            return True, ''
        if IS_MACOS:  # adaptador: notificação do macOS
            rc, out, err = Monitor.run_raw(['osascript', '-e',
                                            'display notification ' + json.dumps(summary[:200]) +
                                            ' with title "server-monitor"'], timeout=20)
            return True, '' if rc == 0 else f'notificação macOS falhou: {(err or out)[:80]}'
        if IS_WINDOWS:  # adaptador: sem wall; o histórico + Telegram são o canal (toast exigiria módulo extra)
            return False, ''
        rc, out, err = self.cmd('wall', ['\n'.join(lines)])
        if rc == 0:
            return True, ''
        motivo = (err or out or '').strip() or f'rc={rc}'
        return True, (motivo if motivo.startswith('wall:') else f'wall: {motivo}')[:200]

    # ==================================================================== CICLO
    def run_checks(self) -> list:
        failures = []
        for name, section in self.config['checks'].items():
            if not to_bool(section.get('enabled'), False):
                continue
            try:
                failures.extend(getattr(self, CHECK_REGISTRY[name])(section))
            except Exception as exc:  # um check com bug não derruba os demais
                failures.append(f'{name}: erro interno {type(exc).__name__}: {exc}')
        return failures

    def run(self, *, force_send=False) -> int:
        """Uma execução por vez (flock); outra instância em andamento faz esta ser
        pulada. Erros de permissão/escrita não são confundidos com isso."""
        lock_handle, lock_path = None, None
        try:
            self.ensure_dir(self.log_dir)
            lock_path = self.log_dir / '.server-monitor.lock'
            if fcntl is not None:
                lock_handle = open(lock_path, 'a+')
                fix_owner(lock_path)
                fcntl.flock(lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.log(f'skipped: outra execução em andamento ({lock_path.name})')
            return EXIT_OK
        except (ConfigError, PermissionError) as exc:
            print(f'Erro de configuração: sem acesso ao log_dir {self.log_dir}: {exc}', file=sys.stderr)
            notify_without_config(self.config_dir, mask_secrets(f'log_dir {self.log_dir} inutilizável em '
                                                                f'{socket.gethostname().split(".")[0]}: {exc}'))
            return EXIT_CONFIG
        except OSError as exc:
            if exc.errno in (errno.ENOLCK, errno.EINVAL, errno.EOPNOTSUPP, errno.ENOSYS):  # filesystem sem flock
                print(f'aviso: sem lock de execução: {exc}', file=sys.stderr)
                lock_handle = None
            else:
                print(f'Erro de configuração: log_dir não utilizável em {self.log_dir}: {exc}', file=sys.stderr)
                notify_without_config(self.config_dir, mask_secrets(f'log_dir {self.log_dir} inutilizável em '
                                                                    f'{socket.gethostname().split(".")[0]}: {exc}'))
                return EXIT_CONFIG
        try:
            return self._run(force_send=force_send)
        finally:
            if lock_handle is not None:
                try:
                    fcntl.flock(lock_handle, fcntl.LOCK_UN)
                    lock_handle.close()
                except (OSError, ValueError):
                    pass

    def _run(self, *, force_send=False) -> int:
        self.warnings, self.write_errors = list(self.warnings), []
        started = self.now()
        pending = self.read_json(self.state_files['undelivered'], {})   # alertas que o Telegram não recebeu antes deste ciclo
        gap = self.gap_note(pending)   # ausência do monitor neste ciclo, ou aviso de ausência ainda não entregue
        self.warnings.extend(w for w in (self.undelivered_notice(pending), gap) if w)
        failures = [mask_secrets(f) for f in self.run_checks()]  # saída de comandos pode conter credenciais
        metrics = self.gather_metrics()
        cfg, words = self.config['metrics'], self.config['metrics']['words']
        interval = int(max(0, to_float(self.config.get('interval_seconds'), 0)))
        send_every = to_int(self.config['telegram'].get('send_every'), 0)
        if send_every == 0 and to_bool(self.config['telegram'].get('send_ok'), False):
            send_every = 1
        status_word = words['fail'] if failures else words['ok']
        base = {'cpu': metrics['cpu'], 'ram': metrics['ram'], 'disk': metrics['disk'], 'avail_gb': metrics['avail_gb'],
                'interval': interval, 'send_every': send_every, 'status': status_word}
        status_plain = render_template(cfg['status_line'], base, get_defaults()['metrics']['status_line'])
        pad = cfg.get('log_padding') or {}
        padded = {}
        for key in ('cpu', 'ram', 'disk', 'avail_gb'):
            decimals = 3 if key == 'avail_gb' else 2
            padded[key] = pad_int_part(f'{metrics[key]:.{decimals}f}', to_int(pad.get(key, 2), 2))
        colors = self.config['colors']
        status_colored = f"{colors['fail'] if failures else colors['ok']}{status_plain}{colors['reset']}"

        self.warnings.extend(f'não foi possível gravar estado: {e}' for e in sorted(set(self.write_errors)))
        if failures:
            self.remove(self.state_files['ok_state'])
            summary = '\n'.join(failures)
            # assinatura estável: números (83%, 1.2GB...) não resetam o acknowledge
            # só medições (83%, 1.2GB, depois de espaço/igual) são normalizadas; app1/app2 continuam falhas distintas
            signature = hashlib.sha256(re.sub(r'(?<![\w./@-])\d+(?:\.\d+)?', '#', summary).encode('utf-8')).hexdigest()
            previous = self.read_json(self.state_files['ack'], {})
            min_gap = max(0, to_int(self.config['telegram'].get('alert_min_seconds'), 0))
            too_soon = (previous.get('failure_signature') == signature
                        and int(time.time()) - to_int(previous.get('last_alert'), 0) < min_gap)
            notice = self.undelivered_notice(pending)
            extras = '\n'.join(f'⚠ {texto}' for texto in (notice, gap) if texto)   # o que ainda não chegou vai junto do alerta
            resumo = telegram_clip(summary, max(1000, TELEGRAM_MAX_CHARS - 600 - len(extras)))   # o corte não pode levar os avisos do fim
            telegram_ok, telegram_error = (True, 'suprimido (alert_min_seconds)') if too_soon else self.send_telegram(
                f"{self.host_text(self.config['telegram']['titles']['alert'])}\n`{self.stamp()}\n"
                + resumo + (f'\n\n{extras}' if extras else ''))
            self.settle_undelivered(pending, telegram_ok, telegram_error, summary, gap)
            log_line = render_template(cfg['log_line_fail'], {**base, **padded}, get_defaults()['metrics']['log_line_fail'])
            if previous.get('failure_signature') == signature:
                ack = dict(previous, summary=summary, last_seen=self.now().isoformat(),
                           telegram={'sent': telegram_ok, 'error': telegram_error})
            else:
                ack = {'failure_signature': signature, 'summary': summary, 'created': self.now().isoformat(),
                       'last_seen': self.now().isoformat(), 'telegram': {'sent': telegram_ok, 'error': telegram_error},
                       'acknowledged': False, 'ack_time': None, 'last_alert': 0}
            if not too_soon and (telegram_ok or telegram_error == 'telegram desativado'):  # envio aconteceu (ou Telegram off)
                ack['last_alert'] = int(time.time())
            # aviso de terminal: canal de alerta com o MESMO relógio do Telegram (alert_min_seconds) — não
            # vira wall a cada ciclo quando o Telegram não entrega, e para depois do acknowledge
            wall_now = self.wall_due(ack, suppressed=too_soon, now=int(time.time()), min_gap=min_gap)
            # o relógio do canal só é consumido quando o aviso foi de fato tentado (com lista de
            # usuários e ninguém dela logado, quem logar depois recebe na hora)
            wall_tried, wall_error = self.notify_terminal(summary) if wall_now else (False, '')
            if wall_tried:
                ack['last_wall'] = int(time.time())
            # registro no log acontece em todo ciclo; as notas de canal só quando deviam entregar e não entregaram
            history_entry = f'{log_line} | {failures[0]}' + (' | warnings: ' + '; '.join(self.warnings) if self.warnings else '') \
                + self.telegram_history_note(telegram_ok, telegram_error) \
                + (f' | wall=não entregue: {wall_error}' if wall_error else '')
            self.record_history(history_entry, failed=True)
            ack['report'] = str(self.history_file)
            self.write_json(self.state_files['ack'], ack)
            telegram_status = ('ok' if telegram_ok and not telegram_error else telegram_error if telegram_ok
                               else 'disabled' if telegram_error == 'telegram desativado' else f'error: {telegram_error or "unknown"}')
            self.log(f'FAIL: {summary} | telegram={telegram_status} | history={self.history_file.name} | metrics={status_plain}'
                     f' | config={self.config_dir.name}'
                     + (' | warnings=' + '; '.join(self.warnings) if self.warnings else ''))
            print(status_colored)
            for line in failures:
                print(line)
            for warning in self.warnings:
                print(f'warning - {warning}')
            self.maybe_log_lines_check(log_line, color=colors['fail'])
            self.save_run(started, 'FAIL', failures, telegram_status)
            return EXIT_FAIL

        self.remove(self.state_files['ack'])
        telegram_status, telegram_delivered, counter = self.maybe_send_ok(status_plain, force_send=force_send)
        if telegram_delivered:   # os avisos pendentes (alertas perdidos, ausência) chegaram junto do status
            self.remove(self.state_files['undelivered'])
        elif gap and telegram_status == 'disabled' and to_bool(self.config['telegram'].get('enabled'), True):
            # sem status OK periódico (send_every 0): o aviso de ausência sai sozinho, uma única vez
            avisos = '\n'.join(f'⚠ {texto}' for texto in (self.undelivered_notice(pending), gap) if texto)   # ausência E alertas perdidos
            ok, erro = self.send_telegram(f"{self.host_text(self.config['telegram']['titles']['warning'])}\n`{self.stamp()}\n{avisos}")
            telegram_status = 'sent (avisos pendentes)' if ok else f'error: {erro or "unknown"} (aviso de ausência)'
            if ok:
                self.remove(self.state_files['undelivered'])
            else:
                self.write_json(self.state_files['undelivered'], dict(pending if isinstance(pending, dict) else {}, gap=gap))
        elif gap:   # a máquina voltou mas a rede ainda não: o aviso de ausência fica para o próximo ciclo
            self.write_json(self.state_files['undelivered'], dict(pending if isinstance(pending, dict) else {}, gap=gap))
        elif isinstance(pending, dict) and pending.get('gap'):
            # o Telegram foi desligado depois de o aviso ficar guardado: não há como entregar — sai da pendência
            restante = {k: v for k, v in pending.items() if k != 'gap'}
            if restante:
                self.write_json(self.state_files['undelivered'], restante)
            else:
                self.remove(self.state_files['undelivered'])
        counter_text = counter or f'{send_every}x'
        log_line = render_template(cfg['log_line_ok'], {**base, **padded, 'counter': counter_text},
                                   get_defaults()['metrics']['log_line_ok'])
        # não entregue = o Telegram devia receber e não recebeu (erro de envio ou token/chat_id ausente).
        # 'waiting'/'skipped' = nada a enviar neste ciclo; 'disabled' = desligado na configuração.
        nothing_to_send = telegram_status.startswith('waiting') or telegram_status == 'skipped'
        not_delivered = '' if telegram_delivered or nothing_to_send or telegram_status == 'disabled' \
            else telegram_status.removeprefix('error: ')
        history_entry = log_line + (' | warnings: ' + '; '.join(self.warnings) if self.warnings else '') \
            + self.telegram_history_note(not not_delivered, not_delivered)
        self.record_history(history_entry, failed=False)
        self.log(f'OK | metrics={log_line}'
                 + (' | warnings=' + '; '.join(self.warnings) if self.warnings else '')
                 + (f' | telegram={telegram_status}' if telegram_status else '')
                 + f' | config={self.config_dir.name}')
        print(status_colored)
        for warning in self.warnings:
            print(f'warning - {warning}')
        if telegram_status.startswith('error'):
            print(f'telegram warning - {telegram_status}')
        self.maybe_log_lines_check(log_line, color=colors['ok'])
        self.save_run(started, 'OK', [], telegram_status)
        return EXIT_OK


# ============================================================================
# COMANDOS
# ============================================================================
def owner_ids(reference: Path):
    """(uid, gid) para arquivos/pastas novos criados sendo root: o usuário do
    sudo, se houver; senão o dono da pasta de referência."""
    entry = _sudo_user_entry()
    if entry is not None:
        return entry.pw_uid, entry.pw_gid
    try:
        stat = reference.stat()
        return stat.st_uid, stat.st_gid
    except OSError:
        return None


def parse_minutes(value):
    """(puro) '5m' / '1h' / '2d' / 90 → minutos (inteiro > 0); None se inválido."""
    text = str(value or '').strip().lower().replace(' ', '')
    match = re.fullmatch(r'(\d+)(mo|m|h|d)?', text)
    if not match:
        return None
    mult = {'mo': 43200, 'm': 1, 'h': 60, 'd': 1440}
    number = int(match.group(1)) * mult[match.group(2) or 'm']
    return number or None


def window_label(every, minutes):
    """(puro) Rótulo da janela COMO foi configurado ('5m', '1h', '24h'); número puro vira '90min'."""
    text = re.sub(r'\s+', '', str(every or '')).lower()
    return text if re.fullmatch(r'\d+(mo|m|h|d)', text) else f'{minutes}min'


def parse_windows(section) -> list:
    """(puro) Janelas do diagnóstico de reinícios, da mais curta para a mais longa:
    [{'minutes', 'label', 'threshold'}]. Com `windows` vale a lista; sem ela (ou sem nenhuma
    válida — o validate já avisou) vale a janela única legada (lookback_minutes/threshold)."""
    result = []
    for item in section.get('windows') or []:
        minutes = parse_minutes(item.get('every')) if isinstance(item, dict) else None
        if minutes:
            result.append({'minutes': minutes, 'label': window_label(item.get('every'), minutes), 'threshold': max(1, to_int(item.get('threshold'), 5))})
    if result:
        return sorted(result, key=lambda w: w['minutes'])
    lookback = max(1, to_int(section.get('lookback_minutes'), 2))
    return [{'minutes': lookback, 'label': f'{lookback}min', 'threshold': max(1, to_int(section.get('threshold'), 5))}]


def monitored_units(section):
    """(puro) (vigia_todas?, {nome: checkbox}) a partir de `monitored`: aceita 'all', nomes de
    unidades e objetos {'name', 'enabled'} — o "checkbox" de cada unidade."""
    watch_all, flags = False, {}
    for item in section.get('monitored') if section.get('monitored') is not None else ['all']:
        if isinstance(item, dict):
            name = str(item.get('name') or '').strip().lower()
            if name:
                flags[name] = to_bool(item.get('enabled'), True)
        else:
            text = str(item or '').strip().lower()
            if text == 'all':
                watch_all = True
            elif text:
                flags[text] = True
    return watch_all, flags


def unit_watched(name, watch_all, flags) -> bool:
    """(puro) A unidade está vigiada? O checkbox vale com ou sem o sufixo .service."""
    key = str(name).lower()
    for candidate in (key, f'{key}.service'):
        if candidate in flags:
            return flags[candidate]
    return watch_all


def bucket_restarts(events, windows, now_us=None) -> dict:
    """(puro) events: [(carimbo_em_microssegundos, nome, contador)] → {nome: {'counts': [n por
    janela], 'counter': maior contador do systemd}}. Cada reinício conta em toda janela que o cobre."""
    now_us = int(time.time() * 1_000_000) if now_us is None else now_us
    result = {}
    for stamp, name, counter in events:
        info = result.setdefault(name, {'counts': [0] * len(windows), 'counter': 0})
        age = max(0.0, (now_us - stamp) / 60_000_000)
        for index, window in enumerate(windows):
            if age <= window['minutes']:
                info['counts'][index] += 1
        info['counter'] = max(info['counter'], to_int(counter, 0))
    return result


def pinned_home_user(cfg_owner, sudo_user):
    """(puro) Nome do usuário cuja home o "~" representa dentro do serviço (que roda como root):
    o DONO da pasta de configuração — estável: não muda quando outro administrador roda o
    install/--update, nem num cron ou shell de root puro (`su -`, console) sem SUDO_USER. Sem
    dono válido, o usuário do sudo; vazio = nenhum (fica a home do root)."""
    if cfg_owner not in (None, 0):
        try:
            return pwd.getpwuid(cfg_owner).pw_name if pwd else str(sudo_user or '').strip()
        except (KeyError, OSError):
            pass
    return str(sudo_user or '').strip()


def exemplo_dono_nao_root():
    """Entrada de passwd de um usuário NÃO-root que existe NESTA máquina: é quem faz o papel de dono da pasta de
    configuração nos testes da fixação do "~" (peton quando existe, senão nobody; None = não há). Nunca o root: com ele
    o "~" não é fixado e o teste de root falhava em toda máquina sem o usuário "peton" — a frota inteira —, e o
    instalador, que roda o selftest do candidato, recusava instalar lá."""
    if pwd is None:
        return None
    for nome in ('peton', 'nobody'):
        try:
            entrada = pwd.getpwnam(nome)
        except KeyError:
            continue
        if entrada.pw_uid != 0:
            return entrada
    return None


def pin_sudo_user(config_dir: Path) -> str:
    """Sendo root, fixa `SUDO_USER` no dono da pasta de configuração para TUDO o que o install
    gravar (estado do install, registro de unidades): o "~" passa a expandir para a home dele, e
    não para a de quem rodou o sudo desta vez. Devolve o nome fixado ('' = nada a fixar)."""
    if euid() != 0:
        return ''
    try:
        cfg_owner = config_dir.stat().st_uid
    except OSError:
        cfg_owner = None
    pinned = pinned_home_user(cfg_owner, os.environ.get('SUDO_USER'))
    if pinned:
        os.environ['SUDO_USER'] = pinned
    return pinned


def fix_owner(path: Path) -> None:
    """Sendo root, entrega o arquivo ao usuário "dono" (ver owner_ids)."""
    if euid() != 0:
        return
    owner = owner_ids(path.parent)
    if owner:
        try:
            os.chown(path, *owner)
        except OSError:
            pass


def ensure_dir(path: Path, mode: int = DIR_MODE) -> None:
    missing, current = [], path
    while not current.exists():
        missing.append(current)
        current = current.parent
    if not missing:
        return
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ConfigError(f'Não foi possível criar a pasta {path}: {exc.strerror or exc}') from exc
    os.chmod(missing[0], mode)  # missing[0] é a folha; ancestrais ficam com a permissão padrão
    for created in missing:
        fix_owner(created)


def write_json_file(path: Path, data, mode: int = FILE_MODE) -> None:
    """Grava JSON (comentários são perdidos; chame backup_comments antes)."""
    ensure_dir(path.parent)
    fd, tmp = tempfile.mkstemp(prefix=f'.{path.name}.', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write(json.dumps(data, indent=2, ensure_ascii=False) + '\n')
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    fix_owner(path)


def _drop_empty_secrets(node):
    """Credencial vazia/nula em settings.json não substitui a real de tokens.json."""
    if isinstance(node, dict):
        out = {}
        for k, v in node.items():
            if is_secret_key(k) and v in (None, ''):
                print(f'aviso: credencial vazia em settings.json ({k}) ignorada; tokens.json preservado')
                continue
            v = _drop_empty_secrets(v)
            if v not in ({}, [], None) or not isinstance(v, (dict, list)):
                out[k] = v
        return out
    if isinstance(node, list):
        return [x for x in (_drop_empty_secrets(i) for i in node) if x not in ({}, None)]
    return node


def _duplicate_names(settings) -> list:
    found = []
    for section, body in (settings.get('checks') or {}).items() if isinstance(settings.get('checks'), dict) else []:
        if not isinstance(body, dict):
            continue
        for key, items in body.items():
            if isinstance(items, list):
                names = [i.get('name') for i in items if isinstance(i, dict) and _valid_name(i.get('name'))]
                found += [f'checks.{section}.{key}={n}' for n in set(names) if names.count(n) > 1]
    return sorted(set(found))


def backup_comments(path: Path) -> None:
    """settings.json é documentado por comentários; antes de regravá-lo sem eles,
    guarda uma cópia .bak (0600, pois pode conter credenciais) para consulta."""
    if not path.is_file():
        return
    text = path.read_text(encoding='utf-8', errors='replace')
    if strip_jsonc(text) != text:
        backup = path.with_name(path.name + '.bak')
        fd, tmp = tempfile.mkstemp(prefix='.bak.', dir=path.parent)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                handle.write(text)
            os.chmod(tmp, SECRET_MODE)
            os.replace(tmp, backup)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
        print(f'aviso: {path.name} foi regravado sem os comentários; cópia anterior em {backup.name}')


def validate_candidate(config_dir: Path, settings: dict, tokens=None) -> list:
    """Erros que o config teria com `settings` (e `tokens`, se dado) no lugar dos atuais,
    com tokens.json e ${ENV:} aplicados — mesma mescla de build_config."""
    if tokens is None:
        tokens = read_json_file(config_dir / TOKENS_FILE) if (config_dir / TOKENS_FILE).is_file() else {}
    if not isinstance(tokens, dict):
        raise ConfigError(f'{config_dir / TOKENS_FILE}: deve conter um objeto JSON')
    declared = deep_merge(get_defaults(), resolve_env_refs(settings))
    effective = deep_merge(declared, secrets_only(resolve_env_refs(tokens))[0], append_new=False)
    errors, _ = validate_config(effective, config_dir / TOKENS_FILE, declared)
    return errors


def create_config_files(config_dir: Path) -> list:
    """Cria settings.json (modelo) e tokens.json (vazio) quando não existirem."""
    created = []
    if plain_exists(config_dir):   # leitura sempre; escrita só quando falta arquivo a criar (pasta somente leitura com a configuração completa não é problema)
        if not os.access(config_dir, os.R_OK | os.X_OK):
            raise ConfigError(f'{config_dir}: sem permissão de leitura (o dono ou o modo da pasta não deixam); '
                              'use a conta do dono da configuração ou corrija o modo da pasta')
        if not plain_exists(config_dir / SETTINGS_FILE) or not plain_exists(config_dir / TOKENS_FILE):
            if not os.access(config_dir, os.W_OK):
                raise ConfigError(f'{config_dir}: sem permissão de escrita e faltam {SETTINGS_FILE} ou {TOKENS_FILE}; '
                                  'use a conta do dono da configuração ou corrija o modo da pasta')
    ensure_dir(config_dir)
    for name, text, mode in ((SETTINGS_FILE, TEMPLATE, FILE_MODE),
                             (TOKENS_FILE, '{\n  # Credenciais: telegram.token, telegram.chat_id,\n  # checks.Databases.targets[].password, ...auto_restart.ssh.password\n  # Valores ${ENV:NOME} são lidos da variável de ambiente NOME.\n}\n', SECRET_MODE)):
        path = config_dir / name
        if not plain_exists(path):
            fd, tmp = tempfile.mkstemp(prefix=f'.{name}.', dir=config_dir)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                    handle.write(text)
                os.chmod(tmp, mode)
                os.replace(tmp, path)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
                raise
            fix_owner(path)
            created.append(path)
    return created


def discover_port_rules(monitor) -> list:
    """Regras sugeridas para checks.Ports a partir dos sockets escutando agora."""
    groups, rules = {}, []
    for entry in monitor.gather_listening_sockets():
        named = [p for p in entry['processes'] if p.lower() != 'systemd'] or entry['processes']
        if named[0].lower() == 'unknown':
            scope = '*' if entry['host'] in ('*', '0.0.0.0', '[::]', '::') else entry['scope']
            rules.append([entry['proto'], entry['port'], scope, '*'])
        else:
            groups.setdefault(named[0], []).append(entry)
    for name, entries in sorted(groups.items(), key=lambda item: item[0].lower()):
        first = entries[0]
        varied = len({e['port'] for e in entries}) > 1 or len({e['host'] for e in entries}) > 1 or len({e['proto'] for e in entries}) > 1
        scope = '*' if first['host'] in ('*', '0.0.0.0', '[::]', '::') else first['scope']
        rules.append(['*', '*', '*', name] if varied else [first['proto'], first['port'], scope, name])
    seen, unique = set(), []
    for rule in rules:
        key = tuple(str(x) for x in rule)
        if key not in seen:
            seen.add(key)
            unique.append(rule)
    return unique


def cmd_restarts(monitor) -> int:
    """Relatório de reinícios por unidade e por janela: lê o journal uma vez e não altera nada."""
    section = monitor.config['checks'].get('RestartLoops')
    if not isinstance(section, dict):
        print('checks.RestartLoops ausente na configuração', file=sys.stderr)
        return EXIT_CONFIG
    windows = parse_windows(section)
    watch_all, flags = monitored_units(section)
    events, error = monitor.restart_events(section)
    if error:
        print(f'aviso: {error}', file=sys.stderr)
    stats = bucket_restarts(events, windows)
    head = ['UNIT', *[w['label'] for w in windows], 'SYSTEMD', 'WATCHED']
    rows = [[name, *[str(c) for c in stats[name]['counts']], str(stats[name]['counter']),
             'yes' if unit_watched(name, watch_all, flags) else 'no']
            for name in sorted(stats, key=lambda n: (-stats[n]['counts'][-1], n))]
    width = max([len(head[0])] + [len(r[0]) for r in rows])
    cols = [max(len(h), 8) for h in head[1:]]
    print(head[0].ljust(width) + ' ' + ' '.join(h.rjust(c) for h, c in zip(head[1:], cols)))
    for row in rows:
        print(row[0].ljust(width) + ' ' + ' '.join(v.rjust(c) for v, c in zip(row[1:], cols)))
    if not rows:
        if error:
            print('(leitura do journal falhou; contagens indisponíveis)')
        else:
            print(f'(nenhum reinício registrado pelo systemd nas janelas: {", ".join(w["label"] for w in windows)})')
    print(f'limiares de alerta: ' + '  '.join(f'{w["label"]}>={w["threshold"]}' for w in windows)
          + f'  |  check {"ligado" if to_bool(section.get("enabled"), False) else "DESLIGADO"}'
          + '  |  contagem = reinícios dentro de cada janela; SYSTEMD = contador do systemd')
    return EXIT_FAIL if error else EXIT_OK


def cmd_install(monitor) -> int:
    if not IS_LINUX and not _SELFTEST_MODE:  # adaptador: schtasks oculto (Windows) / launchd (macOS)
        return install_platform(monitor)
    sd = monitor.config['systemd']
    unit_dir = expand_path(sd['unit_dir'])
    if not unit_dir.is_dir():
        raise ConfigError(f'systemd.unit_dir não existe: {unit_dir}')
    if not os.access(unit_dir, os.W_OK):
        raise ConfigError(f'Sem permissão de escrita em {unit_dir}. Execute com sudo: '
                          f'sudo {sys.executable} {SCRIPT_PATH} --config-dir {monitor.config_dir} install')
    interval = max(MIN_INTERVAL_SECONDS, to_float(monitor.config.get('interval_seconds'), 0))
    window = 0
    try:
        cfg_owner = monitor.config_dir.stat().st_uid
    except OSError:
        cfg_owner = None
    pin_sudo_user(monitor.config_dir)   # o main() já fixou antes de construir o Monitor; aqui cobre quem chamar cmd_install direto
    if not str(sd.get('user') or '').strip() and cfg_owner not in (None, 0):
        print(f'aviso: o serviço roda como root lendo a configuração de {monitor.config_dir}, cujo dono é o uid {cfg_owner}; '
              'quem escreve nessa pasta controla comandos e auto_restart do monitor (considere systemd.user com sudoers restrito)',
              file=sys.stderr)
    for rule in (monitor.config['checks']['CPU'].get('rules') or []) if to_bool(monitor.config['checks']['CPU'].get('enabled'), False) else []:
        if isinstance(rule, dict) and to_bool(rule.get('enabled'), True):
            window = max(window, max(1, to_int(rule.get('repeat'), 1)) * max(1, to_int(rule.get('every_seconds', rule.get('every')), 1)))
    seconds = int(round(interval))  # janela de CPU maior que o intervalo é erro de validação, não ajuste silencioso
    human = f'{seconds // 3600}h' if seconds % 3600 == 0 else f'{seconds // 60}min' if seconds % 60 == 0 else f'{seconds}s'
    name = str(sd['unit_name'])
    try:
        exec_args = shlex.split(str(sd.get('exec_args') or 'run'))
    except ValueError as exc:
        raise ConfigError(f'systemd.exec_args inválido: {exc}') from exc
    exec_start = ' '.join(systemd_quote(part) for part in [sys.executable, SCRIPT_PATH, *exec_args, '--config-dir', monitor.config_dir])
    service = ['[Unit]', f"Description={sd['description']}", 'After=network-online.target', 'Wants=network-online.target', '',
               '[Service]', 'Type=oneshot', f'ExecStart={exec_start}']
    if str(sd.get('user') or '').strip():
        service.append(f"User={sd['user']}")
    if str(sd.get('timeout_start_sec') or '').strip():
        service.append(f"TimeoutStartSec={sd['timeout_start_sec']}")
    environment = {str(k): str(v) for k, v in (sd.get('environment') or {}).items()}
    if any(re.search(r'[\r\n\0]', f'{k}={v}') for k, v in environment.items()):
        raise ConfigError('systemd.environment não pode conter quebras de linha')
    environment_file = str(sd.get('environment_file') or '').strip()
    if any(str(v).startswith('~') for v in monitor.config['paths'].values() if isinstance(v, str)) or any(
            str(v).startswith('~') for v in monitor.config['paths']['state_files'].values()):
        # caminhos com "~": o serviço (root) expanda para a home do DONO da configuração — e não
        # para a de quem rodou o sudo desta vez (um --update de outro admin mudava a "casa" do
        # histórico, do estado e do contador de auto_restart). systemd.environment.SUDO_USER na
        # config continua valendo como fixação explícita.
        if euid() == 0:
            pinned = pinned_home_user(cfg_owner, os.environ.get('SUDO_USER'))
            if pinned:
                environment.setdefault('SUDO_USER', pinned)
    for key, value in environment.items():
        service.append(f'Environment={systemd_quote(key)}={systemd_quote(value)}')
    if environment_file:
        service.append(f'EnvironmentFile=-{systemd_quote(str(expand_path(environment_file)))}')  # '-' = opcional: ausência não impede o start
    service.append('')
    timer = ['[Unit]', f'Description=Run {name} every {human}', '', '[Timer]', f"OnBootSec={sd['on_boot_sec']}",
             f'OnUnitActiveSec={seconds}s', f"AccuracySec={sd['accuracy_sec']}", '', '[Install]', 'WantedBy=timers.target', '']
    changed = False
    for suffix, content in (('service', service), ('timer', timer)):
        path = unit_dir / f'{name}.{suffix}'
        text = '\n'.join(content)
        if not path.exists() or path.read_text(encoding='utf-8') != text:
            fd, tmp = tempfile.mkstemp(prefix=f'.{path.name}.', dir=unit_dir)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                    handle.write(text)
                os.chmod(tmp, 0o644)
                os.replace(tmp, path)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
                raise
            changed = True
    monitor.write_json(monitor.state_files['install'], {'config_dir': str(monitor.config_dir), 'interval_seconds': interval,
                                                     'unit_name': name, 'unit_dir': str(unit_dir), 'log_dir': str(expand_path(monitor.config['paths']['log_dir'])),
                                                     'systemd_hash': systemd_hash(monitor.config.get('systemd'))}, only_if_changed=True)
    try:  # registros de unidades (fora da config): o uninstall acha as unidades mesmo depois de mudar unit_name/unit_dir
        record = {'unit_name': name, 'unit_dir': str(unit_dir), 'log_dir': str(expand_path(monitor.config['paths']['log_dir'])),
                  'config_dir': str(monitor.config_dir.resolve())}   # de QUEM é a unidade: o uninstall só remove as da sua config

        def accumulate(path: Path) -> bool:  # cada install ACRESCENTA sua unidade; nada é sobrescrito
            items = []
            try:
                items = [i for i in _record_items(json.loads(path.read_text(encoding='utf-8'))) if isinstance(i, dict)]
            except (OSError, ValueError, AttributeError):
                items = []
            kept = [i for i in items if not (str(i.get('unit_name')) == name and str(i.get('unit_dir')) == str(unit_dir))]
            kept.append(record)
            text = json.dumps({'units': kept})
            try:   # já está exatamente assim? não regrava: mesmo conteúdo, mesma data de modificação
                if path.read_text(encoding='utf-8') == text:
                    return True
            except (OSError, UnicodeDecodeError, ValueError):
                pass   # ilegível ou corrompido: regrava por cima (como na v0.61)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding='utf-8')
            return True

        try:
            if os.geteuid() == 0:
                accumulate(system_registry())
        except OSError:
            pass
        try:
            accumulate(user_home() / '.local' / 'state' / 'server-monitor' / 'units.json')   # a home fixada, não o $HOME de quem rodou o sudo
        except OSError:
            pass
    except OSError:
        pass
    if changed:
        rc, out, err = monitor.cmd('systemctl', ['daemon-reload'], privileged=True)
        if rc != 0:
            raise ConfigError(f'Falha no daemon-reload: {err or out}')
    pause = paused_state(monitor)
    if pause:   # pausa feita com "server-monitor pause": atualizar o programa (install, --update) não religa o monitor no meio de uma manutenção
        print(f'aviso: o monitor está PAUSADO desde {pause.get("since") or "?"}'
              + (f' (motivo: {pause.get("reason")})' if pause.get('reason') else '')
              + f'; não religuei {name}.timer — para voltar: sudo {TOOL_NAME} resume')
    else:
        rc, out, err = monitor.cmd('systemctl', ['enable', '--now', f'{name}.timer'], privileged=True)
        if rc != 0:
            raise ConfigError(f'Falha ao habilitar {name}.timer: {err or out}')
    print(f'{"Unidades systemd instaladas" if changed else "Unidades systemd já atualizadas"}: {name}.timer a cada {human} | config: {monitor.config_dir}')
    return EXIT_OK

def _record_files(state_dir: Path) -> list:
    """Arquivos de registro possíveis numa pasta (histórico: install-state em log_dir; espelho units.json)."""
    return [state_dir / 'units.json', state_dir / 'server-monitor-install-state.json']


def _record_items(state) -> list:
    """Normaliza um registro: dict antigo (uma unidade) ou {'units': [...]} / lista."""
    if isinstance(state, dict):
        return state['units'] if isinstance(state.get('units'), list) else [state]
    return state if isinstance(state, list) else []


def _unit_text(path):
    try:
        return path.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return None

def _runs_program(text):
    """Alguma linha ExecStart= deste arquivo executa o server-monitor.py? Continuações (uma "\\" no fim da
    linha, como o systemd aceita) são juntadas antes de olhar."""
    flat = (text or '').replace('\\\n', ' ').replace('\\\r\n', ' ')
    return any(line.lstrip().startswith('ExecStart=') and (SCRIPT_PATH.name in line or 'server-monitor.py' in line)
               for line in flat.splitlines())

def unit_ownership(name, directory):
    """(timer é nosso?, service é nosso?). Nosso = EXECUTA o programa, não apenas o cita.
    O service é nosso quando o ExecStart roda o server-monitor.py. O timer é nosso quando o
    service correspondente é nosso ou quando é um resto órfão (sem service, sem Unit= próprio)
    que ainda cita o programa. Um registro antigo ou forjado nunca leva a apagar serviço alheio."""
    service_text = _unit_text(directory / f'{name}.service')
    timer_text = _unit_text(directory / f'{name}.timer')
    service_ours = _runs_program(service_text)
    override = re.search(r'^\s*Unit\s*=\s*(\S+)', timer_text or '', re.MULTILINE)
    targets_other = bool(override) and override.group(1).strip('"\'') != f'{name}.service'
    orphan = (service_text is None and bool(timer_text)
              and (SCRIPT_PATH.name in timer_text or 'server-monitor.py' in timer_text))
    return (bool(timer_text) and not targets_other and (service_ours or orphan)), service_ours


def _record_of(item: dict, config_dir: Path) -> bool:
    """O item de registro pertence a ESTA configuração? Registro antigo (sem config_dir anotado, de versões
    anteriores) conta como dela; com config_dir, só é dela quando é a mesma pasta."""
    dono = str(item.get('config_dir') or '').strip()
    if not dono:
        return True
    try:
        return Path(dono).expanduser().resolve() == Path(config_dir).expanduser().resolve()
    except OSError:
        return dono == str(config_dir)


def _prune_record(record_file: Path, config_dir: Path) -> None:
    """Apaga do registro o que é DESTA configuração. O espelho compartilhado (units.json com "units") guarda as
    unidades de todas as configs do mesmo usuário: só saem os itens dela — o arquivo só sai quando não sobrar
    nada. O install-state (de uma config só) é apagado inteiro, se for dela."""
    try:
        state = json.loads(record_file.read_text(encoding='utf-8'))
    except (OSError, ValueError, AttributeError):
        return
    items = _record_items(state)
    if isinstance(state, dict) and isinstance(state.get('units'), list):
        kept = [i for i in items if not (isinstance(i, dict) and _record_of(i, config_dir))]
        try:
            if kept:
                record_file.write_text(json.dumps({'units': kept}), encoding='utf-8')
            else:
                record_file.unlink()
        except OSError:
            pass
        return
    if any(isinstance(i, dict) and _record_of(i, config_dir) for i in items):
        with contextlib.suppress(OSError):
            record_file.unlink()


def _end_pause(config_dir, raw, targets, systemctl) -> None:
    """O uninstall remove o timer: a pausa dele acaba junto (registro apagado e volta automática cancelada)."""
    for nome, _ in targets:
        try:
            systemctl('stop', f'{nome}-resume.timer')
        except Exception:
            pass
    defaults = get_defaults()
    for paths in (raw.get('paths') if isinstance(raw.get('paths'), dict) else {}, defaults['paths']):
        try:
            arquivo = resolve_under((paths.get('state_files') or {}).get('pause') or defaults['paths']['state_files']['pause'],
                                    expand_path(paths['log_dir']))
        except Exception:
            continue
        Monitor.remove(arquivo)


def cmd_uninstall(config_dir: Path, yes: bool = False) -> int:
    if not IS_LINUX and not _SELFTEST_MODE:  # adaptador: remove tarefa/LaunchAgent; settings/tokens ficam
        try:
            monitor = Monitor(load_config(config_dir), config_dir)
        except Exception:
            monitor = Monitor(get_defaults(), config_dir)
        cfg = monitor.config.get('scheduler') or {}
        if IS_WINDOWS:
            name = str(cfg.get('task_name') or 'server-monitor')
            if not yes:
                print(f'removeria a tarefa agendada "{name}" (settings/tokens em {config_dir} ficam). '
                      'Confirme com: server-monitor uninstall --yes')
                return EXIT_OK
            rc, out, err = Monitor.run_raw(['schtasks', '/Delete', '/TN', name, '/F'], timeout=30)
            print(f'tarefa "{name}" removida.' if rc == 0 else f'nada removido: {(err or out)[:160]}')
            return EXIT_OK if rc == 0 else EXIT_FAIL
        label = str(cfg.get('label') or 'com.iamnexa.server-monitor')
        plist = Path.home() / 'Library' / 'LaunchAgents' / f'{label}.plist'
        if not yes:
            print(f'removeria o LaunchAgent {label} ({plist}); settings/tokens ficam. '
                  'Confirme com: server-monitor uninstall --yes')
            return EXIT_OK
        uid = os.getuid() if hasattr(os, 'getuid') else 0
        Monitor.run_raw(['launchctl', 'bootout', f'gui/{uid}/{label}'], timeout=30)
        plist.unlink(missing_ok=True)
        print(f'LaunchAgent {label} removido.')
        return EXIT_OK
    """Desabilita o timer e remove as unidades systemd — mesmo com settings.json inválido.
    As unidades vêm dos REGISTROS escritos pelo install (espelho units.json em ~/.local/state e em
    /var/lib quando root, install-state em log_dir) e da seção systemd do settings.json cru.
    Só há varredura de diretório (server-monitor*.timer) onde um registro aponta, e cada arquivo varrido
    precisa citar o server-monitor.py no ExecStart. A configuração (settings/tokens) é preservada.
    Só as unidades registradas por ESTA configuração (config_dir anotado no registro a partir da v0.59): as de
    outra configuração do mesmo usuário não são tocadas, nem pela varredura."""
    targets = []  # (unit_name, unit_dir)
    problems, notes = [], []
    raw = {}
    try:
        raw = read_json_file(config_dir / SETTINGS_FILE)
        if not isinstance(raw, dict):
            raw = {}
    except Exception as exc:
        notes.append(f'settings.json ilegível/inválido ({mask_secrets(str(exc))[:100]}); usando os registros do install')

    origens = {}   # (nome, pasta) -> 'registro' (um registro DESTA configuração aponta a unidade) ou 'declarada' (só o settings.json a nomeia)

    def add(name, unit_dir, origem='registro'):
        name = str(name or '').strip()
        directory = Path(str(unit_dir)) if unit_dir else None
        if re.fullmatch(r'[A-Za-z0-9@][A-Za-z0-9_.@-]*', name) and directory and (name, directory) not in targets:
            targets.append((name, directory))
            origens[(name, directory)] = origem

    scan_dirs = set()
    foreign = []  # (nome, pasta) que o registro diz ser de OUTRA configuração do mesmo usuário: não são tocadas
    registradas = []  # (nome, pasta) que os registros DESTA configuração apontam
    registros_lidos = 0  # há algum arquivo de registro legível? então unidade "só declarada" no settings.json não é evidência
    state_dirs = candidate_state_dirs(raw, config_dir)
    for state_dir in state_dirs:
        for record_file in _record_files(state_dir):
            try:
                state = json.loads(record_file.read_text(encoding='utf-8'))
            except (OSError, ValueError, AttributeError):
                continue
            registros_lidos += 1
            for item in _record_items(state):
                if not isinstance(item, dict):
                    continue
                if not _record_of(item, config_dir):   # unidade de outra configuração: nem os arquivos nem o log dela são daqui
                    if item.get('unit_name') and item.get('unit_dir'):
                        foreign.append((str(item['unit_name']).strip(), Path(str(item['unit_dir']))))
                    continue
                add(item.get('unit_name'), item.get('unit_dir'))
                if item.get('unit_dir'):
                    registradas.append((str(item.get('unit_name') or '').strip(), Path(str(item['unit_dir']))))
                if item.get('unit_dir'):
                    scan_dirs.add(Path(str(item['unit_dir'])))
                log_dir = str(item.get('log_dir') or '')
                if log_dir:
                    with contextlib.suppress(OSError, ValueError, AttributeError):
                        prev = json.loads((Path(log_dir) / 'server-monitor-install-state.json').read_text(encoding='utf-8'))
                        for older in _record_items(prev):
                            if isinstance(older, dict) and _record_of(older, config_dir):
                                add(older.get('unit_name'), older.get('unit_dir'))
                                if older.get('unit_dir'):
                                    registradas.append((str(older.get('unit_name') or '').strip(), Path(str(older['unit_dir']))))
    sd = raw.get('systemd') if isinstance(raw.get('systemd'), dict) else {}
    if str(sd.get('unit_name') or '').strip():
        try:
            add(sd.get('unit_name'), expand_path(sd.get('unit_dir') or sd.get('unit_dir')), 'declarada')
        except Exception:
            add(sd.get('unit_name'), None, 'declarada')
    sudo_cmd = str(raw['sudo_command']) if isinstance(raw.get('sudo_command'), str) else str(get_defaults().get('sudo_command') or '')
    systemctl_base = (raw.get('commands') or {}).get('systemctl') if isinstance(raw.get('commands'), dict) else None
    systemctl_base = systemctl_base if systemctl_base not in (None, '') else 'systemctl'

    def systemctl(*args):
        # mesma montagem de Monitor.cmd: commands.systemctl texto ou lista; sudo só quando não é root
        try:
            cmd = (shlex.split(str(systemctl_base)) if isinstance(systemctl_base, str) else [str(x) for x in systemctl_base]) + [str(a) for a in args]
            if euid() != 0 and sudo_cmd:
                cmd = shlex.split(sudo_cmd) + cmd
        except ValueError:
            return 1, 'sudo_command inválido (aspas desbalanceadas)' if euid() != 0 and sudo_cmd else 'commands.systemctl inválido'
        except TypeError:
            return 1, 'commands.systemctl inválido'
        try:  # LC_ALL=C: as mensagens do systemctl chegam em inglês em qualquer idioma do sistema
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, env={**os.environ, 'LC_ALL': 'C', 'LANG': 'C'})
            return proc.returncode, proc.stdout + proc.stderr
        except (OSError, subprocess.SubprocessError) as exc:
            return 127, str(exc)  # o comando nem chegou a rodar

    # varredura: em diretórios apontados por registro, todo server-monitor* é candidato; a posse decide
    for directory in sorted(scan_dirs):
        for pattern in ('server-monitor*.timer', 'server-monitor*.service'):
            try:
                entries = sorted(directory.glob(pattern))
            except OSError:
                continue
            for entry in entries:
                add(entry.stem, directory)
    # unidade registrada por esta config cujos arquivos já sumiram: a rodada anterior removeu e pode ter falhado no daemon-reload
    candidatos = [(n, d) for n, d in registradas if not plain_exists(d / f'{n}.timer') and not plain_exists(d / f'{n}.service')]
    targets = [t for t in targets if t not in foreign]   # a varredura acha, no mesmo diretório, as de outra config: ficam
    # o settings.json NOMEAR a unidade não prova que esta configuração a instalou (uma cópia do modelo aponta para
    # /etc/systemd/system): havendo algum registro legível e nenhum apontando para ela, não toca
    sem_registro = [t for t in targets if origens.get(t) == 'declarada' and registros_lidos]
    targets = [t for t in targets if t not in sem_registro]
    targets = [t for t in targets if any(unit_ownership(*t))]
    sem_registro = [t for t in sem_registro if any(unit_ownership(*t))]
    if sem_registro:
        print('Não tocadas (nomeadas no settings.json, mas nenhum registro diz que esta configuração as instalou): '
              + ', '.join(f'{n} em {d}' for n, d in sem_registro) + ' — para remover à mão: systemctl disable --now <timer>; apague os arquivos; systemctl daemon-reload')
    if foreign:
        print('Não tocadas (o registro diz que são de outra configuração): '
              + ', '.join(f'{nome} em {pasta}' for nome, pasta in dict.fromkeys(foreign)))
    for line in notes:  # nota de settings.json ilegível vale também para o dry-run
        print(f'aviso: {line}', file=sys.stderr)
    if not yes:  # dry-run: nenhuma escrita, nenhum registro apagado
        if targets:
            print('Seriam removidos (nada foi feito; repita com --yes):')
            for name, unit_dir in targets:
                timer_ours, service_ours = unit_ownership(name, unit_dir)
                parts = [f'{name}.{suffix}' for suffix, ours in (('timer', timer_ours), ('service', service_ours)) if ours]
                print(f'  {" / ".join(parts)} em {unit_dir}')
            return EXIT_OK
        print('Nenhuma unidade server-monitor encontrada; nada a remover.', file=sys.stderr)
        return EXIT_OK
    changed = False
    for name, unit_dir in targets:
        timer_ours, service_ours = unit_ownership(name, unit_dir)
        timer_path, service_path = unit_dir / f'{name}.timer', unit_dir / f'{name}.service'
        armed = timer_ours and timer_path.exists()  # há um timer nosso que ainda pode disparar?
        if armed:
            rc, out = systemctl('disable', '--now', f'{name}.timer')
            # O que decide é o retorno do disable: "does not exist"/"not loaded" = o systemd já não conhece a
            # unidade. Qualquer outra falha deixa o timer potencialmente ativo: NADA é apagado desta unidade
            # e os registros ficam para a próxima tentativa.
            text = (out or '').lower()
            armed = not (rc == 0 or 'does not exist' in text or 'not loaded' in text)
            if armed:
                problems.append(f'disable {name}.timer: {out.strip()[:120] or f"rc={rc}, sem saída (o systemctl não disse o motivo)"}')
                continue
        removed = []
        for ours, path in ((timer_ours, timer_path), (service_ours, service_path)):
            if not ours:
                continue
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                problems.append(f'{path}: {exc}')
                continue
            changed = True
            removed.append(path.name)
        if removed:
            notes.append(f'removido: {" / ".join(removed)} em {unit_dir}')
    if changed or candidatos:   # mesmo sem nada removido agora: a rodada anterior pode ter apagado os arquivos e falhado no reload
        rc, out = systemctl('daemon-reload')
        if rc != 0:
            problems.append(f'daemon-reload: {out.strip()[:120] or f"rc={rc}, sem saída"}')
    if not problems:  # os registros só somem quando as unidades foram embora de verdade — e só os DESTA configuração
        for state_dir in state_dirs:
            for record_file in _record_files(state_dir):
                _prune_record(record_file, config_dir)
        _end_pause(config_dir, raw, targets, systemctl)
    for line in problems:
        print(f'aviso: {line}', file=sys.stderr)
    for line in notes:
        print(line)
    if not targets:
        if problems:   # nada a remover agora, mas o daemon-reload repetido falhou: quem chama em lote precisa perceber
            print('Unidades já removidas, mas o daemon-reload NÃO foi feito: veja os avisos acima e repita depois de corrigir. '
                  'Configuração mantida em ' + str(config_dir), file=sys.stderr)
            return EXIT_CONFIG
        print('Nenhuma unidade server-monitor encontrada; nada a remover.', file=sys.stderr)
        return EXIT_OK
    if problems:
        print('Unidades NÃO removidas por completo: veja os avisos acima e repita depois de corrigir. '
              'Configuração mantida em ' + str(config_dir), file=sys.stderr)
        return EXIT_CONFIG
    print('Timer e unidades removidos. Configuração mantida em ' + str(config_dir))
    return EXIT_OK


def candidate_state_dirs(raw, config_dir: Path) -> list:
    """Pastas onde o install-state pode estar (caminho real do log e o padrão de testes)."""
    dirs = []
    defaults = get_defaults()
    for paths in (raw.get('paths') if isinstance(raw.get('paths'), dict) else {}, defaults['paths']):
        try:
            dirs.append(expand_path(paths['log_dir']))
        except Exception:
            continue
    try:
        root_home = Path(pwd.getpwnam('root').pw_dir)
    except KeyError:
        root_home = Path('/root')
    for extra in ((Path('/var/lib/server-monitor'),) if os.geteuid() == 0 else ()) + (
            user_home() / '.local' / 'state' / 'server-monitor', root_home / '.local' / 'state' / 'server-monitor', config_dir):
        dirs.append(extra)
    return list(dict.fromkeys(dirs))


def _secret_paths(node, prefix='') -> list:
    paths = []
    if isinstance(node, dict):
        for key, value in node.items():
            path = f'{prefix}.{key}' if prefix else str(key)
            paths += [path] if is_secret_key(key, path=prefix) else _secret_paths(value, path)
    elif isinstance(node, list):
        for item in node:
            paths += _secret_paths(item, f'{prefix}[{item.get("name")}]' if isinstance(item, dict) and item.get('name') else prefix + '[]')
    return paths


def cmd_validate(config_dir: Path) -> int:
    settings_path = config_dir / SETTINGS_FILE
    problem = settings_problem(settings_path)
    if problem:
        print(f'Erro: {problem}.', file=sys.stderr)
        return EXIT_CONFIG
    warnings = []
    try:
        config, declared, dropped = build_config(config_dir)
        warnings += dropped
    except ConfigError as exc:
        print(f'Configuração INVÁLIDA em {config_dir}:\n{mask_secrets(str(exc))}', file=sys.stderr)
        return EXIT_CONFIG
    errors, more = validate_config(config, config_dir / TOKENS_FILE, declared)
    for warning in warnings + more:
        print(f'aviso: {warning}')
    if errors:
        print('Configuração INVÁLIDA:\n  - ' + '\n  - '.join(mask_secrets(e) for e in errors), file=sys.stderr)
        return EXIT_CONFIG
    enabled = [name for name, section in config['checks'].items() if to_bool(section.get('enabled'), False)]
    print(f'Configuração válida: {config_dir} | checks ativos: {", ".join(enabled) or "nenhum"}')
    note = timer_state_note(config)
    if note:
        print(f'aviso: {note}')
    return EXIT_OK


def timer_state_note(config) -> str:
    """Aviso quando o timer do monitor não está rodando em ciclo (desabilitado, mascarado, parado ou nunca
    instalado). Vazio = ok ou indeterminado."""
    if not IS_LINUX and not _SELFTEST_MODE:  # adaptador: estado do scheduler do SO
        return ''
    base = (config.get('commands') or {}).get('systemctl') or 'systemctl'
    name = str((config.get('systemd') or {}).get('unit_name') or '').strip()
    if not name:
        return ''
    try:
        cmd = (shlex.split(str(base)) if isinstance(base, str) else [str(x) for x in base]) + ['is-enabled', f'{name}.timer']
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20,
                              env={**os.environ, 'LC_ALL': 'C', 'LANG': 'C'})
    except (OSError, ValueError, subprocess.SubprocessError):
        return ''
    out = (proc.stdout + proc.stderr).strip().lower()
    if proc.returncode == 0:
        # habilitado mas parado (stop sem disable): só volta no próximo boot — vale avisar
        try:
            running = subprocess.run(cmd[:-2] + ['is-active', f'{name}.timer'], capture_output=True, text=True, timeout=20,
                                     env={**os.environ, 'LC_ALL': 'C', 'LANG': 'C'})
        except (OSError, ValueError, subprocess.SubprocessError):
            return ''
        if running.returncode != 0 and 'activating' not in (running.stdout + running.stderr).lower():
            return (f'timer {name}.timer está habilitado mas INATIVO (parado): o monitor não roda até o próximo boot; '
                    f'para voltar agora: sudo systemctl start {name}.timer')
        return ''
    if 'not-found' in out or 'does not exist' in out:
        return f'timer {name}.timer não está registrado: rode "sudo server-monitor install"'
    if 'masked' in out:
        return (f'timer {name}.timer está MASCARADO (systemctl mask): o monitor não roda em ciclo; '
                f'para voltar: sudo systemctl unmask {name}.timer && sudo systemctl enable --now {name}.timer')
    return (f'timer {name}.timer está DESABILITADO (pausado): o monitor não roda em ciclo; '
            f'para voltar: sudo {TOOL_NAME} resume (ou sudo systemctl enable --now {name}.timer)')


def system_registry() -> Path:
    """Registro de unidades do sistema: escrito só quando o programa roda como root (o uninstall o lê em qualquer conta)."""
    return Path('/var/lib/server-monitor/units.json')


def boot_time() -> int:
    """(leitura) instante do boot da máquina (tempo unix). 0 = desconhecido."""
    if not IS_LINUX:  # adaptador: agora - uptime
        up = probe_uptime_s()
        return int(time.time() - up) if up else 0
    try:
        for line in Path('/proc/stat').read_text(encoding='utf-8', errors='replace').splitlines():
            if line.startswith('btime '):
                return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return 0


def paused_state(monitor) -> dict:
    """Pausa feita com "server-monitor pause" ainda em vigor (ainda sem resume). Vazio = não pausado por comando.
    Pausa com volta automática (--for) NÃO sobrevive a um reboot: o timer fica só parado e volta com a máquina —
    registro desse tipo posterior ao boot é coisa do passado."""
    state = monitor.read_json(monitor.state_files['pause'], {})
    if not isinstance(state, dict) or not to_int(state.get('since_ts'), 0) or to_int(state.get('resumed_ts'), 0):
        return {}
    if to_int(state.get('until_ts'), 0) and boot_time() > to_int(state.get('since_ts'), 0):
        fatos = timer_facts(monitor)
        return {} if fatos['enabled'] == 'enabled' and fatos['active'] == 'yes' else state   # voltou mesmo? senão a pausa segue
    return state


def need_privilege(monitor, command: str) -> bool:
    """pause/resume/restart mexem no systemd: root ou sudo_command configurado. Sem um nem outro, explica e devolve False."""
    if (not IS_LINUX and not _SELFTEST_MODE) or euid() == 0 or str(monitor.config.get('sudo_command') or '').strip():
        return True
    print(f'"{command}" precisa de root: rode "sudo {TOOL_NAME} {command}"', file=sys.stderr)
    return False


def human_seconds(seconds) -> str:
    """(puro) 45 → '45s'; 3740 → '1h02min'; 90060 → '1d 1h'."""
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f'{seconds}s'
    if seconds < 3600:
        return f'{seconds // 60}min'
    if seconds < 86400:
        return f'{seconds // 3600}h{(seconds % 3600) // 60:02d}min'
    return f'{seconds // 86400}d {(seconds % 86400) // 3600}h'


def parse_duration(text) -> int:
    """(puro) '90s', '45m', '2h', '1d', '1h30m' → segundos. 0 = inválido."""
    match = re.fullmatch(r'(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?', str(text or '').strip())
    if not match or not any(match.groups()):
        return 0
    return sum(int(value or 0) * scale for value, scale in zip(match.groups(), (86400, 3600, 60, 1)))


def timer_facts(monitor) -> dict:
    """(leitura) Estado do timer pelo systemctl da configuração (is-enabled / is-active). '?' = indeterminado
    (systemctl ausente, pendurado ou que não rodou). Saída em inglês (LC_ALL=C), como o timer_state_note."""
    name = str(monitor.config['systemd'].get('unit_name') or '').strip()
    facts = {'enabled': '?', 'active': '?'}
    for key, sub in (('enabled', 'is-enabled'), ('active', 'is-active')):
        rc, out, err = monitor.cmd('systemctl', [sub, f'{name}.timer'], timeout=20, env={**os.environ, 'LC_ALL': 'C', 'LANG': 'C'})
        texto = f'{out} {err}'.strip().lower()
        ausente = any(part in texto for part in ('not-found', 'does not exist', 'could not be found', 'not loaded'))
        if key == 'enabled':
            facts[key] = 'enabled' if rc == 0 else 'not-found' if ausente else 'masked' if 'masked' in texto else 'disabled'
        else:
            facts[key] = 'yes' if rc == 0 else 'masked' if 'masked' in texto else 'not-found' if ausente else 'no'
        if rc in (124, 126, 127):   # pendurou, não existe ou não rodou: não afirma estado nenhum
            facts[key] = '?'
    return facts


def cmd_status(config_dir: Path) -> int:
    """Situação do monitor, sem alterar nada. rc 0 = saudável; 1 = precisa de atenção; 2 = configuração inválida."""
    if not IS_LINUX and not _SELFTEST_MODE:  # adaptador
        return status_platform(config_dir)
    config, declared, _ = build_config(config_dir)
    errors, avisos = validate_config(config, config_dir / TOKENS_FILE, declared)
    monitor = Monitor(config, config_dir)
    name = str(config['systemd'].get('unit_name') or '').strip()
    facts = timer_facts(monitor)
    estado = {'enabled': 'habilitado', 'disabled': 'DESABILITADO', 'masked': 'MASCARADO', 'not-found': 'NÃO registrado'}
    ativo = {'yes': 'ativo', 'no': 'INATIVO'}.get(facts['active'], estado.get(facts['active'], 'indeterminado'))
    telegram_on = to_bool(config['telegram'].get('enabled'), True)
    print(f'{TOOL_NAME} {APP_VERSION} | {config["host"].get("label") or socket.gethostname().split(".")[0]} | config: {config_dir}')
    print(f'timer {name}.timer: {estado.get(facts["enabled"], "indeterminado")} e {ativo}')
    pause = paused_state(monitor)
    registro = monitor.read_json(monitor.state_files['pause'], {})
    if pause:
        ate = to_int(pause.get('until_ts'), 0)
        if ate and ate < time.time():   # a volta automática não aconteceu (reboot antes do prazo com o timer desligado)
            depois = f'; a volta automática era para {pause.get("until")} e NÃO aconteceu (a máquina reiniciou?)'
        elif ate:
            depois = f'; volta sozinho em {pause.get("until")} (um reboot na máquina também encerra a pausa)'
        elif pause.get('mode') == 'stop':
            depois = '; sem volta automática: um reboot da máquina encerra a pausa (o monitor volta com ela)'
        else:
            depois = ' (sobrevive a reboot)'
        if facts['enabled'] == 'enabled' and facts['active'] == 'yes':
            depois += ' — o timer já está religado: a pausa vale só até o próximo ciclo'
        print(f'pausado desde {pause.get("since")}' + (f' (motivo: {pause.get("reason")})' if pause.get('reason') else '')
              + depois + f'; para encerrar agora: sudo {TOOL_NAME} resume')
    elif isinstance(registro, dict) and registro.get('until_ts') and not to_int(registro.get('resumed_ts'), 0):
        print('a pausa com volta automática terminou com um reboot da máquina: o timer voltou com ela; nada a fazer')
    last = monitor.read_json(monitor.state_files['last_run'], {})
    if isinstance(last, dict) and last.get('ended'):
        print(f'último ciclo: {last.get("ended")} {last.get("status")}'
              + (f' | {last.get("first_failure")}' if last.get('first_failure') else '') + f' | telegram={last.get("telegram")}')
    else:
        print(f'último ciclo: desconhecido (nenhum estado gravado; "sudo {TOOL_NAME} restart" dispara um agora)')
    pendente = monitor.read_json(monitor.state_files['undelivered'], {})
    pendente = pendente if isinstance(pendente, dict) else {}
    perdidos = to_int(pendente.get('count'), 0)
    if perdidos > 0:
        print(f'alertas que NÃO chegaram ao Telegram: {perdidos} (de {pendente.get("first")} a {pendente.get("last")})'
              + ('' if telegram_on else ' — o Telegram está desligado na configuração; o aviso sai quando ele voltar'))
    if pendente.get('gap'):
        print(f'aviso de ausência ainda não entregue: {pendente.get("gap")}'
              + ('' if telegram_on else ' — o Telegram está desligado: não há como entregar; sai da pendência no próximo ciclo, sem aviso'))
    print('configuração: ' + (f'INVÁLIDA ({len(errors)} erro(s)); rode validate' if errors
                               else 'válida' + (f' ({len(avisos)} aviso(s))' if avisos else '')))
    pendencias = telegram_on and (perdidos > 0 or bool(pendente.get('gap')))   # sem canal não há pendência que se possa entregar
    saudavel = (facts['enabled'] == 'enabled' and facts['active'] == 'yes' and not pause and not errors and not pendencias
                and isinstance(last, dict) and last.get('status') == 'OK')
    print('situação: ' + ('SAUDÁVEL' if saudavel else 'PRECISA DE ATENÇÃO'))
    return EXIT_CONFIG if errors else EXIT_OK if saudavel else EXIT_FAIL


def cmd_pause(monitor, args) -> int:
    """Desliga o timer (nenhum ciclo, restart ou alerta) e registra a pausa: install e --update passam a não religar.
    Sem --for: DESABILITA o timer — a pausa sobrevive a reboot. Com --for: o timer continua habilitado, só PARADO (um
    reboot encerra a pausa: o monitor volta com a máquina) e systemd-run agenda a volta. Tudo o que dá errado é dito e
    o registro descreve o estado REAL do timer: sem volta agendada vira pausa comum (timer desabilitado); se nem der
    para desabilitar, a pausa vale só até um reboot. Pausa nova cancela a volta de uma pausa anterior. Nada é tocado
    enquanto a validação não passar."""
    if not IS_LINUX and not _SELFTEST_MODE:  # adaptador: stop = desabilita a tarefa/LaunchAgent
        return scheduler_control(monitor, 'stop', args)
    name = str(monitor.config['systemd'].get('unit_name') or '').strip()
    if not need_privilege(monitor, 'pause'):
        return EXIT_FAIL
    until_ts, segundos = 0, 0
    if getattr(args, 'for_', None) is not None:   # "--for ''" é pedido e inválido: não vira pausa comum em silêncio
        segundos = parse_duration(args.for_)
        if segundos <= 0 or segundos > MAX_PAUSE_SECONDS:   # nada foi tocado: a volta agendada antes, se houver, continua valendo
            print(f'--for inválido ({args.for_!r}): use 90s, 45m, 2h, 1d ou 1h30m (até 365d)', file=sys.stderr)
            return EXIT_CONFIG
        until_ts = int(time.time()) + segundos
    if until_ts:   # --for: ANTES de qualquer coisa o timer tem que ficar HABILITADO (só parado) — é isso que faz a máquina
        rc, out, err = monitor.cmd('systemctl', ['enable', f'{name}.timer'], privileged=True)   # voltar a monitorar depois de um reboot
        if rc != 0:   # não conseguiu garantir: não promete uma volta que o reboot não vai cumprir — e não toca em mais nada
            print(f'Erro ao habilitar {name}.timer: {(err or out).strip() or f"rc={rc}"} — nada foi alterado; '
                  f'use "pause" sem --for', file=sys.stderr)
            return EXIT_FAIL
    modo = 'stop' if until_ts else 'disable'
    rc, out, err = monitor.cmd('systemctl', [modo, '--now', f'{name}.timer'], privileged=True)
    if rc != 0:
        detalhe = (err or out).strip() or f'rc={rc}'
        anterior = monitor.read_json(monitor.state_files['pause'], {})
        aberta = isinstance(anterior, dict) and to_int(anterior.get('since_ts'), 0) and not to_int(anterior.get('resumed_ts'), 0)
        if until_ts and aberta and anterior.get('mode') == 'disable':
            # havia uma pausa comum (timer desabilitado) e o --for acabou de habilitar o timer: devolve o estado de antes
            rc_volta, _, err_volta = monitor.cmd('systemctl', ['disable', '--now', f'{name}.timer'], privileged=True)
            print(f'Erro ao parar {name}.timer: {detalhe} — ' + ('a pausa anterior (sem volta automática) continua valendo'
                  if rc_volta == 0 else f'NÃO consegui desabilitar o timer de volta ({(err_volta or "").strip()[:80]}): confira com systemctl status {name}.timer'),
                  file=sys.stderr)
        elif aberta:
            # pausa --for anterior: nem o timer nem a volta que estava agendada foram tocados — o registro anterior continua verdadeiro
            print(f'Erro ao {"parar" if until_ts else "desligar"} {name}.timer: {detalhe} — a pausa anterior (volta sozinho em '
                  f'{anterior.get("until") or "?"}) não foi alterada', file=sys.stderr)
        else:
            print(f'Erro ao {"parar" if until_ts else "desligar"} {name}.timer: {detalhe} — o monitor NÃO foi pausado', file=sys.stderr)
        return EXIT_FAIL
    # o timer está parado (ou desabilitado): só AGORA a volta agendada por uma pausa --for anterior é cancelada — antes
    # disso, uma falha acima deixaria a pausa anterior sem volta, com o registro ainda prometendo "volta sozinho em X"
    monitor.cmd('systemctl', ['stop', f'{name}-resume.timer'], privileged=True)   # pode não existir: não é erro
    agendado = False
    if until_ts:
        rc, out, err = monitor.cmd('systemd-run', ['--on-active', f'{segundos}s', '--unit', f'{name}-resume',
                                                   '--description', f'volta do {TOOL_NAME}', '--quiet',
                                                   sys.executable, SCRIPT_PATH, '--config-dir', str(monitor.config_dir), 'resume'], privileged=True)
        agendado = rc == 0
        if not agendado:   # sem volta automática: vira pausa comum — senão um reboot traria o monitor de volta no meio da manutenção
            rc_dis, out_dis, err_dis = monitor.cmd('systemctl', ['disable', '--now', f'{name}.timer'], privileged=True)
            until_ts = 0   # não há volta agendada: o registro não promete data nenhuma
            if rc_dis == 0:
                modo = 'disable'
                print(f'aviso: não consegui agendar a volta automática ({(err or out).strip()[:120]}): '
                      f'a pausa ficou SEM volta (sobrevive a reboot) — rode "sudo {TOOL_NAME} resume" na mão')
            else:
                print(f'aviso: não consegui agendar a volta automática ({(err or out).strip()[:120]}) nem desabilitar o timer '
                      f'({(err_dis or out_dis or "").strip()[:120]}): a pausa vale só até um REBOOT da máquina (que traz o '
                      f'monitor de volta) — pause de novo depois dele, ou rode "sudo {TOOL_NAME} resume" na mão')
    agora = monitor.now()
    motivo = str(getattr(args, 'motivo', None) or '').strip()[:200]
    state = {'since_ts': int(time.time()), 'since': agora.isoformat(), 'reason': motivo, 'until_ts': until_ts,
             'until': datetime.fromtimestamp(until_ts, tz=agora.tzinfo).isoformat() if until_ts else '', 'mode': modo}
    monitor.write_json(monitor.state_files['pause'], state)
    if until_ts:
        volta = f'; volta sozinho em {state["until"]} (um reboot na máquina também encerra a pausa)'
    elif modo == 'stop':
        volta = '; sem volta automática: um reboot da máquina ENCERRA a pausa (o monitor volta com ela)'
    else:
        volta = ' (sem volta automática; sobrevive a reboot)'
    print(f'{TOOL_NAME} pausado desde {agora:%Y-%m-%d %H:%M:%S}' + (f' (motivo: {motivo})' if motivo else '') + volta
          + f'. Nenhum ciclo, restart ou alerta até "sudo {TOOL_NAME} resume" (ou sudo systemctl enable --now {name}.timer); '
            'install e --update NÃO religam o timer enquanto estiver pausado.')
    return EXIT_OK if (agendado or not segundos) else EXIT_FAIL   # --for pedido e não agendado: a pausa vale, mas é atenção


def cmd_resume(monitor) -> int:
    """Religa o timer depois de um pause e cancela a volta automática, se houver. O registro da pausa só é fechado
    quando o timer realmente voltou."""
    if not IS_LINUX and not _SELFTEST_MODE:  # adaptador: start = habilita + dispara um ciclo
        return scheduler_control(monitor, 'start')
    name = str(monitor.config['systemd'].get('unit_name') or '').strip()
    if not need_privilege(monitor, 'resume'):
        return EXIT_FAIL
    monitor.cmd('systemctl', ['stop', f'{name}-resume.timer'], privileged=True)   # pode não existir: não é erro
    rc, out, err = monitor.cmd('systemctl', ['enable', '--now', f'{name}.timer'], privileged=True)
    if rc != 0:
        print(f'Erro ao religar {name}.timer: {(err or out).strip() or f"rc={rc}"}', file=sys.stderr)
        return EXIT_FAIL
    registro = monitor.read_json(monitor.state_files['pause'], {})
    if isinstance(registro, dict) and to_int(registro.get('since_ts'), 0) and not to_int(registro.get('resumed_ts'), 0):
        monitor.write_json(monitor.state_files['pause'], dict(registro, resumed_ts=int(time.time()), resumed=monitor.now().isoformat()))
        print(f'{TOOL_NAME} religado: {name}.timer ativo. A pausa ficou registrada: a ausência não gera aviso.')
    else:
        print(f'{TOOL_NAME} religado: {name}.timer ativo.')
    return EXIT_OK


def cmd_restart(monitor) -> int:
    """Dispara um ciclo agora (systemctl start no service). O service é Type=oneshot: o systemctl start
    espera o ciclo terminar; o `status` logo depois já mostra o resultado."""
    if not IS_LINUX and not _SELFTEST_MODE:  # adaptador: restart = um ciclo agora, em primeiro plano
        return scheduler_control(monitor, 'restart')
    name = str(monitor.config['systemd'].get('unit_name') or '').strip()
    if not need_privilege(monitor, 'restart'):
        return EXIT_FAIL
    rc, out, err = monitor.cmd('systemctl', ['start', f'{name}.service'], privileged=True)
    if rc != 0:
        print(f'Erro ao disparar {name}.service: {(err or out).strip() or f"rc={rc}"}', file=sys.stderr)
        return EXIT_FAIL
    print(f'ciclo disparado ({name}.service); veja o resultado em: journalctl -u {name}.service -n 20'
          + ('. O monitor está pausado: este ciclo é avulso, o timer continua desligado.' if paused_state(monitor) else ''))
    return EXIT_OK


def cmd_ensure(config_dir: Path) -> int:
    settings_path, tokens_path = config_dir / SETTINGS_FILE, config_dir / TOKENS_FILE
    problem = settings_problem(settings_path)
    if problem:
        raise ConfigError(problem + '.')
    settings = read_json_file(settings_path)
    if not isinstance(settings, dict):
        raise ConfigError(f'{settings_path}: deve conter um objeto JSON')
    tokens = read_json_file(tokens_path) if tokens_path.is_file() else {}
    if not isinstance(tokens, dict):
        raise ConfigError(f'{tokens_path}: deve conter um objeto JSON; corrija antes de rodar ensure')
    skipped = []
    clean, secrets = split_secrets(settings, skipped=skipped)
    if skipped:
        raise ConfigError('Nada foi movido. Adicione "name" aos itens destas listas antes de pôr credenciais neles: '
                          + ', '.join(sorted(set(skipped))))
    duplicates = _duplicate_names(settings)
    if duplicates:
        raise ConfigError('Nada foi movido. "name" duplicado em ' + ', '.join(duplicates)
                          + '; a credencial iria para o item errado')
    if isinstance(secrets, dict):
        secrets = _drop_empty_secrets(secrets) or None
    # valida o resultado ANTES de gravar qualquer coisa
    new_tokens = deep_merge(tokens, secrets or {}) if secrets else tokens
    errors = validate_candidate(config_dir, clean, new_tokens)
    if errors:
        raise ConfigError('Nada foi movido; a configuração resultante seria inválida:\n  - ' + '\n  - '.join(errors))
    if not secrets:
        print('settings.json sem credenciais; nada a mover.')
        return EXIT_OK
    both = sorted(set(_secret_paths(secrets)) & set(_secret_paths(tokens if isinstance(tokens, dict) else {})))
    for path in both:
        print(f'aviso: credencial em settings.json e tokens.json ({path}); a de settings.json passará a valer', file=sys.stderr)
    backup_comments(settings_path)
    if tokens_path.exists():
        shutil.copy2(tokens_path, tokens_path.with_name(tokens_path.name + '.bak'))
        os.chmod(tokens_path.with_name(tokens_path.name + '.bak'), SECRET_MODE)
    write_json_file(tokens_path, new_tokens, SECRET_MODE)
    write_json_file(settings_path, clean, FILE_MODE)
    print(f'Credenciais movidas de settings.json para {tokens_path}: {", ".join(_secret_paths(secrets))}')
    return EXIT_OK


def cmd_migrate(config_dir: Path, args) -> int:
    source = expand_path(args.source)
    old = read_json_file(source)
    if not isinstance(old, dict):
        raise ConfigError(f'{source}: deve conter um objeto JSON')
    settings, tokens = migrate_legacy(old, args)
    targets = ((config_dir / SETTINGS_FILE, settings, FILE_MODE), (config_dir / TOKENS_FILE, tokens, SECRET_MODE))
    if args.dry_run:
        declared = deep_merge(get_defaults(), resolve_env_refs(settings))
        errors, _ = validate_config(deep_merge(declared, secrets_only(resolve_env_refs(tokens))[0], append_new=False), None, declared)
        legacy = legacy_state_file(settings, source)
        destino = effective_log_dir(settings)
        if legacy is None:
            restart_state = f'{LEGACY_STATE_FILE} não encontrado; o contador de retries recomeça em zero'
        elif not writable_target(destino):
            restart_state = (f'ENCONTRADO em {legacy}, mas NÃO será convertido: sem permissão de escrita em {destino} '
                             '— rode com sudo; sem a conversão, o contador recomeça em zero')
        elif not writable_target(legacy.parent):
            restart_state = (f'será convertido de {legacy} para db-restart-state.json em {destino}, mas o arquivo antigo NÃO '
                             'poderá ser removido (a pasta dele é somente leitura) — apague-o à mão depois, para não confundir')
        else:
            restart_state = f'será convertido de {legacy} para db-restart-state.json em {destino}; o arquivo antigo será removido'
        print(json.dumps({'settings': mask_secrets(settings), 'tokens': mask_secrets(tokens),
                          'restart_state': restart_state, 'errors': errors}, indent=2, ensure_ascii=False))
        return EXIT_OK if not errors else EXIT_CONFIG
    for path, _, _ in targets:
        if path.exists() and not args.force:
            raise ConfigError(f'{path} já existe (use --force para sobrescrever)')
    errors, _ = validate_config(deep_merge(deep_merge(get_defaults(), resolve_env_refs(settings)),
                                             secrets_only(resolve_env_refs(tokens))[0], append_new=False), None, None)
    if errors:
        raise ConfigError('Nada foi gerado; o resultado da migração seria inválido:\n  - ' + '\n  - '.join(errors))
    ensure_dir(config_dir)
    for path, data, mode in targets:
        if path.exists():
            backup_comments(path)
            shutil.copy2(path, path.with_name(path.name + '.bak'))
            os.chmod(path.with_name(path.name + '.bak'), SECRET_MODE)
        write_json_file(path, data, mode)
        print(f'Gerado: {path}')
    state = migrate_legacy_state(settings, source)
    rc = cmd_validate(config_dir)
    if state in ('error', 'invalid'):   # a configuração foi migrada, mas o contador de restart não: rc!=0 para quem roda em lote perceber
        print(f'Configuração gerada em {config_dir}, mas o estado de restart NÃO foi convertido (veja o aviso): ' + (
              'rode com sudo e repita com --force' if state == 'error' else 'corrija o arquivo antigo e repita com --force')
              + ' — sem isso o contador de retries do auto_restart recomeça em zero', file=sys.stderr)
        return EXIT_CONFIG
    return rc


LEGACY_STATE_FILE = 'mariadb-restart-state.json'


def legacy_state_file(settings, source=None):
    """Onde está o mariadb-restart-state.json antigo: primeiro ao lado do JSON antigo (source), depois na
    pasta do log antigo (full_path, que vira paths.log_dir). None = não encontrado."""
    candidates = []
    if source is not None:
        candidates.append(Path(source).parent / LEGACY_STATE_FILE)
    log_dir = (settings.get('paths') or {}).get('log_dir')
    if log_dir:
        candidates.append(expand_path(log_dir) / LEGACY_STATE_FILE)
    return next((path for path in candidates if plain_is_file(path)), None)


def writable_target(path) -> bool:
    """(puro) Dá para gravar em `path` — ou para criá-lo? Olha a pasta mais próxima que já existe."""
    current = str(path)
    while not os.path.exists(current):
        parent = os.path.dirname(current)
        if parent == current:
            return False
        current = parent
    return os.access(current, os.W_OK)


def effective_log_dir(settings) -> Path:
    """Onde o programa guarda o estado depois da migração: paths.log_dir convertido ou, se o JSON antigo não
    tinha full_path, o log_dir padrão do modelo (é o que o programa passa a usar)."""
    return expand_path((settings.get('paths') or {}).get('log_dir') or get_defaults()['paths']['log_dir'])


def migrate_legacy_state(settings, source=None):
    """Converte o estado de restart do antigo (chave host:database) para o novo (host:port/database) em
    paths.log_dir — ou no log_dir padrão, quando o JSON antigo não tinha full_path — e remove o arquivo
    antigo. Sem o arquivo, o contador de retries recomeça em zero (avisa). Sem permissão de escrita, avisa e
    NÃO remove o arquivo antigo."""
    legacy = legacy_state_file(settings, source)
    if legacy is None:
        print(f'aviso: estado de restart antigo ({LEGACY_STATE_FILE}) não encontrado; o contador de retries '
              'do auto_restart recomeça em zero', file=sys.stderr)
        return 'missing'
    log_dir = effective_log_dir(settings)
    try:
        data = json.loads(legacy.read_text(encoding='utf-8'))
        targets = ((settings.get('checks') or {}).get('Databases') or {}).get('targets') or []
        port_by_host = {t.get('host'): to_int(t.get('port'), 3306) for t in targets}
        converted = {f'{host}:{port_by_host.get(host.rsplit(":", 1)[0], 3306)}/{db}': value
                     for key, value in data.items() for host, db in [key.rsplit(':', 1)]}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        print(f'aviso: estado de restart antigo ({legacy.name}) não convertido ({exc}); contador recomeça em zero', file=sys.stderr)
        return 'invalid'
    target = log_dir / 'db-restart-state.json'
    try:
        ensure_dir(log_dir)
        write_json_file(target, converted, 0o640)
    except (OSError, ConfigError) as exc:   # ensure_dir levanta ConfigError quando não consegue criar a pasta
        print(f'aviso: estado de restart NÃO convertido ({exc}): sem permissão de escrita em {log_dir}; o arquivo '
              f'antigo foi mantido e o contador recomeça em zero — rode com sudo e repita o migrate com --force', file=sys.stderr)
        return 'error'
    try:
        legacy.unlink()   # só depois que o novo foi gravado
    except OSError as exc:
        print(f'aviso: estado de restart convertido para {target}, mas o arquivo antigo ({legacy}) não pôde ser '
              f'removido ({exc}); apague-o à mão para não confundir uma próxima migração', file=sys.stderr)
        return 'converted'
    print(f'Estado de restart convertido para {target}; o arquivo antigo ({legacy}) foi removido.')
    return 'converted'


def migrate_legacy(old: dict, args) -> tuple:
    """Converte o server-monitor.json antigo em (settings, tokens). Valores que
    antes estavam no código (porta 3306, comando de restart, endpoint do
    WhatsApp...) são materializados aqui para preservar o comportamento."""
    settings, tokens, checks = {}, {}, {}
    flag = to_bool

    host = {}
    if args.host_label:
        host['label'] = args.host_label
    # no antigo, timezone ausente significava UTC
    host['timezone'] = old.get('timezone', 0)
    settings['host'] = host

    interval = to_float(old.get('interval_seconds'), None)
    if interval is None and old.get('interval_minutes') is not None:
        interval = to_float(old.get('interval_minutes'), 120) * 60.0
    if interval is None and old.get('interval_hours') is not None:
        interval = to_float(old.get('interval_hours'), None)
        interval = interval * 3600.0 if interval is not None else None
    settings['interval_seconds'] = interval if interval is not None else 7200  # default do legado

    old_tg = old.get('telegram') if isinstance(old.get('telegram'), dict) else {}
    full_path = str(old.get('full_path') or old_tg.get('full_path') or '').strip()
    if full_path:
        settings['paths'] = {'log_dir': str(Path(full_path).parent), 'history_file': Path(full_path).name}
    tg = {}
    if 'send_ok' in old_tg:
        tg['send_ok'] = to_bool(old_tg['send_ok'], False)
    if 'send_every' in old_tg:
        tg['send_every'] = to_int(old_tg['send_every'], 0)

    def pick(key):
        return old[key] if key in old else old_tg.get(key)

    llc = {new: to_int(pick(key), 0) for key, new in (
        ('interval_hours_check_log_lines', 'interval_hours'), ('check_starting_at', 'starting_at'),
        ('log_max_lines', 'max_lines'), ('last_log_lines_to_cut', 'cut_lines')) if pick(key) is not None}
    if llc:
        tg['log_lines_check'] = llc
    if tg:
        settings['telegram'] = tg
    if old_tg.get('token') or old_tg.get('chat_id'):
        tokens['telegram'] = {k: str(old_tg.get(k) or '') for k in ('token', 'chat_id')}

    def section(key):
        return old.get(key) if isinstance(old.get(key), dict) else {}

    if 'CheckSystemD' in old:
        units = []
        for unit in section('CheckSystemD').get('units') or []:
            if not isinstance(unit, dict) or not unit.get('name'):
                continue
            # no antigo, expected inactive/false/0/off significava "não verificar"
            unit = dict(unit)
            if str(unit.get('expected', '')).strip().lower() in FALSE_WORDS:
                unit.pop('expected', None)
                unit['enabled'] = False
            unit.setdefault('expected', '*')  # no legado, unidade sem expected nunca falhava
            units.append(unit)
        checks['SystemD'] = {'enabled': flag(section('CheckSystemD').get('enabled')), 'units': units}
    if 'AllowPortsApps' in old:
        checks['Ports'] = {'enabled': flag(section('AllowPortsApps').get('enabled')), 'rules': section('AllowPortsApps').get('rules') or []}
    if 'CheckCPU' in old:
        rules = []
        for rule in section('CheckCPU').get('units') or []:
            if isinstance(rule, dict):
                rules.append({'max_percent': rule.get('maxCPU', rule.get('max_percent', 20)), 'repeat': rule.get('repeat', 3),
                              'every_seconds': rule.get('every', rule.get('every_seconds', 10))})
        checks['CPU'] = {'enabled': flag(section('CheckCPU').get('enabled')), 'rules': rules}
    if 'DiskSpaceLeft' in old:
        disk = section('DiskSpaceLeft')
        checks['Disk'] = {'enabled': flag(disk.get('enabled')), 'min_free_gb': disk.get('Absolute', 50),
                          'min_free_percent': disk.get('Relative', 20), 'paths': ['/']}
    if 'CheckDuplicateProcesses' in old:
        checks['DuplicateProcesses'] = {'enabled': flag(section('CheckDuplicateProcesses').get('enabled')),
                                        'processes': section('CheckDuplicateProcesses').get('processes') or {}}
    if 'RestartLoops' in old:
        loops = dict(old['RestartLoops']) if isinstance(old['RestartLoops'], dict) else {}
        loops['enabled'], loops['auto_disable'] = flag(loops.get('enabled')), to_bool(loops.get('auto_disable'), True)
        checks['RestartLoops'] = loops
    if isinstance(old.get('checks'), list):
        items = []
        for n, legacy_item in enumerate(old['checks']):
            if not isinstance(legacy_item, dict):
                continue
            item = {k: v for k, v in legacy_item.items() if k in CUSTOM_ITEM_KEYS and v is not None}
            item.setdefault('name', item.get('label') or f'check-{n}')
            item.setdefault('enabled', False)
            item['type'] = str(item.get('type') or '').lower()
            items.append(item)
        checks['Custom'] = {'enabled': True, 'items': items}

    targets, secrets, http_items = [], [], []
    if 'CheckMariaDB' in old:
        mdb, on = section('CheckMariaDB'), flag(section('CheckMariaDB').get('enabled'))
        name = f"mariadb-{mdb.get('host', 'db')}"
        targets.append({'name': name, 'enabled': on, 'host': mdb.get('host', ''), 'port': 3306, 'database': mdb.get('database', ''),
                        'tcp_check': True, 'queries': [{'sql': 'SELECT 1', 'name': 'alive'}],
                        'auto_restart': {'enabled': True, 'max_retries': to_int(mdb.get('max_retries'), 2),
                                         'retry_delay_seconds': to_int(mdb.get('retry_delay'), 10),
                                         'command': 'systemctl restart mariadb && systemctl status mariadb --no-pager | head -3',
                                         'ssh': {'host': mdb.get('ssh_host') or mdb.get('host', ''), 'user': mdb.get('ssh_user', 'root'),
                                                 'port': 22, 'auth': 'password', 'options': ['StrictHostKeyChecking=accept-new', 'ConnectTimeout=5']}}})
        targets[-1]['user'] = mdb.get('user', '')
        secrets.append({'name': name, 'password': mdb.get('password', ''),
                        'auto_restart': {'ssh': {'password': mdb.get('ssh_password', '')}}})
        if not mdb.get('ssh_password'):
            targets[-1]['auto_restart']['enabled'] = False
            print('aviso: CheckMariaDB sem ssh_password no arquivo antigo; auto_restart migrado DESATIVADO '
                  '(adicione a senha em tokens.json e ligue auto_restart.enabled)', file=sys.stderr)
    if 'CheckWhatsApp' in old:
        wa, on = section('CheckWhatsApp'), flag(section('CheckWhatsApp').get('enabled'))
        base_url = str(wa.get('base_url') or '').rstrip('/')
        if base_url:
              http_items.append({'name': 'WhatsApp bridge WS', 'enabled': on, 'url': f'{base_url}/api/ws', 'ok_codes': [101],
                               'http_version': '1.1', 'resolve_public': False, 'default_headers': False,
                               'headers': {'Upgrade': 'websocket', 'Connection': 'Upgrade'}})
        checks.setdefault('SystemD', {'enabled': False, 'units': []})['units'].append(
            {'name': 'reservas-wa-ws', 'expected': 'active', 'enabled': on})
        creds = {}
        try:
            content = Path(str(wa.get('db_env') or '')).read_text(encoding='utf-8')
            for key, label in (('host', 'Host'), ('database', 'MySQL'), ('user', 'User'), ('password', 'Pass')):
                match = re.search(rf'{label}:\s*(\S+)', content)
                creds[key] = match.group(1) if match else ''
        except OSError:
            creds = {}
        if all(creds.get(k) for k in ('host', 'database', 'user')):
            targets.append({'name': 'whatsapp-inbox', 'enabled': on, 'host': creds['host'], 'port': 3306,
                            'database': creds['database'], 'tcp_check': False,
                            'queries': [{'sql': 'SELECT COUNT(*) FROM reservas_whatsapp_inbox WHERE processed_at IS NULL '
                                               'AND created_at < DATE_SUB(NOW(), INTERVAL 5 MINUTE)',
                                         'name': 'inbox', 'max': 0, 'message': 'WHATSAPP WS: {value} MSG NÃO PROCESSADAS (>5MIN)'}]})
            targets[-1]['user'] = creds['user']
            secrets.append({'name': 'whatsapp-inbox', 'password': creds.get('password', '')})
        else:
            print('aviso: CheckWhatsApp.db_env sem credenciais legíveis; query do inbox não migrada', file=sys.stderr)
    # checks que o script antigo tinha fixos no código (não no JSON): materializados DESATIVADOS
    legacy_units = {'caddy.service': 'active', 'AdGuardHome.service': None, 'cloudflared.service': 'active',
                    'kea-dhcp4-server.service': None, 'server-monitor.service': '*', 'server-monitor.timer': 'active'}
    checks.setdefault('SystemD', {'enabled': False, 'units': []})
    known = {u.get('name') for u in checks['SystemD']['units']}
    for unit, expected in legacy_units.items():
        if unit not in known:
            checks['SystemD']['units'].append({'name': unit, 'enabled': False} if expected is None
                                               else {'name': unit, 'expected': expected, 'enabled': False})
    http_items[0:0] = [
        {'name': 'AdGuard HTTPS', 'url': 'https://adguard.stationunreal.com.br/', 'ok_codes': [200, 202, 204, 301, 302, 303, 307, 308],
         'skip_unless_active': 'AdGuardHome.service', 'enabled': False},
        {'name': 'AdGuard HTTP (22513)', 'url': 'http://127.0.0.1:22513/', 'ok_codes': [200, 301, 302],
         'skip_unless_active': 'AdGuardHome.service', 'enabled': False},
        {'name': 'GPT placeholder', 'url': 'https://gpt.stationunreal.com.br/', 'ok_codes': [200], 'enabled': False}]
    checks['UFW'] = {'enabled': False, 'expected_rules': ['22/tcp ALLOW 192.0.2.0/24', '22513/tcp LIMIT 192.0.2.0/24',
                                                           '22526/tcp ALLOW 192.0.2.0/24']}
    print('aviso: checks fixos do script antigo (HTTP AdGuard/GPT, unidades systemd, UFW) migraram DESATIVADOS; '
          'ative os que fazem sentido nesta máquina', file=sys.stderr)
    if targets:
        checks['Databases'] = {'enabled': any(to_bool(t.get('enabled'), True) for t in targets), 'targets': targets}
        tokens['checks'] = {'Databases': {'targets': secrets}}
    if http_items:
        checks['HTTP'] = {'enabled': any(to_bool(i.get('enabled'), True) for i in http_items), 'items': http_items}
    if checks:
        settings['checks'] = checks
    notify = {}
    if args.notify_user:
        notify['users'] = list(args.notify_user)
    if args.ack_script:
        notify['ack_script'] = args.ack_script
    if notify:
        settings['terminal_notify'] = notify
    return settings, tokens


def notify_without_config(config_dir: Path, message: str) -> None:
    """Aviso mínimo quando a própria configuração impede o monitor de rodar:
    lê só as credenciais do Telegram direto dos arquivos, sem validar nada.
    A mesma mensagem só é reenviada quando muda (marcador apagado após um run válido)."""
    digest = hashlib.sha256(message.encode('utf-8')).hexdigest()
    marker = config_dir / '.last-config-error'
    try:
        try:
            alt = Path(tempfile.gettempdir()) / f'{TOOL_NAME}-last-config-error-{hashlib.sha256(str(config_dir).encode()).hexdigest()[:12]}'
            for candidate in (marker, alt):
                if candidate.is_file() and candidate.read_text(encoding='utf-8').strip() == digest:
                    return
        except OSError:
            pass
        tg = {}
        for name in (TOKENS_FILE, SETTINGS_FILE):  # tokens primeiro: é onde as credenciais devem estar
            path = config_dir / name
            if not path.is_file():
                continue
            try:
                data = json.loads(strip_jsonc(path.read_text(encoding='utf-8', errors='replace')))
            except (OSError, ValueError):
                continue  # arquivo inválido: tenta o próximo
            if isinstance(data, dict) and isinstance(data.get('telegram'), dict):
                for key in ('token', 'chat_id', 'api_url', 'enabled', 'message_prefix', 'timeout_seconds'):
                    if isinstance(data['telegram'].get(key), (str, bool, int)):
                        tg.setdefault(key, data['telegram'][key])
        tg = resolve_env_refs(tg)
        token, chat_id = str(tg.get('token') or ''), str(tg.get('chat_id') or '')
        if not token or not chat_id or not to_bool(tg.get('enabled'), True):
            return
        label_value = ''
        try:
            host_section = json.loads(strip_jsonc((config_dir / SETTINGS_FILE).read_text(encoding='utf-8', errors='replace'))).get('host')
            label_value = str(host_section.get('label') or '') if isinstance(host_section, dict) else ''
        except (OSError, ValueError, AttributeError):
            pass
        label = str(tg.get('message_prefix') or '').replace('{host}', label_value or socket.gethostname().split('.')[0])
        url = f"{str(tg.get('api_url') or get_defaults()['telegram']['api_url']).rstrip('/')}/bot{token}/sendMessage"
        payload = json.dumps({'chat_id': chat_id, 'text': telegram_clip(label + message)}).encode('utf-8')
        request = Request(url, data=payload, headers={'Content-Type': 'application/json'}, method='POST')
        with urlopen(request, timeout=max(1, to_int(tg.get('timeout_seconds'), 10))) as response:
            body = json.loads(response.read().decode('utf-8', 'replace'))
        if not body.get('ok'):
            return
        try:
            fd, tmp = tempfile.mkstemp(prefix='.last-config-error.', dir=config_dir)
        except OSError:  # pasta de config somente leitura: marcador em /tmp
            marker = Path(tempfile.gettempdir()) / f'{TOOL_NAME}-last-config-error-{hashlib.sha256(str(config_dir).encode()).hexdigest()[:12]}'
            fd, tmp = tempfile.mkstemp(prefix=f'.{TOOL_NAME}-last-config-error.')
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write(digest)
        os.chmod(tmp, SECRET_MODE)
        os.replace(tmp, marker)
    except Exception:
        pass  # sem configuração válida, o melhor possível é o stderr (journal)


def cmd_selftest() -> int:
    """Testes das funções puras. Falha com saída != 0 se alguma asserção quebrar."""
    global _SELFTEST_MODE
    _SELFTEST_MODE = True   # em nenhum teste alguém logado recebe wall
    tests = []

    def test(fn):
        tests.append(fn)
        return fn

    @test
    def jsonc():
        assert json.loads(strip_jsonc('{\n# comentário\n"a": [1, 2,], // fim\n}')) == {'a': [1, 2]}
        assert json.loads(strip_jsonc(r'{"b": "x#y // z", "c": "q}",}')) == {"b": "x#y // z", "c": "q}"}

    @test
    def merge():
        base = {'l': [{'name': 'a', 'x': 1, 'keep': 1}, {'no_name': 1}], 's': 'b'}
        over = {'l': [{'name': 'a', 'x': 2}, {'name': 'new', 'y': 3}], 's': 'o'}
        m = deep_merge(base, over, append_new=False)
        assert m['l'] == [{'name': 'a', 'x': 2, 'keep': 1}, {'no_name': 1}] and m['s'] == 'o'
        assert [i.get('name') for i in deep_merge(base, over)['l']] == ['a', None, 'new']
        assert deep_merge({'l': []}, {'l': [{'name': 'a'}]}, append_new=False) == {'l': []}
        assert deep_merge({'l': [1]}, {'l': [2]}) == {'l': [2]}

    @test
    def secrets():
        node = {'telegram': {'token': 't', 'send_every': 3}, 'checks': {'HTTP': {'items': [
            {'name': 'a', 'url': 'u', 'headers': {'Authorization': 'B', 'Accept': 'x'}}]}}}
        clean, sec = split_secrets(node)
        assert clean['telegram'] == {'send_every': 3} and clean['checks']['HTTP']['items'][0]['headers'] == {'Accept': 'x'}
        assert deep_merge(clean, sec) == node
        core, dropped = secrets_only({'telegram': {'token': 't', 'api_url': 'x'}, 'n': 1})
        assert core == {'telegram': {'token': 't'}} and sorted(dropped) == ['n', 'telegram.api_url']
        shown = mask_secrets({'url': 'http://u:p@h/', 'token': 'k', 'password': '', 'headers': {'X-Api-Key': 'v'}})
        assert shown == {'url': 'http://u:***@h/', 'token': '***', 'password': '', 'headers': {'X-Api-Key': '***'}}

    @test
    def misc():
        assert code_allowed(204, ['2xx', 301]) and not code_allowed(400, ['2xx', 301]) and code_allowed(200, parse_codes('200'))
        assert pad_int_part('3.5', 2) == '03.5' and pad_int_part('-1.25', 3) == '-001.25'
        assert telegram_clip('a' * 10, 5).endswith('omitidas]') and telegram_clip('abc', 500) == 'abc'
        assert resolve_timezone('America/Sao_Paulo') is not None and resolve_timezone('-03:00') is not None
        assert resolve_timezone('Marte/X', strict=True) is None and resolve_timezone('local') is not None
        assert parse_codes('2xx') == ['2xx'] and parse_codes([200, '301']) == [200, 301]
        assert compile_pattern('22').search('2222') is None and compile_pattern('22').search('22')
        assert systemd_quote('a b') == '"a b"' and systemd_quote('x=y') == 'x=y'

    @test
    def regressions():
        shown = mask_secrets({'url': 'http://host/x?token=abc&compass=90', 't': 'sshpass -p hunter2 x',
                              'h': 'Authorization: Bearer x', 'b': 'bypass: on', 'p': 'find . -print'})
        assert shown['url'] == 'http://host/x?token=***&compass=90' and shown['t'] == 'sshpass -p *** x'
        assert shown['h'] == 'Authorization: ***' and shown['b'] == 'bypass: on' and shown['p'] == 'find . -print'
        assert mask_secrets('Service password-manager.service expected active but is failed') == 'Service password-manager.service expected active but is failed'
        assert mask_secrets(['curl', '-u', 'admin:pw', 'h']) == ['curl', '-u', '***', 'h']
        assert unresolved_env_refs({'a': '${ENV:SM_TEST_UNSET_XYZ}', 'b': '${ENV:PATH}'}) == ['a']
        tokens = {'checks': {'Databases': {'targets': [{'name': 'b', 'password': 'p'}]}}}
        merged = deep_merge(tokens, {'checks': {'Databases': {'targets': [{'name': 'a', 'password': 'q'}]}}})
        assert [t['name'] for t in merged['checks']['Databases']['targets']] == ['b', 'a']  # ensure não perde credencial

    @test
    def alert_min_seconds_cycles():
        """Falha persistente com alert_min_seconds: sem traceback, 1 envio, histórico em todos os ciclos."""
        cfg = copy.deepcopy(get_defaults())
        cfg['paths']['log_dir'] = tempfile.mkdtemp(prefix='sm-selftest-')
        cfg['telegram'].update({'token': 't', 'chat_id': 'c', 'send_every': 0, 'alert_min_seconds': 3600})
        cfg['telegram']['log_lines_check']['interval_hours'] = 0  # independe da hora do relógio
        cfg['terminal_notify'] = {'enabled': False}   # este teste roda em máquinas de produção: nunca wall
        cfg['checks'] = {'Custom': {'enabled': True, 'items': [{'name': 'x', 'type': 'path', 'target': '/nope/nope'}]}}
        monitor = Monitor(cfg, Path(cfg['paths']['log_dir']))
        monitor.gather_metrics = lambda: {'cpu': 0.0, 'ram': 0.0, 'disk': 0.0, 'avail_gb': 0.0}   # sem esperar a amostragem de CPU: o teste é da cadência
        sent = []
        walls = []
        monitor.send_telegram = lambda message: (sent.append(message) or (True, ''))
        monitor.cmd = lambda name, *a, **k: (walls.append(name) or (0, '', ''))   # nenhum comando externo de verdade
        with contextlib.redirect_stdout(io.StringIO()):
            codes = [monitor.run() for _ in range(3)]
        assert codes == [1, 1, 1], codes
        assert len(sent) == 1 and len(monitor.read_lines(monitor.history_file)) == 3, (len(sent), monitor.read_lines(monitor.history_file))
        assert 'wall' not in walls, walls
        shutil.rmtree(cfg['paths']['log_dir'], ignore_errors=True)

    @test
    def terminal_channel_cadence():
        """Aviso de terminal: mesmo relógio do alerta — Telegram fora do ar NÃO vira wall a cada ciclo."""
        ack = {'failure_signature': 'x', 'acknowledged': False}
        assert Monitor.wall_due(ack, suppressed=False, now=10_000, min_gap=0)
        assert Monitor.wall_due(dict(ack, last_wall=9_500), suppressed=False, now=10_000, min_gap=0)       # 0 = a cada ciclo
        assert not Monitor.wall_due(dict(ack, last_wall=9_500), suppressed=False, now=10_000, min_gap=1800)
        assert Monitor.wall_due(dict(ack, last_wall=8_199), suppressed=False, now=10_000, min_gap=1800)
        assert not Monitor.wall_due(ack, suppressed=True, now=10_000, min_gap=0)
        assert not Monitor.wall_due(dict(ack, acknowledged=True), suppressed=False, now=10_000, min_gap=0)
        base = Path(tempfile.mkdtemp(prefix='sm-selftest-'))
        try:
            cfg = copy.deepcopy(get_defaults())
            cfg['paths']['log_dir'] = str(base)
            cfg['telegram']['log_lines_check']['interval_hours'] = 0  # independe da hora do relógio
            cfg['telegram'].update({'token': 't', 'chat_id': 'c', 'send_every': 0, 'alert_min_seconds': 3600})
            cfg['checks'] = {'Custom': {'enabled': True, 'items': [{'name': 'x', 'type': 'path', 'target': '/nope/nope'}]}}
            monitor = Monitor(cfg, base)
            monitor.gather_metrics = lambda: {'cpu': 0.0, 'ram': 0.0, 'disk': 0.0, 'avail_gb': 0.0}   # sem esperar a amostragem de CPU: o teste é da cadência
            monitor.cmd = lambda name, *a, **k: (0, '', '')   # nenhum comando externo de verdade
            monitor.send_telegram = lambda message: (False, 'sem rede')   # Telegram fora do ar
            walls, original = [], monitor.notify_terminal
            monitor.notify_terminal = lambda summary: (walls.append(summary), original(summary))[1]
            with contextlib.redirect_stdout(io.StringIO()):   # o ciclo imprime o status colorido: não polui o selftest
                codes = [monitor.run() for _ in range(3)]
            assert codes == [1, 1, 1], codes
            assert len(walls) == 1, walls   # falha persistente + Telegram fora do ar: 1 aviso, não 3
            assert to_int(monitor.read_json(monitor.state_files['ack'], {}).get('last_wall'), 0) > 0
            history = monitor.read_lines(monitor.history_file)
            assert len(history) == 3 and all('wall=' not in line for line in history), history            # lista de usuários sem ninguém dela logado: o aviso é devido a cada ciclo e o relógio NÃO é consumido
            monitor.cmd = lambda name, *a, **k: (0, '', '')
            monitor.config['terminal_notify'] = {'enabled': True, 'users': ['ninguem']}
            monitor.remove(monitor.state_files['ack'])
            with contextlib.redirect_stdout(io.StringIO()):
                monitor.run(); monitor.run()
            ack2 = monitor.read_json(monitor.state_files['ack'], {})
            assert not to_int(ack2.get('last_wall'), 0) and len(walls) == 3, (ack2.get('last_wall'), len(walls))
   # log em todos os ciclos, sem nota de wall
        finally:
            shutil.rmtree(base, ignore_errors=True)

    @test
    def terminal_channel_config():
        """notify_terminal segue a config: desligado não tenta; lista de usuários é respeitada (sem consumir o relógio); who e wall quebrados são falha de entrega."""
        base = Path(tempfile.mkdtemp(prefix='sm-selftest-'))
        try:
            monitor = Monitor(copy.deepcopy(get_defaults()), base)
            calls = []
            monitor.cmd = lambda name, *a, **k: (calls.append(name) or (0, 'peton pts/0\n', ''))
            monitor.config['terminal_notify'] = {'enabled': False}
            globals()['_SELFTEST_MODE'] = False   # aqui o cmd é o stub: nenhum comando real pode sair
            try:
                assert monitor.notify_terminal('x') == (False, '') and calls == []
                monitor.config['terminal_notify'] = {'enabled': True, 'users': []}
                assert monitor.notify_terminal('x') == (True, '') and calls == ['wall']
                monitor.config['terminal_notify'] = {'enabled': True, 'users': ['maria']}
                assert monitor.notify_terminal('x') == (False, '') and calls == ['wall', 'who']   # maria não está logada: nada a entregar
                monitor.cmd = lambda name, *a, **k: ((0, 'maria pts/1\n', '') if name == 'who' else (1, '', 'wall: cannot open'))
                assert monitor.notify_terminal('x') == (True, 'wall: cannot open'), monitor.notify_terminal('x')   # não duplica o prefixo
                monitor.cmd = lambda name, *a, **k: ((2, '', 'who: erro') if name == 'who' else (0, '', ''))
                assert monitor.notify_terminal('x') == (True, 'wall: who falhou (rc=2): who: erro')
                monitor.cmd = lambda name, *a, **k: ((0, 'maria pts/1\n', '') if name == 'who' else (3, '', ''))
                assert monitor.notify_terminal('x') == (True, 'wall: rc=3')   # wall sem saída: o rc entra no motivo
            finally:
                globals()['_SELFTEST_MODE'] = True
        finally:
            shutil.rmtree(base, ignore_errors=True)

    @test
    def pinned_home_user_stable():
        """O "~" do serviço aponta para o dono da config, não para quem rodou o sudo."""
        me = os.getuid()
        assert pinned_home_user(me, 'root') == pwd.getpwuid(me).pw_name
        assert pinned_home_user(0, 'admin') == 'admin' and pinned_home_user(None, ' admin ') == 'admin'
        assert pinned_home_user(999_999_999, '') == '' and pinned_home_user(None, None) == ''

    @test
    def restart_windows():
        """Várias janelas, checkbox por unidade e contagem por janela (laço rápido E lento)."""
        assert parse_minutes('5m') == 5 and parse_minutes('1h') == 60 and parse_minutes('2d') == 2880 and parse_minutes('90') == 90
        assert parse_minutes(' 5 m ') == 5 and parse_minutes('1mo') == 43200
        assert parse_minutes('') is None and parse_minutes(None) is None and parse_minutes('abc') is None
        assert parse_minutes('0h') is None and parse_minutes('5x') is None and parse_minutes('-5m') is None
        assert window_label(' 24H ', 1440) == '24h' and window_label('5m', 5) == '5m' and window_label('90', 90) == '90min' and window_label('', 7) == '7min'
        assert parse_windows({'lookback_minutes': 2, 'threshold': 5}) == [{'minutes': 2, 'label': '2min', 'threshold': 5}]
        w = parse_windows({'windows': [{'every': '1h', 'threshold': 20}, {'every': '5m', 'threshold': 5}, {'every': '24h'}]})
        assert [x['label'] for x in w] == ['5m', '1h', '24h'] and w[0]['minutes'] == 5 and w[2]['threshold'] == 5, w
        # janela inválida (o validate avisa) cai na janela única legada
        assert parse_windows({'windows': [{'every': 'lixo'}], 'lookback_minutes': 3, 'threshold': 4}) == [{'minutes': 3, 'label': '3min', 'threshold': 4}]
        assert parse_windows({'windows': 'nao-lista', 'lookback_minutes': 3})[0]['minutes'] == 3
        assert parse_windows({})[0]['label'] == '2min'
        wa, fl = monitored_units({'monitored': ['all', {'name': 'LightDM.service', 'enabled': False}, 'a.service']})
        assert wa and fl == {'lightdm.service': False, 'a.service': True}, fl
        assert unit_watched('x.service', wa, fl) and unit_watched('a.service', wa, fl) and not unit_watched('lightdm', wa, fl)
        assert monitored_units({})[0] and monitored_units({'monitored': None})[0] and monitored_units({'monitored': []}) == (False, {})
        wa2, fl2 = monitored_units({'monitored': ['a.service', {'name': 'b.service', 'enabled': True}]})
        assert not wa2 and unit_watched('a.service', wa2, fl2) and unit_watched('b', wa2, fl2) and not unit_watched('c.service', wa2, fl2)
        now = 10_000 * 60_000_000   # microssegundos
        win = parse_windows({'windows': [{'every': '5m', 'threshold': 5}, {'every': '1h', 'threshold': 20}, {'every': '24h', 'threshold': 100}]})
        events = ([(now - 30_000_000, 'rapido', 3)] * 6
                  + [(now - 40 * 60_000_000 + 1_000_000, 'lento', 9)] * 21
                  + [(now - 3 * 3_600_000_000, 'velho', 1)] * 2)
        st = bucket_restarts(events, win, now_us=now)
        assert st['rapido']['counts'] == [6, 6, 6] and st['lento']['counts'] == [0, 21, 21] and st['velho']['counts'] == [0, 0, 2], st
        assert st['lento']['counter'] == 9 and bucket_restarts([], win, now_us=now) == {}
        base = Path(tempfile.mkdtemp(prefix='sm-selftest-'))
        try:
            cfg = copy.deepcopy(get_defaults())
            cfg['paths']['log_dir'] = str(base)
            cfg['checks'] = {'RestartLoops': {'enabled': True, 'auto_disable': False,
                                              'windows': [{'every': '5m', 'threshold': 5}, {'every': '1h', 'threshold': 20}, {'every': '24h', 'threshold': 100}],
                                              'monitored': ['all', {'name': 'som.service', 'enabled': False}]},
                             'FailedUnits': {'enabled': True, 'ignore': ['ok.service']}}
            monitor = Monitor(cfg, base)
            agora = int(time.time() * 1_000_000)
            linha = lambda nome, carimbo, contador: json.dumps({'_PID': '1', '__REALTIME_TIMESTAMP': str(carimbo),
                                                                'MESSAGE': f'{nome}.service: Scheduled restart job, restart counter is at {contador}.'})
            forjada = json.dumps({'_PID': '4242', '__REALTIME_TIMESTAMP': str(agora - 1000),
                                  'MESSAGE': 'mal.service: Scheduled restart job, restart counter is at 9.'})
            journal = '\n'.join([linha('rapido', agora - 60_000_000, 1)] * 6 + [linha('som', agora - 60_000_000, 1)] * 9
                                + [linha('lento', agora - 50 * 60_000_000, 1)] * 25 + [forjada])
            chamadas = []
            def cmd(name, args=None, *a, **k):
                args = list(args or [])
                chamadas.append((name, args[0] if args else ''))
                if name == 'journalctl':
                    assert args[:2] == ['--since', '1440 minutes ago'], args   # UMA leitura, até a janela mais longa
                    return (0, journal, '')
                if name == 'systemctl' and args[:1] == ['--failed']:
                    return (0, 'ok.service loaded failed failed Desc\nruim.service loaded failed failed Desc\n', '')
                return (0, '', '')
            monitor.cmd = cmd
            falhas = monitor.check_restart_loops(cfg['checks']['RestartLoops'])
            textos = '\n'.join(falhas)
            assert 'RESTART LOOP: rapido has 6 restarts in 5m (1.2/min) | Total: 1 | other windows: 1h=6, 24h=6' in textos, falhas
            assert 'RESTART LOOP: lento has 25 restarts in 1h' in textos and 'other windows: 5m=0, 24h=25' in textos, falhas   # laço lento
            assert 'som.service' not in textos and 'mal.service' not in textos, falhas   # checkbox desligado; linha forjada (PID != 1)
            assert [c for c in chamadas if c[0] == 'systemctl'] == []   # sem auto_disable, nada é parado
            assert monitor.check_failed_units(cfg['checks']['FailedUnits']) == ['FAILED UNIT: ruim.service (load=loaded active=failed)']
            monitor.cmd = lambda name, *a, **k: (1, '', 'boom')
            assert monitor.check_failed_units(cfg['checks']['FailedUnits']) == ['FAILED UNIT CHECK: systemctl --failed falhou (rc=1): boom']
            # janela única legada: mesmo texto de antes
            legado = {'lookback_minutes': 2, 'threshold': 5, 'max_restarts': 15, 'monitored': ['all']}
            monitor.cmd = lambda name, *a, **k: ((0, '\n'.join([linha('velho', agora - 60_000_000, 1)] * 7), '') if a[0][0] == '--since' and a[0][1] == '2 minutes ago' else (0, '', ''))
            assert monitor.check_restart_loops(legado) == ['RESTART LOOP: velho has 7 restarts in 2min (3.5/min) | Total: 1']
        finally:
            shutil.rmtree(base, ignore_errors=True)

    @test
    def pin_sudo_user_env():
        """O install fixa SUDO_USER no dono da config antes de expandir qualquer "~"."""
        base = Path(tempfile.mkdtemp(prefix='sm-selftest-'))
        saved = os.environ.get('SUDO_USER')
        try:
            os.environ['SUDO_USER'] = 'alguem'
            if os.geteuid() != 0:
                assert pin_sudo_user(base) == '' and os.environ['SUDO_USER'] == 'alguem'   # usuário comum: o install nem roda
            else:
                dono = exemplo_dono_nao_root()
                if dono is None:   # máquina sem nenhum usuário não-root: o caso não dá para exerciciar aqui
                    print('      (fixação pelo dono: sem usuário não-root ("peton" ou "nobody") nesta máquina — caso não exercitado)')
                else:
                    os.chown(base, dono.pw_uid, dono.pw_gid)
                    fixado = pin_sudo_user(base)
                    assert fixado == dono.pw_name and os.environ['SUDO_USER'] == dono.pw_name, (fixado, dono.pw_name)   # dono da pasta vence o sudo
        finally:
            if saved is None:
                os.environ.pop('SUDO_USER', None)
            else:
                os.environ['SUDO_USER'] = saved
            shutil.rmtree(base, ignore_errors=True)

    @test
    def dono_exemplo_sem_peton():
        """A frota não tem o usuário "peton": o dono de exemplo cai em "nobody" e nunca no root (o bug fazia o selftest
        de root falhar em toda máquina nova — e o instalador recusar o candidato lá)."""
        real = pwd.getpwnam
        entradas = {nome: real(nome) for nome in ('root', 'nobody')}

        def sem_peton(nome):
            if nome in entradas:
                return entradas[nome]
            raise KeyError(nome)
        try:
            pwd.getpwnam = sem_peton
            assert exemplo_dono_nao_root().pw_name == 'nobody'
        finally:
            pwd.getpwnam = real
        assert exemplo_dono_nao_root().pw_uid != 0

    @test
    def pin_before_monitor():
        """Com root, depois da fixação o "~" do Monitor já aponta para a home do dono da config (sem criar nada lá)."""
        base = Path(tempfile.mkdtemp(prefix='sm-selftest-'))
        saved = os.environ.get('SUDO_USER')
        try:
            cfg = copy.deepcopy(get_defaults())
            cfg['paths']['log_dir'] = '~/sm-pin-teste'
            os.environ['SUDO_USER'] = 'alguem'
            if os.geteuid() != 0:
                assert pin_sudo_user(base) == '' and Monitor(cfg, base).log_dir == Path.home() / 'sm-pin-teste'
            else:
                dono = exemplo_dono_nao_root()
                assert dono is not None, 'sem usuário não-root ("peton" ou "nobody") nesta máquina'
                os.chown(base, dono.pw_uid, dono.pw_gid)
                assert pin_sudo_user(base) == dono.pw_name and os.environ['SUDO_USER'] == dono.pw_name
                monitor = Monitor(cfg, base)
                assert monitor.log_dir == Path(dono.pw_dir) / 'sm-pin-teste', monitor.log_dir
                assert monitor.state_files['install'].parent == monitor.log_dir and not monitor.log_dir.exists()   # nada criado na home alheia
        finally:
            if saved is None:
                os.environ.pop('SUDO_USER', None)
            else:
                os.environ['SUDO_USER'] = saved
            shutil.rmtree(base, ignore_errors=True)

    @test
    def restarts_report_errors():
        """O relatório 'restarts' com o journal ilegível diz isso, em vez de 'nenhum reinício'."""
        base = Path(tempfile.mkdtemp(prefix='sm-selftest-'))
        try:
            monitor = Monitor(copy.deepcopy(get_defaults()), base)
            monitor.cmd = lambda name, *a, **k: (4, '', '')
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cmd_restarts(monitor)
            # o motivo vai para o stderr; a tabela diz que as contagens estão indisponíveis (não "nenhum reinício")
            assert rc == EXIT_FAIL and 'leitura do journal falhou' in buf.getvalue() and 'nenhum reinício' not in buf.getvalue(), buf.getvalue()
            eventos, erro = monitor.restart_events(monitor.config['checks']['RestartLoops'])
            assert eventos == [] and erro == 'journalctl falhou (rc=4)', erro   # sem ": " pendurado quando não há detalhe
            monitor.cmd = lambda name, *a, **k: (2, '', 'boom')
            eventos, erro = monitor.restart_events(monitor.config['checks']['RestartLoops'])
            assert eventos == [] and erro == 'journalctl falhou (rc=2): boom', erro
        finally:
            shutil.rmtree(base, ignore_errors=True)

    @test
    def env_secret_names():
        """systemd.environment segue a MESMA regra de segredos do programa: palavra inteira ou sufixo. Substring não conta."""
        for ok in ('SSH_AUTH_SOCK', 'AUTH_URL', 'AUTH_HOST', 'PASS_MAX_DAYS', 'AUTH_MODE', 'PASSENGER', 'HOME',
                   'PYTHONUNBUFFERED', 'X-Api-Id', 'TOKEN_LIMIT'):
            assert not env_name_is_secret(ok), ok
        for ruim in ('PGPASSWORD', 'SSHPASS', 'MYSQL_PWD', 'CREDENTIALS', 'AUTHORIZATION', 'BASIC_AUTH', 'AUTH',
                     'X-Api-Key', 'DB_PASSWORD', 'DB.PASSWORD', 'AWS_SECRET_ACCESS_KEY', 'ACCESS_KEY', 'AUTH_KEY',
                     'SSH_KEY', 'PRIVATEKEY', 'TOKEN', 'password', 'db-pwd', 'Session_Cookie', 'JWT_SIGNING',
                     'SIGNING_KEY', 'JWT_SIGNING_KEY', 'SESSION_SIGNING_KEY', 'CREDENTIAL', 'DB_CREDENTIAL', 'AWS_CREDENTIAL'):
            assert env_name_is_secret(ruim), ruim
        limpo, sigilo = split_secrets({'DB': {'CREDENTIAL': 'x', 'signing_key': 'y', 'keep': 1}})   # e o ensure os leva para o tokens.json
        assert limpo == {'DB': {'keep': 1}} and deep_merge(limpo, sigilo) == {'DB': {'CREDENTIAL': 'x', 'signing_key': 'y', 'keep': 1}}

    @test
    def windows_legacy_warning():
        """Com janela válida, o aviso sobre lookback_minutes/threshold ignorados sai UMA vez mesmo quando a
        janela é a padrão; sem janela válida não sai (o erro já disse o problema)."""
        cfg = copy.deepcopy(get_defaults())
        loop = cfg['checks']['RestartLoops']
        loop.update({'windows': [{'every': '2m', 'threshold': 5}], 'lookback_minutes': 30, 'threshold': 9})
        errors, avisos = validate_config(cfg, None, cfg)
        assert not errors and sum('lookback_minutes e threshold não têm efeito' in a for a in avisos) == 1, (errors, avisos)
        loop['windows'] = [{'every': 'x', 'threshold': 5}]
        errors, avisos = validate_config(cfg, None, cfg)
        assert errors and not any('não têm efeito' in a for a in avisos), (errors, avisos)

    @test
    def heuristic_candidates():
        """Sem --config-dir: a home do usuário do sudo E o $HOME atual são candidatos — um não substitui o outro."""
        global euid
        base = Path(tempfile.mkdtemp(prefix='sm-selftest-'))
        salvo = (os.environ.get('HOME'), os.environ.get('SUDO_USER'), euid)
        try:
            outro = exemplo_dono_nao_root()
            assert outro is not None, 'sem usuário não-root ("peton" ou "nobody") nesta máquina'
            euid = lambda: 0   # simula "root via sudo"
            os.environ['SUDO_USER'], os.environ['HOME'] = outro.pw_name, str(base / '_home')
            candidatos = heuristic_config_dirs()
            assert candidatos[:2] == [Path(outro.pw_dir) / '.config' / TOOL_DIR_NAME, base / '_home' / '.config' / TOOL_DIR_NAME], candidatos
        finally:
            euid = salvo[2]
            for chave, valor in zip(('HOME', 'SUDO_USER'), salvo):
                if valor is None:
                    os.environ.pop(chave, None)
                else:
                    os.environ[chave] = valor
            shutil.rmtree(base, ignore_errors=True)

    @test
    def migrate_state_roundtrip():
        """migrate converte o estado de restart: sem full_path vai para o log_dir PADRÃO (não desiste); sem
        permissão de escrita, avisa e NÃO perde o arquivo antigo."""
        global user_home
        base = Path(tempfile.mkdtemp(prefix='sm-selftest-'))
        real_home = user_home
        try:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):   # os avisos são o esperado: não poluem a saída do selftest
                user_home = lambda: base / '_home'   # o "~" do log_dir padrão aponta para a pasta temporária do teste
                velho = base / 'old'; velho.mkdir()
                (velho / 'antigo.json').write_text('{}', encoding='utf-8')
                settings = copy.deepcopy(get_defaults())
                settings['checks']['Databases']['targets'] = [{'name': 'db1', 'host': '10.0.0.5', 'port': 3307, 'database': 'db1'}]
                padrao = effective_log_dir(settings)
                assert padrao == expand_path(get_defaults()['paths']['log_dir']) and str(padrao).startswith(str(base))   # sem full_path: o padrão do modelo, nunca "None"
                assert migrate_legacy_state(settings, velho / 'antigo.json') == 'missing'   # sem o arquivo antigo: avisa, não quebra
                (velho / LEGACY_STATE_FILE).write_text(json.dumps({'10.0.0.5:db1': {'retries': 1}}), encoding='utf-8')
                assert legacy_state_file(settings, velho / 'antigo.json') == velho / LEGACY_STATE_FILE
                assert migrate_legacy_state(settings, velho / 'antigo.json') == 'converted'   # (rodada 28: aqui ele desistia em silêncio)
                assert json.loads((padrao / 'db-restart-state.json').read_text(encoding='utf-8')) == {'10.0.0.5:3307/db1': {'retries': 1}}
                assert not (velho / LEGACY_STATE_FILE).exists()
                log = base / 'log'; settings['paths']['log_dir'] = str(log)
                (velho / LEGACY_STATE_FILE).write_text(json.dumps({'10.0.0.5:db1': {'retries': 2}}), encoding='utf-8')
                assert effective_log_dir(settings) == log and migrate_legacy_state(settings, velho / 'antigo.json') == 'converted'
                assert (log / 'db-restart-state.json').is_file() and not (velho / LEGACY_STATE_FILE).exists()
                assert writable_target(log)
                if os.geteuid() != 0:   # pasta somente leitura: a falha vira aviso e o arquivo antigo fica
                    settings['paths']['log_dir'] = str(base / 'trancada'); (base / 'trancada').mkdir(); os.chmod(base / 'trancada', 0o500)
                    assert not writable_target(base / 'trancada' / 'db-restart-state.json')   # sem permissão: é o que o --dry-run avisa
                    try:
                        (velho / LEGACY_STATE_FILE).write_text(json.dumps({'10.0.0.5:db1': {'retries': 3}}), encoding='utf-8')
                        assert migrate_legacy_state(settings, velho / 'antigo.json') == 'error'
                        assert (velho / LEGACY_STATE_FILE).exists() and not (base / 'trancada' / 'db-restart-state.json').exists()
                    finally:
                        os.chmod(base / 'trancada', 0o700)
                    namespace = lambda src: argparse.Namespace(source=str(src), dry_run=True, force=False, host_label=None, notify_user=None, ack_script=None)
                    velho_ro = base / 'oldro'; velho_ro.mkdir()
                    (velho_ro / 'antigo.json').write_text('{}', encoding='utf-8')
                    (velho_ro / LEGACY_STATE_FILE).write_text(json.dumps({'10.0.0.5:db1': {'retries': 4}}), encoding='utf-8')
                    settings['paths']['log_dir'] = str(log)
                    os.chmod(velho_ro, 0o555)
                    try:
                        saida = io.StringIO()
                        with contextlib.redirect_stdout(saida):
                            cmd_migrate(base / 'cfg', namespace(velho_ro / 'antigo.json'))   # o destino vem do JSON antigo migrado: aqui o padrão, gravável
                        assert 'NÃO poderá ser removido' in saida.getvalue() and 'NÃO será convertido' not in saida.getvalue(), saida.getvalue()
                        assert migrate_legacy_state(settings, velho_ro / 'antigo.json') == 'converted' and (velho_ro / LEGACY_STATE_FILE).exists()   # converte; o antigo fica (com aviso)
                    finally:
                        os.chmod(velho_ro, 0o755)
                    (base / 'trancada2').mkdir(); os.chmod(base / 'trancada2', 0o555)   # destino (full_path do JSON antigo) sem escrita
                    velho_dest = base / 'olddest'; velho_dest.mkdir()
                    (velho_dest / 'antigo.json').write_text(json.dumps({'full_path': str(base / 'trancada2' / 'hist.log')}), encoding='utf-8')
                    (velho_dest / LEGACY_STATE_FILE).write_text(json.dumps({'10.0.0.5:db1': {'retries': 5}}), encoding='utf-8')
                    try:
                        saida = io.StringIO()
                        with contextlib.redirect_stdout(saida):
                            cmd_migrate(base / 'cfg', namespace(velho_dest / 'antigo.json'))
                        assert 'NÃO será convertido' in saida.getvalue(), saida.getvalue()
                    finally:
                        os.chmod(base / 'trancada2', 0o755)
                    (velho / LEGACY_STATE_FILE).write_text('{ oops', encoding='utf-8')
                    assert migrate_legacy_state(settings, velho / 'antigo.json') == 'invalid'   # JSON quebrado não é problema de permissão
        finally:
            user_home = real_home
            shutil.rmtree(base, ignore_errors=True)

    @test
    def record_prune_per_config():
        """uninstall só remove do registro o que é da SUA configuração; o que o registro diz ser de outra fica."""
        base = Path(tempfile.mkdtemp(prefix='sm-selftest-'))
        try:
            espelho = base / 'units.json'
            espelho.write_text(json.dumps({'units': [{'unit_name': 'a', 'unit_dir': '/x', 'config_dir': '/cfg/a'},
                                                      {'unit_name': 'b', 'unit_dir': '/y', 'config_dir': '/cfg/b'},
                                                      {'unit_name': 'old', 'unit_dir': '/z'}]}), encoding='utf-8')
            assert _record_of({'config_dir': '/cfg/a'}, Path('/cfg/a')) and not _record_of({'config_dir': '/cfg/b'}, Path('/cfg/a'))
            assert _record_of({}, Path('/cfg/a')) and _record_of({'config_dir': '/cfg/./a'}, Path('/cfg/a'))   # registro antigo conta como desta
            _prune_record(espelho, Path('/cfg/a'))
            assert [i['unit_name'] for i in json.loads(espelho.read_text(encoding='utf-8'))['units']] == ['b'], espelho.read_text(encoding='utf-8')
            _prune_record(espelho, Path('/cfg/b'))
            assert not espelho.exists()   # não sobrou nenhuma: o arquivo sai
            unico = base / 'server-monitor-install-state.json'
            unico.write_text(json.dumps({'unit_name': 'a', 'config_dir': '/cfg/a'}), encoding='utf-8')
            _prune_record(unico, Path('/cfg/b')); assert unico.exists()   # install-state de outra configuração: fica
            _prune_record(unico, Path('/cfg/a')); assert not unico.exists()   # o desta: sai inteiro
            # ExecStart em duas linhas (continuação com barra invertida) também conta como nosso; serviço alheio, não
            (base / 'x.service').write_text('[Service]\nExecStart=/usr/bin/python3 \\\n  /opt/server-monitor/server-monitor.py run\n', encoding='utf-8')
            assert unit_ownership('x', base) == (False, True)
            (base / 'y.service').write_text('[Service]\nExecStart=/usr/bin/sleep 1\n', encoding='utf-8')
            assert unit_ownership('y', base) == (False, False)
        finally:
            shutil.rmtree(base, ignore_errors=True)

    @test
    def timer_notes():
        """validate: timer mascarado, desabilitado, parado e normal — cada um com o aviso certo (systemctl falso)."""
        base = Path(tempfile.mkdtemp(prefix='sm-selftest-'))
        try:
            casos = {'masked': ('masked', 1, '', 0), 'disabled': ('disabled', 1, '', 0),
                     'parado': ('enabled', 0, 'inactive', 3), 'normal': ('enabled', 0, 'active', 0)}
            for caso, (estado, rc, ativo, rc_ativo) in casos.items():
                fake = base / f'systemctl-{caso}'
                fake.write_text(f'#!/bin/sh\ncase "$1" in\n  is-enabled) echo {estado}; exit {rc} ;;\n'
                                f'  is-active) echo {ativo}; exit {rc_ativo} ;;\n  *) exit 0 ;;\nesac\n', encoding='utf-8')
                fake.chmod(0o755)
                nota = timer_state_note({'commands': {'systemctl': str(fake)}, 'systemd': {'unit_name': 'sm'}})
                assert ('MASCARADO' in nota) == (caso == 'masked'), (caso, nota)
                assert ('DESABILITADO' in nota) == (caso == 'disabled'), (caso, nota)
                assert ('INATIVO' in nota) == (caso == 'parado'), (caso, nota)
                assert (nota == '') == (caso == 'normal'), (caso, nota)
        finally:
            shutil.rmtree(base, ignore_errors=True)

    @test
    def unreadable_config_dir():
        """--config-dir numa pasta sem permissão de leitura: erro de configuração dizendo isso (não traceback)."""
        base = Path(tempfile.mkdtemp(prefix='sm-selftest-'))
        try:
            assert settings_problem(base / 'settings.json') == f'{base / "settings.json"} não encontrado. Rode "{TOOL_NAME} install"'
            (base / 'settings.json').write_text('{}', encoding='utf-8')
            assert settings_problem(base / 'settings.json') == ''
            if os.geteuid() != 0:   # o root lê tudo: para ele a pasta nunca é ilegível
                trancada = base / 'trancada'; trancada.mkdir(); os.chmod(trancada, 0o000)
                try:
                    assert 'sem permissão de leitura' in settings_problem(trancada / 'settings.json')
                    try:
                        create_config_files(trancada)
                        assert False, 'pasta 000 deveria ser recusada'
                    except ConfigError as exc:
                        assert 'sem permissão de leitura' in str(exc)
                finally:
                    os.chmod(trancada, 0o700)
                completa = base / 'completa'; completa.mkdir()
                (completa / SETTINGS_FILE).write_text('{}', encoding='utf-8'); (completa / TOKENS_FILE).write_text('{}', encoding='utf-8')
                os.chmod(completa, 0o555)
                try:
                    assert create_config_files(completa) == []   # nada a criar: somente leitura não é problema (IA, rodada 30)
                    os.chmod(completa, 0o755); (completa / TOKENS_FILE).unlink(); os.chmod(completa, 0o555)
                    try:
                        create_config_files(completa)
                        assert False, 'pasta sem escrita e faltando tokens.json deveria ser recusada'
                    except ConfigError as exc:
                        assert 'sem permissão de escrita' in str(exc)
                finally:
                    os.chmod(completa, 0o755)
        finally:
            shutil.rmtree(base, ignore_errors=True)

    @test
    def commands_are_not_secrets():
        """`commands` são nomes de PROGRAMAS (o modelo tem commands.sshpass): a regra de credenciais não vale para eles."""
        modelo = get_defaults()
        assert 'sshpass' in modelo['commands'] and is_secret_key('sshpass')   # o nome é credencial FORA de commands…
        assert not is_secret_key('sshpass', path='commands') and in_commands('commands.systemctl') and not in_commands('checks.commands')
        limpo, sigilo = split_secrets(modelo)
        assert sigilo is None and limpo == modelo   # …e o modelo intacto não tem "credencial embutida"
        assert _secret_paths(modelo) == [] and embedded_secret_paths(modelo) == [] and mask_secrets(modelo) == modelo
        alheias = {'commands': {'sshpass': 'sshpass'}, 'checks': {'Databases': {'targets': [{'name': 'db', 'host': 'h', 'user': 'u', 'password': 'p'}]}}}
        limpo, sigilo = split_secrets(alheias)
        assert limpo['commands'] == {'sshpass': 'sshpass'} and limpo['checks']['Databases']['targets'][0] == {'name': 'db', 'host': 'h', 'user': 'u'}
        assert mask_secrets(alheias)['commands'] == {'sshpass': 'sshpass'}

    @test
    def uninstall_needs_registry():
        """Unidade só NOMEADA no settings.json, sem registro de que esta configuração a instalou, não é tocada quando
        existe algum registro (uma cópia do modelo aponta para /etc/systemd/system). Sem registro nenhum, vale o legado."""
        global candidate_state_dirs
        base = Path(tempfile.mkdtemp(prefix='sm-selftest-'))
        real_csd = candidate_state_dirs
        try:
            candidate_state_dirs = lambda raw, cfg: [base / 'state', cfg]   # só o sandbox: nunca o registro real
            (base / 'state').mkdir()
            fake = base / 'systemctl'
            fake.write_text(f'#!/bin/sh\necho "systemctl $*" >> {base}/calls.log\nexit 0\n', encoding='utf-8'); fake.chmod(0o755)
            units = base / 'units'; units.mkdir()
            cfg = base / 'cfg'; cfg.mkdir()

            def escreve_unidade():
                (units / 'x.service').write_text('[Service]\nExecStart=/usr/bin/python3 /opt/server-monitor/server-monitor.py run\n', encoding='utf-8')
                (units / 'x.timer').write_text('[Timer]\nOnCalendar=hourly\n', encoding='utf-8')

            escreve_unidade()
            (cfg / SETTINGS_FILE).write_text(json.dumps({'systemd': {'unit_name': 'x', 'unit_dir': str(units)}, 'commands': {'systemctl': str(fake)},
                                                         'sudo_command': '', 'telegram': {'enabled': False}, 'terminal_notify': {'enabled': False}}), encoding='utf-8')
            saida = io.StringIO()
            with contextlib.redirect_stdout(saida), contextlib.redirect_stderr(saida):
                assert cmd_uninstall(cfg, yes=True) == 0
            assert not (units / 'x.timer').exists() and not (units / 'x.service').exists() and 'daemon-reload' in (base / 'calls.log').read_text()   # sem registro: legado
            escreve_unidade(); Monitor.remove(base / 'calls.log')
            (base / 'state' / 'units.json').write_text(json.dumps({'units': [{'unit_name': 'y', 'unit_dir': '/other', 'config_dir': str(base / 'outra')}]}), encoding='utf-8')   # registro de OUTRA config
            saida = io.StringIO()
            with contextlib.redirect_stdout(saida), contextlib.redirect_stderr(saida):
                assert cmd_uninstall(cfg, yes=True) == 0   # nunca instalada por esta config: nada a remover, rc=0, e nenhum daemon-reload à toa
            assert (units / 'x.timer').exists() and (units / 'x.service').exists() and not (base / 'calls.log').exists(), saida.getvalue()
            assert 'nenhum registro diz que esta configuração as instalou' in saida.getvalue() and 'Nenhuma unidade server-monitor encontrada' in saida.getvalue()
            saida = io.StringIO()
            with contextlib.redirect_stdout(saida), contextlib.redirect_stderr(saida):
                assert cmd_uninstall(cfg) == 0 and (units / 'x.timer').exists()   # o dry-run também não escreve nada
        finally:
            candidate_state_dirs = real_csd
            shutil.rmtree(base, ignore_errors=True)

    @test
    def write_only_if_changed():
        """Regravar o mesmo conteúdo e o mesmo modo não toca o arquivo: a data de modificação só muda quando algo muda."""
        base = Path(tempfile.mkdtemp(prefix='sm-selftest-'))
        try:
            monitor = Monitor(copy.deepcopy(get_defaults()), base)
            alvo = base / 'estado.json'
            assert monitor.write_json(alvo, {'a': 1}, only_if_changed=True)
            os.utime(alvo, ns=(1, 1))   # data antiga de propósito: se o programa regravar, a data muda
            assert monitor.write_json(alvo, {'a': 1}, only_if_changed=True) and alvo.stat().st_mtime_ns == 1
            assert monitor.write_json(alvo, {'a': 2}, only_if_changed=True) and alvo.stat().st_mtime_ns != 1   # conteúdo diferente: grava
            os.utime(alvo, ns=(1, 1)); os.chmod(alvo, 0o600)
            assert monitor.write_json(alvo, {'a': 2}, only_if_changed=True) and alvo.stat().st_mtime_ns != 1   # modo diferente: grava
        finally:
            shutil.rmtree(base, ignore_errors=True)

    @test
    def install_repeated_writes_nothing_and_respects_pause():
        """install repetido não regrava registro nem estado (mesma data) e garante o timer; com pausa registrada NÃO religa."""
        base = Path(tempfile.mkdtemp(prefix='sm-selftest-'))
        global candidate_state_dirs, user_home, system_registry
        real_csd, real_home, real_reg = candidate_state_dirs, user_home, system_registry
        try:
            candidate_state_dirs = lambda raw, cfg: [base / 'state', cfg]   # só o sandbox: nunca o registro real
            user_home = lambda: base / 'home'
            system_registry = lambda: base / 'state' / 'units.json'
            for pasta in ('state', 'home', 'units'):
                (base / pasta).mkdir()
            lixo = b'\xff\xfe registro corrompido'   # byte não-UTF-8: o install não pode morrer — regrava por cima
            (base / 'home/.local/state/server-monitor').mkdir(parents=True)
            (base / 'home/.local/state/server-monitor/units.json').write_bytes(lixo)
            (base / 'state/units.json').write_bytes(lixo)
            cfg = copy.deepcopy(get_defaults())
            cfg['systemd'].update({'unit_name': 'sm-a', 'unit_dir': str(base / 'units')})
            cfg['paths']['log_dir'] = str(base / 'log')
            chamadas = []
            def cmd(name, args=None, *a, **k):
                chamadas.append(tuple(args or []))
                return (0, '', '')
            monitor = Monitor(cfg, base)
            monitor.cmd = cmd
            saida = io.StringIO()
            with contextlib.redirect_stdout(saida), contextlib.redirect_stderr(saida):
                assert cmd_install(monitor) == EXIT_OK
            arquivos = [base / 'home/.local/state/server-monitor/units.json', monitor.state_files['install']]
            if os.geteuid() == 0:
                arquivos.append(base / 'state/units.json')   # registro do sistema: só existe quando o programa roda como root
            assert all(p.exists() for p in arquivos), [str(p) for p in arquivos if not p.exists()]
            datas = {p: p.stat().st_mtime_ns for p in arquivos}
            chamadas.clear(); time.sleep(0.02)
            with contextlib.redirect_stdout(saida), contextlib.redirect_stderr(saida):
                assert cmd_install(monitor) == EXIT_OK
            assert all(p.stat().st_mtime_ns == datas[p] for p in arquivos), '2º install regravou registro ou estado'
            assert not [c for c in chamadas if c[:1] == ('daemon-reload',)], chamadas   # nada mudou: sem daemon-reload
            assert [c for c in chamadas if c[:1] == ('enable',)] == [('enable', '--now', 'sm-a.timer')]
            monitor.write_json(monitor.state_files['pause'], {'since_ts': int(time.time()), 'since': 'agora', 'reason': 'manutenção do banco'})
            chamadas.clear()
            with contextlib.redirect_stdout(saida), contextlib.redirect_stderr(saida):
                assert cmd_install(monitor) == EXIT_OK
            assert 'PAUSADO' in saida.getvalue() and 'manutenção do banco' in saida.getvalue(), saida.getvalue()[-300:]
            assert not [c for c in chamadas if c[:1] == ('enable',)], 'install religou o timer pausado'
            assert paused_state(monitor).get('reason') == 'manutenção do banco'
        finally:
            candidate_state_dirs, user_home, system_registry = real_csd, real_home, real_reg
            shutil.rmtree(base, ignore_errors=True)

    @test
    def undelivered_and_gap_notices():
        """Alerta que o Telegram não recebeu é contado; quando o envio volta, a mensagem diz quantos se perderam e a
        pendência acaba. Aviso de ausência é guardado e repetido até chegar. Pausa registrada, ciclo lento e pausa
        antiga: cada um no seu lugar."""
        base = Path(tempfile.mkdtemp(prefix='sm-selftest-'))
        try:
            cfg = copy.deepcopy(get_defaults())
            cfg['paths']['log_dir'] = str(base)
            cfg['telegram'].update({'enabled': True, 'token': 'x', 'chat_id': '1', 'send_every': -1})
            monitor = Monitor(cfg, base)
            enviadas, estado = [], {'pendura': True}
            def send(message):
                enviadas.append(message)
                return (False, '<urlopen error [Errno -3] Temporary failure in name resolution>') if estado['pendura'] else (True, '')
            monitor.send_telegram = send
            monitor.gather_metrics = lambda: {'cpu': 1.0, 'ram': 2.0, 'disk': 3.0, 'avail_gb': 4.0}   # sem esperar a amostra de CPU: este teste é dos avisos
            monitor.run_checks = lambda: ['banco: TCP TIMED OUT']
            for _ in range(2):
                monitor.warnings = []
                assert monitor._run() == EXIT_FAIL
            pendente = monitor.read_json(monitor.state_files['undelivered'], {})
            assert pendente.get('count') == 2 and pendente.get('alert') == 'banco: TCP TIMED OUT', pendente
            assert monitor.read_json(monitor.state_files['last_run'], {}).get('status') == 'FAIL'   # o status lê isto: ciclo em falha não é "saudável"
            # segredo no texto do erro guardado: passa pela mesma máscara dos logs (SECURITY.md)
            monitor.settle_undelivered({}, False, 'mysql -uroot -pS3nh0Forte falhou password=abc123', 'db password=xyz321', '')
            guardado_seg = monitor.read_json(monitor.state_files['undelivered'], {})
            assert 'S3nh0Forte' not in json.dumps(guardado_seg) and 'abc123' not in json.dumps(guardado_seg) and 'xyz321' not in json.dumps(guardado_seg), guardado_seg
            monitor.write_json(monitor.state_files['undelivered'], pendente)
            assert any('1 alerta(s) NÃO chegaram' in w for w in monitor.warnings), monitor.warnings
            # alerta suprimido (alert_min_seconds): nem entregou nem perdeu — não mexe na contagem…
            monitor.settle_undelivered(pendente, True, 'suprimido (alert_min_seconds)', 'x', '')
            assert monitor.read_json(monitor.state_files['undelivered'], {}).get('count') == 2
            # …mas o aviso de ausência deste ciclo fica guardado (IA, rodada 32)
            monitor.settle_undelivered(pendente, True, 'suprimido (alert_min_seconds)', 'x', 'aviso de ausência A')
            guardado_sup = monitor.read_json(monitor.state_files['undelivered'], {})
            assert guardado_sup.get('count') == 2 and guardado_sup.get('gap') == 'aviso de ausência A', guardado_sup
            # Telegram desligado: a pendência fica como rastro (não some em silêncio) e o aviso de ausência também fica
            monitor.settle_undelivered(pendente, False, 'telegram desativado', 'x', 'aviso de ausência B')
            guardado_off = monitor.read_json(monitor.state_files['undelivered'], {})
            assert guardado_off.get('count') == 2 and guardado_off.get('gap') == 'aviso de ausência B', guardado_off
            monitor.write_json(monitor.state_files['undelivered'], pendente)
            estado['pendura'] = False
            monitor.warnings = []
            assert monitor._run() == EXIT_FAIL
            assert '2 alerta(s) NÃO chegaram ao Telegram' in enviadas[-1], enviadas[-1]
            assert not monitor.state_files['undelivered'].exists()   # avisou: a pendência acaba
            monitor.run_checks = lambda: []
            monitor.write_json(monitor.state_files['undelivered'], {'count': 3, 'first': 'a', 'last': 'b', 'error': 'sem rede', 'alert': 'x'})
            monitor.warnings = []
            assert monitor._run() == EXIT_OK
            assert '3 alerta(s) NÃO chegaram' in enviadas[-1] and not monitor.state_files['undelivered'].exists(), enviadas[-1]
            # alerta longo (60 linhas: bem acima do limite): o corte do resumo não pode levar os avisos do fim
            monitor.run_checks = lambda: [f'linha {k}: ' + 'x' * 100 for k in range(60)]
            monitor.write_json(monitor.state_files['undelivered'], {'count': 2, 'first': 'a', 'last': 'b', 'error': 'sem rede', 'alert': 'x'})
            monitor.warnings = []
            assert monitor._run() == EXIT_FAIL and '2 alerta(s) NÃO chegaram' in enviadas[-1] and len(enviadas[-1]) <= 4096, (len(enviadas[-1]), enviadas[-1][-160:])
            monitor.run_checks = lambda: []
            # piso de 10 minutos: com intervalo curto (60 s), 5 min sem ciclo NÃO é ausência; 11 min é
            monitor.remove(monitor.state_files['undelivered'])
            intervalo_original = cfg['interval_seconds']; cfg['interval_seconds'] = 60
            monitor.write_json(monitor.state_files['last_run'], {'started': 'x', 'started_ts': int(time.time()) - 300, 'ended': 'agora',
                                                                 'ended_ts': int(time.time()) - 300, 'status': 'OK'}); monitor.warnings = []
            assert monitor._run() == EXIT_OK and not any('sem rodar' in w for w in monitor.warnings), monitor.warnings
            monitor.write_json(monitor.state_files['last_run'], {'started': 'x', 'started_ts': int(time.time()) - 660, 'ended': 'agora',
                                                                 'ended_ts': int(time.time()) - 660, 'status': 'OK'}); monitor.warnings = []
            assert monitor._run() == EXIT_OK and any('11min sem rodar' in w for w in monitor.warnings), monitor.warnings
            cfg['interval_seconds'] = intervalo_original
            monitor.remove(monitor.state_files['undelivered'])
            # ausência longa: 4h sem ciclo vira aviso e vai na mensagem
            antigo = int(time.time()) - 4 * 3600
            sem_rodar = {'started': 'x', 'started_ts': antigo, 'ended': '2026-01-01T00:00:00', 'ended_ts': antigo, 'status': 'OK'}
            monitor.write_json(monitor.state_files['last_run'], sem_rodar); monitor.warnings = []
            assert monitor._run() == EXIT_OK
            assert any('monitor ficou 4h00min sem rodar' in w for w in monitor.warnings), monitor.warnings
            assert '4h00min sem rodar' in enviadas[-1], enviadas[-1]
            # a máquina voltou mas a rede ainda não: o aviso fica guardado e é repetido até chegar. (Outra ausência, outro
            # texto: um aviso idêntico ao ÚLTIMO que já foi entregue não é reenviado — deduplicação por conteúdo.)
            estado['pendura'] = True
            monitor.write_json(monitor.state_files['last_run'], {'started': 'x', 'started_ts': antigo, 'ended': '2026-01-02T00:00:00',
                                                                 'ended_ts': antigo, 'status': 'OK'}); monitor.warnings = []
            assert monitor._run() == EXIT_OK
            guardado = monitor.read_json(monitor.state_files['undelivered'], {})
            assert 'sem rodar' in guardado.get('gap', ''), guardado
            monitor.warnings = []
            assert monitor._run() == EXIT_OK and any('sem rodar' in w for w in monitor.warnings), monitor.warnings   # repetido
            estado['pendura'] = False
            monitor.warnings = []
            assert monitor._run() == EXIT_OK and 'sem rodar' in enviadas[-1] and not monitor.state_files['undelivered'].exists()
            # sem status OK periódico (send_every 0): os avisos pendentes (ausência E alertas perdidos) saem sozinhos, uma vez
            cfg['telegram']['send_every'] = 0
            monitor.write_json(monitor.state_files['undelivered'], {'count': 3, 'first': 'a', 'last': 'b', 'error': 'e', 'alert': 'x'})
            monitor.write_json(monitor.state_files['last_run'], {'started': 'x', 'started_ts': antigo, 'ended': '2026-01-03T00:00:00',
                                                                 'ended_ts': antigo, 'status': 'OK'}); monitor.warnings = []
            assert monitor._run() == EXIT_OK and 'sem rodar' in enviadas[-1] and '3 alerta(s) NÃO chegaram' in enviadas[-1], enviadas[-1]
            assert not monitor.state_files['undelivered'].exists()
            # …mas se o envio falhar, a pendência (contagem E ausência) fica para a próxima: nada se perde antes de sair
            monitor.write_json(monitor.state_files['undelivered'], {'count': 2, 'first': 'a', 'last': 'b', 'error': 'e', 'alert': 'x'})
            monitor.write_json(monitor.state_files['last_run'], {'started': 'x', 'started_ts': antigo, 'ended': '2026-01-03T00:00:00',
                                                                 'ended_ts': antigo, 'status': 'OK'})
            estado['pendura'] = True; monitor.warnings = []
            assert monitor._run() == EXIT_OK
            guardado0 = monitor.read_json(monitor.state_files['undelivered'], {})
            assert guardado0.get('count') == 2 and 'sem rodar' in guardado0.get('gap', ''), guardado0
            estado['pendura'] = False
            monitor.remove(monitor.state_files['undelivered'])
            cfg['telegram']['send_every'] = -1
            # ciclo longo legítimo (começou há 4h, terminou agora) não é ausência
            monitor.write_json(monitor.state_files['last_run'], {'started': 'x', 'started_ts': antigo, 'ended': 'agora', 'ended_ts': int(time.time()), 'status': 'OK'})
            monitor.warnings = []
            assert monitor._run() == EXIT_OK and not any('sem rodar' in w for w in monitor.warnings), monitor.warnings
            # pausa registrada cobrindo a ausência: esperada, só no log
            monitor.write_json(monitor.state_files['last_run'], sem_rodar)
            monitor.write_json(monitor.state_files['pause'], {'since_ts': antigo + 60, 'since': '2026-01-01T00:01:00',
                                                              'resumed_ts': int(time.time()), 'resumed': 'agora'})
            monitor.warnings = []
            assert monitor._run() == EXIT_OK and not any('sem rodar' in w for w in monitor.warnings), monitor.warnings
            # pausa feita DEPOIS de um ciclo lento (começou 50 min depois do fim do último) também cobre
            monitor.write_json(monitor.state_files['last_run'], sem_rodar)
            monitor.write_json(monitor.state_files['pause'], {'since_ts': antigo + 3000, 'resumed_ts': int(time.time())})
            monitor.warnings = []
            assert monitor._run() == EXIT_OK and not any('sem rodar' in w for w in monitor.warnings), monitor.warnings
            # pausa começada NO MEIO de um ciclo lento (depois do início dele, antes do fim dele) também cobre
            i = max(1, to_int(cfg.get('interval_seconds'), 0))
            agora_ts = int(time.time())
            fim = agora_ts - (4 * i + 700)   # o ciclo terminou há tempo suficiente para ser ausência…
            monitor.write_json(monitor.state_files['last_run'], {'started_ts': fim - 3600, 'ended': 'ha tempo', 'ended_ts': fim, 'status': 'OK'})
            monitor.write_json(monitor.state_files['pause'], {'since_ts': fim - 2 * i, 'resumed_ts': agora_ts})   # …mas a pausa veio antes do fim
            monitor.warnings = []
            assert monitor._run() == EXIT_OK and not any('sem rodar' in w for w in monitor.warnings), monitor.warnings
            # pausa antiga (encerrada há muito) não cobre uma ausência nova
            monitor.write_json(monitor.state_files['pause'], {'since_ts': antigo - 10 * 86400, 'resumed_ts': antigo - 9 * 86400})
            monitor.write_json(monitor.state_files['last_run'], sem_rodar); monitor.warnings = []
            assert monitor._run() == EXIT_OK
            assert any('sem rodar' in w for w in monitor.warnings), monitor.warnings
            monitor.remove(monitor.state_files['undelivered'])
            # pausa aberta + "run" manual (timer DESLIGADO): a pausa continua — quem fecharia o registro seria o timer voltando
            monitor.cmd = lambda name, args=None, *a, **k: (1, 'disabled', '') if (args or [None])[0] == 'is-enabled' else (3, 'inactive', '')
            monitor.write_json(monitor.state_files['pause'], {'since_ts': int(time.time()) - 60, 'since': 'agora'})
            monitor.write_json(monitor.state_files['last_run'], {'ended': 'agora', 'ended_ts': int(time.time()) - 30, 'status': 'OK'}); monitor.warnings = []
            assert monitor._run() == EXIT_OK and paused_state(monitor)   # ainda pausado
            # timer religado à mão (habilitado e ativo): o ciclo seguinte fecha a pausa (sem falso "pausado" no status)
            monitor.cmd = lambda name, args=None, *a, **k: (0, 'enabled', '')
            monitor.warnings = []
            assert monitor._run() == EXIT_OK and not paused_state(monitor)
            assert 'à mão' in monitor.read_json(monitor.state_files['pause'], {}).get('resumed_by', '')
            monitor.cmd = lambda name, args=None, *a, **k: (0, '', '')   # os ciclos seguintes não dependem do systemctl
            ultimo = monitor.read_json(monitor.state_files['last_run'], {})
            assert ultimo.get('status') == 'OK' and to_int(ultimo.get('started_ts'), 0) > 0 and to_int(ultimo.get('ended_ts'), 0) > 0
            # Telegram DESLIGADO (a frota começa assim): ausência vira só linha de log — nunca uma pendência que não sairia
            cfg['telegram']['enabled'] = False
            monitor.remove(monitor.state_files['undelivered'])
            monitor.remove(monitor.state_files['pause'])   # sem pausa explicando: a ausência é real
            monitor.write_json(monitor.state_files['last_run'], sem_rodar); monitor.warnings = []
            assert monitor._run() == EXIT_OK and not any('sem rodar' in w for w in monitor.warnings), monitor.warnings
            assert not monitor.state_files['undelivered'].exists()   # nada guardado "para o próximo ciclo" (seria para sempre)
            # aviso que ficou guardado ANTES de o canal ser desligado: sai da pendência no ciclo seguinte
            monitor.write_json(monitor.state_files['undelivered'], {'gap': 'monitor ficou 4h00min sem rodar (antigo)'})
            monitor.warnings = []
            assert monitor._run() == EXIT_OK and not monitor.state_files['undelivered'].exists()
            cfg['telegram']['enabled'] = True
        finally:
            shutil.rmtree(base, ignore_errors=True)

    @test
    def status_pause_resume_restart():
        """status não altera nada e devolve rc 0/1/2 conforme o caso; pause desliga (ou só para, com --for) e registra;
        pausa nova cancela a volta anterior; resume religa; restart dispara; FailedUnits não denuncia as unidades do
        próprio monitor."""
        base = Path(tempfile.mkdtemp(prefix='sm-selftest-'))
        global timer_facts
        real_facts = timer_facts
        try:
            cfg = copy.deepcopy(get_defaults())
            cfg['paths']['log_dir'] = str(base)
            cfg['systemd'].update({'unit_name': 'sm-a', 'unit_dir': str(base / 'units')})
            monitor = Monitor(cfg, base)
            chamadas = []
            def cmd(name, args=None, *a, **k):
                args = list(args or []); chamadas.append((name, tuple(args)))
                if name == 'systemctl' and args[:1] == ['--failed']:
                    return (0, 'sm-a.service loaded failed failed x\nsm-a-resume.service loaded failed failed x\n'
                              'ruim.service loaded failed failed Desc\n', '')
                return (0, '', '')
            monitor.cmd = cmd
            assert monitor.check_failed_units({'enabled': True, 'ignore': []}) == ['FAILED UNIT: ruim.service (load=loaded active=failed)']
            assert 0 < boot_time() < time.time()
            sonda = Monitor(cfg, base)
            sonda.cmd = lambda name, args=None, *a, **k: (124, '', 'timeout após 20s')
            assert timer_facts(sonda) == {'enabled': '?', 'active': '?'}, timer_facts(sonda)   # systemctl pendurado: não afirma
            sonda.cmd = lambda name, args=None, *a, **k: (4, '', 'Unit sm-a.timer could not be found.')
            assert timer_facts(sonda) == {'enabled': 'not-found', 'active': 'not-found'}
            sonda.cmd = lambda name, args=None, *a, **k: (0, 'enabled', '') if (args or [])[0] == 'is-enabled' else (3, 'inactive', '')
            assert timer_facts(sonda) == {'enabled': 'enabled', 'active': 'no'}
            sonda.cmd = lambda name, args=None, *a, **k: (0, 'enabled', '') if (k.get('env') or {}).get('LC_ALL') == 'C' else (5, '', 'saída traduzida')
            assert timer_facts(sonda) == {'enabled': 'enabled', 'active': 'yes'}   # sempre em inglês
            cfgdir = base / 'cfg'; cfgdir.mkdir()
            (cfgdir / SETTINGS_FILE).write_text(json.dumps({'paths': {'log_dir': str(base)}, 'systemd': {'unit_name': 'sm-a'},
                                                            'telegram': {'enabled': True}, 'terminal_notify': {'enabled': False},
                                                            'sudo_command': '', 'commands': {'systemctl': '/bin/true'}}), encoding='utf-8')
            (cfgdir / TOKENS_FILE).write_text('{}', encoding='utf-8')
            estado_fatos = {}
            timer_facts = lambda m: dict(estado_fatos)
            def status():
                saida = io.StringIO()
                with contextlib.redirect_stdout(saida):
                    rc = cmd_status(cfgdir)
                return rc, saida.getvalue()
            estado_fatos.update({'enabled': 'not-found', 'active': 'not-found'})
            rc, texto = status()
            assert rc == EXIT_FAIL and 'PRECISA DE ATENÇÃO' in texto and 'NÃO registrado' in texto and 'último ciclo: desconhecido' in texto, texto
            estado_fatos.update({'enabled': 'enabled', 'active': 'yes'})
            monitor.write_json(monitor.state_files['last_run'], {'ended': 'agora', 'started_ts': int(time.time()), 'ended_ts': int(time.time()), 'status': 'OK'})
            rc, texto = status()
            assert rc == EXIT_OK and 'SAUDÁVEL' in texto and 'último ciclo: agora OK' in texto, texto
            # timer certo mas último ciclo em FAIL: não é saudável (rc=1)
            monitor.write_json(monitor.state_files['last_run'], {'ended': 'agora', 'started_ts': int(time.time()), 'ended_ts': int(time.time()), 'status': 'FAIL'})
            rc, texto = status()
            assert rc == EXIT_FAIL and 'PRECISA DE ATENÇÃO' in texto and 'agora FAIL' in texto, texto
            monitor.write_json(monitor.state_files['last_run'], {'ended': 'agora', 'started_ts': int(time.time()), 'ended_ts': int(time.time()), 'status': 'OK'})
            # Telegram desligado + aviso de ausência que ficou guardado ANTES: não há como entregar — não derruba o status
            config_st = json.loads((cfgdir / SETTINGS_FILE).read_text(encoding='utf-8'))
            config_st['telegram']['enabled'] = False
            (cfgdir / SETTINGS_FILE).write_text(json.dumps(config_st), encoding='utf-8')
            monitor.write_json(monitor.state_files['undelivered'], {'gap': 'monitor ficou 4h00min sem rodar (antigo)'})
            rc, texto = status()
            assert rc == EXIT_OK and 'Telegram está desligado' in texto, texto
            monitor.remove(monitor.state_files['undelivered'])
            config_st['telegram']['enabled'] = True
            (cfgdir / SETTINGS_FILE).write_text(json.dumps(config_st), encoding='utf-8')
            monitor.write_json(monitor.state_files['undelivered'], {'count': 2, 'first': 'a', 'last': 'b'})
            rc, texto = status()
            assert rc == EXIT_FAIL and 'alertas que NÃO chegaram ao Telegram: 2' in texto, texto
            # com o Telegram desligado na configuração a pendência não derruba o status (não há para onde mandar), mas é mostrada
            settings = json.loads((cfgdir / SETTINGS_FILE).read_text(encoding='utf-8')); settings['telegram'] = {'enabled': False}
            (cfgdir / SETTINGS_FILE).write_text(json.dumps(settings), encoding='utf-8')
            rc, texto = status()
            assert rc == EXIT_OK and 'SAUDÁVEL' in texto and 'o Telegram está desligado' in texto, texto
            settings['telegram'] = {'enabled': True}
            (cfgdir / SETTINGS_FILE).write_text(json.dumps(settings), encoding='utf-8')
            monitor.remove(monitor.state_files['undelivered'])
            # pausa simples: desabilita o timer (sobrevive a reboot)
            saida = io.StringIO()
            with contextlib.redirect_stdout(saida):
                assert cmd_pause(monitor, argparse.Namespace(for_=None, motivo='manutenção do banco')) == EXIT_OK
            assert chamadas[-2:] == [('systemctl', ('disable', '--now', 'sm-a.timer')), ('systemctl', ('stop', 'sm-a-resume.timer'))], chamadas[-2:]
            assert 'NÃO religam' in saida.getvalue() and 'sobrevive a reboot' in saida.getvalue()
            pausa = monitor.read_json(monitor.state_files['pause'], {})
            assert pausa.get('reason') == 'manutenção do banco' and not pausa.get('until_ts') and paused_state(monitor) == pausa
            rc, texto = status()
            assert rc == EXIT_FAIL and 'pausado desde' in texto and 'manutenção do banco' in texto, texto
            # pausa com volta automática: o timer segue HABILITADO, só PARADO (um reboot encerra a pausa), e a volta é agendada
            saida = io.StringIO()
            with contextlib.redirect_stdout(saida):
                assert cmd_pause(monitor, argparse.Namespace(for_='1h30m', motivo=None)) == EXIT_OK
            assert chamadas[-4] == ('systemctl', ('enable', 'sm-a.timer')) and chamadas[-3] == ('systemctl', ('stop', '--now', 'sm-a.timer')) \
                and chamadas[-2] == ('systemctl', ('stop', 'sm-a-resume.timer')), chamadas[-4:]   # o timer para ANTES de a volta anterior ser cancelada
            assert chamadas[-1][0] == 'systemd-run' and chamadas[-1][1][1] == '5400s' and chamadas[-1][1][-1] == 'resume', chamadas[-1]
            assert 'volta sozinho' in saida.getvalue() and 'reboot' in saida.getvalue()
            assert to_int(monitor.read_json(monitor.state_files['pause'], {}).get('until_ts'), 0) > time.time() + 5300
            # --for inválido: não mexe em nada (a volta agendada antes continua valendo)
            chamadas.clear()
            with contextlib.redirect_stderr(io.StringIO()) as erros6:
                assert cmd_pause(monitor, argparse.Namespace(for_='abc', motivo=None)) == EXIT_CONFIG
            assert chamadas == [] and 'inválido' in erros6.getvalue()
            assert to_int(monitor.read_json(monitor.state_files['pause'], {}).get('until_ts'), 0) > time.time() + 5300
            # --for absurdo (acima de 365 dias) é recusado na validação, sem tocar em nada (a data da volta nem existe)
            chamadas.clear()
            with contextlib.redirect_stderr(io.StringIO()) as erros9:
                assert cmd_pause(monitor, argparse.Namespace(for_='3000000d', motivo=None)) == EXIT_CONFIG
            assert chamadas == [] and '365d' in erros9.getvalue()
            # --for vazio é recusado: não vira pausa comum em silêncio
            chamadas.clear()
            with contextlib.redirect_stderr(io.StringIO()) as erros14:
                assert cmd_pause(monitor, argparse.Namespace(for_='', motivo=None)) == EXIT_CONFIG
            assert chamadas == [] and 'inválido' in erros14.getvalue()
            # --for com o enable do timer falhando: rc=1 e NADA alterado (não promete uma volta que o reboot não cumpriria)
            def cmd_sem_enable(name, args=None, *a, **k):
                return (1, '', 'Unit sm-a.timer is masked') if name == 'systemctl' and (args or [''])[0] == 'enable' else cmd(name, args)
            monitor.cmd = cmd_sem_enable; chamadas.clear(); antes_pausa = monitor.read_json(monitor.state_files['pause'], {})
            with contextlib.redirect_stderr(io.StringIO()) as erros7:
                assert cmd_pause(monitor, argparse.Namespace(for_='30m', motivo=None)) == EXIT_FAIL
            assert chamadas == [] and 'habilitar' in erros7.getvalue(), (chamadas, erros7.getvalue())
            assert monitor.read_json(monitor.state_files['pause'], {}) == antes_pausa   # nem a volta agendada antes foi cancelada
            # pausa comum com o disable do timer falhando: rc=1 e a pausa NÃO fica registrada (senão o status diria "pausado" com o timer ligado)
            def cmd_sem_disable(name, args=None, *a, **k):
                return (1, '', 'Failed to disable unit: Access denied') if name == 'systemctl' and (args or [''])[0] == 'disable' else cmd(name, args)
            monitor.cmd = cmd_sem_disable; chamadas.clear()
            with contextlib.redirect_stderr(io.StringIO()) as erros8:
                assert cmd_pause(monitor, argparse.Namespace(for_=None, motivo='x')) == EXIT_FAIL
            assert 'Access denied' in erros8.getvalue() and 'não foi alterada' in erros8.getvalue(), erros8.getvalue()   # havia uma pausa --for: nada foi tocado
            assert monitor.read_json(monitor.state_files['pause'], {}) == antes_pausa
            monitor.remove(monitor.state_files['pause'])   # sem pausa anterior: o monitor segue rodando e o erro diz isso
            with contextlib.redirect_stderr(io.StringIO()) as erros8b:
                assert cmd_pause(monitor, argparse.Namespace(for_=None, motivo='x')) == EXIT_FAIL
            assert 'NÃO foi pausado' in erros8b.getvalue() and not monitor.state_files['pause'].exists(), erros8b.getvalue()
            monitor.write_json(monitor.state_files['pause'], antes_pausa)
            # pausa comum feita, depois --for com o stop falhando: o --for habilitou o timer — a pausa comum anterior é devolvida
            monitor.cmd = cmd
            with contextlib.redirect_stdout(io.StringIO()):
                assert cmd_pause(monitor, argparse.Namespace(for_=None, motivo='pausa comum')) == EXIT_OK
            pausa_comum = monitor.read_json(monitor.state_files['pause'], {})
            def cmd_sem_stop(name, args=None, *a, **k):
                return (1, '', 'Failed to stop sm-a.timer: Access denied') if name == 'systemctl' and (args or [''])[0] == 'stop' else cmd(name, args)
            monitor.cmd = cmd_sem_stop; chamadas.clear()
            with contextlib.redirect_stderr(io.StringIO()) as erros10:
                assert cmd_pause(monitor, argparse.Namespace(for_='30m', motivo=None)) == EXIT_FAIL
            assert 'continua valendo' in erros10.getvalue() and chamadas[-1] == ('systemctl', ('disable', '--now', 'sm-a.timer')), (chamadas, erros10.getvalue())
            assert monitor.read_json(monitor.state_files['pause'], {}) == pausa_comum
            # pausa --for em vigor e uma pausa NOVA que falha: a volta que estava agendada NÃO é cancelada (o registro anterior continua verdadeiro)
            monitor.cmd = cmd
            with contextlib.redirect_stdout(io.StringIO()):
                assert cmd_pause(monitor, argparse.Namespace(for_='2h', motivo=None)) == EXIT_OK
            pausa_for = monitor.read_json(monitor.state_files['pause'], {})
            monitor.cmd = cmd_sem_stop; chamadas.clear()
            with contextlib.redirect_stderr(io.StringIO()) as erros12:
                assert cmd_pause(monitor, argparse.Namespace(for_='3h', motivo=None)) == EXIT_FAIL
            assert chamadas == [('systemctl', ('enable', 'sm-a.timer'))] and 'não foi alterada' in erros12.getvalue(), (chamadas, erros12.getvalue())
            monitor.cmd = cmd_sem_disable; chamadas.clear()
            with contextlib.redirect_stderr(io.StringIO()) as erros13:
                assert cmd_pause(monitor, argparse.Namespace(for_=None, motivo=None)) == EXIT_FAIL
            assert chamadas == [] and 'não foi alterada' in erros13.getvalue(), (chamadas, erros13.getvalue())   # pausa comum com o disable falhando: idem, nada tocado
            assert monitor.read_json(monitor.state_files['pause'], {}) == pausa_for
            # --for com o systemd-run E o disable de emergência falhando: o registro diz a verdade — a pausa vale só até um reboot
            def cmd_sem_run_dis(name, args=None, *a, **k):
                if name == 'systemd-run' or (name == 'systemctl' and (args or [''])[0] == 'disable'):
                    return (1, '', 'boom')
                return cmd(name, args)
            monitor.cmd = cmd_sem_run_dis; saida11 = io.StringIO()
            with contextlib.redirect_stdout(saida11), contextlib.redirect_stderr(io.StringIO()):
                assert cmd_pause(monitor, argparse.Namespace(for_='20m', motivo=None)) == EXIT_FAIL
            registro11 = monitor.read_json(monitor.state_files['pause'], {})
            assert 'até um REBOOT' in saida11.getvalue() and registro11.get('mode') == 'stop' and not registro11.get('until_ts'), (saida11.getvalue(), registro11)
            rc, texto = status()
            assert rc == EXIT_FAIL and 'reboot da máquina encerra a pausa' in texto and 'sobrevive a reboot' not in texto, texto
            monitor.cmd = cmd
            # --motivo é guardado como digitado, cortado em 200 caracteres (vai para o status e para o log)
            with contextlib.redirect_stdout(io.StringIO()):
                assert cmd_pause(monitor, argparse.Namespace(for_=None, motivo='m' * 300)) == EXIT_OK
            assert len(monitor.read_json(monitor.state_files['pause'], {}).get('reason')) == 200
            # pausa nova cancela a volta agendada antes (o monitor NÃO volta sozinho no meio da manutenção)
            with contextlib.redirect_stdout(io.StringIO()) as saida4:
                assert cmd_pause(monitor, argparse.Namespace(for_=None, motivo=None)) == EXIT_OK
            assert chamadas[-2:] == [('systemctl', ('disable', '--now', 'sm-a.timer')), ('systemctl', ('stop', 'sm-a-resume.timer'))], chamadas[-2:]
            assert not monitor.read_json(monitor.state_files['pause'], {}).get('until_ts') and 'sem volta automática' in saida4.getvalue()
            # systemd-run falhando: a pausa vale, mas fica sem volta — rc=1 e aviso
            def cmd_sem_run(name, args=None, *a, **k):
                return (1, '', 'systemd-run: boom') if name == 'systemd-run' else cmd(name, args)
            monitor.cmd = cmd_sem_run
            chamadas.clear()   # só as chamadas DESTA pausa: o disable logo abaixo tem que ser dele
            saida5 = io.StringIO()
            with contextlib.redirect_stdout(saida5):
                assert cmd_pause(monitor, argparse.Namespace(for_='20m', motivo=None)) == EXIT_FAIL
            assert 'SEM volta' in saida5.getvalue() and 'sobrevive a reboot' in saida5.getvalue()
            assert not monitor.read_json(monitor.state_files['pause'], {}).get('until_ts') \
                and monitor.read_json(monitor.state_files['pause'], {}).get('mode') == 'disable'   # virou pausa comum: um reboot não traz o monitor de volta
            assert chamadas[-4:] == [('systemctl', ('enable', 'sm-a.timer')), ('systemctl', ('stop', '--now', 'sm-a.timer')),
                                     ('systemctl', ('stop', 'sm-a-resume.timer')), ('systemctl', ('disable', '--now', 'sm-a.timer'))], chamadas
            monitor.cmd = cmd
            # reboot depois de uma pausa com volta automática: a pausa acabou com a máquina; o status explica
            monitor.write_json(monitor.state_files['pause'], {'since_ts': boot_time() - 3600, 'until_ts': boot_time() + 60, 'since': 'antes do boot', 'until': 'x'})
            assert paused_state(monitor) == {}
            rc, texto = status()
            assert rc == EXIT_OK and 'terminou com um reboot' in texto and 'pausado desde' not in texto, texto
            # reboot, mas o timer NÃO voltou (desabilitado): a pausa segue — e o install não vai religar nada
            estado_fatos.update({'enabled': 'disabled', 'active': 'no'})
            assert paused_state(monitor).get('since') == 'antes do boot'
            rc, texto = status()
            assert rc == EXIT_FAIL and 'pausado desde' in texto and 'NÃO aconteceu' in texto, texto   # a volta era para "x": venceu
            # pausa aberta mas o timer já foi religado à mão: o status diz que ela vale só até o próximo ciclo
            monitor.write_json(monitor.state_files['pause'], {'since_ts': int(time.time()) - 60, 'since': 'agora pouco',
                                                              'until_ts': int(time.time()) + 3600, 'until': 'daqui a 1h'})
            estado_fatos.update({'enabled': 'enabled', 'active': 'yes'})
            rc, texto = status()
            assert rc == EXIT_FAIL and 'já está religado' in texto and 'volta sozinho em daqui a 1h' in texto, texto
            monitor.remove(monitor.state_files['pause'])
            with contextlib.redirect_stdout(io.StringIO()) as saida6:
                assert cmd_pause(monitor, argparse.Namespace(for_=None, motivo=None)) == EXIT_OK
            chamadas.clear()
            saida2 = io.StringIO()
            with contextlib.redirect_stdout(saida2):
                assert cmd_resume(monitor) == EXIT_OK
            assert chamadas == [('systemctl', ('stop', 'sm-a-resume.timer')), ('systemctl', ('enable', '--now', 'sm-a.timer'))], chamadas
            assert to_int(monitor.read_json(monitor.state_files['pause'], {}).get('resumed_ts'), 0) > 0 and not paused_state(monitor)
            assert 'religado' in saida2.getvalue()
            # religar falhou: o registro fica aberto (continua pausado de verdade)
            def cmd_sem_enable(name, args=None, *a, **k):
                return (1, '', 'boom') if name == 'systemctl' and (args or [None])[0] == 'enable' else cmd(name, args)
            monitor.cmd = cmd_sem_enable
            with contextlib.redirect_stdout(io.StringIO()):
                assert cmd_pause(monitor, argparse.Namespace(for_=None, motivo=None)) == EXIT_OK
            chamadas.clear()
            with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
                assert cmd_resume(monitor) == EXIT_FAIL
            assert paused_state(monitor)
            monitor.cmd = cmd
            with contextlib.redirect_stdout(io.StringIO()):
                assert cmd_resume(monitor) == EXIT_OK
            chamadas.clear()
            with contextlib.redirect_stdout(io.StringIO()):
                assert cmd_restart(monitor) == EXIT_OK
            assert chamadas == [('systemctl', ('start', 'sm-a.service'))], chamadas
            # com o monitor pausado: dispara o ciclo avulso e AVISA que o timer continua desligado
            monitor.write_json(monitor.state_files['pause'], {'since_ts': int(time.time()) - 60, 'since': 'agora'})
            with contextlib.redirect_stdout(io.StringIO()) as saida_r:
                assert cmd_restart(monitor) == EXIT_OK
            assert 'pausado' in saida_r.getvalue(), saida_r.getvalue()
            monitor.remove(monitor.state_files['pause'])
            if euid() != 0:   # sem root e sem sudo_command: explica em vez de tentar
                monitor.config['sudo_command'] = ''; chamadas.clear()
                erros = io.StringIO()
                with contextlib.redirect_stderr(erros):
                    assert cmd_restart(monitor) == EXIT_FAIL
                assert chamadas == [] and f'sudo {TOOL_NAME} restart' in erros.getvalue()   # TOOL_NAME: de um backup, o nome do arquivo é outro
            # configuração inválida que carrega: rc=2 (igual ao validate)
            (cfgdir / SETTINGS_FILE).write_text(json.dumps({'systemd': {'unit_name': 'sm-a', 'chave_que_nao_existe': 1}}), encoding='utf-8')
            saida3 = io.StringIO()
            with contextlib.redirect_stdout(saida3):
                assert cmd_status(cfgdir) == EXIT_CONFIG
            assert 'INVÁLIDA' in saida3.getvalue()
            # sinônimos aceitos pelo CLI: stop = pause, start = resume
            args_stop = build_parser().parse_args(['stop', '--for', '90s', '--motivo', 'x'])
            assert args_stop.command == 'stop' and args_stop.for_ == '90s' and build_parser().parse_args(['start']).command == 'start'
            assert parse_duration('90s') == 90 and parse_duration('45m') == 2700 and parse_duration('2h') == 7200 and parse_duration('1d') == 86400 \
                and parse_duration('1h30m') == 5400 and parse_duration('') == 0 and parse_duration('30m1h') == 0 and parse_duration('abc') == 0
            assert human_seconds(45) == '45s' and human_seconds(3740) == '1h02min' and human_seconds(90060) == '1d 1h' and human_seconds(5400) == '1h30min'
        finally:
            timer_facts = real_facts
            shutil.rmtree(base, ignore_errors=True)

    @test
    def defaults_valid():
        errors, _ = validate_config(get_defaults(), None, get_defaults())
        assert not errors, errors

    linux_only = {'pin_sudo_user_env', 'dono_exemplo_sem_peton', 'pin_before_monitor',
                  'heuristic_candidates', 'migrate_state_roundtrip', 'timer_notes',
                  'unreadable_config_dir', 'uninstall_needs_registry', 'write_only_if_changed',
                  'install_repeated_writes_nothing_and_respects_pause', 'record_prune_per_config',
                  'pinned_home_user_stable', 'restarts_report_errors', 'terminal_channel_config'}
    failures = 0
    for fn in tests:
        if not IS_LINUX and fn.__name__ in linux_only:
            print(f'skip  {fn.__name__} (Linux/systemd)')
            continue
        try:
            fn()
            print(f'ok    {fn.__name__}')
        except (Exception, SystemExit) as exc:   # qualquer erro dentro de um teste é falha do teste — e a linha diz onde
            failures += 1
            print(f'FAIL  {fn.__name__}: {exc!r}' if isinstance(exc, AssertionError)
                  else f'FAIL  {fn.__name__}: {type(exc).__name__}: {str(exc)[:200]}')
            quadros = traceback.extract_tb(exc.__traceback__)
            quadros = [f for f in quadros if Path(f.filename).name == Path(__file__).name] or quadros   # o último quadro DENTRO do programa
            for frame in quadros[-1:]:
                print(f'      {Path(frame.filename).name}:{frame.lineno}  {str(frame.line)[:160]}')
    print(f'{len(tests) - failures}/{len(tests)} testes ok')
    return EXIT_OK if not failures else EXIT_FAIL


# ============================================================================
# ADAPTADORES DE PLATAFORMA (v0.63) — UM código, três sistemas.
# O núcleo acima (config, checks, alertas, histórico) é idêntico em
# Windows/Linux/macOS. Só o que está aqui — e os desvios marcados
# "adaptador" nas funções do núcleo — sabe em que SO está rodando:
#   scheduler : systemd (Linux) | schtasks oculto via pythonw/VBS (Windows)
#               | launchd LaunchAgent (macOS)
#   probes    : /proc (Linux) | ctypes+netstat/sc/wevtutil (Windows)
#               | vm_stat/sysctl/lsof/launchctl (macOS); nvidia-smi nos três
# ============================================================================

def _win_no_window_kwargs():
    """CREATE_NO_WINDOW: nenhum processo filho abre janela de terminal no Windows.
    Era isto (python.exe + filhos netstat/sc) que piscava 2 janelas a cada ciclo."""
    if IS_WINDOWS:
        return {'creationflags': getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)}
    return {}


def probe_gpu():
    """[(util%, vram_used_mb, vram_total_mb, temp_c)] via nvidia-smi; [] sem GPU/driver."""
    exe = shutil.which('nvidia-smi')
    if not exe:
        return []
    rc, out, _ = Monitor.run_raw([exe, '--query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu',
                                  '--format=csv,noheader,nounits'], timeout=20)
    gpus = []
    if rc == 0:
        for line in out.splitlines():
            parts = [p.strip() for p in line.split(',')]
            try:
                gpus.append({'util': float(parts[0]), 'mem_used_mb': float(parts[1]),
                             'mem_total_mb': float(parts[2]), 'temp_c': float(parts[3])})
            except (ValueError, IndexError):
                continue
    return gpus


def probe_ram():
    """{'used_pct': float|None, 'avail_gb': float|None} nos três SOs."""
    if IS_WINDOWS:
        try:
            import ctypes
            class _MS(ctypes.Structure):
                _fields_ = [('dwLength', ctypes.c_ulong), ('dwMemoryLoad', ctypes.c_ulong)] + \
                           [(n, ctypes.c_ulonglong) for n in
                            ('ullTotalPhys', 'ullAvailPhys', 'ullTotalPageFile', 'ullAvailPageFile',
                             'ullTotalVirtual', 'ullAvailVirtual', 'ullAvailExtendedVirtual')]
            ms = _MS()
            ms.dwLength = ctypes.sizeof(_MS)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
                return {'used_pct': float(ms.dwMemoryLoad), 'avail_gb': ms.ullAvailPhys / 1e9}
        except Exception:
            pass
        return {'used_pct': None, 'avail_gb': None}
    if IS_MACOS:
        try:
            total = int(subprocess.run(['sysctl', '-n', 'hw.memsize'], capture_output=True,
                                       text=True, timeout=10).stdout.strip())
            vm = subprocess.run(['vm_stat'], capture_output=True, text=True, timeout=10).stdout
            page = 4096
            m = re.search(r'page size of (\d+) bytes', vm)
            if m:
                page = int(m.group(1))
            free_pages = 0
            for key in ('Pages free', 'Pages inactive', 'Pages speculative'):
                m = re.search(rf'{key}:\s+(\d+)', vm)
                if m:
                    free_pages += int(m.group(1))
            avail = free_pages * page
            return {'used_pct': 100.0 * (1 - avail / total) if total else None, 'avail_gb': avail / 1e9}
        except Exception:
            return {'used_pct': None, 'avail_gb': None}
    try:
        info = dict(re.findall(r'(\w+):\s+(\d+)', Path('/proc/meminfo').read_text(encoding='utf-8')))
        total, avail = int(info['MemTotal']), int(info['MemAvailable'])
        return {'used_pct': 100.0 * (1 - avail / total), 'avail_gb': avail / 1e6}
    except Exception:
        return {'used_pct': None, 'avail_gb': None}


def probe_uptime_s():
    if IS_WINDOWS:
        try:
            import ctypes
            return ctypes.windll.kernel32.GetTickCount64() / 1000.0
        except Exception:
            return None
    if IS_MACOS:
        try:
            out = subprocess.run(['sysctl', '-n', 'kern.boottime'], capture_output=True,
                                 text=True, timeout=10).stdout
            m = re.search(r'sec\s*=\s*(\d+)', out)
            return max(0.0, time.time() - int(m.group(1))) if m else None
        except Exception:
            return None
    try:
        return float(Path('/proc/uptime').read_text(encoding='utf-8').split()[0])
    except Exception:
        return None


def ping_once(target, timeout_s=2):
    """(ok, detalhe) — ping do SO, sem janela no Windows."""
    timeout_s = max(1, int(timeout_s))
    if IS_WINDOWS:
        args = ['ping', '-n', '1', '-w', str(timeout_s * 1000), str(target)]
    elif IS_MACOS:
        args = ['ping', '-c', '1', '-W', str(timeout_s * 1000), str(target)]
    else:
        args = ['ping', '-c', '1', '-W', str(timeout_s), str(target)]
    rc, out, err = Monitor.run_raw(args, timeout=timeout_s + 3)
    detail = ''
    m = re.search(r'time[=<]([\d.]+)\s*ms', out)
    if m:
        detail = f'{m.group(1)}ms'
    elif rc != 0:
        detail = (err or out).strip().splitlines()[-1][:80] if (err or out).strip() else f'rc={rc}'
    return rc == 0, detail


def _parse_netstat_win(text):
    """netstat -ano (Windows) -> entradas no formato de gather_listening_sockets."""
    entries = []
    for line in text.splitlines():
        m = re.match(r'\s*(TCP|UDP)\s+(\S+)\s+(\S+)\s+(?:(\S+)\s+)?(\d+)\s*$', line)
        if not m:
            continue
        proto, local, _remote, state, pid = m.groups()
        if proto == 'TCP' and state != 'LISTENING':
            continue
        host, port = split_local_address(local)
        entries.append({'proto': proto.lower(), 'local_addr': local, 'host': host, 'port': port,
                        'scope': scope_label(host), 'processes': [f'pid:{pid}']})
    return entries


def _service_state(name):
    """Estado de um serviço: running|stopped|missing|unknown (Win: sc, Mac: launchctl, Linux: systemctl)."""
    if IS_WINDOWS:
        rc, out, _ = Monitor.run_raw(['sc', 'query', str(name)], timeout=20)
        if rc != 0:
            return 'missing'
        m = re.search(r'STATE\s*:\s*\d+\s+(\w+)', out)
        state = m.group(1).lower() if m else 'unknown'
        return 'running' if state == 'running' else 'stopped' if state in ('stopped', 'stop_pending') else state
    if IS_MACOS:
        rc, out, _ = Monitor.run_raw(['launchctl', 'list', str(name)], timeout=20)
        if rc != 0:
            return 'missing'
        return 'running' if re.search(r'"PID"\s*=\s*\d+', out) else 'stopped'
    rc, out, err = Monitor.run_raw(['systemctl', 'is-active', str(name)], timeout=20)
    status = (out or err or '').strip()
    return 'running' if status == 'active' else 'stopped' if status in ('inactive', 'failed') else status or 'unknown'


# ---------------------------------------------------------------- checks novos
# (RAM/GPU/Services/Uptime/Events/Ping: vieram do porte Windows e agora valem
#  nos três SOs; onde a fonte não existe o check é pulado, nunca falha à toa)

def _check_ram(self, section):
    ram = probe_ram()
    if ram['used_pct'] is None:
        return []
    limit = to_float(section.get('max_percent'), 95.0)
    return [f"RAM {ram['used_pct']:.0f}% acima do limite {limit:.0f}% (OVER METRIC)"] if ram['used_pct'] > limit else []


def _check_gpu(self, section):
    failures = []
    max_temp = to_float(section.get('max_temp_c'), 90.0)
    max_util = to_float(section.get('max_util_percent'), 0.0)
    max_vram = to_float(section.get('max_vram_percent'), 0.0)
    for i, gpu in enumerate(probe_gpu()):
        if gpu['temp_c'] > max_temp:
            failures.append(f"GPU{i} {gpu['temp_c']:.0f}C acima do limite {max_temp:.0f}C")
        if max_util > 0 and gpu['util'] > max_util:
            failures.append(f"GPU{i} load {gpu['util']:.0f}% acima do limite {max_util:.0f}% (OVER METRIC)")
        if max_vram > 0 and gpu['mem_total_mb'] and 100.0 * gpu['mem_used_mb'] / gpu['mem_total_mb'] > max_vram:
            failures.append(f"GPU{i} VRAM {gpu['mem_used_mb']:.0f}/{gpu['mem_total_mb']:.0f}MB acima de {max_vram:.0f}% (OVER METRIC)")
    return failures


def _check_services(self, section):
    failures = []
    for item in section.get('items') or []:
        if not isinstance(item, dict) or not item.get('name') or not to_bool(item.get('enabled'), True):
            continue
        expected = str(item.get('expected', 'running')).strip().lower()
        expected = {'active': 'running', 'inactive': 'stopped'}.get(expected, expected)
        state = _service_state(item['name'])
        if expected != '*' and state != expected:
            failures.append(f"Serviço {item['name']}: esperado {expected}, está {state}")
    return failures


def _check_uptime(self, section):
    up = probe_uptime_s()
    max_days = to_float(section.get('max_days'), 0.0)
    if up is None or max_days <= 0:
        return []
    return [f'Uptime {up / 86400:.1f}d acima do limite {max_days:.0f}d (reboot pendente?)'] if up > max_days * 86400 else []


def _check_events(self, section):
    """Windows: eventos Critical/Error do log System (wevtutil). Linux: journal
    prioridade err..emerg. macOS: sem fonte equivalente barata — pulado."""
    hours = max(1, to_int(section.get('hours'), 1))
    limit = to_int(section.get('max'), 50)
    if IS_WINDOWS:
        query = f'*[System[(Level=1 or Level=2) and TimeCreated[timediff(@SystemTime) <= {hours * 3600000}]]]'
        rc, out, err = Monitor.run_raw(['wevtutil', 'qe', 'System', f'/q:{query}', f'/c:{limit + 1}',
                                        '/f:text', '/rd:true'], timeout=60)
        if rc != 0:
            return [f'Events: wevtutil falhou (rc={rc}): {(err or out)[:80]}']
        count = out.count('Event[')
    elif IS_LINUX:
        rc, out, err = self.cmd('journalctl', ['--since', f'{hours} hours ago', '-p', 'err',
                                               '--no-pager', '-q', '--output=cat'], privileged=True)
        if rc != 0:
            return []  # sem journal/permissão: RestartLoops/FailedUnits já cobrem; não duplicar ruído
        count = len([line for line in out.splitlines() if line.strip()])
    else:
        return []
    return [f'Eventos críticos/erro ({hours}h): {count} acima do limite {limit}'] if count > limit else []


def _check_ping(self, section):
    failures = []
    for item in section.get('items') or []:
        if not isinstance(item, dict) or not to_bool(item.get('enabled'), True):
            continue
        target = str(item.get('target') or item.get('host') or '').strip()
        if not target:
            continue
        retries = max(1, to_int(item.get('retries'), 1))
        pause = max(0, to_int(item.get('retry_pause_seconds'), 2))
        ok, detail = False, ''
        for attempt in range(retries):  # pausa/retries antes de declarar falha (OVER METRIC)
            ok, detail = ping_once(target, item.get('timeout_seconds', 2))
            if ok:
                break
            if attempt + 1 < retries and pause:
                time.sleep(pause)
        if not ok:
            label = str(item.get('name') or target)
            failures.append(f'Ping {label} ({target}) falhou após {retries} tentativa(s)' + (f': {detail}' if detail else ''))
    return failures


for _name, _fn in (('RAM', _check_ram), ('GPU', _check_gpu), ('Services', _check_services),
                   ('Uptime', _check_uptime), ('Events', _check_events), ('Ping', _check_ping)):
    setattr(Monitor, _fn.__name__, _fn)
    CHECK_REGISTRY[_name] = _fn.__name__


# ---------------------------------------------------------------- scheduler
def scheduler_kind():
    return 'schtasks' if IS_WINDOWS else 'launchd' if IS_MACOS else 'systemd'


def _pythonw():
    """pythonw.exe ao lado do python atual (sem console); '' se não houver."""
    exe = Path(sys.executable)
    for candidate in (exe.with_name('pythonw.exe'), shutil.which('pythonw') or ''):
        if candidate and Path(candidate).is_file():
            return str(candidate)
    return ''


def _hidden_launcher(config_dir: Path) -> Path:
    """Fallback sem pythonw: VBS que roda o comando com janela oculta (0 = hidden)."""
    launcher = config_dir / 'server-monitor-hidden.vbs'
    command = f'""{sys.executable}"" ""{SCRIPT_PATH}"" check --config-dir ""{config_dir}""'
    text = f'CreateObject("Wscript.Shell").Run "{command}", 0, False\n'
    if not launcher.is_file() or launcher.read_text(encoding='utf-8', errors='replace') != text:
        launcher.write_text(text, encoding='utf-8')
    return launcher


def _schtask_action(config_dir: Path):
    """(executável, argumentos) da tarefa: pythonw (sem console) ou wscript+VBS oculto."""
    pythonw = _pythonw()
    if pythonw:
        return pythonw, f'"{SCRIPT_PATH}" check --config-dir "{config_dir}"'
    return 'wscript.exe', f'"{_hidden_launcher(config_dir)}"'


def scheduler_facts(monitor):
    """{'kind','name','enabled','active','detail'} — leitura, sem alterar nada."""
    cfg = monitor.config.get('scheduler') or {}
    if IS_WINDOWS:
        name = str(cfg.get('task_name') or 'server-monitor')
        rc, out, err = Monitor.run_raw(['schtasks', '/Query', '/TN', name, '/V', '/FO', 'LIST'], timeout=30)
        if rc != 0:
            return {'kind': 'schtasks', 'name': name, 'enabled': 'not-found', 'active': 'no',
                    'detail': 'tarefa não registrada (rode: server-monitor install)'}
        status = ''
        action = ''
        for line in out.splitlines():
            if re.match(r'\s*Status\s*:', line):
                status = line.split(':', 1)[1].strip()
            if 'Task To Run' in line or 'Tarefa a ser executada' in line:
                action = line.split(':', 1)[1].strip()
        enabled = 'disabled' if status.lower().startswith(('disabled', 'desabilitada')) else 'enabled'
        active = 'yes' if status.lower().startswith(('running', 'em execução', 'executando')) else 'no'
        hidden = 'pythonw' in action.lower() or 'wscript' in action.lower()
        return {'kind': 'schtasks', 'name': name, 'enabled': enabled, 'active': active,
                'detail': f'status={status or "?"}; ação={action or "?"}; oculto={"sim" if hidden else "NÃO (pode piscar)"}'}
    if IS_MACOS:
        label = str(cfg.get('label') or 'com.iamnexa.server-monitor')
        plist = Path.home() / 'Library' / 'LaunchAgents' / f'{label}.plist'
        rc, out, _ = Monitor.run_raw(['launchctl', 'list', label], timeout=20)
        if not plist.is_file():
            return {'kind': 'launchd', 'name': label, 'enabled': 'not-found', 'active': 'no',
                    'detail': f'{plist} ausente (rode: server-monitor install)'}
        return {'kind': 'launchd', 'name': label,
                'enabled': 'enabled' if rc == 0 else 'disabled',
                'active': 'yes' if re.search(r'"PID"\s*=\s*\d+', out) else 'no',
                'detail': str(plist)}
    facts = timer_facts(monitor)
    name = str(monitor.config['systemd'].get('unit_name') or 'server-monitor')
    return {'kind': 'systemd', 'name': f'{name}.timer', 'enabled': facts['enabled'],
            'active': facts['active'], 'detail': 'timer systemd'}


def _xml(text):
    return str(text).replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')


def _install_windows(monitor) -> int:
    cfg = monitor.config.get('scheduler') or {}
    name = str(cfg.get('task_name') or 'server-monitor')
    interval = int(max(MIN_INTERVAL_SECONDS, to_float(monitor.config.get('interval_seconds'), 124)))
    exe, args = _schtask_action(monitor.config_dir)
    # XML da tarefa: repetição a cada interval_seconds, Hidden=true, sem janela.
    # (schtasks /Create via XML é o único jeito de gravar Hidden + repetição fina.)
    start = (datetime.now() + timedelta(minutes=1)).strftime('%Y-%m-%dT%H:%M:%S')
    xml = f'''<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>server-monitor health check (oculto, sem janela)</Description></RegistrationInfo>
  <Triggers><TimeTrigger><Repetition><Interval>PT{interval}S</Interval><StopAtDurationEnd>false</StopAtDurationEnd></Repetition>
  <StartBoundary>{start}</StartBoundary><Enabled>true</Enabled></TimeTrigger></Triggers>
  <Principals><Principal id="Author"><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings><MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy><DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
  <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries><AllowHardTerminate>true</AllowHardTerminate>
  <StartWhenAvailable>true</StartWhenAvailable><RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
  <Hidden>true</Hidden><ExecutionTimeLimit>PT10M</ExecutionTimeLimit></Settings>
  <Actions Context="Author"><Exec><Command>{_xml(exe)}</Command><Arguments>{_xml(args)}</Arguments>
  <WorkingDirectory>{_xml(str(monitor.config_dir))}</WorkingDirectory></Exec></Actions>
</Task>
'''
    xml_path = monitor.config_dir / 'server-monitor-task.xml'
    xml_path.write_text(xml, encoding='utf-16')
    rc, out, err = Monitor.run_raw(['schtasks', '/Create', '/TN', name, '/XML', str(xml_path), '/F'], timeout=60)
    if rc != 0:
        raise ConfigError(f'schtasks /Create falhou (rc={rc}): {(err or out)[:200]}')
    shim = _install_shim(monitor)
    pause = paused_state(monitor)
    if pause:
        Monitor.run_raw(['schtasks', '/Change', '/TN', name, '/DISABLE'], timeout=30)
        print(f'aviso: o monitor está PAUSADO desde {pause.get("since") or "?"}; tarefa registrada mas DESABILITADA '
              f'— para voltar: server-monitor start')
    print(f'[OK] server-monitor {APP_VERSION} instalado (Windows): tarefa "{name}" a cada {interval}s, '
          f'OCULTA ({"pythonw" if "pythonw" in exe else "wscript/VBS hidden"}, sem janela de terminal)')
    print(f'     config: {monitor.config_dir} | shim: {shim} | log: {monitor.history_file}')
    print('     teste: server-monitor help | show | status | check')
    return EXIT_OK


def _install_macos(monitor) -> int:
    cfg = monitor.config.get('scheduler') or {}
    label = str(cfg.get('label') or 'com.iamnexa.server-monitor')
    interval = int(max(MIN_INTERVAL_SECONDS, to_float(monitor.config.get('interval_seconds'), 124)))
    plist_dir = Path.home() / 'Library' / 'LaunchAgents'
    plist_dir.mkdir(parents=True, exist_ok=True)
    plist = plist_dir / f'{label}.plist'
    log = monitor.log_dir / 'launchd.log'
    text = f'''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>{label}</string>
  <key>ProgramArguments</key><array><string>{sys.executable}</string><string>{SCRIPT_PATH}</string>
  <string>check</string><string>--config-dir</string><string>{monitor.config_dir}</string></array>
  <key>StartInterval</key><integer>{interval}</integer>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>{log}</string>
  <key>StandardErrorPath</key><string>{log}</string>
</dict></plist>
'''
    changed = not plist.is_file() or plist.read_text(encoding='utf-8', errors='replace') != text
    if changed:
        plist.write_text(text, encoding='utf-8')
    uid = os.getuid() if hasattr(os, 'getuid') else 0
    Monitor.run_raw(['launchctl', 'bootout', f'gui/{uid}/{label}'], timeout=30)
    if not paused_state(monitor):
        rc, out, err = Monitor.run_raw(['launchctl', 'bootstrap', f'gui/{uid}', str(plist)], timeout=30)
        if rc != 0:
            rc, out, err = Monitor.run_raw(['launchctl', 'load', '-w', str(plist)], timeout=30)
        if rc != 0:
            raise ConfigError(f'launchctl falhou (rc={rc}): {(err or out)[:200]}')
    shim = _install_shim(monitor)
    print(f'[OK] server-monitor {APP_VERSION} instalado (macOS): LaunchAgent {label} a cada {interval}s')
    print(f'     config: {monitor.config_dir} | shim: {shim} | log: {monitor.history_file}')
    return EXIT_OK


def _install_shim(monitor) -> str:
    """Comando `server-monitor` chamável de qualquer terminal (padrão do dono)."""
    if IS_WINDOWS:
        bin_dir = monitor.config_dir / 'bin'
        bin_dir.mkdir(parents=True, exist_ok=True)
        bat = bin_dir / 'server-monitor.bat'
        bat.write_text('@echo off\r\nrem server-monitor — shim (gerado pelo install; idempotente)\r\n'
                       f'python "{SCRIPT_PATH}" --config-dir "{monitor.config_dir}" %*\r\n'
                       'exit /b %ERRORLEVEL%\r\n', encoding='utf-8')
        # PATH do usuário via registro (sem janela): só acrescenta se faltar
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, 'Environment', 0,
                                winreg.KEY_READ | winreg.KEY_WRITE) as key:
                try:
                    current, kind = winreg.QueryValueEx(key, 'Path')
                except OSError:
                    current, kind = '', winreg.REG_EXPAND_SZ
                parts = [p for p in str(current).split(';') if p]
                if str(bin_dir) not in parts:
                    winreg.SetValueEx(key, 'Path', 0, kind, ';'.join(parts + [str(bin_dir)]))
                    print(f'     PATH do usuário: + {bin_dir} (vale para terminais novos)')
        except Exception as exc:
            print(f'aviso: não consegui ajustar o PATH do usuário ({exc}); adicione {bin_dir} manualmente')
        return str(bat)
    bin_dir = Path.home() / '.local' / 'bin'
    bin_dir.mkdir(parents=True, exist_ok=True)
    shim = bin_dir / 'server-monitor'
    shim.write_text('#!/bin/sh\n# server-monitor — shim (gerado pelo install; idempotente)\n'
                    f'exec "{sys.executable}" "{SCRIPT_PATH}" --config-dir "{monitor.config_dir}" "$@"\n',
                    encoding='utf-8')
    shim.chmod(0o755)
    return str(shim)


def install_platform(monitor) -> int:
    """install fora do Linux (no Linux o systemd continua sendo o caminho)."""
    return _install_windows(monitor) if IS_WINDOWS else _install_macos(monitor)


def _pause_record(monitor, reason=''):
    agora = monitor.now()
    monitor.write_json(monitor.state_files['pause'],
                       {'since_ts': int(time.time()), 'since': agora.isoformat(),
                        'reason': str(reason or '')[:200], 'until_ts': 0, 'until': '', 'mode': 'disable'})


def _resume_record(monitor):
    registro = monitor.read_json(monitor.state_files['pause'], {})
    if isinstance(registro, dict) and to_int(registro.get('since_ts'), 0) and not to_int(registro.get('resumed_ts'), 0):
        monitor.write_json(monitor.state_files['pause'],
                           dict(registro, resumed_ts=int(time.time()), resumed=monitor.now().isoformat()))


def scheduler_control(monitor, action, args=None) -> int:
    """start/stop/restart fora do Linux. start=habilita+dispara 1 ciclo;
    stop=pausa (desabilita, sobrevive a reboot); restart=1 ciclo agora."""
    cfg = monitor.config.get('scheduler') or {}
    if IS_WINDOWS:
        name = str(cfg.get('task_name') or 'server-monitor')
        if action == 'stop':
            Monitor.run_raw(['schtasks', '/End', '/TN', name], timeout=30)
            rc, out, err = Monitor.run_raw(['schtasks', '/Change', '/TN', name, '/DISABLE'], timeout=30)
            if rc != 0:
                print(f'Erro ao desabilitar a tarefa "{name}": {(err or out)[:160]}', file=sys.stderr)
                return EXIT_FAIL
            _pause_record(monitor, getattr(args, 'motivo', '') if args else '')
            print(f'server-monitor pausado: tarefa "{name}" desabilitada (sobrevive a reboot). '
                  'Para voltar: server-monitor start')
            return EXIT_OK
        if action == 'start':
            rc, out, err = Monitor.run_raw(['schtasks', '/Change', '/TN', name, '/ENABLE'], timeout=30)
            if rc != 0:
                print(f'Erro ao habilitar a tarefa "{name}" (já rodou install?): {(err or out)[:160]}', file=sys.stderr)
                return EXIT_FAIL
            _resume_record(monitor)
            rc, out, err = Monitor.run_raw(['schtasks', '/Run', '/TN', name], timeout=30)
            print(f'server-monitor ligado: tarefa "{name}" habilitada' +
                  (' e um ciclo disparado agora (oculto).' if rc == 0 else f'; disparo imediato falhou: {(err or out)[:120]}'))
            return EXIT_OK if rc == 0 else EXIT_FAIL
        # restart: ciclo agora, em primeiro plano, para o operador ver o resultado
        print('disparando um ciclo agora (restart)...')
        return monitor.run()
    if IS_MACOS:
        label = str(cfg.get('label') or 'com.iamnexa.server-monitor')
        uid = os.getuid() if hasattr(os, 'getuid') else 0
        plist = Path.home() / 'Library' / 'LaunchAgents' / f'{label}.plist'
        if action == 'stop':
            Monitor.run_raw(['launchctl', 'bootout', f'gui/{uid}/{label}'], timeout=30)
            _pause_record(monitor, getattr(args, 'motivo', '') if args else '')
            print(f'server-monitor pausado: LaunchAgent {label} descarregado. Para voltar: server-monitor start')
            return EXIT_OK
        if action == 'start':
            rc, out, err = Monitor.run_raw(['launchctl', 'bootstrap', f'gui/{uid}', str(plist)], timeout=30)
            if rc != 0:
                rc, out, err = Monitor.run_raw(['launchctl', 'kickstart', f'gui/{uid}/{label}'], timeout=30)
            if rc != 0:
                print(f'Erro ao carregar {label} (já rodou install?): {(err or out)[:160]}', file=sys.stderr)
                return EXIT_FAIL
            _resume_record(monitor)
            print(f'server-monitor ligado: LaunchAgent {label} ativo.')
            return EXIT_OK
        print('disparando um ciclo agora (restart)...')
        return monitor.run()
    return EXIT_FAIL


def status_platform(config_dir: Path) -> int:
    """status fora do Linux: scheduler + último ciclo + contagem OK/falha."""
    config, declared, _ = build_config(config_dir)
    errors, avisos = validate_config(config, config_dir / TOKENS_FILE, declared)
    monitor = Monitor(config, config_dir)
    facts = scheduler_facts(monitor)
    print(f'{TOOL_NAME} {APP_VERSION} | {monitor.host_label} | {platform.system()} | config: {config_dir}')
    print(f'scheduler ({facts["kind"]}) {facts["name"]}: {facts["enabled"]}'
          + (', executando agora' if facts['active'] == 'yes' else '') + f' | {facts["detail"]}')
    pause = paused_state(monitor)
    if pause:
        print(f'pausado desde {pause.get("since")}' + (f' (motivo: {pause.get("reason")})' if pause.get('reason') else '')
              + '; para voltar: server-monitor start')
    last = monitor.read_json(monitor.state_files['last_run'], {})
    if isinstance(last, dict) and last.get('ended'):
        print(f'último ciclo: {last.get("ended")} {last.get("status")}'
              + (f' | {last.get("first_failure")}' if last.get('first_failure') else ''))
    else:
        print('último ciclo: desconhecido (dispare um: server-monitor restart)')
    ok_count, fail_count = history_counts(monitor)
    print(f'histórico: {ok_count} OK / {fail_count} falha(s) em {monitor.history_file}')
    print('configuração: ' + (f'INVÁLIDA ({len(errors)} erro(s)); rode validate' if errors
                               else 'válida' + (f' ({len(avisos)} aviso(s))' if avisos else '')))
    saudavel = (facts['enabled'] == 'enabled' and not pause and not errors
                and isinstance(last, dict) and last.get('status') == 'OK')
    print('situação: ' + ('SAUDÁVEL' if saudavel else 'PRECISA DE ATENÇÃO'))
    return EXIT_CONFIG if errors else EXIT_OK if saudavel else EXIT_FAIL


def history_counts(monitor):
    """(OK, falhas) contados nas linhas do histórico (palavras de metrics.words)."""
    words = monitor.config['metrics']['words']
    ok = fail = 0
    for line in monitor.read_lines(monitor.history_file):
        plain = re.sub(r'\x1b\[[0-9;]*m', '', line)
        if re.search(rf'\b{re.escape(str(words["fail"]))}\b', plain):
            fail += 1
        elif re.search(rf'\b{re.escape(str(words["ok"]))}\b', plain):
            ok += 1
    return ok, fail


# ---------------------------------------------------------------- migração Win
def migrate_legacy_windows_settings(config_dir: Path) -> bool:
    """settings.json do porte Windows antigo (win-0.2.x: só host/interval/checks
    com RAM/GPU/Services/Events/Uptime) -> formato unificado, preservando
    thresholds e enabled. Backup em settings.win-legacy.json. Idempotente:
    formato já unificado (tem telegram/paths) não é tocado."""
    path = config_dir / SETTINGS_FILE
    if not path.is_file():
        return False
    try:
        data = json.loads(strip_jsonc(path.read_text(encoding='utf-8', errors='replace')))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict) or 'telegram' in data or 'paths' in data:
        return False
    checks = data.get('checks') if isinstance(data.get('checks'), dict) else {}
    if not checks:
        return False
    backup = config_dir / 'settings.win-legacy.json'
    if not backup.is_file():
        backup.write_text(path.read_text(encoding='utf-8', errors='replace'), encoding='utf-8')
    new_checks = {}
    for name, section in checks.items():
        if not isinstance(section, dict):
            continue
        section = dict(section)
        if name == 'CPU':
            section['rules'] = [dict(rule, repeat=rule.get('repeat', 3), every_seconds=rule.get('every_seconds', 5))
                                if isinstance(rule, dict) else rule for rule in section.get('rules') or []]
        if name == 'Ports':
            section.setdefault('strict_listeners', False)  # Windows: só mandatory/forbidden
        new_checks[name] = section
    migrated = {'host': data.get('host') or {'label': ''},
                'interval_seconds': data.get('interval_seconds', 124),
                'checks': new_checks,
                'telegram': {'enabled': False},
                'terminal_notify': {'enabled': False}}
    write_json_file(path, migrated, FILE_MODE)
    print(f'settings.json migrado do formato Windows antigo (backup: {backup.name}); '
          'thresholds e checks ativos preservados — confira com: server-monitor show')
    return True


# ---------------------------------------------------------------- show
CHECK_HELP = {
    'SystemD': 'serviços systemd (Linux) pelo estado esperado; override: item "enabled": false',
    'Services': 'serviços do SO (Windows: sc; macOS: launchctl; Linux: systemctl); override por item',
    'Ports': 'portas escutando: mandatory=forbidden/allowed; strict_listeners=true falha em listener inesperado',
    'CPU': 'OVER METRIC: falha só após "repeat" amostras seguidas acima de max_percent, uma a cada every_seconds (pausa/retries)',
    'RAM': 'OVER METRIC: % de RAM usada acima de max_percent',
    'GPU': 'load/VRAM/temperatura via nvidia-smi; limites max_util_percent/max_vram_percent/max_temp_c (0=ignora)',
    'Disk': 'espaço livre mínimo; override individual por caminho: {"path": "...", "min_free_gb": N}',
    'HTTP': 'HTTP(S) com ok_codes; override por item ("enabled": false)',
    'Ping': 'ping com retries e retry_pause_seconds antes de declarar falha; override por item',
    'Custom': 'avulsos: type http|ping|path|command; override por item',
    'UFW': 'regras esperadas no ufw (Linux)',
    'DuplicateProcesses': 'máximo de instâncias por processo',
    'RestartLoops': 'restart loop de serviços systemd por janela (Linux)',
    'FailedUnits': 'unidades systemd em failed (Linux)',
    'Events': 'eventos críticos/erro recentes (Windows: System; Linux: journal)',
    'Uptime': 'uptime acima de max_days = reboot pendente',
    'Databases': 'MySQL/MariaDB: conectividade, queries com limite e auto-restart (retries em auto_restart)',
}


def cmd_show(config_dir: Path, reveal=False, json_only=False) -> int:
    """show: settings atuais + onde alterar + possibilidades/thresholds +
    pausa/retries antes de OVER METRIC + overrides + log + destino dos
    alertas + contagem OK/falha + GPU load/VRAM + ping — e o JSON efetivo."""
    try:
        config, warnings = load_config(config_dir, with_warnings=True)
    except ConfigError as exc:
        config, warnings, _ = build_config(config_dir, strict=False)
        warnings = [str(exc)] + [w for w in warnings if w not in str(exc)]
        print('aviso: configuração inválida; mostrando mesmo assim', file=sys.stderr)
    for warning in warnings:
        print(f'aviso: {warning}', file=sys.stderr)
    if json_only:
        print(json.dumps(config if reveal else mask_secrets(config), indent=2, ensure_ascii=False))
        return EXIT_OK
    monitor = Monitor(config, config_dir)
    facts = scheduler_facts(monitor)
    print(f'== server-monitor {APP_VERSION} | {monitor.host_label} | {platform.system()} {platform.release()} ==')
    print(f'ONDE ALTERAR: comportamento em {config_dir / SETTINGS_FILE}')
    print(f'              credenciais em  {config_dir / TOKENS_FILE} (nunca em settings.json)')
    print(f'              depois de editar: server-monitor validate && server-monitor restart')
    print(f'intervalo: {config.get("interval_seconds")}s entre ciclos | scheduler ({facts["kind"]}) '
          f'{facts["name"]}: {facts["enabled"]} — {facts["detail"]}')
    print(f'LOG/HISTÓRICO: {monitor.history_file}')
    ok_count, fail_count = history_counts(monitor)
    last = monitor.read_json(monitor.state_files['last_run'], {})
    print(f'CONTAGEM: {ok_count} OK / {fail_count} falha(s) no histórico'
          + (f' | último ciclo: {last.get("ended")} {last.get("status")}' if isinstance(last, dict) and last.get('ended') else ' | nenhum ciclo registrado ainda'))
    tg = config['telegram']
    destino = []
    if to_bool(tg.get('enabled'), True):
        destino.append('Telegram' + ('' if tg.get('token') and tg.get('chat_id') else ' (SEM token/chat_id em tokens.json: nada sai)'))
    if to_bool(config['terminal_notify'].get('enabled'), True):
        destino.append('terminal (wall)' if IS_LINUX else 'notificação local')
    destino.append(f'histórico em {monitor.history_file}')
    print(f'DESTINO DOS ALERTAS: {" + ".join(destino)}')
    print(f'  pausa entre alertas da mesma falha: telegram.alert_min_seconds={tg.get("alert_min_seconds", 0)}s '
          f'(0=a cada ciclo) | status OK periódico: send_every={tg.get("send_every", 0)} '
          f'(0=desligado, N=a cada N ciclos, -1=só com avisos)')
    print('CHECKS (atual -> possibilidades; override individual = "enabled": false no item/regra, '
          'ou threshold próprio onde indicado):')
    for name, section in config['checks'].items():
        if not isinstance(section, dict):
            continue
        on = to_bool(section.get('enabled'), False)
        resumo = {k: v for k, v in section.items() if k != 'enabled'}
        print(f'  [{"ON " if on else "off"}] {name}: {json.dumps(resumo, ensure_ascii=False, default=str)[:220]}')
        print(f'        {CHECK_HELP.get(name, "")}')
    gpus = probe_gpu()
    if gpus:
        for i, gpu in enumerate(gpus):
            vram_pct = 100.0 * gpu['mem_used_mb'] / gpu['mem_total_mb'] if gpu['mem_total_mb'] else 0
            print(f'GPU{i} AGORA: load {gpu["util"]:.0f}% | VRAM {gpu["mem_used_mb"]:.0f}/{gpu["mem_total_mb"]:.0f}MB '
                  f'({vram_pct:.0f}%) | {gpu["temp_c"]:.0f}C')
    else:
        print('GPU AGORA: nenhuma via nvidia-smi (sem GPU NVIDIA/driver, ou nvidia-smi fora do PATH)')
    ram = probe_ram()
    if ram['used_pct'] is not None:
        print(f'RAM AGORA: {ram["used_pct"]:.0f}% usada | {ram["avail_gb"]:.1f}GB disponíveis')
    ping_items = [i for i in (config['checks'].get('Ping', {}).get('items') or []) if isinstance(i, dict)]
    ping_items += [{'name': i.get('name'), 'target': i.get('target')} for i in
                   (config['checks'].get('Custom', {}).get('items') or [])
                   if isinstance(i, dict) and str(i.get('type')).lower() == 'ping']
    if ping_items:
        for item in ping_items:
            target = str(item.get('target') or item.get('host') or '')
            if target:
                ok, detail = ping_once(target, item.get('timeout_seconds', 2))
                print(f'PING {item.get("name") or target} ({target}): {"OK " + detail if ok else "FALHOU " + detail}')
    else:
        print('PING: nenhum alvo configurado (checks.Ping.items ou checks.Custom type=ping); '
              'ex.: {"name": "gateway", "target": "192.0.2.1", "retries": 3, "retry_pause_seconds": 2}')
    print('== configuração efetiva (JSON, segredos mascarados; --json = só isto) ==')
    print(json.dumps(config if reveal else mask_secrets(config), indent=2, ensure_ascii=False))
    return EXIT_OK


# ---------------------------------------------------------------- update
def _version_tuple(text):
    m = re.search(r'(\d+)\.(\d+)(?:\.(\d+))?', str(text or ''))
    return tuple(int(x or 0) for x in m.groups()) if m else (0, 0, 0)


def cmd_update(config_dir: Path, check_only=False) -> int:
    """update: compara com a última release do GitHub; se houver versão nova,
    baixa server-monitor.py do asset, confere o SHA-256, roda o selftest do
    candidato e só então troca o programa (settings/tokens intactos) e
    reinstala o scheduler. Sem rede/sem release: diz e não altera nada."""
    repo = 'iamnexa-us/server-monitor'
    try:
        config = load_config(config_dir)
        repo = str((config.get('update') or {}).get('repo') or repo)
    except Exception:
        pass
    api = f'https://api.github.com/repos/{repo}/releases/latest'
    try:
        request = Request(api, headers={'User-Agent': f'server-monitor/{APP_VERSION}',
                                        'Accept': 'application/vnd.github+json'})
        with urlopen(request, timeout=20) as response:
            release = json.loads(response.read().decode('utf-8', 'replace'))
    except Exception as exc:
        print(f'update: GitHub inacessível ({exc}); versão local mantida: {APP_VERSION}. Nada alterado.')
        return EXIT_FAIL
    tag = str(release.get('tag_name') or '')
    print(f'update: local {APP_VERSION} | última release {tag or "?"} ({release.get("html_url", "")})')
    if _version_tuple(tag) <= _version_tuple(APP_VERSION):
        print('update: já está na versão atual.')
        return EXIT_OK
    if check_only:
        print('update: há versão nova (rode "server-monitor update" para aplicar).')
        return 10
    assets = {a.get('name'): a.get('browser_download_url') for a in release.get('assets') or []}
    if 'server-monitor.py' not in assets:
        print('update: release sem asset server-monitor.py; nada alterado.', file=sys.stderr)
        return EXIT_FAIL
    def download(url):
        req = Request(url, headers={'User-Agent': f'server-monitor/{APP_VERSION}'})
        with urlopen(req, timeout=60) as response:
            return response.read()
    try:
        payload = download(assets['server-monitor.py'])
        if 'SHA256SUMS' in assets:
            sums = download(assets['SHA256SUMS']).decode('utf-8', 'replace')
            expected = next((line.split()[0] for line in sums.splitlines()
                             if line.strip().endswith('server-monitor.py')), '')
            actual = hashlib.sha256(payload).hexdigest()
            if expected and actual != expected:
                print(f'update: SHA-256 não confere (esperado {expected[:12]}…, veio {actual[:12]}…); nada alterado.',
                      file=sys.stderr)
                return EXIT_FAIL
            print('update: SHA-256 do asset confere.')
    except Exception as exc:
        print(f'update: download falhou ({exc}); nada alterado.', file=sys.stderr)
        return EXIT_FAIL
    with tempfile.TemporaryDirectory(prefix='server-monitor-update-') as tmp:
        candidate = Path(tmp) / 'server-monitor.py'
        candidate.write_bytes(payload)
        rc, out, err = Monitor.run_raw([sys.executable, str(candidate), 'selftest'], timeout=120)
        if rc != 0:
            print(f'update: selftest do candidato falhou (rc={rc}); versão atual mantida.\n{(out or err)[-400:]}',
                  file=sys.stderr)
            return EXIT_FAIL
    backup = SCRIPT_PATH.with_name(f'server-monitor-{APP_VERSION}.py.bak')
    try:
        shutil.copy2(SCRIPT_PATH, backup)
        fd, tmp_name = tempfile.mkstemp(prefix='.server-monitor.', dir=SCRIPT_PATH.parent)
        with os.fdopen(fd, 'wb') as handle:
            handle.write(payload)
        os.replace(tmp_name, SCRIPT_PATH)
    except OSError as exc:
        print(f'update: sem permissão para trocar {SCRIPT_PATH} ({exc}); '
              f'rode com sudo (Linux) ou reinstale pelo instalador de uma linha.', file=sys.stderr)
        return EXIT_FAIL
    print(f'update: {APP_VERSION} -> {tag} aplicado (backup: {backup.name}); reinstalando o scheduler...')
    rc, out, err = Monitor.run_raw([sys.executable, str(SCRIPT_PATH), '--config-dir', str(config_dir), 'install'],
                                   timeout=180)
    print((out or err).strip())
    return EXIT_OK if rc == 0 else EXIT_FAIL


# ============================================================================
# CLI
# ============================================================================
def build_parser() -> argparse.ArgumentParser:
    help_dir = f'pasta de configuração (padrão: ~/.config/{TOOL_DIR_NAME} ou ${ENV_CONFIG_DIR})'
    # SUPPRESS: só define o atributo quando informado, para não sobrescrever --config-dir do parser principal
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('--config-dir', default=argparse.SUPPRESS, help=help_dir)
    parser = argparse.ArgumentParser(prog=TOOL_NAME, description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--config-dir', default=None, help=help_dir)
    parser.add_argument('--version', action='version', version=f'{TOOL_NAME} {APP_VERSION}')
    sub = parser.add_subparsers(dest='command', required=True)
    for _nome in ('run', 'check'):
        run = sub.add_parser(_nome, parents=[common], help='executa os checks uma vez (check = run)')
        run.add_argument('--force-send', action='store_true', help='força o envio do status OK')
    upd = sub.add_parser('update', parents=[common], help='atualiza a partir da última release do GitHub')
    upd.add_argument('--check-only', action='store_true', help='só compara a versão (rc=10 se houver nova)')
    inst = sub.add_parser('install', parents=[common], help='cria settings.json/tokens.json (se ausentes) e o timer systemd')
    inst.add_argument('--config-only', action='store_true', help='só cria settings.json/tokens.json a partir do modelo (sem o timer)')
    unl = sub.add_parser('uninstall', parents=[common], help='remove o timer e as unidades systemd (mantém settings.json/tokens.json)')
    unl.add_argument('--yes', action='store_true', help='confirma: sem esta flag o comando só mostra o que removeria')
    sub.add_parser('validate', parents=[common], help='valida a configuração')
    show = sub.add_parser('show', parents=[common], help='mostra a configuração efetiva')
    show.add_argument('--reveal-secrets', action='store_true', help='mostra as credenciais')
    show.add_argument('--json', action='store_true', help='só o JSON da configuração efetiva')
    sub.add_parser('ensure', parents=[common], help='move credenciais de settings.json para tokens.json')
    discover = sub.add_parser('discover', parents=[common], help='lista regras de Ports a partir das portas atuais')
    discover.add_argument('--write', action='store_true', help='grava as regras em settings.json')
    sub.add_parser('restarts', parents=[common], help='relatório de reinícios por unidade e por janela (lê o journal; não altera nada)')
    sub.add_parser('selftest', parents=[common], help='testes internos (usam uma pasta temporária; nunca enviam wall nem Telegram)')
    migrate = sub.add_parser('migrate', parents=[common], help='converte um server-monitor.json antigo')
    migrate.add_argument('source', help='caminho do server-monitor.json antigo')
    migrate.add_argument('--force', action='store_true', help='sobrescreve settings.json/tokens.json existentes')
    migrate.add_argument('--dry-run', action='store_true', help='apenas mostra o resultado')
    migrate.add_argument('--host-label', help='valor para host.label')
    migrate.add_argument('--notify-user', action='append', help='usuário para terminal_notify.users (repita por usuário)')
    migrate.add_argument('--ack-script', help='script de acknowledge para terminal_notify.ack_script')
    sub.add_parser('status', parents=[common], help='situação: timer, último ciclo, pausa e alertas que não chegaram (0=saudável, 1=atenção, 2=config inválida)')
    for nome, texto in (('pause', 'desliga o timer até você voltar (stop): sem ciclo, restart ou alerta; --for 2h volta sozinho; install e --update NÃO religam'),
                        ('stop', 'o mesmo que pause')):
        p = sub.add_parser(nome, parents=[common], help=texto)
        p.add_argument('--for', dest='for_', metavar='DURAÇÃO', help='volta sozinho depois deste tempo: 90s, 45m, 2h, 1d, 1h30m')
        p.add_argument('--motivo', help='por que pausou (aparece no status)')
    for nome, texto in (('resume', 'religa o timer depois de um pause (start)'), ('start', 'o mesmo que resume')):
        sub.add_parser(nome, parents=[common], help=texto)
    sub.add_parser('restart', parents=[common], help='dispara um ciclo agora')
    sub.add_parser('help', help='mostra esta ajuda')
    return parser


def main(argv=None) -> int:
    for _stream in (sys.stdout, sys.stderr):   # console Windows cp1252 nao quebra com emoji/acentos
        try:
            _stream.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            pass
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == 'help':   # antes de resolver a configuração: help nunca depende dela
        parser.print_help()
        return EXIT_OK
    config_dir = None
    try:
        config_dir = resolve_config_dir(args.config_dir)
        pin_sudo_user(config_dir)   # (v0.58) antes de construir qualquer Monitor: o "~" de TODO comando já expande para a home do dono da config
        if args.command == 'update':
            return cmd_update(config_dir, check_only=getattr(args, 'check_only', False))
        if args.command == 'install':
            migrate_legacy_windows_settings(config_dir)
            for path in create_config_files(config_dir):
                print(f'Criado: {path}')
            if getattr(args, 'config_only', False):
                print(f'Configuração criada em {config_dir} (edite settings.json; credenciais em tokens.json)')
                return EXIT_OK
            return cmd_install(Monitor(load_config(config_dir), config_dir))
        if args.command == 'uninstall':
            return cmd_uninstall(config_dir, getattr(args, 'yes', False))
        if args.command == 'status':
            return cmd_status(config_dir)
        if args.command in ('pause', 'stop'):
            return cmd_pause(Monitor(load_config(config_dir), config_dir), args)
        if args.command in ('resume', 'start'):
            return cmd_resume(Monitor(load_config(config_dir), config_dir))
        if args.command == 'restart':
            return cmd_restart(Monitor(load_config(config_dir), config_dir))
        if args.command == 'ensure':
            return cmd_ensure(config_dir)
        if args.command == 'validate':
            return cmd_validate(config_dir)
        if args.command == 'migrate':
            return cmd_migrate(config_dir, args)
        if args.command == 'selftest':
            return cmd_selftest()
        if args.command in ('run', 'check'):
            config, runtime_warnings = load_config(config_dir, with_warnings=True)
            monitor = Monitor(config, config_dir)
            monitor.warnings = list(runtime_warnings)
            code = monitor.run(force_send=args.force_send or to_bool(os.environ.get(ENV_FORCE_SEND), False))
            if code != EXIT_CONFIG:  # execução válida: um erro futuro volta a avisar
                for marker in (config_dir / '.last-config-error', Path(tempfile.gettempdir()) / f'{TOOL_NAME}-last-config-error-{hashlib.sha256(str(config_dir).encode()).hexdigest()[:12]}'):
                    Monitor.remove(marker)
            return code
        if args.command == 'show':
            return cmd_show(config_dir, reveal=args.reveal_secrets, json_only=getattr(args, 'json', False))
        if args.command == 'restarts':
            return cmd_restarts(Monitor(load_config(config_dir), config_dir))
        monitor = Monitor(load_config(config_dir), config_dir)
        try:
            rules = discover_port_rules(monitor)
        except RuntimeError as exc:
            raise ConfigError(f'discover: {exc}') from exc
        if not args.write:
            print(json.dumps(rules, indent=2))
            return EXIT_OK
        settings_path = config_dir / SETTINGS_FILE
        settings = read_json_file(settings_path)
        if (settings.get('checks') or {}).get('Ports', {}).get('rules'):
            print('aviso: checks.Ports.rules já tinha conteúdo; ele será substituído', file=sys.stderr)
        candidate = copy.deepcopy(settings)
        if not isinstance(candidate.get('checks'), dict) or not isinstance(candidate['checks'].get('Ports', {}), dict):
            raise ConfigError('checks.Ports deve ser um objeto em settings.json; corrija antes de discover --write')
        candidate.setdefault('checks', {}).setdefault('Ports', {})['rules'] = rules
        errors = validate_candidate(config_dir, candidate)
        if errors:
            raise ConfigError('Regras descobertas rejeitadas pelo validador; nada foi gravado:\n  - ' + '\n  - '.join(errors))
        backup_comments(settings_path)
        write_json_file(settings_path, candidate, FILE_MODE)
        print(f'{len(rules)} regras gravadas em checks.Ports.rules ({settings_path})')
        return EXIT_OK
    except ConfigError as exc:
        message = mask_secrets(f'Erro de configuração do monitor em {socket.gethostname().split(".")[0]}: {exc}')
        print(message, file=sys.stderr)
        if config_dir is not None and args.command in ('run', 'check', 'install'):
            notify_without_config(config_dir, message)
        return EXIT_CONFIG
    except Exception:
        buffer = io.StringIO()
        traceback.print_exc(file=buffer)
        print(buffer.getvalue(), file=sys.stderr)
        if config_dir is not None and args.command in ('run', 'check'):
            notify_without_config(config_dir, mask_secrets('Falha interna do monitor em ' + socket.gethostname().split('.')[0] + ':\n' + buffer.getvalue()[-1500:]))
        return EXIT_FAIL


if __name__ == '__main__':
    sys.exit(main())
