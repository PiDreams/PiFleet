#!/usr/bin/env python3
"""PiFleet - every Raspberry Pi and Linux server on one tiny web page.

Two ways to read a host:
  * SSH    - nothing installed, PiFleet pipes a short POSIX probe over ssh
  * agent  - run pifleet-agent.py on the host; it reports in and runs commands

One Python file, standard library only, so a Pi Zero can serve the whole fleet.
Login is a single password with a session cookie; see README.md.
"""

import argparse, getpass, hashlib, hmac, json, math, os, platform, queue
import re, secrets, shutil, socket, subprocess, sys, threading, time, uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

VERSION = "2.0.0"
HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "pifleet.json"
PROBE_TIMEOUT, SSH_TIMEOUT, MAX_OUTPUT = 20, 5, 20000
SESSION_COOKIE = "pifleet_session"
METRIC_KEYS = ("hostname", "os", "kernel", "arch", "uptime", "load", "cpu", "mem_total",
               "mem_used", "disk_total", "disk_used", "temp", "sudo")

VERBOSE = DEMO = False
CFG = {}
CFG_LOCK = threading.RLock()
CACHE, CACHE_LOCK = {}, threading.Lock()
SESSIONS, SESSIONS_LOCK = {}, threading.Lock()
AGENT_QUEUES, AGENT_RESULTS, AGENT_LOCK = {}, {}, threading.Lock()


class ProbeError(Exception):
    """A host could not be read; the message is shown in the dashboard."""


# --------------------------------------------------------------------------
# The SSH probe - plain POSIX sh, nothing installed on the target.
# --------------------------------------------------------------------------
PROBE_SCRIPT = r"""
echo "hostname=$(hostname 2>/dev/null || echo unknown)"
echo "arch=$(uname -m 2>/dev/null)"
echo "kernel=$(uname -sr 2>/dev/null)"
if [ -r /etc/os-release ]; then
  . /etc/os-release 2>/dev/null || true
  if [ -n "${PRETTY_NAME:-}" ]; then echo "os=$PRETTY_NAME"; fi
fi
echo "uptime=$(cut -d. -f1 /proc/uptime 2>/dev/null || echo 0)"
if [ -r /proc/loadavg ]; then
  set -- $(cat /proc/loadavg 2>/dev/null)
  echo "load=$1 $2 $3"
fi
if [ -r /proc/stat ]; then
  set -- $(awk '/^cpu /{t=0; for(i=2;i<=NF;i++) t+=$i; print t, ($5+$6)}' /proc/stat)
  echo "cpu_a=$1 $2"
  sleep 0.3
  set -- $(awk '/^cpu /{t=0; for(i=2;i<=NF;i++) t+=$i; print t, ($5+$6)}' /proc/stat)
  echo "cpu_b=$1 $2"
fi
if [ -r /proc/meminfo ]; then
  awk '/^MemTotal:/{t=$2} /^MemAvailable:/{a=$2} /^MemFree:/{f=$2} /^Buffers:/{b=$2} /^Cached:/{c=$2} \
       END { if (!a) a=f+b+c; printf "mem_total=%d\nmem_used=%d\n", t*1024, (t-a)*1024 }' /proc/meminfo
fi
usage=$(df -Pk / 2>/dev/null | awk 'NR>1 && $2+0>0 { print $2, $3; exit }')
if [ -z "$usage" ]; then
  usage=$(df -Pk /etc 2>/dev/null | awk 'NR>1 && $2+0>0 { print $2, $3; exit }')
fi
if [ -n "$usage" ]; then
  set -- $usage
  echo "disk_total=$(( $1 * 1024 ))"
  echo "disk_used=$(( $2 * 1024 ))"
fi
if [ -r /sys/class/thermal/thermal_zone0/temp ]; then
  awk '{ printf "temp=%.1f\n", $1/1000 }' /sys/class/thermal/thermal_zone0/temp
elif command -v vcgencmd >/dev/null 2>&1; then
  t=$(vcgencmd measure_temp 2>/dev/null | tr -dc '0-9.')
  if [ -n "$t" ]; then echo "temp=$t"; fi
fi
if sudo -n true 2>/dev/null; then echo "sudo=yes"; else echo "sudo=no"; fi
echo "done=1"
"""

PRESETS = [
    ["Uptime", "uptime"],
    ["Disk", "df -h /"],
    ["Memory", "free -h"],
    ["Top", "top -b -n1 | head -12"],
    ["Failed units", "systemctl --failed --no-pager"],
    ["Reboot needed", "[ -f /var/run/reboot-required ] && cat /var/run/reboot-required || echo 'no reboot needed'"],
]

DEMO_HOSTS = [
    {"id": "demo-pi5", "name": "pi5-build", "address": "192.168.1.42", "user": "ubuntu",
     "port": 22, "tags": ["ci", "docker"]},
    {"id": "demo-pi4", "name": "pi4-media", "address": "192.168.1.24", "user": "pi",
     "port": 22, "tags": ["media", "samba"]},
    {"id": "demo-pizero", "name": "pi-zero-garage", "address": "192.168.1.31", "user": "pi",
     "port": 22, "tags": ["sensor"], "mode": "agent"},
    {"id": "demo-nas", "name": "truenas", "address": "192.168.1.10", "user": "root",
     "port": 22, "tags": ["storage"]},
    {"id": "demo-offline", "name": "pi-b-bench", "address": "192.168.1.88", "user": "pi",
     "port": 22, "tags": ["spare"]},
]


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------
def default_config():
    return {"bind": "0.0.0.0", "port": 8080, "refresh_seconds": 5, "command_timeout": 60,
            "auth": {"password": "", "session_hours": 168},
            "hosts": [{"id": "this-pi", "name": "This Pi", "address": "127.0.0.1",
                       "user": "", "port": 22, "tags": ["local"], "local": True}]}


def _write(path, cfg):
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, Path(path))


def save_config():
    if not DEMO:
        _write(CONFIG_PATH, CFG)


def load_config(path):
    if not path.exists():
        cfg = default_config()
        _write(path, cfg)
        print(f"[pifleet] created {path}")
        return cfg
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        sys.exit(f"[pifleet] cannot read {path}: {exc}")
    for key, value in default_config().items():
        cfg.setdefault(key, value)
    cfg.setdefault("auth", {})
    cfg["auth"].setdefault("password", "")
    cfg["auth"].setdefault("session_hours", 168)
    for host in cfg["hosts"]:
        normalise(host)
    return cfg


def normalise(host):
    host["id"] = str(host.get("id") or uuid.uuid4().hex[:8])
    host["address"] = str(host.get("address") or "127.0.0.1")
    host["name"] = str(host.get("name") or host["address"])
    host["user"] = str(host.get("user") or "")
    host["local"] = bool(host.get("local"))
    host["mode"] = "agent" if host.get("mode") == "agent" else "ssh"
    try:
        host["port"] = int(host.get("port") or 22)
    except (TypeError, ValueError):
        host["port"] = 22
    host["tags"] = [str(t)[:20] for t in (host.get("tags") or []) if str(t).strip()][:8]
    if host["mode"] == "agent":
        host["token"] = str(host.get("token") or secrets.token_hex(16))
    return host


def host_view(host, with_token=False):
    view = {"id": host["id"], "name": host["name"], "address": host["address"],
            "user": host["user"], "port": host["port"], "tags": host["tags"],
            "local": host["local"], "mode": host["mode"], "has_key": bool(host.get("key"))}
    if with_token and host["mode"] == "agent":
        view["token"] = host.get("token", "")
    return view


def find_host(host_id):
    with CFG_LOCK:
        return next((dict(h) for h in CFG.get("hosts", []) if h["id"] == host_id), None)


ADDRESS_RE = re.compile(r"^[A-Za-z0-9_.:\-\[\]]+$")
USER_RE = re.compile(r"^[A-Za-z0-9_.\-]+$")


def clean_payload(payload, existing=None):
    """Validate a host definition coming from the browser."""
    if not isinstance(payload, dict):
        raise ValueError("Expected a JSON object")
    name = str(payload.get("name") or "").strip()
    if not name:
        raise ValueError("Give the host a name")
    if len(name) > 60:
        raise ValueError("Name is too long (max 60 characters)")
    mode = "agent" if payload.get("mode") == "agent" else "ssh"
    local = bool(payload.get("local")) and mode == "ssh"
    address = str(payload.get("address") or "").strip() or ("127.0.0.1" if local else "")
    if not address:
        address = "agent" if mode == "agent" else ""
    if not address:
        raise ValueError("Address is required")
    if mode == "ssh" and not ADDRESS_RE.match(address):
        raise ValueError("Address may only contain letters, numbers, dots, dashes, colons and brackets")
    user = str(payload.get("user") or "").strip()
    if user and not USER_RE.match(user):
        raise ValueError("Username may only contain letters, numbers, dots and dashes")
    try:
        port = int(payload.get("port") or 22)
    except (TypeError, ValueError):
        raise ValueError("Port must be a number")
    if not 0 < port < 65536:
        raise ValueError("Port must be between 1 and 65535")
    tags = payload.get("tags") or []
    if isinstance(tags, str):
        tags = tags.split(",")
    if not isinstance(tags, list):
        raise ValueError("Tags must be a list")
    key = str(payload.get("key") or "").strip()
    if key and not Path(key).is_file():
        raise ValueError(f"No such private key file: {key}")
    host = normalise({"id": (existing or {}).get("id") or uuid.uuid4().hex[:8], "name": name,
                      "address": address, "user": user, "port": port, "tags": tags,
                      "local": local, "mode": mode,
                      "token": (existing or {}).get("token") if mode == "agent" else None})
    if key:
        host["key"] = key
    return host


