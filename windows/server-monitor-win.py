#!/usr/bin/env python3
"""server-monitor Windows port (isolated, stdlib only).

Same spirit as the Linux original: JSON-driven health checks, exit 0=OK 1=fail 2=config error.
Platform layer uses ctypes + built-in Windows tools (sc, netstat, wevtutil, nvidia-smi).
On non-Windows, parsers still work (unit-tested) and live checks degrade to 'skipped'.
"""
import argparse, ctypes, json, os, platform, re, shutil, subprocess, sys, time
from pathlib import Path

IS_WIN = platform.system() == "Windows"
BASE_VERSION = "0.62.1"
VERSION = f"win-0.2.0 (base v{BASE_VERSION})"
GITEA = "http://192.168.0.55:3000/Marco/server-monitor"
TASK = "server-monitor"

def run_cmd(args, timeout=30):
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout or "", p.stderr or ""
    except Exception as e:
        return 127, "", str(e)

# ---------- parsers (pure, tested) ----------
def parse_netstat(text):
    """netstat -ano -> [{proto, local, port, scope, pid, state}]"""
    out = []
    for line in text.splitlines():
        m = re.match(r"\s*(TCP|UDP)\s+(\S+)\s+(\S+)\s+(?:(\S+)\s+)?(\d+)\s*$", line)
        if not m: continue
        proto, local, _remote, state, pid = m.groups()
        host, _, port = local.rpartition(":")
        if not port.isdigit(): continue
        host = host.strip("[]")
        scope = "local" if host in ("127.0.0.1", "::1") else ("net" if host in ("0.0.0.0", "::", "*") else "private")
        if state and state != "LISTENING" and proto == "TCP": continue
        out.append({"proto": proto.lower(), "host": host, "port": int(port), "scope": scope, "pid": int(pid)})
    return out

def parse_sc_query(text):
    """sc query <svc> output -> state string or None"""
    m = re.search(r"STATE\s*:\s*\d+\s+(\w+)", text)
    return m.group(1).lower() if m else None

def parse_nvidia_smi(text):
    """csv,noheader,nounits: util, mem.used, mem.total, temp"""
    gpus = []
    for line in text.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 4 and all(p.replace(".", "", 1).isdigit() for p in parts[:4]):
            gpus.append({"util": float(parts[0]), "mem_used_mb": float(parts[1]),
                         "mem_total_mb": float(parts[2]), "temp_c": float(parts[3])})
    return gpus

# ---------- live probes ----------
def probe_disk(paths):
    res = []
    for p in paths:
        try:
            u = shutil.disk_usage(p)
            res.append({"path": p, "free_gb": u.free / 1e9, "free_pct": 100 * u.free / u.total})
        except Exception as e:
            res.append({"path": p, "error": str(e)})
    return res

def probe_ram():
    if IS_WIN:
        class MS(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        ms = MS(); ms.dwLength = ctypes.sizeof(MS)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms))
        return {"used_pct": float(ms.dwMemoryLoad), "avail_gb": ms.ullAvailPhys / 1e9}
    try:
        info = dict(re.findall(r"(\w+):\s+(\d+)", Path("/proc/meminfo").read_text()))
        total, avail = int(info["MemTotal"]), int(info["MemAvailable"])
        return {"used_pct": 100 * (1 - avail / total), "avail_gb": avail / 1e6}
    except Exception:
        return {"used_pct": None, "avail_gb": None}

def _cpu_times():
    if IS_WIN:
        class FT(ctypes.Structure):
            _fields_ = [("lo", ctypes.c_ulong), ("hi", ctypes.c_ulong)]
        idle, kern, user = FT(), FT(), FT()
        ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user))
        v = lambda f: (f.hi << 32) | f.lo
        return v(idle), v(kern) + v(user)
    vals = [int(x) for x in Path("/proc/stat").read_text().splitlines()[0].split()[1:]]
    return vals[3] + vals[4], sum(vals)

