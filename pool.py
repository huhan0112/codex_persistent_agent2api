#!/usr/bin/env python3
"""One-command launcher + supervisor for the local Codex pool stack.

Starts and keeps alive BOTH services with one process:
  - Agent2API gateway : http://127.0.0.1:3065  (agent2api.exe, auto-detected)
  - Codex pool proxy  : http://127.0.0.1:3070  (python proxy.py)

Usage:
  python pool.py            # start both if down, then supervise (2s probe, auto-restart)
  python pool.py --open     # same + open the 3070 dashboard in the browser
  python pool.py --status   # print current status of both ports and exit
  python pool.py --check    # check environment (python / node / Agent2API / DB / key) and exit

Configuration (optional, precedence: environment variable > config.json > default):
  port / outboundProxy / agent2apiExe / agent2apiKey / nodeDir   (see config.example.json)
  env names: PROXY_PORT, GATEWAY_PORT, OUTBOUND_PROXY, AGENT2API_EXE, AGENT2API_KEY, NODE_DIR

Notes:
  - If a port is already served by another process (e.g. Agent2API started manually),
    it is left alone; only when it goes down does this supervisor spawn its own copy.
  - If agent2api.exe cannot be found, the gateway target is monitored but never spawned
    (start Agent2API yourself; the proxy still works against the running gateway/DB).
  - On Windows the spawned children are put into a Job Object with KILL_ON_JOB_CLOSE,
    so closing this console window / stopping this process also stops both services.
  - Single instance: a named mutex prevents running two supervisors at once.
"""
from __future__ import annotations

import ctypes
import datetime as _dt
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser

BASE = (os.path.dirname(os.path.abspath(sys.executable))
        if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__)))
LOG_PATH = os.path.join(BASE, "pool.log")
PYTHON = sys.executable
MUTEX_NAME = "Local\\Agent2PoolSupervisor_v1"


# ---------------------------------------------------------------- config
def _load_config() -> dict:
    path = os.path.join(BASE, "config.json")
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except Exception as e:
            print(f"[warn] config.json invalid, ignored: {e}")
    return {}


CONFIG = _load_config()


def _cfg(env_key: str, cfg_key: str, default=None):
    val = os.environ.get(env_key)
    if val is not None and str(val).strip() != "":
        return str(val).strip()
    val = CONFIG.get(cfg_key)
    if val is not None and str(val).strip() != "":
        return str(val).strip()
    return default


PROXY_PORT = int(_cfg("PROXY_PORT", "proxyPort", 3070))
GATEWAY_PORT = int(_cfg("GATEWAY_PORT", "gatewayPort", 3065))
OUTBOUND_PROXY = _cfg("OUTBOUND_PROXY", "outboundProxy", "http://127.0.0.1:7890")
API_KEY = _cfg("AGENT2API_KEY", "agent2apiKey", "") or ""


def _find_agent2api() -> str | None:
    cands = [
        os.environ.get("AGENT2API_EXE"),
        CONFIG.get("agent2apiExe"),
    ]
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    pfx86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    la = os.environ.get("LOCALAPPDATA", "")
    for root in (pf, pfx86, la):
        if not root:
            continue
        cands.append(os.path.join(root, "Agent2API", "agent2api.exe"))
        if root == la:
            cands.append(os.path.join(root, "Programs", "Agent2API", "agent2api.exe"))
    for c in cands:
        if c and os.path.isfile(c):
            return os.path.abspath(c)
    w = shutil.which("agent2api") or shutil.which("agent2api.exe")
    return w


AGENT2API_EXE = _find_agent2api()


def _find_node_dir() -> str | None:
    node = shutil.which("node")
    if node:
        return os.path.dirname(node)
    base = os.path.dirname(os.path.abspath(sys.executable)) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
    cands = [CONFIG.get("nodeDir"), os.environ.get("NODE_DIR"), base, os.path.join(base, "node")]
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    pfx86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    cands += [os.path.join(pf, "nodejs"), os.path.join(pfx86, "nodejs"), r"C:\Program Files\nodejs"]
    for d in cands:
        if d and os.path.isfile(os.path.join(d, "node.exe")):
            return os.path.abspath(d)
    return None


NODE_DIR = _find_node_dir()

CLEAN_ENV = {
    k: v
    for k, v in os.environ.items()
    if k.upper() not in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")
}
CLEAN_ENV["NO_PROXY"] = "127.0.0.1,localhost,::1"
CLEAN_ENV["PYTHONUNBUFFERED"] = "1"
CLEAN_ENV["PROXY_PORT"] = str(PROXY_PORT)
CLEAN_ENV["OUTBOUND_PROXY"] = OUTBOUND_PROXY
if NODE_DIR and not shutil.which("node"):
    CLEAN_ENV["PATH"] = NODE_DIR + os.pathsep + CLEAN_ENV.get("PATH", "")

_API_HEADERS = {"Authorization": f"Bearer {API_KEY}"} if API_KEY else {}