# --------------------------------------------------------------------------
# Auth
# --------------------------------------------------------------------------
def hash_password(password, salt=None, rounds=120_000):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), rounds).hex()
    return f"pbkdf2${rounds}${salt}${digest}"


def verify_password(password, stored):
    try:
        _, rounds, salt, digest = str(stored).split("$")
        calc = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), int(rounds)).hex()
    except (AttributeError, ValueError):
        return False
    return hmac.compare_digest(calc, digest)


def make_session():
    token = secrets.token_urlsafe(32)
    hours = float(CFG.get("auth", {}).get("session_hours") or 168)
    with SESSIONS_LOCK:
        now = time.time()
        for old, expiry in list(SESSIONS.items()):
            if expiry < now:
                SESSIONS.pop(old, None)
        SESSIONS[token] = now + hours * 3600
    return token


def session_valid(token):
    if not token:
        return False
    with SESSIONS_LOCK:
        expiry = SESSIONS.get(token)
        if not expiry:
            return False
        if expiry < time.time():
            SESSIONS.pop(token, None)
            return False
    return True


# --------------------------------------------------------------------------
# Probing
# --------------------------------------------------------------------------
def ssh_argv(host, remote_command):
    argv = ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={SSH_TIMEOUT}",
            "-o", "StrictHostKeyChecking=accept-new", "-o", "LogLevel=ERROR"]
    if host.get("key"):
        argv += ["-i", host["key"]]
    argv += ["-p", str(host.get("port") or 22)]
    target = f"{host['user']}@{host['address']}" if host.get("user") else host["address"]
    return argv + ["--", target, remote_command]


def is_local(host):
    return bool(host.get("local")) or host["address"] in ("127.0.0.1", "localhost", "::1")


def _read(path):
    try:
        return Path(path).read_text()
    except OSError:
        return ""


def _cpu_ticks():
    for line in _read("/proc/stat").splitlines():
        if line.startswith("cpu "):
            parts = [int(x) for x in line.split()[1:] if x.isdigit()]
            if parts:
                return sum(parts), parts[3] + (parts[4] if len(parts) > 4 else 0)
    return 0, 0


def _local_probe():
    if not sys.platform.startswith("linux"):
        raise ProbeError("Local probe needs Linux (/proc). Give this host an SSH address instead.")
    before = _cpu_ticks()
    time.sleep(0.3)
    after = _cpu_ticks()
    total, idle = after[0] - before[0], after[1] - before[1]
    cpu = round(100.0 * (total - idle) / total, 1) if total > 0 else None

    mem = {}
    for line in _read("/proc/meminfo").splitlines():
        name, _, rest = line.partition(":")
        values = rest.strip().split()
        if values and values[0].isdigit():
            mem[name] = int(values[0]) * 1024
    mem_total = mem.get("MemTotal") or None
    available = mem.get("MemAvailable")
    if available is None:
        available = sum(mem.get(k, 0) for k in ("MemFree", "Buffers", "Cached"))
    try:
        usage = shutil.disk_usage("/")
        disk_total, disk_used = usage.total, usage.used
    except OSError:
        disk_total = disk_used = None

    temp = None
    thermal = _read("/sys/class/thermal/thermal_zone0/temp").strip()
    if thermal.isdigit():
        temp = round(int(thermal) / 1000, 1)

    uptime = None
    raw_uptime = _read("/proc/uptime").split()
    if raw_uptime:
        try:
            uptime = int(float(raw_uptime[0]))
        except ValueError:
            pass

    try:
        load = [round(v, 2) for v in os.getloadavg()]
    except OSError:
        load = []

    pretty = next((line.split("=", 1)[1].strip().strip('"')
                   for line in _read("/etc/os-release").splitlines()
                   if line.startswith("PRETTY_NAME=")), "")

    try:
        hostname = socket.gethostname()
    except OSError:
        hostname = "localhost"

    return {"hostname": hostname, "os": pretty,
            "kernel": f"{platform.system()} {platform.release()}".strip(),
            "arch": platform.machine(), "uptime": uptime, "load": load, "cpu": cpu,
            "mem_total": mem_total,
            "mem_used": max(mem_total - available, 0) if mem_total else None,
            "disk_total": disk_total, "disk_used": disk_used, "temp": temp,
            "sudo": True, "latency_ms": None}


def _num(value, cast):
    try:
        return cast(float(value))
    except (TypeError, ValueError):
        return None


def parse_probe(text):
    raw = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        key = key.strip()
        if sep and key and " " not in key:
            raw[key] = value.strip()

    def ticks(value):
        parts = (value or "").split()
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            return int(parts[0]), int(parts[1])
        return 0, 0

    total_a, idle_a = ticks(raw.get("cpu_a"))
    total_b, idle_b = ticks(raw.get("cpu_b"))
    delta, idle_delta = total_b - total_a, idle_b - idle_a
    load = [v for v in (_num(p, lambda x: round(x, 1)) for p in (raw.get("load") or "").split()[:3])
            if v is not None]
    return {
        "hostname": raw.get("hostname", ""), "os": raw.get("os", ""),
        "kernel": raw.get("kernel", ""), "arch": raw.get("arch", ""),
        "uptime": _num(raw.get("uptime"), int), "load": load,
        "cpu": round(100.0 * (delta - idle_delta) / delta, 1) if delta > 0 else None,
        "mem_total": _num(raw.get("mem_total"), int),
        "mem_used": _num(raw.get("mem_used"), int),
        "disk_total": _num(raw.get("disk_total"), int),
        "disk_used": _num(raw.get("disk_used"), int),
        "temp": _num(raw.get("temp"), lambda x: round(x, 1)),
        "sudo": raw.get("sudo") == "yes", "latency_ms": None,
    }


def ssh_error(stderr, host):
    text = (stderr or "").strip()
    for needle, message in (
        ("Permission denied", "SSH key rejected - run `ssh-copy-id` for this host"),
        ("Host key verification failed", "Host key mismatch - fix known_hosts"),
        ("Connection refused", f"Connection refused on port {host.get('port', 22)}"),
        ("No route to host", "No route to host - is it powered on?"),
        ("Network is unreachable", "Network unreachable"),
        ("Could not resolve hostname", "Hostname could not be resolved"),
        ("timed out", "Connection timed out"),
    ):
        if needle.lower() in text.lower():
            return message
    last = [line.strip() for line in text.splitlines() if line.strip()]
    return last[-1][:200] if last else "SSH connection failed"


def ssh_probe(host):
    started = time.time()
    try:
        # Bytes, not text: Windows would otherwise send CRLF and busybox sh chokes.
        proc = subprocess.run(ssh_argv(host, "sh"), input=PROBE_SCRIPT.encode(),
                              capture_output=True, timeout=PROBE_TIMEOUT)
    except FileNotFoundError:
        raise ProbeError("`ssh` is not installed on the machine running PiFleet")
    except subprocess.TimeoutExpired:
        raise ProbeError(f"Timed out after {PROBE_TIMEOUT}s")
    stdout = proc.stdout.decode("utf-8", "replace")
    stderr = proc.stderr.decode("utf-8", "replace")
    if proc.returncode != 0:
        raise ProbeError(ssh_error(stderr, host))
    if "done=1" not in stdout:
        raise ProbeError(ssh_error(stderr, host) if stderr.strip() else "Incomplete probe output")
    metrics = parse_probe(stdout)
    metrics["latency_ms"] = int((time.time() - started) * 1000)
    return metrics


def demo_probe(host):
    if host["id"] == "demo-offline":
        raise ProbeError("Connection timed out - no route to 192.168.1.88")
    seed, now = sum(ord(c) for c in host["id"]), time.time()

    def wobble(base, amplitude, speed=11.0):
        return max(0.0, min(99.0, round(base + amplitude * math.sin(now / speed + seed % 17), 1)))

    mem_total, disk_gb = {"demo-pi5": (8 << 30, 64), "demo-pi4": (4 << 30, 32),
                          "demo-pizero": (512 << 20, 29), "demo-nas": (32 << 30, 8000)}.get(
        host["id"], (2 << 30, 16))
    disk_pct = 30 + seed % 45
    return {"hostname": host["name"], "os": "Debian GNU/Linux 12 (bookworm)",
            "kernel": "Linux 6.6.31+rpt-rpi-2712", "arch": "aarch64",
            "uptime": 86400 * 12 + int(now) % 86400,
            "load": [round(wobble(0.4, 0.35) / 2, 2), round(wobble(0.3, 0.2) / 2, 2), 0.21],
            "cpu": wobble(18, 15, 7.0), "mem_total": mem_total,
            "mem_used": int(mem_total * wobble(46, 12) / 100),
            "disk_total": disk_gb << 30, "disk_used": int((disk_gb << 30) * disk_pct / 100),
            "temp": wobble(51, 6, 23.0), "sudo": True,
            "latency_ms": int(wobble(9, 7))}