def probe_cpu(sample=0.3):
    i1, t1 = _cpu_times(); time.sleep(sample); i2, t2 = _cpu_times()
    return 100 * (1 - (i2 - i1) / max(t2 - t1, 1))

def probe_uptime_s():
    if IS_WIN:
        return ctypes.windll.kernel32.GetTickCount64() / 1000
    return float(Path("/proc/uptime").read_text().split()[0])

def probe_ports():
    if not IS_WIN: return None
    rc, out, _ = run_cmd(["netstat", "-ano"])
    return parse_netstat(out) if rc == 0 else None

def probe_service(name):
    if not IS_WIN: return None
    rc, out, _ = run_cmd(["sc", "query", name])
    return parse_sc_query(out) if rc == 0 else "missing"

def probe_gpu():
    exe = shutil.which("nvidia-smi")
    if not exe: return []
    rc, out, _ = run_cmd([exe, "--query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu",
                          "--format=csv,noheader,nounits"])
    return parse_nvidia_smi(out) if rc == 0 else []

def probe_events(hours=1, max_events=20):
    """Critical/Error events from System log (Windows only)."""
    if not IS_WIN: return None
    q = f"*[System[(Level=1 or Level=2) and TimeCreated[timediff(@SystemTime) <= {hours*3600000}]]]"
    rc, out, _ = run_cmd(["wevtutil", "qe", "System", f"/q:{q}", f"/c:{max_events}", "/f:text", "/rd:true"], timeout=60)
    return out.count("Event[") if rc == 0 else None

def probe_processes():
    if IS_WIN:
        rc, out, _ = run_cmd(["tasklist", "/fo", "csv", "/nh"])
        names = [line.split('","')[0].strip('"') for line in out.splitlines() if line.strip()]
    else:
        names = [Path(f"/proc/{p}/comm").read_text().strip() for p in os.listdir("/proc") if p.isdigit()
                 and Path(f"/proc/{p}/comm").exists()]
    counts = {}
    for n in names: counts[n] = counts.get(n, 0) + 1
    return counts