_AGENT_CMD = [AGENT2API_EXE] if AGENT2API_EXE else []

TARGETS = [
    {
        "name": f"codexpool-{PROXY_PORT}",
        "port": PROXY_PORT,
        "url": f"http://127.0.0.1:{PROXY_PORT}/health",
        "headers": {},
        "cmd": [PYTHON, os.path.join(BASE, "proxy.py")],
        "cwd": BASE,
        "log": os.path.join(BASE, "proxy.log"),
        "enabled": True,
        "next_try": 0.0,
        "fails": 0,
        "child": None,
    },
    {
        "name": f"agent2api-{GATEWAY_PORT}",
        "port": GATEWAY_PORT,
        "url": f"http://127.0.0.1:{GATEWAY_PORT}/v1/models",
        "headers": _API_HEADERS,
        "cmd": _AGENT_CMD,
        "cwd": os.path.dirname(AGENT2API_EXE) if AGENT2API_EXE else BASE,
        "log": os.path.join(BASE, "agent2api-watchdog.log"),
        "enabled": bool(AGENT2API_EXE),
        "next_try": 0.0,
        "fails": 0,
        "child": None,
    },
]

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# ---------------------------------------------------------------- single instance
_mutex_handle = None


def acquire_single_instance() -> bool:
    global _mutex_handle
    if os.name != "nt":
        return True
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.restype = ctypes.c_void_p
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        h = k32.CreateMutexW(None, False, MUTEX_NAME)
        err = ctypes.get_last_error()
        if not h:
            return True
        if err == 183:  # ERROR_ALREADY_EXISTS
            return False
        _mutex_handle = h
        return True
    except Exception:
        return True


# ---------------------------------------------------------------- job object (kill children on close)
_job = None


