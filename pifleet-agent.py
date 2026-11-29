#!/usr/bin/env python3
"""PiFleet agent - report a Linux host to a PiFleet server and run its commands.

Copy this one file to the host and run it (systemd unit below in the README):

    python3 pifleet-agent.py --server http://pi.local:8080 --token <token>

Standard library only. It sends CPU/RAM/disk/temp/uptime every few seconds and
long-polls for commands, so hosts behind NAT never need an inbound port.
"""

import argparse, json, os, platform, shutil, socket, subprocess, sys, time
import urllib.error, urllib.request

VERSION = "2.0.0"


def read(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return ""


def cpu_ticks():
    for line in read("/proc/stat").splitlines():
        if line.startswith("cpu "):
            parts = [int(x) for x in line.split()[1:] if x.isdigit()]
            if parts:
                return sum(parts), parts[3] + (parts[4] if len(parts) > 4 else 0)
    return 0, 0


def collect(name):
    """Same keys the server's SSH probe produces."""
    before = cpu_ticks()
    time.sleep(0.3)
    after = cpu_ticks()
    total, idle = after[0] - before[0], after[1] - before[1]
    cpu = round(100.0 * (total - idle) / total, 1) if total > 0 else None

    mem = {}
    for line in read("/proc/meminfo").splitlines():
        key, _, rest = line.partition(":")
        values = rest.strip().split()
        if values and values[0].isdigit():
            mem[key] = int(values[0]) * 1024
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
    thermal = read("/sys/class/thermal/thermal_zone0/temp").strip()
    if thermal.isdigit():
        temp = round(int(thermal) / 1000, 1)
    elif shutil.which("vcgencmd"):
        try:
            raw = subprocess.run(["vcgencmd", "measure_temp"], capture_output=True,
                                 timeout=5).stdout.decode(errors="replace")
            digits = "".join(c for c in raw if c.isdigit() or c == ".")
            temp = round(float(digits), 1) if digits else None
        except (OSError, subprocess.SubprocessError, ValueError):
            temp = None

    uptime = None
    raw_uptime = read("/proc/uptime").split()
    if raw_uptime:
        try:
            uptime = int(float(raw_uptime[0]))
        except ValueError:
            pass

    try:
        load = [round(v, 2) for v in os.getloadavg()]
    except (OSError, AttributeError):  # no getloadavg outside Unix
        load = []

    pretty = next((line.split("=", 1)[1].strip().strip('"')
                   for line in read("/etc/os-release").splitlines()
                   if line.startswith("PRETTY_NAME=")), "")

    try:
        sudo_ok = subprocess.run(["sudo", "-n", "true"], capture_output=True, timeout=5).returncode == 0
    except (OSError, subprocess.SubprocessError):
        sudo_ok = False

    return {
        "hostname": name or socket.gethostname(),
        "os": pretty,
        "kernel": f"{platform.system()} {platform.release()}".strip(),
        "arch": platform.machine(),
        "uptime": uptime,
        "load": load,
        "cpu": cpu,
        "mem_total": mem_total,
        "mem_used": max(mem_total - available, 0) if mem_total else None,
        "disk_total": disk_total,
        "disk_used": disk_used,
        "temp": temp,
        "sudo": sudo_ok,
    }


def call(server, token, path, payload=None, timeout=30):
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(
        server.rstrip("/") + path, data=data,
        headers={"X-Agent-Token": token, "Content-Type": "application/json",
                 "User-Agent": f"PiFleet-Agent/{VERSION}"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = response.read().decode("utf-8", "replace")
    return json.loads(body) if body.strip() else {}


def run(command):
    started = time.time()
    try:
        proc = subprocess.run(["sh", "-c", command], capture_output=True, timeout=300)
        return {"code": proc.returncode,
                "stdout": proc.stdout.decode("utf-8", "replace"),
                "stderr": proc.stderr.decode("utf-8", "replace"),
                "duration_ms": int((time.time() - started) * 1000)}
    except subprocess.TimeoutExpired:
        return {"code": 124, "stdout": "", "stderr": "killed after 300s",
                "duration_ms": int((time.time() - started) * 1000)}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Report a Linux host to PiFleet.")
    parser.add_argument("--server", required=True, help="http://pi.local:8080")
    parser.add_argument("--token", required=True, help="token shown by PiFleet when you add the agent")
    parser.add_argument("--interval", type=int, default=5, help="seconds between reports (default 5)")
    parser.add_argument("--name", help="name to report instead of the hostname")
    parser.add_argument("--once", action="store_true", help="send one report and exit")
    parser.add_argument("--version", action="version", version=f"PiFleet-Agent {VERSION}")
    args = parser.parse_args(argv)

    if args.once:
        try:
            call(args.server, args.token, "/api/agent/report", collect(args.name))
            print("[agent] report sent")
            return 0
        except (urllib.error.URLError, OSError, ValueError) as exc:
            print(f"[agent] {exc}", file=sys.stderr)
            return 1

    print(f"[agent] reporting to {args.server} every {args.interval}s. Ctrl+C to stop.")
    while True:
        try:
            call(args.server, args.token, "/api/agent/report", collect(args.name), timeout=20)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            print(f"[agent] cannot reach the server: {exc}", file=sys.stderr)
            time.sleep(max(2, args.interval))
            continue
        try:
            data = call(args.server, args.token,
                        f"/api/agent/tasks?wait={max(2, args.interval)}", timeout=args.interval + 25)
            for task in data.get("tasks", []):
                result = run(task.get("command", ""))
                result["id"] = task.get("id")
                try:
                    call(args.server, args.token, "/api/agent/result", result)
                except (urllib.error.URLError, OSError, ValueError) as exc:
                    print(f"[agent] cannot send the result: {exc}", file=sys.stderr)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            print(f"[agent] cannot poll for commands: {exc}", file=sys.stderr)
            time.sleep(2)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n[agent] bye")