# ---------- checks ----------
def run_checks(cfg):
    fails, notes = [], []
    checks = cfg.get("checks", {})
    def on(name): return checks.get(name, {}).get("enabled", False)

    if on("Disk"):
        c = checks["Disk"]
        for d in probe_disk(c.get("paths", ["C:\\" if IS_WIN else "/"])):
            if "error" in d: fails.append(f"Disk {d['path']}: {d['error']}"); continue
            if d["free_gb"] < c.get("min_free_gb", 0): fails.append(f"Disk {d['path']}: {d['free_gb']:.1f}GB livres < {c['min_free_gb']}")
            if d["free_pct"] < c.get("min_free_percent", 0): fails.append(f"Disk {d['path']}: {d['free_pct']:.1f}% livre")
    if on("RAM"):
        r = probe_ram(); mx = checks["RAM"].get("max_percent", 95)
        if r["used_pct"] is not None and r["used_pct"] > mx: fails.append(f"RAM {r['used_pct']:.0f}% > {mx}%")
        notes.append(f"RAM {r['used_pct']:.0f}% avail {r['avail_gb']:.1f}GB" if r["used_pct"] is not None else "RAM n/a")
    if on("CPU"):
        pct = probe_cpu(); notes.append(f"CPU {pct:.1f}%")
        for rule in checks["CPU"].get("rules", []):
            if pct > rule.get("max_percent", 100): fails.append(f"CPU {pct:.0f}% > {rule['max_percent']}%")
    if on("Services"):
        for svc in checks["Services"].get("items", []):
            state = probe_service(svc["name"])
            if state is None: notes.append(f"Services: skip (não-Windows)"); break
            if state != svc.get("expected", "running"): fails.append(f"Serviço {svc['name']}: {state}")
    if on("Ports"):
        ports = probe_ports()
        if ports is None: notes.append("Ports: skip (não-Windows)")
        else:
            for rule in checks["Ports"].get("rules", []):
                hit = any(p["port"] == rule.get("port") and (rule.get("proto", "*") in ("*", p["proto"]))
                          and (rule.get("scope", "*") in ("*", p["scope"])) for p in ports)
                if rule.get("mandatory") and not hit: fails.append(f"Porta obrigatória ausente: {rule}")
                if rule.get("forbidden") and hit: fails.append(f"Porta proibida aberta: {rule}")
            notes.append(f"Ports: {len(ports)} escutando")
    if on("GPU"):
        gpus = probe_gpu(); c = checks["GPU"]
        if not gpus: notes.append("GPU: nenhuma/nvidia-smi ausente")
        for i, g in enumerate(gpus):
            notes.append(f"GPU{i} {g['util']:.0f}% VRAM {g['mem_used_mb']:.0f}/{g['mem_total_mb']:.0f}MB {g['temp_c']:.0f}C")
            if g["temp_c"] > c.get("max_temp_c", 95): fails.append(f"GPU{i} {g['temp_c']:.0f}C")
    if on("Uptime"):
        up = probe_uptime_s(); notes.append(f"Uptime {up/3600:.1f}h")
        if up > checks["Uptime"].get("max_days", 1e9) * 86400: fails.append("Uptime acima do limite (reboot pendente?)")
    if on("Events"):
        n = probe_events(checks["Events"].get("hours", 1))
        if n is None: notes.append("Events: skip (não-Windows)")
        else:
            notes.append(f"Events críticos/erro 1h: {n}")
            if n > checks["Events"].get("max", 50): fails.append(f"Eventos System: {n}")
    if on("DuplicateProcesses"):
        counts = probe_processes()
        for name, mx in checks["DuplicateProcesses"].get("processes", {}).items():
            if counts.get(name, 0) > mx: fails.append(f"Processo {name}: {counts[name]} > {mx}")
    if on("HTTP"):
        import urllib.request
        for item in checks["HTTP"].get("items", []):
            try:
                with urllib.request.urlopen(item["url"], timeout=item.get("timeout_seconds", 10)) as r:
                    if r.status >= 400: fails.append(f"HTTP {item['name']}: {r.status}")
            except Exception as e:
                fails.append(f"HTTP {item.get('name', item['url'])}: {e}")
    return fails, notes

DEFAULT_CFG = {"host": {"label": ""}, "interval_seconds": 124, "checks": {
    "Disk": {"enabled": True, "min_free_gb": 50, "min_free_percent": 10, "paths": ["C:\\"]},
    "RAM": {"enabled": True, "max_percent": 95},
    "CPU": {"enabled": True, "rules": [{"max_percent": 95}]},
    "Services": {"enabled": False, "items": []},
    "Ports": {"enabled": True, "rules": []},
    "GPU": {"enabled": True, "max_temp_c": 90},
    "Uptime": {"enabled": True, "max_days": 60},
    "Events": {"enabled": True, "hours": 1, "max": 50},
    "DuplicateProcesses": {"enabled": False, "processes": {}},
    "HTTP": {"enabled": False, "items": []}}}

# ---------- CLI padrão Max: status/start/stop/restart/update/check/install/purge ----------
def parse_schtasks(text):
    m = re.search(r"Status:\s*(\S+)", text)
    return m.group(1).lower() if m else None

def task_cmd(action):
    return {"status": ["schtasks", "/Query", "/TN", TASK, "/V", "/FO", "LIST"],
            "start": ["schtasks", "/Run", "/TN", TASK],
            "stop": ["schtasks", "/End", "/TN", TASK],
            "enable": ["schtasks", "/Change", "/TN", TASK, "/ENABLE"],
            "disable": ["schtasks", "/Change", "/TN", TASK, "/DISABLE"]}[action]

def cmd_task(action):
    if not IS_WIN:
        print(f"{action}: tarefa agendada só existe no Windows (schtasks)."); return 2
    if action == "restart":
        cmd_task("stop"); time.sleep(1); return cmd_task("start")
    rc, out, err = run_cmd(task_cmd(action))
    if action == "status":
        st = parse_schtasks(out)
        print(f"server-monitor {VERSION} | tarefa '{TASK}': {st or 'não instalada'}")
        return 0 if st else 1
    print((out or err).strip() or f"{action} ok")
    return 0 if rc == 0 else 1