def probe_host(host):
    """Status entry for one host. Never raises."""
    try:
        metrics = demo_probe(host) if DEMO else (_local_probe() if is_local(host) else ssh_probe(host))
        return {"online": True, "checked": time.time(), "metrics": metrics, "error": None}
    except ProbeError as exc:
        return {"online": False, "checked": time.time(), "metrics": None, "error": str(exc)}
    except Exception as exc:
        return {"online": False, "checked": time.time(), "metrics": None,
                "error": f"{type(exc).__name__}: {exc}"[:200]}


def collect_status(force=False):
    hosts = [dict(h) for h in CFG.get("hosts", [])]
    refresh = max(1, int(CFG.get("refresh_seconds") or 5))
    now, results, pending = time.time(), {}, []
    stale_after = max(30, refresh * 6)

    with CACHE_LOCK:
        for host in hosts:
            entry = CACHE.get(host["id"])
            if host["mode"] == "agent" and not DEMO:
                if entry:
                    results[host["id"]] = entry
                else:
                    results[host["id"]] = {"online": False, "checked": now, "metrics": None,
                                           "error": "Waiting for the agent's first report"}
                continue
            ttl = refresh if entry and entry["online"] else max(refresh, 15)
            if entry and not force and now - entry["checked"] < ttl:
                results[host["id"]] = entry
            else:
                pending.append(host)

    if pending:
        with ThreadPoolExecutor(min(8, len(pending))) as pool:
            for host, entry in zip(pending, pool.map(probe_host, pending)):
                with CACHE_LOCK:
                    CACHE[host["id"]] = entry
                results[host["id"]] = entry

    fallback = {"online": False, "checked": now, "metrics": None, "error": "Not collected yet"}
    payload = []
    for host in hosts:
        entry = results.get(host["id"], fallback)
        if host["mode"] == "agent" and entry.get("online") and now - entry["checked"] > stale_after:
            entry = {"online": False, "checked": entry["checked"], "metrics": entry.get("metrics"),
                     "error": f"No report for {int(now - entry['checked'])}s - is the agent running?"}
        payload.append({**host_view(host), "status": entry})
    return {"updated": now, "version": VERSION, "demo": DEMO, "hosts": payload}


# --------------------------------------------------------------------------
# Remote actions and the command runner
# --------------------------------------------------------------------------
ACTION_COMMANDS = {"reboot": "reboot", "shutdown": "poweroff"}


def run_action(host, action):
    """Reboot or power off a host. A dropped SSH connection means it worked."""
    command = ACTION_COMMANDS.get(action)
    if not command:
        return {"ok": False, "message": f"Unknown action: {action}"}
    if DEMO:
        return {"ok": True, "message": f"{action} sent to {host['name']} (demo mode)"}
    if host["mode"] == "agent":
        result = agent_command(host, f"sudo -n systemctl {command} || sudo -n {command}")
        if result.get("ok"):
            return {"ok": True, "message": f"{action} sent to {host['name']}"}
        return {"ok": False, "message": result.get("error") or (result.get("stderr") or "Host refused").strip()}
    remote = (f"if command -v systemctl >/dev/null 2>&1; then sudo -n systemctl {command}; "
              f"else sudo -n {command}; fi")
    argv = ["sh", "-c", remote] if is_local(host) else ssh_argv(host, remote)
    try:
        proc = subprocess.run(argv, capture_output=True, timeout=15)
    except FileNotFoundError:
        return {"ok": False, "message": "`ssh` is not installed on this machine"}
    except subprocess.TimeoutExpired:
        # systemctl does not return while the machine is going down.
        return {"ok": True, "message": f"{action} in progress on {host['name']}"}
    stderr = proc.stderr.decode("utf-8", "replace").strip()
    if "password is required" in stderr or "not in the sudoers" in stderr:
        return {"ok": False, "message": "Host refused: passwordless sudo is required (see README, step 3)"}
    if "Permission denied" in stderr or "Connection" in stderr:
        return {"ok": False, "message": ssh_error(stderr, host)}
    if proc.returncode in (0, 255):  # 255: the host closed the connection on its way down
        return {"ok": True, "message": f"{action} sent to {host['name']}"}
    return {"ok": False, "message": (stderr or f"exit {proc.returncode}").splitlines()[-1][:200]}


def _trim(text):
    text = text or ""
    return text if len(text) <= MAX_OUTPUT else text[:MAX_OUTPUT] + f"\n... truncated ({len(text)} bytes)"


def agent_command(host, command):
    """Queue a command for the host's agent and wait for the result."""
    task_id = uuid.uuid4().hex[:12]
    slot = {"event": threading.Event(), "result": None}
    with AGENT_LOCK:
        AGENT_RESULTS[task_id] = slot
        AGENT_QUEUES.setdefault(host["id"], queue.Queue()).put({"id": task_id, "command": command})
    timeout = max(5, int(CFG.get("command_timeout") or 60))
    if not slot["event"].wait(timeout):
        with AGENT_LOCK:
            AGENT_RESULTS.pop(task_id, None)
        return {"ok": False, "error": f"The agent did not answer within {timeout}s"}
    with AGENT_LOCK:
        AGENT_RESULTS.pop(task_id, None)
    return slot["result"] or {"ok": False, "error": "The agent sent an empty result"}


def run_command(host, command):
    """Run a shell command on the host and return its output. Never raises."""
    command = str(command or "").strip()
    if not command:
        return {"ok": False, "error": "Type a command first"}
    if len(command) > 2000:
        return {"ok": False, "error": "Command is too long (max 2000 characters)"}
    if DEMO:
        return {"ok": True, "code": 0, "stderr": "", "duration_ms": 11, "via": host["mode"],
                "stdout": f"[demo] {host['name']} would run:\n  $ {command}\n\n"
                          f"Linux {host['name']} 6.6.31+rpt-rpi-2712 #1 SMP aarch64 GNU/Linux\n"}
    if host["mode"] == "agent":
        return agent_command(host, command)
    timeout = max(5, int(CFG.get("command_timeout") or 60))
    started = time.time()
    argv = ["sh", "-c", command] if is_local(host) else ssh_argv(host, "sh")
    try:
        proc = subprocess.run(argv, input=None if is_local(host) else (command + "\n").encode(),
                              capture_output=True, timeout=timeout)
    except FileNotFoundError:
        return {"ok": False, "error": "`ssh` is not installed on this machine"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"Timed out after {timeout}s"}
    return {"ok": proc.returncode == 0, "code": proc.returncode,
            "stdout": _trim(proc.stdout.decode("utf-8", "replace")),
            "stderr": _trim(proc.stderr.decode("utf-8", "replace")),
            "duration_ms": int((time.time() - started) * 1000)}


# --------------------------------------------------------------------------
# Agent API
# --------------------------------------------------------------------------
def agent_host(token):
    if not token:
        return None
    with CFG_LOCK:
        for host in CFG.get("hosts", []):
            if host.get("mode") == "agent" and host.get("token") \
                    and hmac.compare_digest(host["token"], token):
                return dict(host)
    return None


def agent_report(host, payload):
    metrics = {}
    for key in METRIC_KEYS:
        if key in payload:
            metrics[key] = payload[key]
    metrics["hostname"] = str(payload.get("hostname") or host["name"])[:60]
    metrics["latency_ms"] = 0
    entry = {"online": True, "checked": time.time(), "metrics": metrics, "error": None}
    with CACHE_LOCK:
        CACHE[host["id"]] = entry
    return entry


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
HOST_RE = re.compile(r"^/api/hosts/([A-Za-z0-9_-]{1,40})$")
ACTION_RE = re.compile(r"^/api/hosts/([A-Za-z0-9_-]{1,40})/(action|exec|probe)$")