def init_job() -> None:
    global _job
    if os.name != "nt":
        return
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = ctypes.c_void_p
        k32.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_ulong]
        k32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        k32.AssignProcessToJobObject.restype = ctypes.c_bool

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [(n, ctypes.c_ulonglong) for n in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class BASIC_LIMIT(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_longlong),
                ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", ctypes.c_ulong),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", ctypes.c_ulong),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", ctypes.c_ulong),
                ("SchedulingClass", ctypes.c_ulong),
            ]

        class EXT_LIMIT(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", BASIC_LIMIT),
                ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        job = k32.CreateJobObjectW(None, None)
        if not job:
            return
        info = EXT_LIMIT()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
        if ok:
            _job = job
    except Exception:
        _job = None


def assign_to_job(proc: subprocess.Popen) -> None:
    if not _job or os.name != "nt":
        return
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        k32.AssignProcessToJobObject.restype = ctypes.c_bool
        k32.AssignProcessToJobObject(_job, ctypes.c_void_p(int(proc._handle)))
    except Exception:
        pass


# ---------------------------------------------------------------- core helpers
def log(msg: str) -> None:
    line = f"{_dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    try:
        print(line, flush=True)
    except Exception:
        pass


def http_ok(t: dict) -> str:
    """'up' (200), 'resp' (got non-200 HTTP response), 'slow' (TCP ok), or 'down'."""
    req = urllib.request.Request(t["url"], headers=t["headers"], method="GET")
    try:
        with _OPENER.open(req, timeout=4) as r:
            return "up" if r.status == 200 else "resp"
    except urllib.error.HTTPError:
        return "resp"
    except Exception:
        pass
    try:
        with socket.create_connection(("127.0.0.1", t["port"]), timeout=1.0):
            return "slow"
    except OSError:
        return "down"


def start(t: dict, reason: str) -> bool:
    if not t.get("enabled", True) or not t.get("cmd"):
        log(f"[{t['name']}] not started: executable not configured ({reason})")
        return False
    os.makedirs(os.path.dirname(t["log"]), exist_ok=True)
    try:
        logf = open(t["log"], "ab")
    except Exception as e:
        log(f"[{t['name']}] cannot open log {t['log']}: {e}")
        return False
    try:
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        p = subprocess.Popen(
            t["cmd"],
            cwd=t["cwd"],
            env=CLEAN_ENV,
            stdin=subprocess.DEVNULL,
            stdout=logf,
            stderr=subprocess.STDOUT,
            creationflags=flags,
        )
        t["child"] = p
        assign_to_job(p)
        log(f"[{t['name']}] {reason} pid={p.pid} cmd={' '.join(t['cmd'])}")
        return True
    except Exception as e:
        log(f"[{t['name']}] start failed: {type(e).__name__}: {e}")
        return False
    finally:
        logf.close()


def wait_up(t: dict, attempts: int = 10) -> bool:
    for _ in range(attempts):
        time.sleep(1)
        if http_ok(t) in ("up", "resp", "slow"):
            return True
    return False


def stop_children() -> None:
    for t in TARGETS:
        p = t.get("child")
        if p is not None and p.poll() is None:
            try:
                log(f"[{t['name']}] stopping pid={p.pid}")
                p.terminate()
            except Exception:
                pass
    deadline = time.time() + 5
    for t in TARGETS:
        p = t.get("child")
        if p is not None and p.poll() is None:
            try:
                p.wait(timeout=max(0.1, deadline - time.time()))
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass


def status_line() -> str:
    return ", ".join(f"{t['name']}={http_ok(t)}" for t in TARGETS)


def print_status() -> int:
    for t in TARGETS:
        note = "" if t.get("enabled", True) else "  (exe not found, monitor only)"
        print(f"{t['name']:16s} http://127.0.0.1:{t['port']}  {http_ok(t)}{note}")
    return 0


def run_check() -> int:
    home = os.path.expanduser("~")
    db = os.path.join(home, ".agent2api", "agent2api.db")
    key = os.path.join(home, ".agent2api", "account.key")
    node = os.path.join(NODE_DIR, "node.exe") if NODE_DIR else None
    rows = []
    rows.append(("Python", PYTHON if os.path.isfile(PYTHON) or shutil.which(PYTHON) else None, PYTHON, True))
    rows.append(("Node.js", shutil.which("node") or node, node or "install Node.js 18+ and add to PATH", True))
    rows.append(("agent2api.exe", AGENT2API_EXE, "set agent2apiExe in config.json or AGENT2API_EXE", False))
    rows.append(("agent2api.db", db if os.path.isfile(db) else None, db + "  (login at least one account in Agent2API)", True))
    rows.append(("account.key", key if os.path.isfile(key) else None, key, True))
    ok = True
    for name, val, hint, required in rows:
        good = bool(val) and (os.path.isfile(val) if os.path.sep in str(val) or ":" in str(val) or "/" in str(val) else True)
        if not good and required:
            ok = False
        print(f"[{' OK ' if good else 'FAIL' if required else 'WARN'}] {name:14s} {val if good else '-> ' + str(hint)}")
    print(f"       config.json    {'found' if os.path.isfile(os.path.join(BASE, 'config.json')) else 'not found (defaults: proxy=%d gateway=%d outbound=%s)' % (PROXY_PORT, GATEWAY_PORT, OUTBOUND_PROXY)}")
    for t in TARGETS:
        print(f"       port {t['port']:<5d}       {t['name']}: {http_ok(t)}")
    return 0 if ok else 1


def main(argv: list[str]) -> int:
    if "--status" in argv:
        return print_status()
    if "--check" in argv:
        return run_check()
    if not acquire_single_instance():
        print("pool.py 已经在运行（同一时间只允许一个守护实例）。")
        return 0

    init_job()
    log(f"pool supervisor started pid={os.getpid()} python={PYTHON} proxy_port={PROXY_PORT} gateway_port={GATEWAY_PORT} outbound={OUTBOUND_PROXY} agent2api={AGENT2API_EXE or 'NOT FOUND'}")
    for t in TARGETS:
        if not t.get("enabled", True):
            log(f"[{t['name']}] executable not found - monitoring port {t['port']} only (start Agent2API manually or set agent2apiExe in config.json)")
            continue
        st = http_ok(t)
        if st in ("up", "resp", "slow"):
            log(f"[{t['name']}] already running ({st}) on port {t['port']} - not restarted, monitored only")
        else:
            t["fails"] = 1  # start immediately on first loop
    if "--open" in argv:
        try:
            webbrowser.open(f"http://127.0.0.1:{PROXY_PORT}/")
        except Exception:
            pass

    last_heartbeat = 0.0
    try:
        while True:
            now = time.time()
            for t in TARGETS:
                if not t.get("enabled", True):
                    continue
                state = http_ok(t)
                if state in ("up", "resp", "slow"):
                    if state != "up" and t["fails"] == 0:
                        log(f"[{t['name']}] state={state} (process answering but not 200; not killed)")
                    if t["child"] is not None and t["child"].poll() is not None:
                        t["child"] = None
                    t["fails"] = 0
                    continue

                t["fails"] += 1
                if t["fails"] < 2:
                    continue
                if now < t["next_try"]:
                    continue
                log(f"[{t['name']}] port {t['port']} DOWN (fails={t['fails']}) -> starting")
                ok = start(t, "started")
                ready = wait_up(t) if ok else False
                if ready:
                    log(f"[{t['name']}] UP on port {t['port']}")
                    t["fails"] = 0
                    t["next_try"] = 0.0
                else:
                    delay = min(30, 3 * t["fails"])
                    t["next_try"] = time.time() + delay
                    log(f"[{t['name']}] still down after start; retry in {delay}s")

            if now - last_heartbeat >= 300:
                log(f"heartbeat {status_line()}")
                last_heartbeat = now
            time.sleep(2)
    except KeyboardInterrupt:
        log("Ctrl+C received -> stopping child services")
    finally:
        stop_children()
        log("pool supervisor stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