def extract_version(text):
    """Versão de release JSON do Gitea ou do README (vX.Y.Z)."""
    try:
        data = json.loads(text)
        items = data if isinstance(data, list) else [data]
        for it in items:
            for k in ("tag_name", "name"):
                m = re.search(r"(\d+\.\d+\.\d+)", str(it.get(k, "")))
                if m: return m.group(1)
    except Exception:
        pass
    m = re.search(r"\bv(\d+\.\d+\.\d+)\b", text)
    return m.group(1) if m else None

def ver_tuple(v): return tuple(int(x) for x in v.split("."))

def fetch(url, timeout=10):
    import urllib.request
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")

def remote_version(fetcher=fetch):
    for url in (GITEA.replace("/Marco/", "/api/v1/repos/Marco/") + "/releases?limit=1",
                GITEA + "/raw/branch/main/README.md"):
        try:
            v = extract_version(fetcher(url))
            if v: return v, url
        except Exception:
            continue
    return None, None

def cmd_update(fetcher=fetch):
    v, src = remote_version(fetcher)
    if not v:
        print(f"update: gitea da família inacessível ({GITEA}) — offline ou fora da LAN. "
              f"Versão local mantida: base v{BASE_VERSION}. Nada alterado.")
        return 3
    if ver_tuple(v) > ver_tuple(BASE_VERSION):
        print(f"update: nova versão no gitea: v{v} (local base v{BASE_VERSION}, fonte {src}). "
              "Rode 'server-monitor install' após baixar o pacote novo; settings.json é preservado.")
        return 10
    print(f"update: já está na versão atual (base v{BASE_VERSION}, gitea v{v}).")
    return 0

def cmd_install(purge=False):
    ps1 = Path(__file__).parent / "install.ps1"
    if not IS_WIN:
        print("install/purge: só no Windows (install.ps1, sem admin)."); return 2
    if not ps1.exists():
        print(f"install.ps1 não encontrado ao lado do script: {ps1}"); return 2
    args = ["powershell", "-ExecutionPolicy", "Bypass", "-File", str(ps1)] + (["-Purge"] if purge else [])
    rc, out, err = run_cmd(args, timeout=300)
    print((out or err).strip())
    return rc

def load_cfg(path):
    p = Path(path)
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else DEFAULT_CFG

def main(argv=None):
    ap = argparse.ArgumentParser(prog="server-monitor",
        description="server-monitor Windows — status/start/stop/restart/update/check/install/purge")
    ap.add_argument("cmd", choices=["status", "start", "stop", "restart", "update", "check",
                                    "install", "purge", "run", "validate", "show", "version"],
                    nargs="?", default="check")
    ap.add_argument("--config", default=str(Path(__file__).parent / "settings.json"))
    a = ap.parse_args(argv)
    if a.cmd == "version": print(VERSION); return 0
    if a.cmd in ("status", "start", "stop", "restart"): return cmd_task(a.cmd)
    if a.cmd == "update": return cmd_update()
    if a.cmd == "install": return cmd_install()
    if a.cmd == "purge": return cmd_install(purge=True)
    try:
        cfg = load_cfg(a.config)
    except Exception as e:
        print(f"config inválida: {e}"); return 2
    if a.cmd == "validate": print("config OK"); return 0
    if a.cmd == "show": print(json.dumps(cfg, indent=2, ensure_ascii=False)); return 0
    fails, notes = run_checks(cfg)
    label = cfg.get("host", {}).get("label") or platform.node()
    print(f"[{label}] " + " | ".join(notes))
    for f in fails: print(f"FAIL {f}")
    print("OK" if not fails else f"{len(fails)} falha(s)")
    return 0 if not fails else 1

if __name__ == "__main__":
    sys.exit(main())