class Handler(BaseHTTPRequestHandler):
    server_version = f"PiFleet/{VERSION}"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        if VERBOSE:
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    # ---- plumbing ----
    def _send(self, code, body, ctype, headers=()):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _json(self, obj, code=200, headers=()):
        self._send(code, json.dumps(obj), "application/json; charset=utf-8", headers)

    def _redirect(self, location):
        self._send(302, "", "text/plain; charset=utf-8", [("Location", location)])

    def _body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return {}
        if length > 262144:
            raise ValueError("Request body is too large")
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise ValueError("Request body must be valid JSON")

    def _cookie(self, name):
        for part in (self.headers.get("Cookie") or "").split(";"):
            key, _, value = part.strip().partition("=")
            if key == name:
                return value
        return ""

    def _authed(self):
        return session_valid(self._cookie(SESSION_COOKIE))

    def _same_origin(self):
        origin = self.headers.get("Origin")
        return not origin or urlparse(origin).netloc == self.headers.get("Host")

    def _agent(self):
        return agent_host((self.headers.get("X-Agent-Token") or "").strip())

    # ---- GET ----
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        url = urlparse(self.path)
        path = url.path

        if path == "/healthz":
            return self._send(200, "ok", "text/plain; charset=utf-8")
        if path == "/api/agent/tasks":
            host = self._agent()
            if not host:
                return self._json({"error": "Bad agent token"}, 401)
            wait = min(15, max(1, int(parse_qs(url.query).get("wait", ["10"])[0] or 10)))
            tasks = []
            try:
                tasks.append(AGENT_QUEUES.setdefault(host["id"], queue.Queue()).get(timeout=wait))
            except queue.Empty:
                pass
            return self._json({"tasks": tasks, "interval": int(CFG.get("refresh_seconds") or 5)})
        if path == "/login":
            if self._authed():
                return self._redirect("/")
            return self._send(200, LOGIN_HTML.replace("{{DEMO}}", "block" if DEMO else "none"),
                              "text/html; charset=utf-8")
        if path == "/":
            if not self._authed():
                return self._redirect("/login")
            return self._send(200, INDEX_HTML.replace("{{DEMO}}", "block" if DEMO else "none"),
                              "text/html; charset=utf-8")
        if not self._authed():
            return self._json({"error": "Sign in first"}, 401)

        if path == "/api/config":
            return self._json({"version": VERSION, "demo": DEMO, "presets": PRESETS,
                               "refresh_seconds": CFG.get("refresh_seconds", 5),
                               "command_timeout": CFG.get("command_timeout", 60)})
        if path == "/api/status":
            force = parse_qs(url.query).get("force", ["0"])[0] in ("1", "true", "yes")
            return self._json(collect_status(force))
        if path == "/api/hosts":
            with CFG_LOCK:
                return self._json({"hosts": [host_view(h, True) for h in CFG.get("hosts", [])]})
        return self._json({"error": "Not found"}, 404)

    # ---- POST ----
    def do_POST(self):
        path = urlparse(self.path).path
        try:
            payload = self._body()
        except ValueError as exc:
            return self._json({"error": str(exc)}, 400)

        # Agent endpoints authenticate with their token, not a session.
        if path == "/api/agent/report":
            host = self._agent()
            if not host:
                return self._json({"ok": False, "error": "Bad agent token"}, 401)
            agent_report(host, payload)
            return self._json({"ok": True, "name": host["name"]})
        if path == "/api/agent/result":
            host = self._agent()
            if not host:
                return self._json({"ok": False, "error": "Bad agent token"}, 401)
            task_id = str(payload.get("id") or "")
            with AGENT_LOCK:
                slot = AGENT_RESULTS.get(task_id)
            if not slot:
                return self._json({"ok": False, "error": "Unknown or expired task"}, 404)
            slot["result"] = {
                "ok": payload.get("code") == 0, "code": payload.get("code"),
                "stdout": _trim(str(payload.get("stdout") or "")),
                "stderr": _trim(str(payload.get("stderr") or "")),
                "duration_ms": int(payload.get("duration_ms") or 0),
                "via": "agent",
            }
            slot["event"].set()
            return self._json({"ok": True})

        if path == "/api/login":
            if not self._same_origin():
                return self._json({"error": "Cross-origin request refused"}, 403)
            password = str((payload or {}).get("password") or "")
            if not verify_password(password, CFG.get("auth", {}).get("password")):
                time.sleep(0.4)
                return self._json({"error": "Wrong password"}, 401)
            token = make_session()
            hours = float(CFG.get("auth", {}).get("session_hours") or 168)
            cookie = (f"{SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax; "
                      f"Max-Age={int(hours * 3600)}")
            return self._json({"ok": True}, 200, [("Set-Cookie", cookie)])
        if path == "/api/logout":
            with SESSIONS_LOCK:
                SESSIONS.pop(self._cookie(SESSION_COOKIE), None)
            return self._json({"ok": True}, 200,
                              [("Set-Cookie", f"{SESSION_COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax")])

        if not self._authed():
            return self._json({"error": "Sign in first"}, 401)
        if not self._same_origin():
            return self._json({"error": "Cross-origin request refused"}, 403)

        if path == "/api/hosts":
            return self._add_host(payload)
        match = ACTION_RE.match(path)
        if not match:
            return self._json({"error": "Not found"}, 404)
        host = find_host(match.group(1))
        if not host:
            return self._json({"error": "No such host"}, 404)
        if match.group(2) == "probe":
            if host["mode"] == "ssh":
                entry = probe_host(host)
                with CACHE_LOCK:
                    CACHE[host["id"]] = entry
            else:
                entry = {"online": False, "checked": time.time(), "metrics": None,
                         "error": "Agent hosts report on their own schedule"}
            return self._json({"host": {**host_view(host, True), "status": entry}})
        if match.group(2) == "exec":
            return self._json(run_command(host, (payload or {}).get("command")))
        action = str((payload or {}).get("action") or "")
        if action not in ACTION_COMMANDS:
            return self._json({"error": "Unknown action"}, 400)
        result = run_action(host, action)
        with CACHE_LOCK:
            CACHE.pop(host["id"], None)
        return self._json(result, 200 if result["ok"] else 409)

    # ---- PUT / DELETE ----
    def do_PUT(self):
        match = HOST_RE.match(urlparse(self.path).path)
        if not match:
            return self._json({"error": "Not found"}, 404)
        if not self._authed():
            return self._json({"error": "Sign in first"}, 401)
        if not self._same_origin():
            return self._json({"error": "Cross-origin request refused"}, 403)
        try:
            payload = self._body()
        except ValueError as exc:
            return self._json({"error": str(exc)}, 400)
        return self._update_host(match.group(1), payload)

    def do_DELETE(self):
        match = HOST_RE.match(urlparse(self.path).path)
        if not match:
            return self._json({"error": "Not found"}, 404)
        if not self._authed():
            return self._json({"error": "Sign in first"}, 401)
        if not self._same_origin():
            return self._json({"error": "Cross-origin request refused"}, 403)
        host_id = match.group(1)
        with CFG_LOCK:
            before = len(CFG["hosts"])
            CFG["hosts"] = [h for h in CFG["hosts"] if h["id"] != host_id]
            if len(CFG["hosts"]) == before:
                return self._json({"error": "No such host"}, 404)
            save_config()
        with CACHE_LOCK:
            CACHE.pop(host_id, None)
        with AGENT_LOCK:
            AGENT_QUEUES.pop(host_id, None)
        return self._json({"ok": True})

    # ---- host mutations ----
    def _add_host(self, payload):
        try:
            host = clean_payload(payload)
        except ValueError as exc:
            return self._json({"error": str(exc)}, 400)
        with CFG_LOCK:
            taken = {h["id"] for h in CFG["hosts"]}
            while host["id"] in taken:
                host["id"] = uuid.uuid4().hex[:8]
            CFG["hosts"].append(host)
            save_config()
        return self._json({"host": host_view(host, True)}, 201)

    def _update_host(self, host_id, payload):
        existing = find_host(host_id)
        if not existing:
            return self._json({"error": "No such host"}, 404)
        try:
            updated = clean_payload(payload, existing)
        except ValueError as exc:
            return self._json({"error": str(exc)}, 400)
        with CFG_LOCK:
            for index, host in enumerate(CFG["hosts"]):
                if host["id"] == host_id:
                    CFG["hosts"][index] = updated
                    save_config()
                    with CACHE_LOCK:
                        CACHE.pop(host_id, None)
                    return self._json({"host": host_view(updated, True)})
        return self._json({"error": "No such host"}, 404)


# --------------------------------------------------------------------------
# Login page
# --------------------------------------------------------------------------
LOGIN_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sign in - PiFleet</title>
<style>
  :root{--paper:#f3f2ec;--surface:#fff;--ink:#16150f;--muted:#6c695e;--rule:#dcd8cb;
        --rule2:#c6c2b2;--line:#989483;--accent:#b03a15;--bad:#a9271d;
        --mono:ui-monospace,SFMono-Regular,"SF Mono",Menlo,Consolas,monospace;
        --serif:Georgia,"Iowan Old Style","Palatino Linotype",serif}
  *{box-sizing:border-box}
  html,body{margin:0;height:100%}
  body{background:var(--paper);color:var(--ink);display:grid;place-items:center;padding:24px;
       font:14.5px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
       -webkit-font-smoothing:antialiased}
  .card{width:100%;max-width:368px;background:var(--surface);border:1px solid var(--rule2);
        border-radius:6px;padding:28px 26px 22px}
  .brand{display:flex;align-items:center;gap:9px;font:600 22px/1 var(--serif);letter-spacing:-.01em}
  .brand svg{color:var(--ink)}
  .kicker{margin:10px 0 22px;font:9.5px/1 var(--mono);letter-spacing:.2em;text-transform:uppercase;
          color:var(--muted)}
  label{display:block;margin-bottom:6px;font:9.5px/1 var(--mono);letter-spacing:.16em;
        text-transform:uppercase;color:var(--muted)}
  input{width:100%;background:var(--surface);border:1px solid var(--line);border-radius:3px;
        padding:11px 12px;font:14px/1.4 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
        color:var(--ink);outline:none}
  input:focus{border-color:var(--ink);box-shadow:0 0 0 2px rgba(22,21,15,.08)}
  button{width:100%;margin-top:14px;padding:11px 12px;border-radius:3px;cursor:pointer;
         background:var(--ink);border:1px solid var(--ink);color:var(--paper);
         font:11px/1 var(--mono);letter-spacing:.14em;text-transform:uppercase}
  button:hover{background:#000}
  button:disabled{opacity:.6;cursor:wait}
  .err{margin-top:10px;min-height:17px;font:11.5px/1.4 var(--mono);color:var(--bad)}
  .demo{margin-top:12px;padding:8px 10px;border-left:2px solid var(--accent);background:#fdf5f1;
        font:11px/1.5 var(--mono);color:#5b4238}
  .demo b{font-weight:700;color:var(--accent)}
  footer{margin-top:22px;padding-top:12px;border-top:1px solid var(--rule);
         font:9.5px/1.5 var(--mono);letter-spacing:.12em;text-transform:uppercase;color:var(--muted)}
</style>
</head>
<body>
<form class="card" id="form">
  <div class="brand">
    <svg width="18" height="18" viewBox="0 0 16 16" aria-hidden="true">
      <rect x="0.5" y="1.5" width="15" height="3.4" fill="currentColor"></rect>
      <rect x="0.5" y="6.3" width="15" height="3.4" fill="currentColor"></rect>
      <rect x="0.5" y="11.1" width="15" height="3.4" fill="currentColor" opacity="0.4"></rect>
    </svg>
    PiFleet
  </div>
  <div class="kicker">Sign in to the fleet console</div>
  <label for="pw">Password</label>
  <input id="pw" type="password" autocomplete="current-password" autofocus required>
  <button id="go" type="submit">Sign in</button>
  <div class="err" id="err"></div>
  <div class="demo" id="demo" style="display:{{DEMO}}">Demo mode. The password is <b>pifleet</b>.</div>
  <footer>SSH and agents / no cloud</footer>
</form>
<script>
const form = document.getElementById("form"), err = document.getElementById("err");
form.addEventListener("submit", async (event) => {
  event.preventDefault();
  err.textContent = "";
  document.getElementById("go").disabled = true;
  try {
    const res = await fetch("/api/login", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ password: document.getElementById("pw").value }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || "Sign in failed");
    location.replace("/");
  } catch (error) {
    err.textContent = error.message;
    document.getElementById("pw").select();
    document.getElementById("go").disabled = false;
  }
});
</script>
</body>
</html>
"""


# --------------------------------------------------------------------------
# Dashboard - one page, inline CSS/JS, no external assets
# --------------------------------------------------------------------------
INDEX_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>PiFleet</title>
<style>
  :root{--paper:#f3f2ec;--surface:#fff;--ink:#16150f;--muted:#6c695e;--rule:#dcd8cb;
        --rule2:#c6c2b2;--line:#989483;--accent:#b03a15;--ok:#1c7a4d;--warn:#8f5d08;
        --bad:#a9271d;
        --mono:ui-monospace,SFMono-Regular,"SF Mono",Menlo,Consolas,monospace;
        --serif:Georgia,"Iowan Old Style","Palatino Linotype",serif}
  *{box-sizing:border-box}
  html,body{margin:0}
  body{background:var(--paper);color:var(--ink);
       font:14.5px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
       -webkit-font-smoothing:antialiased;padding-bottom:40px}
  .wrap{max-width:1180px;margin:0 auto;padding:0 clamp(14px,3vw,32px)}
  header{position:sticky;top:0;z-index:10;background:var(--paper);
         border-bottom:1px solid var(--rule2)}
  .bar{display:flex;align-items:center;gap:14px;padding:13px 0}
  .brand{display:flex;align-items:center;gap:9px;font:600 19px/1 var(--serif);letter-spacing:-.01em}
  .brand svg{display:block;color:var(--ink)}
  .kicker{font:10.5px/1 var(--mono);letter-spacing:.18em;text-transform:uppercase;
          color:var(--muted);padding-left:14px;border-left:1px solid var(--rule2)}
  .bar .right{margin-left:auto;display:flex;align-items:center;gap:8px}
  .chip{font:10.5px/1 var(--mono);letter-spacing:.12em;text-transform:uppercase;
        border:1px solid var(--rule2);border-radius:2px;padding:5px 7px;color:var(--muted);
        background:var(--surface)}
  .chip.agent{color:var(--accent);border-color:#e2c2b3;background:#fdf5f1}
  .chip.demo{color:var(--accent);border-color:#e2c2b3}
  .stats{display:grid;grid-template-columns:repeat(4,1fr);border:1px solid var(--rule2);
         background:var(--surface);margin:24px 0 16px;border-radius:2px}
  .stat{padding:13px 16px 14px;border-right:1px solid var(--rule)}
  .stat:last-child{border-right:0}
  .stat span{display:block;font:10.5px/1 var(--mono);letter-spacing:.14em;
             text-transform:uppercase;color:var(--muted)}
  .stat b{display:block;margin-top:7px;font:400 24px/1 var(--mono);letter-spacing:-.02em}
  .stat.ok b{color:var(--ok)}.stat.warn b{color:var(--warn)}.stat.bad b{color:var(--bad)}
  .stat b small{font:13px/1 var(--mono);color:var(--muted);letter-spacing:0}
  .toolbar{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:16px}
  input{background:var(--surface);border:1px solid var(--line);border-radius:3px;
        padding:9px 11px;font:13px/1.4 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
        color:var(--ink);outline:none;width:100%}
  input::placeholder{color:#757162;opacity:1}
  input:focus{border-color:var(--ink);box-shadow:0 0 0 2px rgba(22,21,15,.08)}
  #filter{max-width:260px}
  .btn{font:11.5px/1 var(--mono);letter-spacing:.09em;text-transform:uppercase;
       background:var(--surface);border:1px solid var(--line);color:var(--ink);
       border-radius:3px;padding:10px 12px;cursor:pointer;white-space:nowrap}
  .btn:hover{border-color:var(--ink)}
  .btn:active{transform:translateY(1px)}
  .btn.solid{background:var(--ink);border-color:var(--ink);color:var(--paper)}
  .btn.solid:hover{background:#000}
  .btn.ghost{background:transparent;border-color:transparent;color:var(--muted)}
  .btn.ghost:hover{color:var(--ink);border-color:var(--rule2)}
  .btn.danger{color:var(--bad)}
  .btn:disabled{opacity:.45;cursor:not-allowed}
  .grid{display:grid;gap:14px;align-items:start;
        grid-template-columns:repeat(auto-fill,minmax(min(100%,318px),1fr))}
  .card{background:var(--surface);border:1px solid var(--rule2);border-radius:6px;
        display:flex;flex-direction:column;min-width:0}
  .card-head{display:flex;align-items:center;gap:9px;padding:12px 14px 0}
  .card h2{margin:0;font-size:15px;font-weight:620;letter-spacing:-.01em;
           overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .dot{width:7px;height:7px;flex:none;border-radius:1px}
  .dot.on{background:var(--ok)}
  .dot.off{background:transparent;border:1px solid var(--bad)}
  .sub{margin:4px 14px 0;font:11.5px/1.45 var(--mono);color:var(--muted);
       overflow-wrap:break-word}
  .grp{display:flex;gap:10px;flex-wrap:wrap;margin:8px 14px 0}
  .tag{font:11px/1 var(--mono);letter-spacing:.06em;text-transform:uppercase;color:var(--muted)}
  .tag::before{content:"#";opacity:.55;margin-right:1px}
  .meters{display:grid;gap:9px;padding:13px 14px 2px}
  .meter{display:grid;grid-template-columns:40px 1fr 38px;gap:9px;align-items:center}
  .meter span{font:10.5px/1 var(--mono);letter-spacing:.12em;text-transform:uppercase;
              color:var(--muted)}
  .meter b{font:11px/1 var(--mono);text-align:right;font-variant-numeric:tabular-nums}
  .track{height:3px;background:#e9e6d9;border-radius:1px;overflow:hidden}
  .track i{display:block;height:100%;background:var(--ink);transition:width .45s ease}
  .track i.warn{background:var(--warn)}.track i.bad{background:var(--bad)}
  .facts{display:grid;grid-template-columns:1fr 1fr;gap:0 20px;margin:0;padding:11px 14px 12px}
  .facts div{display:flex;justify-content:space-between;gap:8px;border-bottom:1px dotted var(--rule);
             padding:4px 0;min-width:0}
  .facts dt{font:11px/1.5 var(--mono);letter-spacing:.06em;text-transform:uppercase;
            color:var(--muted);white-space:nowrap}
  .facts dd{margin:0;font:12px/1.5 var(--mono);text-align:right;
            overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .err{margin:11px 14px;padding:8px 10px;border-left:2px solid var(--bad);background:#fbf1ef;
       font:11.5px/1.5 var(--mono);color:#7c1f16}
  .actions{display:flex;align-items:center;gap:14px;margin-top:auto;padding:10px 14px;
           border-top:1px solid var(--rule);background:#fcfbf6;border-radius:0 0 5px 5px;
           flex-wrap:wrap}
  .actions .spacer{flex:1}
  .lk{background:none;border:0;padding:0;font:11px/1 var(--mono);letter-spacing:.1em;
      text-transform:uppercase;color:var(--ink);cursor:pointer}
  .lk:hover{color:var(--accent);text-decoration:underline;text-underline-offset:3px}
  .lk:disabled{color:#8a8677;cursor:not-allowed;text-decoration:none}
  .lk.run{color:var(--accent);font-weight:700}
  .lk.run:hover{color:#8c2c0f}
  .lk.danger:hover{color:var(--bad)}
  .empty{padding:56px 24px;border:1px solid var(--rule2);background:var(--surface);
         text-align:center;border-radius:6px}
  .empty h3{margin:0 0 6px;font:600 18px/1.3 var(--serif)}
  .empty p{margin:0 0 18px;color:var(--muted);font-size:13px}
  footer.page{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-top:26px;
              font:10px/1 var(--mono);letter-spacing:.12em;text-transform:uppercase;
              color:var(--muted)}
  .modal{position:fixed;inset:0;background:rgba(22,21,15,.42);display:grid;place-items:center;
         padding:18px;z-index:20}
  .modal[hidden]{display:none}
  .sheet{background:var(--surface);border:1px solid var(--rule2);border-radius:8px;width:100%;
         max-width:430px;max-height:92vh;overflow:auto;padding:22px;
         box-shadow:0 18px 44px rgba(22,21,15,.18)}
  .sheet.wide{max-width:720px}
  .sheet h3{margin:0 0 4px;font:600 18px/1.25 var(--serif);letter-spacing:-.01em}
  .hint{margin:0 0 15px;font:12px/1.6 var(--mono);color:var(--muted)}
  .field{margin-bottom:11px}
  .field label{display:block;margin-bottom:6px;font:10.5px/1 var(--mono);letter-spacing:.12em;
               text-transform:uppercase;color:var(--muted)}
  .row2{display:grid;grid-template-columns:1fr 92px;gap:10px}
  .check{display:flex;align-items:center;gap:8px;font:11.5px/1.4 var(--mono);color:var(--muted);
         margin:2px 0 12px}
  .check input{accent-color:var(--ink);width:14px;height:14px}
  .sheet-actions{display:flex;gap:8px;align-items:center;justify-content:flex-end;margin-top:16px}
  .meta{font:11px/1.4 var(--mono);letter-spacing:.06em;text-transform:uppercase;
        color:var(--muted);margin-right:auto}
  .presets{display:flex;flex-wrap:wrap;gap:6px;margin:0 0 10px}
  .runner{display:flex;gap:8px;align-items:center;margin-bottom:10px}
  .runner input{min-width:0}
  .runner .prompt{font:12px/1 var(--mono);color:var(--accent);font-weight:700}
  .out{margin:0;background:#fbfaf5;border:1px solid var(--rule);border-radius:3px;padding:12px;
       min-height:96px;max-height:44vh;overflow:auto;white-space:pre-wrap;word-break:break-word;
       font:12px/1.55 var(--mono);color:#2a271e}
  .cmd{display:flex;gap:8px;align-items:center;background:#fbfaf5;border:1px solid var(--rule);
       border-radius:3px;padding:10px 12px;margin:2px 0 12px;overflow:auto}
  .cmd code{font:11.5px/1.6 var(--mono);color:#2a271e;white-space:pre;overflow:auto}
  .toasts{position:fixed;left:16px;bottom:16px;display:flex;flex-direction:column;gap:8px;z-index:30}
  .toast{background:var(--ink);color:#f6f4ec;font:11.5px/1.5 var(--mono);letter-spacing:.03em;
         padding:9px 12px;border-radius:3px;border-left:3px solid var(--ok);max-width:340px;
         box-shadow:0 10px 26px rgba(22,21,15,.28)}
  .toast.bad{border-left-color:#ff8574}
  @media(max-width:760px){.stats{grid-template-columns:repeat(2,1fr)}
    .stat:nth-child(2){border-right:0}
    .stat:nth-child(1),.stat:nth-child(2){border-bottom:1px solid var(--rule)}}
  @media(max-width:520px){.facts{grid-template-columns:1fr}.kicker{display:none}}
  @media(max-width:460px){.bar{gap:10px}.actions{gap:10px;padding:9px 12px}
    .actions .spacer{display:none}.lk{font-size:10.5px;letter-spacing:.08em}
    .stat{padding:12px 14px 13px}.stat b{font-size:22px}
    .modal{padding:12px}.sheet{padding:18px}
    .presets .btn{padding:8px 10px;font-size:10.5px;letter-spacing:.06em}
    .presets{gap:5px}.sheet-actions{gap:6px}}
</style>
</head>
<body>
<header>
  <div class="wrap"><div class="bar">
    <div class="brand">
      <svg width="17" height="17" viewBox="0 0 16 16" aria-hidden="true">
        <rect x="0.5" y="1.5" width="15" height="3.4" fill="currentColor"></rect>
        <rect x="0.5" y="6.3" width="15" height="3.4" fill="currentColor"></rect>
        <rect x="0.5" y="11.1" width="15" height="3.4" fill="currentColor" opacity="0.4"></rect>
      </svg>
      PiFleet
    </div>
    <div class="kicker">Fleet console</div>
    <div class="right">
      <span class="chip demo" id="demoChip" style="display:{{DEMO}}">demo</span>
      <button class="lk" id="logoutBtn">Sign out</button>
    </div>
  </div></div>
</header>

<div class="wrap">
  <section class="stats" id="stats"></section>

  <div class="toolbar">
    <input id="filter" type="text" placeholder="Filter by name, address or tag" aria-label="Filter hosts">
    <button class="btn" id="refreshBtn">Refresh</button>
    <button class="btn solid" id="addBtn">Add host</button>
    <button class="btn" id="addAgentBtn">Add agent</button>
  </div>

  <main id="grid" class="grid"></main>
  <div id="empty" class="empty" hidden>
    <h3>No machines yet</h3>
    <p>Add a host over SSH, or install the agent on a machine that cannot be reached directly.</p>
    <button class="btn solid" id="emptyAdd">Add your first host</button>
  </div>

  <footer class="page">
    <span id="stamp">Connecting...</span><span>/</span>
    <span>SSH or agent</span><span>/</span><span id="version"></span>
  </footer>
</div>

<div class="modal" id="modal" hidden>
  <form class="sheet" id="form">
    <h3 id="modalTitle">Add host</h3>
    <p class="hint">PiFleet logs in with your SSH key. Password login is not supported.</p>
    <div class="field"><label for="f-name">Name</label>
      <input id="f-name" type="text" placeholder="pi-hole" required maxlength="60"></div>
    <div class="field row2">
      <div><label for="f-address">Address</label>
        <input id="f-address" type="text" placeholder="192.168.1.20" autocomplete="off"></div>
      <div><label for="f-port">SSH port</label>
        <input id="f-port" type="number" min="1" max="65535" value="22"></div>
    </div>
    <div class="field"><label for="f-user">User</label>
      <input id="f-user" type="text" placeholder="pi" autocomplete="off"></div>
    <div class="field"><label for="f-tags">Tags, comma separated</label>
      <input id="f-tags" type="text" placeholder="media, docker"></div>
    <div class="field"><label for="f-key">Private key file, optional</label>
      <input id="f-key" type="text" placeholder="~/.ssh/id_ed25519"></div>
    <label class="check"><input id="f-local" type="checkbox"> This is the machine running PiFleet</label>
    <div class="sheet-actions">
      <button type="button" class="btn ghost" id="cancelBtn">Cancel</button>
      <button type="submit" class="btn solid">Save host</button>
    </div>
  </form>
</div>

<div class="modal" id="agentModal" hidden>
  <div class="sheet">
    <h3 id="agentTitle">Add agent</h3>
    <p class="hint">A small Python script on the host reports in over HTTP: no SSH keys, works through NAT.</p>
    <div id="agentForm">
      <div class="field"><label for="a-name">Name</label>
        <input id="a-name" type="text" placeholder="pi-garage" required maxlength="60"></div>
      <div class="field"><label for="a-tags">Tags, comma separated</label>
        <input id="a-tags" type="text" placeholder="sensor, garage"></div>
      <div class="sheet-actions">
        <button type="button" class="btn ghost" id="agentCancel">Cancel</button>
        <button type="button" class="btn solid" id="agentCreate">Create agent</button>
      </div>
    </div>
    <div id="agentDone" hidden>
      <p class="hint" style="margin-bottom:8px">Run this on the host, with <code>pifleet-agent.py</code> copied there:</p>
      <div class="cmd"><code id="agentCmd"></code>
        <button type="button" class="btn" id="copyCmd">Copy</button></div>
      <p class="hint">It reports every few seconds and runs commands you send from here.</p>
      <div class="sheet-actions">
        <button type="button" class="btn" id="agentClose">Done</button>
      </div>
    </div>
  </div>
</div>

<div class="modal" id="term" hidden>
  <form class="sheet wide" id="termForm">
    <h3 id="termTitle">Run a command</h3>
    <p class="hint">Runs <code>sh</code> on the host as your user. Output is capped at 20 KB.</p>
    <div class="presets" id="presets"></div>
    <div class="runner">
      <span class="prompt">$</span>
      <input id="cmd" autocomplete="off" spellcheck="false" placeholder="uptime">
      <button class="btn solid" type="submit" id="runBtn">Run</button>
    </div>
    <pre id="out" class="out">Pick a preset or type a command.</pre>
    <div class="sheet-actions">
      <span class="meta" id="termMeta"></span>
      <button type="button" class="btn ghost" id="termClose">Close</button>
    </div>
  </form>
</div>
<div class="toasts" id="toasts"></div>

<script>
const state = { hosts: [], filter: "", refresh: 5, updated: 0, editing: null, target: null,
                history: {}, presets: [] };
const $ = (id) => document.getElementById(id);
const esc = (v) => String(v == null ? "" : v).replace(/[&<>"']/g,
  (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

function fmtBytes(bytes) {
  if (bytes == null) return "-";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let n = bytes, i = 0;
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
  return (n >= 10 || i === 0 ? Math.round(n) : n.toFixed(1)) + " " + units[i];
}
function fmtUptime(s) {
  if (s == null) return "-";
  const d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60);
  return d > 0 ? d + "d " + h + "h" : h > 0 ? h + "h " + m + "m" : m + "m";
}
function pct(used, total) {
  return total ? Math.max(0, Math.min(100, Math.round(used / total * 100))) : null;
}
function barClass(p) { return p >= 90 ? "bad" : p >= 70 ? "warn" : ""; }
function ago(s) { return s < 1 ? "just now" : s < 60 ? Math.round(s) + "s ago" : Math.round(s / 60) + "m ago"; }

async function api(path, options) {
  let res;
  try { res = await fetch(path, options); } catch (e) { throw new Error("PiFleet is not responding"); }
  if (res.status === 401) { location.replace("/login"); throw new Error("Signed out"); }
  const data = await res.json().catch(() => null);
  if (!res.ok) throw new Error((data && data.error) || res.statusText);
  return data;
}
function toast(message, kind) {
  const node = document.createElement("div");
  node.className = "toast" + (kind === "bad" ? " bad" : "");
  node.textContent = message;
  $("toasts").appendChild(node);
  setTimeout(() => node.remove(), 4200);
}
function bar(label, value) {
  return '<div class="meter"><span>' + label + '</span><div class="track"><i class="' +
    (value == null ? "" : barClass(value)) + '" style="width:' + (value || 0) + '%"></i></div><b>' +
    (value == null ? "-" : value + "%") + "</b></div>";
}
function stat(label, value, kind) {
  return '<div class="stat ' + (kind || "") + '"><span>' + label + "</span><b>" + value + "</b></div>";
}

function card(host) {
  const st = host.status || {}, m = st.metrics || {}, online = !!st.online;
  const isAgent = host.mode === "agent";
  const login = isAgent
    ? "agent · " + (st.checked ? ago(Date.now() / 1000 - st.checked) : "no report yet")
    : (host.user ? host.user + "@" : "") + host.address + (host.port !== 22 ? ":" + host.port : "");
  const canAct = online && m.sudo !== false;
  const why = m.sudo === false ? "Passwordless sudo is not configured on this host" : "";
  const tags = (host.tags || []).map((t) => '<span class="tag">' + esc(t) + "</span>").join("");
  const facts = online ? [
    ["Temp", m.temp == null ? "-" : m.temp + " &deg;C"],
    ["Load", m.load && m.load.length ? m.load[0].toFixed(2) : "-"],
    ["Uptime", fmtUptime(m.uptime)],
    ["Kernel", esc((m.kernel || "-").replace(/^Linux\s+/, ""))],
    ["Memory", fmtBytes(m.mem_used) + " / " + fmtBytes(m.mem_total)],
    ["Disk", fmtBytes(m.disk_used) + " / " + fmtBytes(m.disk_total)],
  ].map(([k, v]) => "<div><dt>" + k + "</dt><dd>" + v + "</dd></div>").join("") : "";

  return '<article class="card ' + (online ? "" : "offline") + '">' +
    '<div class="card-head"><span class="dot ' + (online ? "on" : "off") + '"></span>' +
    "<h2>" + esc(host.name) + "</h2>" +
    '<span class="chip ' + (isAgent ? "agent" : "") + '">' + (isAgent ? "agent" : "ssh") + "</span></div>" +
    '<p class="sub">' + login + (m.os ? " · " + esc(m.os) : "") + "</p>" +
    (tags ? '<div class="grp">' + tags + "</div>" : "") +
    (online
      ? '<div class="meters">' + bar("CPU", m.cpu == null ? null : Math.round(m.cpu)) +
        bar("RAM", pct(m.mem_used, m.mem_total)) + bar("Disk", pct(m.disk_used, m.disk_total)) +
        '</div><dl class="facts">' + facts + "</dl>"
      : '<div class="err">' + esc(st.error || "Unreachable") + "</div>") +
    '<div class="actions">' +
    '<button class="lk run" data-act="exec" data-id="' + esc(host.id) + '"' +
      (online ? "" : " disabled") + ">run</button>" +
    '<button class="lk" data-act="reboot" data-id="' + esc(host.id) + '"' +
      (canAct ? "" : " disabled") + ' title="' + esc(why || (online ? "" : "Host is offline")) + '">reboot</button>' +
    '<button class="lk" data-act="shutdown" data-id="' + esc(host.id) + '"' +
      (canAct ? "" : " disabled") + ' title="' + esc(why || (online ? "" : "Host is offline")) + '">shut down</button>' +
    '<span class="spacer"></span>' +
    (isAgent ? '<button class="lk" data-act="token" data-id="' + esc(host.id) + '">setup</button>' : "") +
    '<button class="lk" data-act="edit" data-id="' + esc(host.id) + '">edit</button>' +
    '<button class="lk danger" data-act="delete" data-id="' + esc(host.id) + '">remove</button>' +
    "</div></article>";
}

function render() {
  const q = state.filter.trim().toLowerCase();
  const visible = state.hosts.filter((h) => !q ||
    [h.name, h.address, h.user, h.mode, (h.tags || []).join(" ")].join(" ").toLowerCase().includes(q));
  $("grid").innerHTML = visible.map(card).join("");
  $("empty").hidden = state.hosts.length !== 0;
  $("grid").hidden = state.hosts.length === 0;

  const online = state.hosts.filter((h) => h.status && h.status.online);
  const offline = state.hosts.length - online.length;
  const cpus = online.map((h) => h.status.metrics && h.status.metrics.cpu).filter((v) => v != null);
  const temps = online.map((h) => h.status.metrics && h.status.metrics.temp).filter((v) => v != null);
  const avg = cpus.length ? Math.round(cpus.reduce((a, b) => a + b, 0) / cpus.length) : null;
  const hot = temps.length ? Math.max.apply(null, temps) : null;
  $("stats").innerHTML = stat("Online", online.length + "<small> / " + state.hosts.length + "</small>", "ok") +
    stat("Offline", offline, offline ? "bad" : "") +
    stat("Avg CPU", avg == null ? "-" : avg + "%", avg >= 80 ? "warn" : "") +
    stat("Hottest", hot == null ? "-" : hot.toFixed(0) + "&deg;C", hot >= 80 ? "warn" : "");
}

function stamp() {
  if (state.updated) $("stamp").textContent = "Updated " + ago(Date.now() / 1000 - state.updated);
}
async function load(force) {
  try {
    const data = await api("/api/status" + (force ? "?force=1" : ""));
    Object.assign(state, { hosts: data.hosts || [], updated: data.updated });
    render(); stamp();
  } catch (e) { $("stamp").textContent = e.message; }
}

/* ---- host form ---- */
function openModal(host) {
  state.editing = host ? host.id : null;
  $("modalTitle").textContent = host ? "Edit " + host.name : "Add host";
  $("f-name").value = host ? host.name : "";
  $("f-address").value = host ? (host.mode === "agent" ? "" : host.address) : "";
  $("f-port").value = host ? host.port : 22;
  $("f-user").value = host ? host.user : "";
  $("f-tags").value = host ? (host.tags || []).join(", ") : "";
  $("f-key").value = "";
  $("f-local").checked = host ? !!host.local : false;
  $("f-key").placeholder = host && host.has_key ? "unchanged (private key set)" : "~/.ssh/id_ed25519";
  $("f-address").closest(".field").hidden = !!host && host.mode === "agent";
  $("modal").hidden = false;
  $("f-name").focus();
}
function closeModal() { $("modal").hidden = true; state.editing = null; }

$("form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const editingId = state.editing;
  const existing = state.hosts.find((h) => h.id === editingId);
  const payload = {
    name: $("f-name").value.trim(), address: $("f-address").value.trim(),
    user: $("f-user").value.trim(), port: Number($("f-port").value) || 22,
    tags: $("f-tags").value.split(",").map((t) => t.trim()).filter(Boolean),
    local: $("f-local").checked,
    mode: existing ? existing.mode : "ssh",
  };
  const key = $("f-key").value.trim();
  if (key) payload.key = key;
  try {
    await api(editingId ? "/api/hosts/" + editingId : "/api/hosts", {
      method: editingId ? "PUT" : "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    closeModal();
    toast(editingId ? "Host updated" : "Added " + payload.name);
    load(true);
  } catch (e) { toast(e.message, "bad"); }
});

/* ---- agent install ---- */
function agentCommand(host) {
  return "python3 pifleet-agent.py --server " + location.origin + " --token " + host.token;
}
function showAgentCommand(host) {
  $("agentTitle").textContent = "Agent: " + host.name;
  $("agentForm").hidden = true;
  $("agentDone").hidden = false;
  $("agentCmd").textContent = agentCommand(host);
  $("agentModal").hidden = false;
}
function openAgentForm() {
  $("agentTitle").textContent = "Add agent";
  $("agentForm").hidden = false;
  $("agentDone").hidden = true;
  $("a-name").value = "";
  $("a-tags").value = "";
  $("agentModal").hidden = false;
  $("a-name").focus();
}
async function createAgent() {
  const name = $("a-name").value.trim();
  if (!name) return toast("Give the agent a name", "bad");
  try {
    const data = await api("/api/hosts", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name, mode: "agent",
        tags: $("a-tags").value.split(",").map((t) => t.trim()).filter(Boolean) }),
    });
    showAgentCommand(data.host);
    toast("Agent created - install it on the host");
    load(true);
  } catch (e) { toast(e.message, "bad"); }
}

/* ---- command runner ---- */
function openTerm(host) {
  state.target = host;
  $("termTitle").textContent = "Run on " + host.name;
  $("termMeta").textContent = "";
  $("out").textContent = "Pick a preset or type a command.";
  $("cmd").value = "";
  $("presets").innerHTML = state.presets.map(([label, command], i) =>
    '<button type="button" class="btn" data-preset="' + i + '">' + esc(label) + "</button>").join("");
  $("term").hidden = false;
  $("cmd").focus();
}
function closeTerm() { $("term").hidden = true; state.target = null; }

async function runCommand(command) {
  if (!state.target || !command.trim()) return;
  const host = state.target;
  (state.history[host.id] = state.history[host.id] || []).push(command);
  $("out").textContent = "$ " + command + "\n\nrunning...";
  $("termMeta").textContent = "";
  $("runBtn").disabled = true;
  try {
    const r = await api("/api/hosts/" + host.id + "/exec", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ command }),
    });
    $("out").textContent = "$ " + command + "\n\n" + (r.stdout || "") +
      (r.stderr ? (r.stdout ? "\n" : "") + "[stderr]\n" + r.stderr : "") || "(no output)";
    $("termMeta").textContent = "exit " + r.code + " · " + r.duration_ms + " ms" +
      (host.mode === "agent" ? " · via agent" : "");
  } catch (e) {
    $("out").textContent = "$ " + command + "\n\n" + e.message;
  } finally { $("runBtn").disabled = false; }
}

/* ---- wiring ---- */
$("addBtn").addEventListener("click", () => openModal(null));
$("emptyAdd").addEventListener("click", () => openModal(null));
$("cancelBtn").addEventListener("click", closeModal);
$("modal").addEventListener("click", (e) => { if (e.target === $("modal")) closeModal(); });
$("f-local").addEventListener("change", (e) => {
  if (e.target.checked && !$("f-address").value) $("f-address").value = "127.0.0.1";
});
$("addAgentBtn").addEventListener("click", openAgentForm);
$("agentCancel").addEventListener("click", () => { $("agentModal").hidden = true; });
$("agentClose").addEventListener("click", () => { $("agentModal").hidden = true; });
$("agentModal").addEventListener("click", (e) => { if (e.target === $("agentModal")) $("agentModal").hidden = true; });
$("agentCreate").addEventListener("click", createAgent);
$("copyCmd").addEventListener("click", async () => {
  try { await navigator.clipboard.writeText($("agentCmd").textContent); toast("Command copied"); }
  catch (e) { toast("Copy failed - select the command instead", "bad"); }
});
$("filter").addEventListener("input", (e) => { state.filter = e.target.value; render(); });
$("refreshBtn").addEventListener("click", () => load(true));
$("logoutBtn").addEventListener("click", async () => {
  try { await api("/api/logout", { method: "POST" }); } catch (e) { /* ignore */ }
  location.replace("/login");
});
$("termForm").addEventListener("submit", (e) => { e.preventDefault(); runCommand($("cmd").value); });
$("presets").addEventListener("click", (e) => {
  const btn = e.target.closest("[data-preset]");
  if (!btn) return;
  const [, command] = state.presets[Number(btn.dataset.preset)];
  $("cmd").value = command;
  runCommand(command);
});
$("termClose").addEventListener("click", closeTerm);
$("term").addEventListener("click", (e) => { if (e.target === $("term")) closeTerm(); });
$("cmd").addEventListener("keydown", (e) => {
  if (e.key !== "ArrowUp" || !state.target) return;
  const history = state.history[state.target.id] || [];
  if (!history.length) return;
  e.preventDefault();
  const index = history.indexOf($("cmd").value);
  $("cmd").value = history[Math.max(0, (index < 0 ? history.length : index) - 1)];
});
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  closeModal(); closeTerm(); $("agentModal").hidden = true;
});

$("grid").addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-act]");
  if (!btn) return;
  const host = state.hosts.find((h) => h.id === btn.dataset.id);
  if (!host) return;
  const act = btn.dataset.act;
  if (act === "edit") return openModal(host);
  if (act === "exec") return openTerm(host);
  if (act === "token") {
    if (!host.token) {
      try {
        const data = await api("/api/hosts");
        const fresh = (data.hosts || []).find((h) => h.id === host.id);
        if (fresh) { Object.assign(host, fresh); }
      } catch (err) { return toast(err.message, "bad"); }
    }
    return showAgentCommand(host);
  }
  if (act === "delete") {
    if (!confirm("Remove " + host.name + " from PiFleet? The machine itself is untouched.")) return;
    try { await api("/api/hosts/" + host.id, { method: "DELETE" }); toast("Removed " + host.name); load(true); }
    catch (err) { toast(err.message, "bad"); }
    return;
  }
  if (!confirm((act === "reboot" ? "Reboot " : "Shut down ") + host.name + "? It will drop off the list for a minute.")) return;
  btn.disabled = true;
  try {
    await api("/api/hosts/" + host.id + "/action", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action: act }),
    });
    toast((act === "reboot" ? "Reboot" : "Shutdown") + " sent to " + host.name);
    setTimeout(() => load(true), 4000);
  } catch (err) { toast(err.message, "bad"); btn.disabled = false; }
});

/* ---- boot ---- */
(async () => {
  try {
    const meta = await api("/api/config");
    state.refresh = Math.max(2, meta.refresh_seconds || 5);
    state.presets = meta.presets || [];
    $("version").textContent = "PiFleet " + (meta.version || "");
  } catch (e) { /* defaults are fine */ }
  await load(false);
  setInterval(() => {
    if (!document.hidden && $("modal").hidden && $("term").hidden && $("agentModal").hidden) load(false);
  }, state.refresh * 1000);
  setInterval(stamp, 1000);
})();
</script>
</body>
</html>
"""


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def read_new_password():
    if sys.stdin.isatty():
        first = getpass.getpass("New PiFleet password: ")
        if first != getpass.getpass("Repeat: "):
            sys.exit("[pifleet] passwords did not match")
        return first
    return sys.stdin.readline().strip()


def main(argv=None):
    global VERBOSE, DEMO, CFG, CONFIG_PATH

    parser = argparse.ArgumentParser(description="PiFleet - a tiny dashboard for your Pis and Linux boxes.")
    parser.add_argument("--config", default=str(CONFIG_PATH), help="path to pifleet.json")
    parser.add_argument("--bind", help="address to listen on (default 0.0.0.0)")
    parser.add_argument("--port", type=int, help="port to listen on (default 8080)")
    parser.add_argument("--demo", action="store_true", help="serve fake hosts to try the UI")
    parser.add_argument("--set-password", action="store_true", help="set the login password and exit")
    parser.add_argument("--verbose", action="store_true", help="log every HTTP request")
    parser.add_argument("--version", action="version", version=f"PiFleet {VERSION}")
    args = parser.parse_args(argv)

    VERBOSE, DEMO = args.verbose, args.demo
    CONFIG_PATH = Path(args.config).expanduser().resolve()

    if args.set_password:
        cfg = load_config(CONFIG_PATH)
        password = read_new_password()
        if len(password) < 4:
            sys.exit("[pifleet] password must be at least 4 characters")
        cfg["auth"]["password"] = hash_password(password)
        _write(CONFIG_PATH, cfg)
        print(f"[pifleet] password updated in {CONFIG_PATH}")
        return

    if DEMO:
        CFG = {**default_config(),
               "auth": {"password": hash_password("pifleet"), "session_hours": 24},
               "hosts": [normalise(dict(h)) for h in DEMO_HOSTS]}
    else:
        CFG = load_config(CONFIG_PATH)
        if not CFG["auth"].get("password"):
            generated = secrets.token_urlsafe(9)
            CFG["auth"]["password"] = hash_password(generated)
            _write(CONFIG_PATH, CFG)
            print(f"[pifleet] first run - login password: {generated}")
            print("[pifleet] change it with: python3 pifleet.py --set-password")

    bind = args.bind or CFG.get("bind") or "0.0.0.0"
    port = args.port or int(CFG.get("port") or 8080)
    try:
        server = ThreadingHTTPServer((bind, port), Handler)
    except OSError as exc:
        sys.exit(f"[pifleet] cannot listen on {bind}:{port} - {exc}")
    server.daemon_threads = True

    print(f"PiFleet {VERSION}" + ("  (demo mode, password: pifleet)" if DEMO else ""))
    print(f"  http://127.0.0.1:{port}")
    if bind in ("0.0.0.0", "::", ""):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.connect(("1.1.1.1", 80))
                print(f"  http://{sock.getsockname()[0]}:{port}   (from other machines)")
        except OSError:
            pass
    print(f"  {len(CFG.get('hosts', []))} host(s), refresh {CFG.get('refresh_seconds')}s. Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[pifleet] bye")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
