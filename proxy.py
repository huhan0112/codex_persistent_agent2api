#!/usr/bin/env python3
"""Thin pass-through Codex account-pool proxy + built-in web dashboard.

Codex (provider base_url=http://127.0.0.1:3070/v1) -> this proxy -> chatgpt.com backend.

Design:
- Forward request body bytes UNCHANGED (so reasoning.context=all_turns for native
  persistent survives), only swap Authorization / chatgpt-account-id.
- Sticky sessions: same conversation sticks to one account (prompt_cache_key/headers).
- Rotation: 401/402/403/429/5xx -> next account. 429 freezes the account; a background
  worker re-checks its quota every 5 minutes via /backend-api/wham/usage and keeps it
  frozen until quota is available again.
- Dashboard: http://127.0.0.1:3070/  (JSON: /api/state , /api/stats , /api/order , /health , /v1/models)
- Consumption order: /api/order (GET view, POST set order list + mode rr|fill), persisted in order.json.
Stdlib only.
"""
import collections
import atexit
import base64
import hashlib
import http.client
import http.server
import json
import os
import pathlib
import sqlite3
import ssl
import subprocess
import tempfile
import threading
import time
import urllib.parse

LISTEN_HOST = "127.0.0.1"
LISTEN_PORT = int(os.environ.get("PROXY_PORT", "3070"))
UPSTREAM_HOST = "chatgpt.com"
UPSTREAM_PREFIX = "/backend-api/codex"
USAGE_PATH = "/backend-api/wham/usage"
OUTBOUND_PROXY = os.environ.get("OUTBOUND_PROXY", "http://127.0.0.1:7890")
USAGE_INTERVAL = 300          # seconds: refresh quota snapshot
FREEZE_PROBE_INTERVAL = 300   # seconds: frozen-account quota probe cadence
PIN_PROBE_INTERVAL = int(os.environ.get("PIN_PROBE_INTERVAL", "60"))  # seconds: pinned-account quota probe cadence

HOME = pathlib.Path(os.path.expanduser("~"))
DB_PATH = HOME / ".agent2api" / "agent2api.db"
NODE_DUMP = pathlib.Path(__file__).with_name("dump_accounts.js")
VERSION = "1.6"
# Windows: pythonw 无控制台，spawn 控制台程序(node.exe) 时如不指定 CREATE_NO_WINDOW 会弹出黑色控制台窗口闪烁
NODE_SPAWN_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)

STARTED_AT = time.time()

_lock = threading.Lock()
_accounts = []
_accounts_loaded_at = 0.0
_accounts_error = ""
_accounts_meta = {"total": 0, "expired": [], "relogin": [], "dualHold": []}
LIVE_CODEX_AUTH = HOME / ".codex" / "auth.json"
_last_refresh_at = 0.0
_rr = 0
_sticky = {}  # session key -> account email

_frozen = {}   # email -> {since, reason, probes, nextProbeAt}
_usage = {}    # email -> {at, ok, error, allowed, limitReached, used5h, reset5hSec, usedWeek, resetWeekSec, plan}
_warmup = {}   # email -> {at, ok, status, ms, model, tokens, error, used5h, reset5hSec, activated5h}
WARMUP_MODEL = os.environ.get("WARMUP_MODEL", "gpt-6-luna")
PIN_FILE = pathlib.Path(__file__).with_name("pinned_account.json")
_pinned = None  # email of the account that all requests must use (None = normal rotation)
ORDER_FILE = pathlib.Path(__file__).with_name("order.json")
ORDER_MODES = ("rr", "fill")  # rr = round-robin over active accounts, fill = strict order (first healthy wins)
_order = []          # saved email list defining consumption order (unknown accounts go after, by DB priority)
_order_mode = "rr"   # "rr" (default, previous behavior) | "fill" (strict order)
_order_updated_at = 0.0

_ev_lock = threading.Lock()
_events = collections.deque(maxlen=600)
_seq = 0

_acct_lock = threading.Lock()
_acct_stats = {}  # email -> {hits, ok, err, rot, last_ts, last_status, last_ms}

_logged_keys = False

# ---------------------------------------------------------------- usage stats (persisted per day)
STATS_FILE = pathlib.Path(__file__).with_name("usage_stats.json")
STATS_KEEP_DAYS = 180
# Flush cadence. pool.py stops the proxy with TerminateProcess on Windows, which skips
# atexit handlers, so the interval is also the worst-case loss window.
STATS_FLUSH_INTERVAL = 5
_stats_lock = threading.Lock()
_stats_dirty = False
_stats_flush_started = False


def _new_day_stats():
    return {"requests": 0, "ok": 0, "fail": 0, "warmup": 0,
            "tokensIn": 0, "tokensOut": 0, "tokensCached": 0,
            "durMs": 0.0, "bytes": 0, "byModel": {}, "byAccount": {}}


def _new_sub_stats():
    """Per-model / per-account bucket. tokensTotal = input+output (cache reads are counted inside input)."""
    return {"requests": 0, "ok": 0, "tokensIn": 0, "tokensOut": 0, "tokensCached": 0, "tokensTotal": 0}


_stats = {"days": {}, "total": _new_day_stats()}


def _norm_sub(v):
    """Normalize a per-model/per-account bucket (old files lack tokensTotal; derive it)."""
    b = _new_sub_stats()
    if isinstance(v, dict):
        for k in b:
            if k in v and isinstance(v[k], (int, float)):
                b[k] = v[k]
    if not b["tokensTotal"]:
        b["tokensTotal"] = int(b["tokensIn"]) + int(b["tokensOut"])
    return b


def stats_load():
    """(Re)load persisted usage stats from STATS_FILE (tolerates missing/corrupt file)."""
    global _stats, _stats_dirty
    with _stats_lock:
        data = None
        try:
            if STATS_FILE.exists():
                data = json.loads(STATS_FILE.read_text(encoding="utf-8"))
        except Exception as e:
            log(f"usage_stats load failed: {type(e).__name__}: {e}")
            data = None
        days = {}
        if isinstance(data, dict) and isinstance(data.get("days"), dict):
            for k, v in data["days"].items():
                if not isinstance(v, dict):
                    continue
                base = _new_day_stats()
                for kk, vv in v.items():
                    if kk in base and not isinstance(base[kk], dict):
                        base[kk] = vv
                for sub in ("byModel", "byAccount"):
                    if isinstance(v.get(sub), dict):
                        base[sub] = {str(sk): _norm_sub(sv) for sk, sv in v[sub].items()}
                days[str(k)[:10]] = base
        total = data.get("total") if isinstance(data, dict) else None
        if not isinstance(total, dict):
            total = _new_day_stats()
        else:
            norm = _new_day_stats()
            for kk, vv in total.items():
                if kk in norm and not isinstance(norm[kk], dict):
                    norm[kk] = vv
            for sub in ("byModel", "byAccount"):
                if isinstance(total.get(sub), dict):
                    norm[sub] = {str(sk): _norm_sub(sv) for sk, sv in total[sub].items()}
            total = norm
        _stats = {"days": days, "total": total}
        _stats_dirty = False


def _bump(bucket, ev, ok):
    tok = ev.get("tokens") or {}
    tin = int(tok.get("input") or 0)
    tout = int(tok.get("output") or 0)
    tcached = int(tok.get("cached") or 0)
    bucket["requests"] += 1
    bucket["ok"] += ok
    bucket["fail"] += 1 - ok
    bucket["warmup"] += 1 if ev.get("warmup") else 0
    bucket["tokensIn"] += tin
    bucket["tokensOut"] += tout
    bucket["tokensCached"] += tcached
    bucket["durMs"] += float(ev.get("durMs") or 0)
    bucket["bytes"] += int(ev.get("bytes") or 0)
    m = bucket["byModel"].setdefault(str(ev.get("model") or "?"), _new_sub_stats())
    m["requests"] += 1
    m["ok"] += ok
    m["tokensIn"] += tin
    m["tokensOut"] += tout
    m["tokensCached"] += tcached
    m["tokensTotal"] += tin + tout
    a = bucket["byAccount"].setdefault(str(ev.get("account") or "-"), _new_sub_stats())
    a["requests"] += 1
    a["ok"] += ok
    a["tokensIn"] += tin
    a["tokensOut"] += tout
    a["tokensCached"] += tcached
    a["tokensTotal"] += tin + tout


def _record_stats(ev):
    global _stats_dirty, _stats_flush_started
    try:
        day = time.strftime("%Y-%m-%d", time.localtime(ev.get("ts") or time.time()))
        ok = 1 if ev.get("status") == 200 else 0
        with _stats_lock:
            _bump(_stats["days"].setdefault(day, _new_day_stats()), ev, ok)
            _bump(_stats["total"], ev, ok)
            _stats_dirty = True
            if not _stats_flush_started:
                _stats_flush_started = True
                threading.Thread(target=_stats_flush_loop, daemon=True).start()
    except Exception as e:
        try:
            log(f"usage_stats record failed: {type(e).__name__}: {e}")
        except Exception:
            pass


def _stats_flush_now():
    """Write the stats snapshot to disk immediately (used on shutdown and by /api/stats/flush)."""
    global _stats_dirty
    with _stats_lock:
        if not _stats_dirty and STATS_FILE.exists():
            return False
        days = sorted(_stats["days"])
        if len(days) > STATS_KEEP_DAYS:
            for d in days[:-STATS_KEEP_DAYS]:
                _stats["days"].pop(d, None)
        snap = json.dumps(_stats, ensure_ascii=False)
        _stats_dirty = False
    tmp = STATS_FILE.with_suffix(".json.tmp")
    tmp.write_text(snap, encoding="utf-8")
    os.replace(str(tmp), str(STATS_FILE))
    return True


def _stats_flush_loop():
    while True:
        time.sleep(STATS_FLUSH_INTERVAL)
        try:
            _stats_flush_now()
        except Exception as e:
            try:
                log(f"usage_stats flush failed: {type(e).__name__}: {e}")
            except Exception:
                pass


def stats_flush_sync():
    """Flush with error swallowing, for shutdown paths."""
    try:
        if _stats_flush_now():
            log(f"usage_stats flushed to {STATS_FILE.name}")
    except Exception as e:
        try:
            log(f"usage_stats final flush failed: {type(e).__name__}: {e}")
        except Exception:
            pass


def _with_total(bucket):
    """Copy a day/total bucket and add the derived cumulative token field."""
    row = dict(bucket)
    row["tokensTotal"] = int(row.get("tokensIn") or 0) + int(row.get("tokensOut") or 0)
    return row


def usage_stats_view():
    """Persisted cumulative usage: today / per-day series / all-time total (+ per-account totals)."""
    today = time.strftime("%Y-%m-%d")
    with _stats_lock:
        names = sorted(_stats["days"])[-14:]
        days = []
        for d in names:
            row = _with_total(_stats["days"][d])
            row["date"] = d
            days.append(row)
        total = _with_total(_stats["total"])
        return {"today": _with_total(_stats["days"].get(today) or _new_day_stats()),
                "days": days, "total": total,
                "accountTotals": {k: dict(v) for k, v in (_stats["total"].get("byAccount") or {}).items()},
                "modelTotals": {k: dict(v) for k, v in (_stats["total"].get("byModel") or {}).items()}}



def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def fmt_secs(s):
    if s is None:
        return "-"
    s = int(s)
    if s >= 3600:
        return f"{s // 3600}h{(s % 3600) // 60:02d}m"
    return f"{s // 60}m{s % 60:02d}s"


def _read_live_codex_email():
    """Email of the account currently signed in to the local Codex desktop app / CLI (~/.codex/auth.json)."""
    try:
        d = json.loads(LIVE_CODEX_AUTH.read_text(encoding="utf-8"))
        t = ((d.get("tokens") or {}).get("id_token") or "").split(".")
        if len(t) < 2:
            return None
        seg = t[1].replace("-", "+").replace("_", "/")
        seg += "=" * (-len(seg) % 4)
        return (json.loads(base64.urlsafe_b64decode(seg)) or {}).get("email")
    except Exception:
        return None


# --------------------------------------------------------------------------- accounts
def load_accounts(force=False):
    global _accounts, _accounts_loaded_at, _accounts_error, _accounts_meta
    with _lock:
        if not force and _accounts and time.time() - _accounts_loaded_at < 300:
            return list(_accounts)
    rows = []
    try:
        con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=5)
        rows = [r[0] for r in con.execute(
            "select data from accounts where provider='codex-subscription' and enabled=1")]
        con.close()
    except Exception as e:
        _accounts_error = f"DB 读取失败: {e}"
        log("DB read failed:", e)
    if not rows:
        if not _accounts_error:
            _accounts_error = "DB 中没有 enabled 的 codex-subscription 账号"
        return list(_accounts)
    try:
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
            json.dump(rows, f)
            tmp = f.name
        env = dict(os.environ, RAW_ROWS_FILE=tmp)
        out = subprocess.run(["node", str(NODE_DUMP)], capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=30,
                             creationflags=NODE_SPAWN_FLAGS)
        os.unlink(tmp)
        if out.returncode != 0:
            _accounts_error = "解密输出失败: " + out.stderr.strip()[:200]
            log("node dump failed:", out.stderr.strip()[:300])
            return list(_accounts)
        accs = json.loads(out.stdout or "[]")
        accs = [a for a in accs if a.get("accessToken") and a.get("email")]
        # 同一邮箱可能有多行（重新登录后追加）-> 保留 expiresAt 最新的那条
        best = {}
        for a in accs:
            em = a["email"]
            cur = best.get(em)
            if not cur or (a.get("expiresAt") or 0) >= (cur.get("expiresAt") or 0):
                best[em] = a
        all_accs = sorted(best.values(), key=lambda x: x.get("priority") or 99)
        now_ms = int(time.time() * 1000)
        # Agent2API 已判定授权失效的账号（refresh token 被顶掉/设备限制踢登录）：不再当有效号用
        relogin = [{"email": a["email"], "reason": a.get("reloginReason") or "授权已失效"}
                   for a in all_accs if a.get("needsRelogin")]
        relogin_emails = {a["email"] for a in relogin}
        valid = [a for a in all_accs
                 if a["email"] not in relogin_emails and (not a.get("expiresAt") or a["expiresAt"] > now_ms)]
        valid = _apply_order(valid)
        for _i, _a in enumerate(valid, 1):
            _a["orderRank"] = _i
        expired = [{"email": a["email"], "expiresAt": a.get("expiresAt"),
                    "expiredSinceSec": int((now_ms - a["expiresAt"]) / 1000)}
                   for a in all_accs if a["email"] not in relogin_emails
                   and a.get("expiresAt") and a["expiresAt"] <= now_ms]
        # 被禁用但 Agent2API 已标记 needsRelogin 的账号也一并提示（不进号池，仅用于面板告警）
        try:
            con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=5)
            dis_rows = [r[0] for r in con.execute(
                "select data from accounts where provider='codex-subscription' and enabled=0")]
            con.close()
        except Exception:
            dis_rows = []
        known = {a["email"] for a in all_accs}
        if dis_rows:
            try:
                with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
                    json.dump(dis_rows, f)
                    tmp = f.name
                out2 = subprocess.run(["node", str(NODE_DUMP)], capture_output=True, text=True,
                                      encoding="utf-8", errors="replace",
                                      env=dict(os.environ, RAW_ROWS_FILE=tmp), timeout=30,
                                      creationflags=NODE_SPAWN_FLAGS)
                os.unlink(tmp)
                for a in json.loads(out2.stdout or "[]"):
                    em = a.get("email")
                    if a.get("needsRelogin") and em and em not in known:
                        relogin.append({"email": em, "reason": a.get("reloginReason") or "授权已失效"})
                        known.add(em)
            except Exception as e:
                log("disabled rows dump failed:", e)
        # 同一账号同时登录在本机 Codex 桌面端(~/.codex/auth.json)与号池：两边各自刷新会互相顶掉 refresh token
        dual = []
        live_email = _read_live_codex_email()
        if live_email and any(a["email"] == live_email for a in all_accs):
            dual.append(live_email)
        with _lock:
            _accounts = valid
            _accounts_loaded_at = time.time()
            _accounts_error = ""
            _accounts_meta = {"total": len(all_accs), "expired": expired,
                              "relogin": relogin, "dualHold": dual}
        log(f"loaded {len(valid)} accounts:" + (" " + ", ".join(f"{a['email']}(p{a['priority']})" for a in valid) if valid else " (none)") +
            (f" | expired: {', '.join(a['email'] for a in expired)}" if expired else "") +
            (f" | needs relogin: {', '.join(a['email'] for a in relogin)}" if relogin else "") +
            (f" | DUAL-HOLD with desktop app: {', '.join(dual)}" if dual else ""))
        return list(valid)
    except Exception as e:
        _accounts_error = f"账号加载异常: {e}"
        log("load_accounts failed:", e)
        return list(_accounts)


def _public_account(a, now):
    em = a["email"]
    with _lock:
        fr = _frozen.get(em)
        u = dict(_usage.get(em) or {})
    with _acct_lock:
        st = dict(_acct_stats.get(em) or {})
    return {
        "email": em, "priority": a["priority"], "orderRank": a.get("orderRank"),
        "expiresAt": a.get("expiresAt"),
        "expiresInSec": (int(a["expiresAt"] / 1000 - now) if a.get("expiresAt") else None),
        "hits": st.get("hits", 0), "ok": st.get("ok", 0), "rot": st.get("rot", 0), "err": st.get("err", 0),
        "last_status": st.get("last_status"), "last_ms": st.get("last_ms"), "last_ts": st.get("last_ts"),
        "frozen": bool(fr), "frozenReason": (fr.get("reason") if fr else None),
        "usage": ({k: u.get(k) for k in ("at", "ok", "error", "plan", "allowed", "limitReached",
                                         "used5h", "reset5hSec", "usedWeek", "resetWeekSec")} if u else None),
    }


def refresh_pool(probe=True, unfreeze=False):
    """强制重读 agent2api.db（拿到重新登录后的新 token），清理过期/换 token 账号的残留状态，并重新探测额度。"""
    global _rr, _sticky, _last_refresh_at, _pinned
    with _lock:
        before = {a["email"]: (a.get("accessToken"), a.get("expiresAt")) for a in _accounts}
    load_accounts(force=True)
    with _lock:
        err = _accounts_error
        accs = list(_accounts)
        meta = {"total": _accounts_meta.get("total", 0), "expired": list(_accounts_meta.get("expired") or []), "relogin": list(_accounts_meta.get("relogin") or []), "dualHold": list(_accounts_meta.get("dualHold") or [])}
    if err and not accs:
        return {"ok": False, "error": err, "at": time.time()}
    now_emails = {a["email"] for a in accs}
    added, token_changed = [], []
    for a in accs:
        em = a["email"]
        if em not in before:
            added.append(em)
        elif before[em][0] != a.get("accessToken") or before[em][1] != a.get("expiresAt"):
            token_changed.append(em)
    removed = sorted(set(before) - now_emails)
    cleared = set(added) | set(token_changed) | set(removed)
    unpin = False
    with _lock:
        for em in cleared:
            _frozen.pop(em, None)
            _usage.pop(em, None)
            _warmup.pop(em, None)
            if _pinned == em and em not in now_emails:
                unpin = True
        if unpin:
            _pinned = None
        if unfreeze:
            for em in now_emails:
                _frozen.pop(em, None)
        _sticky = {k: v for k, v in _sticky.items() if v in now_emails}
        _rr = 0
    if unpin:
        set_pinned(None, "pinned account removed/token changed during refresh")
    t_probe = time.time()
    if probe and accs:
        ths = []
        for a in accs:
            t = threading.Thread(target=probe_account, args=(a,), daemon=True)
            t.start()
            ths.append(t)
        deadline = time.time() + 15
        for t in ths:
            t.join(timeout=max(0.1, deadline - time.time()))
    probe_failed = []
    with _lock:
        for a in accs:
            u = _usage.get(a["email"]) or {}
            if probe and accs and (u.get("at") or 0) < t_probe:
                # 超时未返回
                if u.get("ok") is not True:
                    probe_failed.append({"email": a["email"], "error": "probe timeout"})
            elif u.get("ok") is False and (u.get("at") or 0) >= t_probe:
                probe_failed.append({"email": a["email"], "error": u.get("error")})
        _last_refresh_at = time.time()
        frozen_count = len(_frozen)
        sticky_count = len(_sticky)
        expired = list(meta["expired"])
        total = meta["total"]
    ts = time.time()
    return {
        "ok": True, "at": ts, "version": VERSION,
        "accounts": [_public_account(a, ts) for a in accs],
        "added": added, "tokenChanged": token_changed, "removed": removed,
        "expired": expired, "total": total,
        "relogin": list(meta.get("relogin") or []), "dualHold": list(meta.get("dualHold") or []),
        "probed": (len(accs) - len(probe_failed)) if probe else 0,
        "probeFailed": probe_failed,
        "frozenCount": frozen_count, "stickyCount": sticky_count,
    }


def is_frozen(email):
    with _lock:
        return email in _frozen


def freeze_account(email, reason):
    iv = FREEZE_PROBE_INTERVAL
    with _lock:
        fr = _frozen.get(email)
        if fr:
            fr["probes"] = fr.get("probes", 0) + 1
            fr["nextProbeAt"] = time.time() + (PIN_PROBE_INTERVAL if email == _pinned else FREEZE_PROBE_INTERVAL)
            return
        now = time.time()
        # 固定账号被冻结/耗尽时探测更勤（默认 60s），恢复后尽快切回固定
        iv = PIN_PROBE_INTERVAL if email == _pinned else FREEZE_PROBE_INTERVAL
        _frozen[email] = {"since": now, "reason": reason, "probes": 0,
                          "nextProbeAt": now + iv}
    log(f"FREEZE {email} reason={reason} -> probe quota in {iv}s")


def unfreeze_account(email, why=""):
    with _lock:
        fr = _frozen.pop(email, None)
        is_pin = (email == _pinned)
    if fr:
        log(f"UNFREEZE {email} after {fmt_secs(time.time() - fr['since'])} ({why})")
        if is_pin:
            log(f"PIN RESTORED {email} -> 后续请求优先回到固定账号")


def load_pin():
    global _pinned
    try:
        if PIN_FILE.exists():
            j = json.loads(PIN_FILE.read_text(encoding="utf-8"))
            em = j.get("email") if isinstance(j, dict) else None
            if isinstance(em, str) and em:
                with _lock:
                    _pinned = em
                log(f"PIN restored from file: {em}")
    except Exception as e:
        log("pin load failed:", e)


def set_pinned(email, reason=""):
    """Fix all proxied requests to one account email; pass None/'' to clear."""
    global _pinned
    with _lock:
        prev = _pinned
        _pinned = email or None
    try:
        if email:
            PIN_FILE.write_text(json.dumps({"email": email, "at": time.time()}, ensure_ascii=False), encoding="utf-8")
        elif PIN_FILE.exists():
            PIN_FILE.unlink()
    except Exception as e:
        log("pin save failed:", e)
    log(f"PIN {prev or '-'} -> {email or 'none (rotation)'} {reason}")


# --------------------------------------------------------------------------- consumption order
def _apply_order(accs):
    """Return accs reordered by saved order list; accounts not listed keep DB priority order after them."""
    with _lock:
        order = list(_order)
    if not order:
        return sorted(accs, key=lambda a: (a.get("priority") or 99))
    rank = {em: i for i, em in enumerate(order)}

    def key(a):
        em = a["email"]
        if em in rank:
            return (0, rank[em], a.get("priority") or 99)
        return (1, a.get("priority") or 99, em)

    return sorted(accs, key=key)


def _resort_accounts():
    """Reorder the in-memory pool after order changes and refresh per-account orderRank."""
    global _accounts, _order_updated_at
    with _lock:
        cur = list(_accounts)
    accs = _apply_order(cur)
    for i, a in enumerate(accs, 1):
        a["orderRank"] = i
    with _lock:
        _accounts = accs
        _order_updated_at = time.time()


def load_order():
    global _order, _order_mode, _order_updated_at
    try:
        if ORDER_FILE.exists():
            j = json.loads(ORDER_FILE.read_text(encoding="utf-8"))
            if isinstance(j, dict):
                order = [str(x) for x in (j.get("order") or []) if isinstance(x, str) and x]
                mode = j.get("mode") if j.get("mode") in ORDER_MODES else "rr"
                with _lock:
                    _order = order
                    _order_mode = mode
                    _order_updated_at = float(j.get("at") or ORDER_FILE.stat().st_mtime)
                log(f"ORDER restored: mode={mode} order={order or '-'}")
    except Exception as e:
        log("order load failed:", e)


def save_order():
    with _lock:
        data = {"order": list(_order), "mode": _order_mode, "at": time.time()}
    try:
        if not data["order"] and data["mode"] == "rr":
            if ORDER_FILE.exists():
                ORDER_FILE.unlink()
        else:
            ORDER_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:
        log("order save failed:", e)


def _resolve_order_accounts(sel):
    """Resolve one selector for /api/order: exact email, exact local part, or unique substring."""
    accs = load_accounts()
    raw = str(sel or "").strip()
    low = raw.lower()
    if not raw:
        return None, "empty selector in order"
    exact = [a for a in accs if a["email"].lower() == low]
    if len(exact) == 1:
        return exact[0], None
    loc = [a for a in accs if a["email"].split("@")[0].lower() == low]
    if len(loc) == 1:
        return loc[0], None
    sub = [a for a in accs if low in a["email"].lower()]
    if len(sub) == 1:
        return sub[0], None
    if len(sub) > 1:
        return None, f"ambiguous selector '{raw}': matches {len(sub)} accounts ({', '.join(a['email'] for a in sub)}), use exact email"
    return None, f"account not found: {raw} (pool: {', '.join(a['email'] for a in accs) or 'empty'})"


def apply_order_update(order_in=None, mode_in=None, reset=False):
    """Update consumption order / mode. Returns (ok, result_or_error)."""
    global _order, _order_mode
    accs = load_accounts()
    if mode_in is not None:
        mode_in = str(mode_in).strip().lower()
        if mode_in not in ORDER_MODES:
            return False, f"invalid mode '{mode_in}', use one of: {', '.join(ORDER_MODES)}"
    if reset:
        with _lock:
            _order = []
            _order_mode = "rr"
    else:
        if order_in is not None:
            if isinstance(order_in, str):
                order_in = [x.strip() for x in order_in.replace(",", " ").split() if x.strip()]
            if not isinstance(order_in, list):
                return False, "'order' must be a list of accounts (emails or local parts)"
            emails, seen = [], set()
            for sel in order_in:
                if not isinstance(sel, str):
                    return False, f"invalid selector {sel!r}"
                a, err = _resolve_order_accounts(sel)
                if err:
                    return False, err
                if a["email"] in seen:
                    return False, f"duplicate account in order: {a['email']}"
                seen.add(a["email"])
                emails.append(a["email"])
            with _lock:
                _order = emails
        if mode_in is not None:
            with _lock:
                _order_mode = mode_in
    save_order()
    _resort_accounts()
    with _lock:
        mode = _order_mode
        saved = list(_order)
    log(f"ORDER updated: mode={mode} order={saved or '-'} accs={len(accs)}")
    return True, order_view()


def order_view():
    accs = load_accounts()
    ordered = _apply_order(list(accs))
    with _lock:
        mode = _order_mode
        saved = list(_order)
        pinned = _pinned
        updated = _order_updated_at
        frozen = set(_frozen.keys())
        usage = {k: dict(v) for k, v in _usage.items()}
    eff = []
    for i, a in enumerate(ordered, 1):
        em = a["email"]
        u = usage.get(em) or {}
        used5, usedW = u.get("used5h"), u.get("usedWeek")
        eff.append({
            "rank": i, "email": em, "priority": a.get("priority"),
            "pinned": em == pinned, "frozen": em in frozen,
            "remaining5h": (max(0, 100 - used5) if used5 is not None else None),
            "remainingWeek": (max(0, 100 - usedW) if usedW is not None else None),
        })
    return {
        "ok": True, "mode": mode, "order": saved, "effective": eff,
        "pinned": pinned, "updatedAt": updated,
        "modes": {
            "rr": "每次请求顺延一位，在所有未冻结账号间轮流消耗",
            "fill": "始终从第 1 顺位开始，失败/冻结后顺延到下一顺位",
        },
        "file": str(ORDER_FILE),
    }


def pick_order(session_key, avoid_email=None):
    accs = load_accounts()
    if not accs:
        return []
    with _lock:
        pinned = _pinned
        frozen = set(_frozen.keys())
    pinned_acct = None
    if pinned:
        match = next((a for a in accs if a["email"] == pinned), None)
        if match is None:
            # 固定账号已不在号池（被删/过期/禁用）-> 自动解除固定
            set_pinned(None, "pinned account no longer in pool")
        elif pinned in frozen:
            # 固定账号耗尽/冻结：本次先切到号池其他账号兜底；固定关系保留，
            # 后台每 PIN_PROBE_INTERVAL 秒探测，恢复可用后自动切回（下一请求直接回到固定账号）
            pass
        else:
            pinned_acct = match
    active = [a for a in accs if a["email"] not in frozen]
    last_resort = False
    if not active:
        active = list(accs)
        last_resort = True
    global _rr
    with _lock:
        mode = _order_mode
        if mode == "fill":
            start = 0
        else:
            start = _rr % len(active)
            _rr = (start + 1) % len(active)
    order = active[start:] + active[:start]
    if session_key and session_key in _sticky:
        for i, a in enumerate(order):
            if a["email"] == _sticky[session_key]:
                order = [a] + order[:i] + order[i + 1:]
                break
    if avoid_email:
        order = [a for a in order if a["email"] != avoid_email] + [a for a in order if a["email"] == avoid_email]
    pairs = [(a, last_resort) for a in order]
    if pinned_acct is not None:
        # 固定账号放在队首：正常请求只命中它（不消耗其他号）；若它本次返回 401/429/5xx，
        # 循环会继续沿后面的号池账号兜底，不影响请求成功；下一请求仍从固定账号开始。
        pairs = [(pinned_acct, False)] + [(a, lr) for (a, lr) in pairs if a["email"] != pinned_acct["email"]]
    return pairs


def bump_acct(email, kind, status=None, ms=None):
    with _acct_lock:
        s = _acct_stats.setdefault(email, {"hits": 0, "ok": 0, "err": 0, "rot": 0,
                                           "last_ts": None, "last_status": None, "last_ms": None})
        if kind == "hit":
            s["hits"] += 1
        elif kind == "ok":
            s["ok"] += 1
        elif kind == "rot":
            s["rot"] += 1
        elif kind == "err":
            s["err"] += 1
        s["last_ts"] = time.time()
        if status is not None:
            s["last_status"] = status
        if ms is not None:
            s["last_ms"] = round(ms, 1)


# --------------------------------------------------------------------------- quota
def parse_proxy(url):
    p = url.split("://", 1)[-1]
    if p.startswith("["):
        host, _, rest = p[1:].partition("]")
        port = int(rest.lstrip(":").split("/")[0])
    else:
        host, _, port_s = p.partition(":")
        port = int(port_s.split("/")[0] or 80)
    return host, port


def http_via_proxy(method, path, headers=None, body=None, timeout=25):
    proxy_host, proxy_port = parse_proxy(OUTBOUND_PROXY)
    conn = http.client.HTTPSConnection(proxy_host, proxy_port, context=ssl.create_default_context(), timeout=timeout)
    conn.set_tunnel(UPSTREAM_HOST, 443)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        raw = resp.read(262144)
        return resp.status, raw
    finally:
        try:
            conn.close()
        except Exception:
            pass


def fetch_usage(acct):
    status, raw = http_via_proxy("GET", USAGE_PATH, headers={
        "Authorization": "Bearer " + acct["accessToken"],
        "chatgpt-account-id": acct.get("accountId", ""),
        "User-Agent": "codex_cli_rs/0.179.0",
        "Accept": "application/json",
    }, timeout=20)
    if status != 200:
        raise RuntimeError(f"HTTP {status}: {raw[:120].decode('utf-8', 'replace')}")
    j = json.loads(raw.decode("utf-8", "replace"))
    rl = j.get("rate_limit") or {}
    p = rl.get("primary_window") or {}
    s = rl.get("secondary_window") or {}
    return {
        "plan": j.get("plan_type"),
        "allowed": bool(rl.get("allowed")),
        "limitReached": bool(rl.get("limit_reached")),
        "used5h": p.get("used_percent"),
        "reset5hSec": p.get("reset_after_seconds"),
        "usedWeek": s.get("used_percent"),
        "resetWeekSec": s.get("reset_after_seconds"),
    }


def usage_available(u):
    if not u or u.get("ok") is False:
        return False
    if not u.get("allowed") or u.get("limitReached"):
        return False
    for k in ("used5h", "usedWeek"):
        v = u.get(k)
        if v is not None and v >= 100:
            return False
    return True


def probe_account(acct):
    email = acct["email"]
    now = time.time()
    try:
        u = fetch_usage(acct)
        u["at"] = now
        u["ok"] = True
        with _lock:
            _usage[email] = u
        with _lock:
            is_fr = email in _frozen
        if usage_available(u):
            if is_fr:
                unfreeze_account(email, f"quota ok 5h={u.get('used5h')}% week={u.get('usedWeek')}%")
        elif not is_fr:
            # quota snapshot says limit_reached / 100% -> freeze proactively, probe every 5 min
            freeze_account(email, f"配额耗尽 5h={u.get('used5h')}% week={u.get('usedWeek')}%")
        return True
    except Exception as e:
        with _lock:
            prev = _usage.get(email) or {}
            prev.update({"at": now, "ok": False, "error": str(e)[:200]})
            _usage[email] = prev
        log(f"usage probe failed {email}: {str(e)[:160]}")
        return False


def upstream_post_raw(acct, body, timeout=120):
    """One-shot POST to upstream /responses with a specific account. Returns (status, raw_bytes)."""
    headers = {
        "Authorization": "Bearer " + acct["accessToken"],
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "User-Agent": "codex_cli_rs/0.179.0",
        "Accept-Encoding": "identity",
        "Content-Length": str(len(body)),
    }
    if acct.get("accountId"):
        headers["chatgpt-account-id"] = acct["accountId"]
    proxy_host, proxy_port = parse_proxy(OUTBOUND_PROXY)
    conn = http.client.HTTPSConnection(proxy_host, proxy_port, context=ssl.create_default_context(), timeout=timeout)
    conn.set_tunnel(UPSTREAM_HOST, 443)
    try:
        conn.request("POST", UPSTREAM_PREFIX + "/responses", body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read(1048576)
        return resp.status, raw
    finally:
        try:
            conn.close()
        except Exception:
            pass


def resolve_warmup_targets(selector):
    """Match an account by full email, local part, priority ('p2' / '2'), or 'all' / '*'."""
    accs = load_accounts()
    sel = (selector or "").strip()
    if not sel:
        return [], "missing 'account' (email / local part / pN / all)"
    if sel.lower() in ("all", "*"):
        return list(accs), None
    hits = []
    for a in accs:
        em = a["email"]
        local = em.split("@")[0]
        if sel.lower() == em.lower() or sel.lower() == local.lower() or sel.lower() in (str(a["priority"]), f"p{a['priority']}"):
            hits.append(a)
    if not hits:
        low = sel.lower()
        hits = [a for a in accs if low in a["email"].lower()]
    if not hits:
        return [], f"account not found: {sel} (pool: {', '.join(a['email'] for a in accs) or 'empty'})"
    return hits, None


def warmup_account(acct, model=None, prompt="hi"):
    """Send a minimal /responses request through one specific account to activate its 5h quota window,
    then re-probe /wham/usage and record the before/after 5h state."""
    email = acct["email"]
    model = model or WARMUP_MODEL
    t0 = time.time()
    res = {"email": email, "priority": acct.get("priority"), "model": model,
           "ok": False, "status": None, "ms": None, "tokens": None,
           "activated5h": False, "usage": None, "before": None, "error": None, "at": t0}
    with _lock:
        prev = dict(_usage.get(email) or {})
    if prev.get("used5h") is not None:
        res["before"] = {"used5h": prev.get("used5h"), "reset5hSec": prev.get("reset5hSec"),
                         "usedWeek": prev.get("usedWeek"), "resetWeekSec": prev.get("resetWeekSec")}
    body = json.dumps({
        "model": model,
        "instructions": "Reply with the single word OK.",
        "input": [{"type": "message", "role": "user",
                   "content": [{"type": "input_text", "text": prompt}]}],
        "reasoning": {"effort": "disabled", "context": "all_turns"},
        "stream": True,
        "store": False,
        "prompt_cache_key": f"warmup-{int(t0 * 1000)}",
    }, ensure_ascii=False).encode("utf-8")
    status, raw = None, b""
    try:
        status, raw = upstream_post_raw(acct, body, timeout=120)
        raw_text = raw.decode("utf-8", "replace")
        res["status"] = status
        if status == 200:
            u = _extract_last_usage(raw_text)
            if u:
                res["tokens"] = {"input": u.get("input_tokens"), "output": u.get("output_tokens"),
                                 "total": u.get("total_tokens")}
            res["ok"] = True
        elif status == 401:
            res["error"] = "token 失效 (401): " + raw_text[:160]
        elif status == 429:
            res["error"] = "429 限流/额度耗尽: " + raw_text[:160]
            freeze_account(email, "预热 429")
        else:
            res["error"] = (raw_text[:200] or f"HTTP {status}")
    except Exception as e:
        res["error"] = f"{type(e).__name__}: {e}"
    ms = round((time.time() - t0) * 1000, 1)
    res["ms"] = ms
    # 统计（命中/成功/失败）
    bump_acct(email, "hit", status, ms)
    if res["ok"]:
        bump_acct(email, "ok", 200, ms)
    else:
        bump_acct(email, "err", status, ms)
    # 重新探测额度：成功后 5h 窗口应为激活状态（reset5hSec > 0 且 used5h 有值）
    probe_ok = False
    try:
        probe_ok = probe_account(acct)
    except Exception:
        pass
    with _lock:
        u = dict(_usage.get(email) or {})
    if probe_ok and u.get("ok"):
        res["usage"] = {k: u.get(k) for k in ("used5h", "reset5hSec", "usedWeek", "resetWeekSec",
                                                "allowed", "limitReached", "at")}
        res["activated5h"] = bool(res["ok"] and (u.get("used5h") is not None or (u.get("reset5hSec") or 0) > 0))
        # 5h 窗口是首次请求后固定 5h 倒计时：预热后 reset5hSec≈18000 才算本次真正"开始计时"，
        # 否则说明窗口原本就在计时（预热只消耗少量额度，不会重置倒计时）。
        ra = u.get("reset5hSec") or 0
        res["startedNow"] = bool(res["ok"] and ra >= 17900)
        res["windowState"] = "started" if res["startedNow"] else ("counting" if ra > 0 else "unknown")
    else:
        res["startedNow"] = False
        res["windowState"] = "unknown"
    with _lock:
        _warmup[email] = {
            "at": t0, "ok": res["ok"], "status": status, "ms": ms, "model": model,
            "tokens": res["tokens"], "error": res["error"],
            "activated5h": res["activated5h"], "startedNow": res["startedNow"],
            "windowState": res["windowState"],
            "used5h": (res["usage"] or {}).get("used5h"),
            "reset5hSec": (res["usage"] or {}).get("reset5hSec"),
        }
    b = res["before"] or {}
    a = res["usage"] or {}
    log(f"WARMUP {email} ok={res['ok']} status={status} ms={ms} startedNow={res['startedNow']} "
        f"5h {b.get('used5h')}%/{fmt_secs(b.get('reset5hSec'))} -> {a.get('used5h')}%/{fmt_secs(a.get('reset5hSec'))} "
        f"tokens={res['tokens']} err={res['error']}")
    ev = {"ts": t0, "model": model, "stream": True, "effort": "disabled", "context": "all_turns",
          "summary": None, "persistent": True, "account": email, "status": status,
          "attempts": [{"email": email, "status": status, "ms": ms}],
          "ttfbMs": None, "durMs": ms, "tokens": res["tokens"], "bytes": len(raw),
          "error": (res["error"][:400] if res["error"] else None), "rotated": False,
          "session": "warmup", "frozenSkips": [], "warmup": True}
    add_event(ev)
    return res


def usage_loop():
    """Background: refresh quota snapshot every 5 min; frozen accounts stay frozen until quota returns."""
    time.sleep(1.5)
    while True:
        try:
            accs = load_accounts()
            now = time.time()
            with _lock:
                snap = {k: dict(v) for k, v in _usage.items()}
                frozen_info = {k: dict(v) for k, v in _frozen.items()}
                pinned = _pinned
            due = []
            for a in accs:
                em = a["email"]
                is_pinned = (em == pinned)
                if em in frozen_info:
                    # 固定账号冻结时使用更短的 nextProbeAt（PIN_PROBE_INTERVAL），恢复即解冻并切回
                    if now >= frozen_info[em].get("nextProbeAt", 0):
                        due.append((a, True))
                else:
                    interval = PIN_PROBE_INTERVAL if is_pinned else USAGE_INTERVAL
                    if now - (snap.get(em, {}).get("at") or 0) >= interval:
                        due.append((a, False))
            for a, is_fr in due:
                probe_account(a)
                em = a["email"]
                with _lock:
                    is_pinned = (em == _pinned)
                if is_fr:
                    with _lock:
                        fr = _frozen.get(em)
                        if fr:  # still frozen -> schedule next probe
                            fr["probes"] = fr.get("probes", 0) + 1
                            fr["nextProbeAt"] = time.time() + (PIN_PROBE_INTERVAL if is_pinned else FREEZE_PROBE_INTERVAL)
                    with _lock:
                        still = em in _frozen
                    if still:
                        u = _usage.get(em) or {}
                        log(f"still frozen {em} 5h={u.get('used5h')}% week={u.get('usedWeek')}% "
                            f"limitReached={u.get('limitReached')} next probe in "
                            f"{PIN_PROBE_INTERVAL if is_pinned else FREEZE_PROBE_INTERVAL}s"
                            + (" [PINNED]" if is_pinned else ""))
        except Exception as e:
            log("usage_loop error:", e)
        time.sleep(5)


# --------------------------------------------------------------------------- events
def add_event(ev):
    global _seq
    with _ev_lock:
        _seq += 1
        ev["id"] = _seq
        _events.append(ev)
    _record_stats(ev)


def _extract_last_usage(text):
    key = '"usage"'
    i = text.rfind(key)
    if i < 0:
        return None
    j = text.find("{", i + len(key))
    if j < 0:
        return None
    depth = 0
    in_str = False
    esc = False
    for k in range(j, len(text)):
        c = text[k]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[j:k + 1])
                except Exception:
                    return None
    return None


def extract_session_key(j, headers):
    """Find a stable conversation key: Codex sends prompt_cache_key / session headers."""
    hed = {k.lower(): v for k, v in headers.items()}
    for h in ("session_id", "conversation_id", "x-session-id", "x-codex-session-id",
              "session-id", "x-client-session-id", "x-thread-id"):
        v = hed.get(h)
        if v:
            return "h:" + str(v)
    if isinstance(j, dict):
        for k in ("prompt_cache_key", "session_id", "conversation_id", "thread_id"):
            v = j.get(k)
            if isinstance(v, str) and v:
                return "b:" + v
        for mk in ("metadata", "client_metadata"):
            m = j.get(mk)
            if isinstance(m, dict):
                for k in ("session_id", "conversation_id", "thread_id"):
                    v = m.get(k)
                    if isinstance(v, str) and v:
                        return f"b:{mk}.{v}"
    return ""


# --------------------------------------------------------------------------- handler
class _BufResp:
    def __init__(self, status, body):
        self.status = status
        self.body = body

    def read(self, *a):
        return b""

    def close(self):
        pass


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (ConnectionError, TimeoutError):
            self.close_connection = True

    # ---------- helpers ----------
    def _read_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def _send_json(self, code, obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _send_html(self, html_text):
        data = html_text.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _model_list(self):
        ids = ["gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6-astra",
               "gpt-6.1-sol", "gpt-6.1-terra", "gpt-6-sol", "gpt-6-luna",
               "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna", "codex-auto-review"]
        return {"object": "list",
                "data": [{"id": i, "object": "model", "created": 0, "owned_by": "openai"} for i in ids]}

    # ---------- routes ----------
    def do_GET(self):
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if path == "/health":
            self._send_json(200, {"ok": True, "accounts": len(load_accounts()), "version": VERSION})
        elif path in ("/", "/dashboard", "/index.html"):
            self._send_html(DASHBOARD_HTML)
        elif path == "/api/state":
            self._send_json(200, self._state())
        elif path == "/api/stats":
            v = usage_stats_view()
            v["ok"] = True
            v["file"] = str(STATS_FILE)
            v["keepDays"] = STATS_KEEP_DAYS
            self._send_json(200, v)
        elif path == "/api/stats/flush":
            wrote = _stats_flush_now()
            self._send_json(200, {"ok": True, "wrote": wrote, "file": str(STATS_FILE),
                                  "at": time.time()})
        elif path == "/api/refresh":
            self._handle_refresh()
        elif path == "/api/warmup":
            self._handle_warmup(b"")
        elif path == "/api/pin":
            self._handle_pin(b"")
        elif path == "/api/order":
            self._handle_order(b"")
        elif path.endswith("/models"):
            self._send_json(200, self._model_list())
        else:
            self._send_json(404, {"error": {"message": "not found: " + self.path}})

    def _handle_refresh(self):
        """POST/GET /api/refresh        -> 强制重读 DB + 清理失效状态 + 重新探测额度
           /api/refresh?probe=0         -> 只重读 DB，不探测额度（更快）
           /api/refresh?unfreeze=1      -> 同时解除所有 429 冻结"""
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        probe = (q.get("probe", ["1"])[0] or "1").strip().lower() not in ("0", "false", "no")
        unfreeze = (q.get("unfreeze", ["0"])[0] or "0").strip().lower() in ("1", "true", "yes")
        t0 = time.time()
        try:
            res = refresh_pool(probe=probe, unfreeze=unfreeze)
        except Exception as e:
            log("refresh_pool failed:", e)
            res = {"ok": False, "error": str(e), "at": time.time()}
        log(f"REFRESH ok={res.get('ok')} accounts={len(res.get('accounts') or [])} "
            f"added={len(res.get('added') or [])} tokenChanged={len(res.get('tokenChanged') or [])} "
            f"removed={len(res.get('removed') or [])} expired={len(res.get('expired') or [])} "
            f"took={(time.time() - t0) * 1000:.0f}ms")
        self._send_json(200 if res.get("ok") else 503, res)

    def _handle_warmup(self, raw_body=b""):
        """POST/GET /api/warmup?account=<email|local|pN|all>[&model=...]
           JSON body: {"account": "...", "model": "..."}
           用指定账号发一次极小的 /responses 请求，激活其 5h 额度窗口，并重新探测额度返回前后对比。"""
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        account = q.get("account", [""])[0] or ""
        model = q.get("model", [""])[0] or None
        if raw_body:
            try:
                jb = json.loads(raw_body.decode("utf-8", "replace"))
                if isinstance(jb, dict):
                    account = jb.get("account") or jb.get("email") or jb.get("target") or account
                    model = jb.get("model") or model
            except Exception:
                pass
        account = str(account).strip()
        model = str(model).strip() if model else None
        targets, err = resolve_warmup_targets(account)
        if err or not targets:
            log(f"WARMUP rejected selector={account!r} err={err}")
            self._send_json(400 if err and "missing" in err else 404,
                            {"ok": False, "error": err or "no target account", "at": time.time()})
            return
        t0 = time.time()
        results = []

        def run(t):
            try:
                results.append(warmup_account(t, model))
            except Exception as e:
                results.append({"email": t["email"], "priority": t.get("priority"), "ok": False,
                                "status": None, "ms": None, "activated5h": False, "usage": None,
                                "error": f"{type(e).__name__}: {e}", "at": time.time()})

        ths = []
        for t in targets:
            th = threading.Thread(target=run, args=(t,), daemon=True)
            th.start()
            ths.append(th)
        deadline = time.time() + 150
        for th in ths:
            th.join(timeout=max(0.1, deadline - time.time()))
        by = {r["email"]: r for r in results}
        out = []
        for t in targets:
            r = by.get(t["email"]) or {"email": t["email"], "priority": t.get("priority"), "ok": False,
                                       "status": None, "ms": None, "activated5h": False,
                                       "usage": None, "error": "timeout (>150s)", "at": t0}
            out.append(r)
        all_ok = all(r.get("ok") for r in out)
        self._send_json(200, {"ok": all_ok, "at": time.time(), "count": len(out),
                              "model": model or WARMUP_MODEL, "results": out})

    def _handle_pin(self, raw_body=b""):
        """POST/GET /api/pin  body {"account": "email|local|pN|null"}
        把全部代理请求固定到某一个账号消耗（不轮询、失败不换号）；account 为空/none/off/clear 取消固定。"""
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        if "account" in q:
            account = q.get("account", [""])[0] or ""
        else:
            account = ""
        if raw_body:
            try:
                jb = json.loads(raw_body.decode("utf-8", "replace"))
                if isinstance(jb, dict):
                    if "account" in jb:
                        account = jb.get("account") or ""
                    elif "email" in jb:
                        account = jb.get("email") or ""
            except Exception:
                pass
        account = str(account).strip()
        if account.lower() in ("", "none", "off", "clear", "null", "0", "unpin"):
            set_pinned(None, "via api")
            self._send_json(200, {"ok": True, "pinned": None, "at": time.time()})
            return
        targets, err = resolve_warmup_targets(account)
        if err:
            self._send_json(404, {"ok": False, "error": err, "at": time.time()})
            return
        if len(targets) != 1:
            self._send_json(400, {"ok": False,
                                  "error": f"ambiguous selector '{account}': matches {len(targets)} accounts, use exact email or pN",
                                  "matches": [a["email"] for a in targets], "at": time.time()})
            return
        a = targets[0]
        set_pinned(a["email"], "via api")
        self._send_json(200, {"ok": True, "pinned": a["email"], "priority": a["priority"],
                              "account": _public_account(a, time.time()), "at": time.time()})

    def _handle_order(self, raw_body=b""):
        """GET  /api/order  -> current mode / saved order / effective consumption order
           POST /api/order  JSON: {"order": ["email|local", ...], "mode": "rr"|"fill", "reset": true}
                - order: full or partial list; accounts not listed are appended in DB priority order
                - order: [] clears saved order; reset:true clears order and restores mode=rr
                - mode: rr = round-robin (default, previous behavior); fill = strict order (first healthy wins)
           Query form also accepted: ?order=a,b&mode=fill  or  ?reset=1"""
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        order_in = None
        mode_in = q.get("mode", [None])[0]
        reset = q.get("reset", ["0"])[0].strip().lower() in ("1", "true", "yes")
        if "order" in q and not raw_body:
            raw_order = q.get("order", [""])[0]
            order_in = [x.strip() for x in raw_order.split(",") if x.strip()]
        if raw_body:
            try:
                jb = json.loads(raw_body.decode("utf-8", "replace"))
            except Exception as e:
                self._send_json(400, {"ok": False, "error": f"invalid JSON body: {e}"})
                return
            if not isinstance(jb, dict):
                self._send_json(400, {"ok": False, "error": "body must be a JSON object"})
                return
            if "order" in jb:
                order_in = jb.get("order")
            if "mode" in jb and jb.get("mode") is not None:
                mode_in = jb.get("mode")
            reset = reset or bool(jb.get("reset"))
        if order_in is None and mode_in is None and not reset:
            self._send_json(200, order_view())
            return
        ok, res = apply_order_update(order_in=order_in, mode_in=mode_in, reset=reset)
        if not ok:
            self._send_json(400, {"ok": False, "error": res})
            return
        self._send_json(200, res)

    def _state(self):
        accs = load_accounts()
        now = time.time()
        with _acct_lock:
            astats = {k: dict(v) for k, v in _acct_stats.items()}
        with _ev_lock:
            events = list(_events)
        with _lock:
            sticky = dict(_sticky)
            frozen = {k: dict(v) for k, v in _frozen.items()}
            usage = {k: dict(v) for k, v in _usage.items()}
            warmup = {k: dict(v) for k, v in _warmup.items()}
            pinned = _pinned
            order_mode = _order_mode
            order_saved = list(_order)
            meta = {"total": _accounts_meta.get("total", 0), "expired": list(_accounts_meta.get("expired") or []), "relogin": list(_accounts_meta.get("relogin") or []), "dualHold": list(_accounts_meta.get("dualHold") or [])}
        accounts = []
        with _stats_lock:
            acct_totals = {k: dict(v) for k, v in (_stats["total"].get("byAccount") or {}).items()}
        for a in accs:
            em = a["email"]
            st = astats.get(em, {})
            fr = frozen.get(em)
            u = usage.get(em) or {}
            accounts.append({
                "email": em, "priority": a["priority"], "orderRank": a.get("orderRank"),
                "expiresAt": a.get("expiresAt"),
                "expiresInSec": (int(a["expiresAt"] / 1000 - now) if a.get("expiresAt") else None),
                "hits": st.get("hits", 0), "ok": st.get("ok", 0), "rot": st.get("rot", 0), "err": st.get("err", 0),
                "last_status": st.get("last_status"), "last_ms": st.get("last_ms"), "last_ts": st.get("last_ts"),
                "tokensUsed": acct_totals.get(em),
                "sticky": em in sticky.values(),
                "frozen": bool(fr),
                "frozenSinceSec": (int(now - fr["since"]) if fr else None),
                "frozenReason": (fr["reason"] if fr else None),
                "nextProbeSec": (max(0, int(fr["nextProbeAt"] - now)) if fr else None),
                "probes": (fr.get("probes", 0) if fr else 0),
                "usage": ({
                    "at": u.get("at"), "ok": u.get("ok", False), "error": u.get("error"),
                    "plan": u.get("plan"), "allowed": u.get("allowed"), "limitReached": u.get("limitReached"),
                    "used5h": u.get("used5h"), "reset5hSec": u.get("reset5hSec"),
                    "usedWeek": u.get("usedWeek"), "resetWeekSec": u.get("resetWeekSec"),
                } if u else None),
                "warmup": warmup.get(em),
                "pinned": em == pinned,
            })
        events.reverse()
        ok = sum(1 for e in events if e.get("status") == 200)
        return {
            "version": VERSION, "now": now, "since": STARTED_AT, "uptimeSec": int(now - STARTED_AT),
            "listen": f"{LISTEN_HOST}:{LISTEN_PORT}", "upstream": f"{UPSTREAM_HOST}{UPSTREAM_PREFIX}",
            "egressProxy": OUTBOUND_PROXY, "accountsError": _accounts_error,
            "accountsLoadedAt": _accounts_loaded_at, "accounts": accounts,
            "expiredAccounts": meta["expired"], "poolTotal": meta["total"],
            "reloginAccounts": meta["relogin"], "dualHold": meta["dualHold"],
            "lastRefreshAt": _last_refresh_at, "pinned": pinned, "pinProbeSec": PIN_PROBE_INTERVAL,
            "orderMode": order_mode, "order": order_saved,
            "stickyCount": len(sticky), "sticky": sticky, "frozenCount": len(frozen),
            "usageIntervalSec": USAGE_INTERVAL, "freezeProbeSec": FREEZE_PROBE_INTERVAL,
            "events": events[:250],
            "statsInBuffer": {"total": len(events), "ok": ok},
            "usageStats": usage_stats_view(),
        }

    def do_POST(self):
        global _logged_keys
        path = self.path.split("?", 1)[0].rstrip("/")
        if path == "/api/stats/flush":
            self._read_body()
            wrote = _stats_flush_now()
            self._send_json(200, {"ok": True, "wrote": wrote, "file": str(STATS_FILE),
                                  "at": time.time()})
            return
        if path == "/api/refresh":
            self._read_body()
            self._handle_refresh()
            return
        if path == "/api/warmup":
            self._handle_warmup(self._read_body())
            return
        if path == "/api/pin":
            self._handle_pin(self._read_body())
            return
        if path == "/api/order":
            self._handle_order(self._read_body())
            return
        if not path.endswith("/responses"):
            self._send_json(404, {"error": {"message": "not found: " + self.path}})
            return
        t0 = time.time()
        body = self._read_body()
        info = {"model": None, "stream": None, "effort": None, "context": None,
                "summary": None, "persistent": False}
        j = None
        try:
            j = json.loads(body)
            if isinstance(j, dict):
                info["model"] = j.get("model")
                info["stream"] = j.get("stream")
                r = j.get("reasoning")
                if isinstance(r, dict):
                    info["effort"] = r.get("effort")
                    info["context"] = r.get("context")
                    info["summary"] = r.get("summary")
                info["persistent"] = (info["effort"] == "disabled" or info["context"] == "all_turns")
        except Exception:
            pass
        session_key = extract_session_key(j, self.headers)
        if not session_key and not _logged_keys and isinstance(j, dict):
            _logged_keys = True
            log("NO session key in request; header keys=", sorted(k.lower() for k in self.headers.keys()),
                "body keys=", sorted(j.keys()))

        client_desc = (f"model={info['model']} stream={info['stream']} "
                       f"reasoning={{'effort': {info['effort']!r}, 'context': {info['context']!r}, 'summary': {info['summary']!r}}}")

        order = pick_order(session_key)
        if not order:
            ev = {"ts": t0, "model": info["model"], "stream": info["stream"], "effort": info["effort"],
                  "context": info["context"], "summary": info["summary"], "persistent": info["persistent"],
                  "account": None, "status": 502, "attempts": [], "ttfbMs": None,
                  "durMs": round((time.time() - t0) * 1000, 1), "tokens": None, "bytes": 0,
                  "error": "no pooled accounts available", "rotated": False,
                  "session": session_key[:24], "frozenSkips": []}
            add_event(ev)
            self._send_json(502, {"error": {"message": "no pooled accounts available"}})
            return

        attempts, rotated, frozen_skips = [], False, []
        last_status, last_hdrs, last_up, ttfb, chosen = None, None, None, None, None
        retried_401 = set()
        queue = list(order)
        while queue:
            a, last_resort = queue.pop(0)
            if last_resort:
                frozen_skips.append("ALL_FROZEN_FALLBACK")
            t_att = time.time()
            status, hdrs, up, ttfb = self._forward(a, body)
            ms_att = (time.time() - t_att) * 1000
            attempts.append({"email": a["email"], "status": status, "ms": round(ms_att, 1)})
            last_status, last_hdrs, last_up = status, hdrs, up
            if status == 401 and a["email"] not in retried_401:
                # token 可能已被 Agent2API 刷新/重新登录覆盖，强制重读 DB；拿到新 token 就原地重试一次
                retried_401.add(a["email"])
                try:
                    up.close()
                except Exception:
                    pass
                load_accounts(force=True)
                with _lock:
                    fresh = {x["email"]: x for x in _accounts}
                na = fresh.get(a["email"])
                if na and na.get("accessToken") != a.get("accessToken"):
                    log(f"401 stale token for {a['email']} -> reloaded DB, retry with fresh token")
                    queue.insert(0, (na, last_resort))
                    continue
                if not na:
                    log(f"401 dead token for {a['email']} -> 已从号池剔除（需重新登录/已过期），改切下一个号")
            if status in (401, 402, 403, 429) or status >= 500:
                rotated = True
                bump_acct(a["email"], "rot", status, ms_att)
                try:
                    up.close()
                except Exception:
                    pass
                if status == 429:
                    freeze_account(a["email"], "HTTP 429")
                log(f"rotate account {a['email']} status={status} | {client_desc}")
                continue
            chosen = a
            break

        ev = {"ts": t0, "model": info["model"], "stream": info["stream"], "effort": info["effort"],
              "context": info["context"], "summary": info["summary"], "persistent": info["persistent"],
              "account": chosen["email"] if chosen else None, "status": last_status,
              "attempts": attempts, "ttfbMs": round((ttfb - t0) * 1000, 1) if ttfb else None,
              "durMs": None, "tokens": None, "bytes": 0, "error": None,
              "rotated": rotated, "session": session_key[:24], "frozenSkips": frozen_skips}
        if chosen:
            bump_acct(chosen["email"], "hit", last_status, (time.time() - t0) * 1000)
            with _lock:
                if session_key:
                    _sticky[session_key] = chosen["email"]
        relay_info = self._relay(last_status, last_hdrs, last_up)
        took_ms = (time.time() - t0) * 1000
        ev["durMs"] = round(took_ms, 1)
        ev["bytes"] = relay_info.get("bytes", 0)
        ev["tokens"] = relay_info.get("tokens")
        if relay_info.get("errorText"):
            ev["error"] = relay_info["errorText"][:400]
        if chosen:
            if last_status == 200:
                bump_acct(chosen["email"], "ok", 200, took_ms)
            else:
                bump_acct(chosen["email"], "err", last_status, took_ms)
        add_event(ev)
        log(f"acct={chosen['email'] if chosen else '-'} status={last_status} "
            f"dur={ev['durMs']}ms ttfb={ev['ttfbMs']}ms bytes={ev['bytes']} "
            f"pinned={_pinned or '-'} sess={session_key[:20]!r} "
            f"reasoning={{'effort': {info['effort']!r}, 'context': {info['context']!r}}} | attempts={attempts}")

    def _forward(self, acct, body):
        upstream_path = UPSTREAM_PREFIX + "/responses"
        up_headers = {}
        hop_by_hop = {"host", "content-length", "connection", "keep-alive", "proxy-connection",
                      "proxy-authorization", "te", "trailer", "upgrade", "authorization",
                      "accept-encoding"}
        for k, v in self.headers.items():
            if k.lower() in hop_by_hop:
                continue
            up_headers[k] = v
        up_headers["Authorization"] = "Bearer " + acct["accessToken"]
        if acct.get("accountId"):
            up_headers["chatgpt-account-id"] = acct["accountId"]
        up_headers["Accept-Encoding"] = "identity"
        up_headers["Content-Length"] = str(len(body))
        try:
            proxy_host, proxy_port = parse_proxy(OUTBOUND_PROXY)
            conn = http.client.HTTPSConnection(proxy_host, proxy_port, context=ssl.create_default_context(), timeout=600)
            conn.set_tunnel(UPSTREAM_HOST, 443)
            conn.request("POST", upstream_path, body=body, headers=up_headers)
            resp = conn.getresponse()
            ttfb = time.time()
        except Exception as e:
            log(f"upstream connect error acct={acct['email']}: {e}")
            try:
                conn.close()
            except Exception:
                pass
            buf = json.dumps({"error": {"message": f"proxy upstream error: {e}"}}).encode()
            return 502, {"Content-Type": "application/json", "Content-Length": str(len(buf))}, _BufResp(502, buf), None
        hdrs = {k: v for k, v in resp.getheaders()}
        status = resp.status
        if status >= 400:
            try:
                raw_err = resp.read(65536)
            except Exception:
                raw_err = b""
            try:
                conn.close()
            except Exception:
                pass
            hdrs["Content-Length"] = str(len(raw_err))
            return status, hdrs, _BufResp(status, raw_err), ttfb
        return status, hdrs, resp, ttfb

    def _relay(self, status, hdrs, up):
        out = {"bytes": 0, "tokens": None, "errorText": None}
        try:
            self.send_response(status)
            skip = {"transfer-encoding", "connection", "keep-alive", "content-length", "server", "date"}
            for k, v in hdrs.items():
                if k.lower() in skip:
                    continue
                self.send_header(k, v)
            if isinstance(up, _BufResp):
                self.send_header("Content-Length", str(len(up.body)))
                self.end_headers()
                try:
                    self.wfile.write(up.body)
                except ConnectionError:
                    pass
                out["bytes"] = len(up.body)
                if status >= 400:
                    try:
                        out["errorText"] = up.body.decode("utf-8", "replace")
                    except Exception:
                        pass
                return out
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            tail = ""
            while True:
                chunk = up.read(4096)
                if not chunk:
                    break
                out["bytes"] += len(chunk)
                try:
                    tail = (tail + chunk.decode("utf-8", "replace"))[-24000:]
                except Exception:
                    pass
                self.wfile.write(f"{len(chunk):X}\r\n".encode())
                self.wfile.write(chunk)
                self.wfile.write(b"\r\n")
                self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
            u = _extract_last_usage(tail)
            if u:
                out["tokens"] = {
                    "input": u.get("input_tokens"),
                    "output": u.get("output_tokens"),
                    "total": u.get("total_tokens"),
                    "cached": ((u.get("input_tokens_details") or {}).get("cached_tokens")),
                }
        except ConnectionError:
            out["errorText"] = out["errorText"] or "client closed early"
            log("client closed early")
        finally:
            try:
                up.close()
            except Exception:
                pass
        return out


# --------------------------------------------------------------------------- dashboard
DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Codex Pool 控制台</title>
<style>
  :root{
    --bg:#F5F7FA;
    --panel:#FFFFFF;
    --panel-2:#F8FAFC;
    --panel-3:#EEF2F6;
    --line:#DDE3EA;
    --line-soft:#E9EEF3;
    --text:#0F172A;
    --muted:#5B6779;
    --faint:#8A95A5;
    --accent:#16A34A;
    --accent-soft:#E8F7EE;
    --amber:#D97706;
    --amber-soft:#FEF3E2;
    --red:#DC2626;
    --red-soft:#FDECEC;
    --blue:#2563EB;
    --blue-soft:#E8F0FE;
    --violet:#7C3AED;
    --violet-soft:#F1EBFE;
    --cyan:#0284C7;
    --radius:14px;
    --radius-sm:10px;
    --shadow:0 1px 2px rgba(15,23,42,.04), 0 6px 20px rgba(15,23,42,.05);
    --sans:"Fira Sans","Segoe UI Variable Text","Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
    --mono:"Fira Code","Cascadia Code","JetBrains Mono",Consolas,monospace;
  }
  *{box-sizing:border-box}
  html{scroll-behavior:smooth}
  body{
    margin:0;min-height:100vh;color:var(--text);font:14px/1.55 var(--sans);background:var(--bg);
    -webkit-font-smoothing:antialiased;
  }
  ::selection{background:rgba(37,99,235,.16)}
  :focus-visible{outline:2px solid var(--blue);outline-offset:2px;border-radius:6px}
  button{font-family:inherit}
  .ic{width:16px;height:16px;flex:none;stroke:currentColor;fill:none;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round}
  .ic.sm{width:14px;height:14px}
  .ic.lg{width:18px;height:18px}

  /* ---------- app shell ---------- */
  .app{display:flex;min-height:100vh}
  .sidebar{
    width:216px;flex:none;position:sticky;top:0;height:100vh;padding:20px 14px;
    background:#FFFFFF;border-right:1px solid var(--line-soft);
    display:flex;flex-direction:column;gap:20px;z-index:30;
  }
  .brand{display:flex;align-items:center;gap:10px;padding:4px 8px 2px}
  .brand-mark{
    width:34px;height:34px;border-radius:10px;display:grid;place-items:center;color:#FFFFFF;
    background:linear-gradient(145deg,#22C55E,#16A34A);box-shadow:0 3px 10px rgba(22,163,74,.25);
  }
  .brand-mark .ic{width:19px;height:19px;stroke-width:2.1}
  .brand-name{font-weight:600;letter-spacing:.2px;font-size:14.5px;line-height:1.2}
  .brand-sub{font-size:11px;color:var(--faint);letter-spacing:.4px}
  .nav{display:flex;flex-direction:column;gap:4px}
  .nav a{
    display:flex;align-items:center;gap:10px;padding:9px 10px;border-radius:10px;color:var(--muted);
    text-decoration:none;font-size:13.5px;transition:background .15s,color .15s;border:1px solid transparent;
  }
  .nav a:hover{background:var(--panel-2);color:var(--text)}
  .nav a.active{background:var(--accent-soft);color:#15803D;border-color:#C7EBD3}
  .nav a.active .ic{color:var(--accent)}
  .sidebar-foot{margin-top:auto;border:1px solid var(--line-soft);background:var(--panel-2);border-radius:var(--radius-sm);padding:12px}
  .svc-row{display:flex;align-items:center;justify-content:space-between;font-size:12px;padding:3px 0;color:var(--muted)}
  .svc-row b{color:var(--text);font-weight:500}
  .dot{width:7px;height:7px;border-radius:50%;display:inline-block;background:#22C55E;box-shadow:0 0 0 3px rgba(34,197,94,.16);margin-right:7px;vertical-align:middle}
  .dot.warn{background:#F59E0B;box-shadow:0 0 0 3px rgba(245,158,11,.18)}
  .dot.red{background:#EF4444;box-shadow:0 0 0 3px rgba(239,68,68,.16)}
  .dot.off{background:#EF4444;box-shadow:0 0 0 3px rgba(239,68,68,.16)}
  .dot.gray{background:#94A3B8;box-shadow:none}
  .dot.blue{background:#3B82F6;box-shadow:0 0 0 3px rgba(59,130,246,.16)}
  .dot.violet{background:#8B5CF6;box-shadow:0 0 0 3px rgba(139,92,246,.16)}
  .ver-line{margin-top:8px;padding-top:8px;border-top:1px dashed var(--line);font-size:11px;color:var(--faint);display:flex;justify-content:space-between}
  .main{flex:1;min-width:0;display:flex;flex-direction:column}

  /* ---------- topbar ---------- */
  .topbar{
    position:sticky;top:0;z-index:20;display:flex;align-items:center;gap:16px;padding:14px 28px;
    background:rgba(255,255,255,.9);border-bottom:1px solid var(--line-soft);backdrop-filter:blur(10px);
  }
  .menu-btn{display:none}
  .topbar h1{font-size:19px;margin:0;font-weight:600;letter-spacing:.2px}
  .topbar-right{margin-left:auto;display:flex;align-items:center;gap:10px;flex-wrap:wrap}
  .live-pill{
    display:inline-flex;align-items:center;gap:8px;font-size:12px;color:var(--muted);
    border:1px solid var(--line-soft);background:#FFFFFF;padding:6px 11px;border-radius:999px;
  }
  .live-pill .mono{font-family:var(--mono);color:var(--text);font-size:11.5px}
  .pulse{position:relative;width:8px;height:8px;border-radius:50%;background:#22C55E}
  .pulse::after{content:"";position:absolute;inset:-4px;border-radius:50%;border:1.5px solid rgba(34,197,94,.45);animation:pulse 2.2s ease-out infinite}
  @keyframes pulse{0%{transform:scale(.55);opacity:.9}100%{transform:scale(1.35);opacity:0}}

  .btn{
    display:inline-flex;align-items:center;justify-content:center;gap:7px;height:34px;padding:0 13px;
    border-radius:9px;border:1px solid var(--line);background:#FFFFFF;color:var(--text);
    font-size:12.5px;font-weight:500;cursor:pointer;transition:background .15s,border-color .15s,transform .1s,color .15s;
    white-space:nowrap;
  }
  .btn:hover{background:var(--panel-2);border-color:#C5CFDB}
  .btn:active{transform:translateY(1px)}
  .btn:disabled{opacity:.55;cursor:not-allowed}
  .btn.primary{background:#16A34A;border-color:#16A34A;color:#FFFFFF;box-shadow:0 2px 8px rgba(22,163,74,.22);font-weight:600}
  .btn.primary:hover{background:#15803D;border-color:#15803D}
  .btn.ghost{background:transparent;border-color:transparent;color:var(--muted)}
  .btn.ghost:hover{background:var(--panel-2);color:var(--text);border-color:var(--line-soft)}
  .btn.sm{height:30px;padding:0 10px;font-size:12px;border-radius:8px}
  .btn.pin-active{color:#1D4ED8;border-color:#BFDBFE;background:#EFF6FF}
  .btn.pin-active:hover{background:#DBEAFE}
  .btn.loading .ic{animation:spin .8s linear infinite}
  @keyframes spin{to{transform:rotate(360deg)}}

  /* ---------- content ---------- */
  .content{padding:20px 28px 52px;max-width:1420px;width:100%;margin:0 auto;display:flex;flex-direction:column;gap:14px}
  section{scroll-margin-top:80px}
  .panel{background:var(--panel);border:1px solid var(--line-soft);border-radius:var(--radius);box-shadow:var(--shadow);overflow:hidden}
  .panel-head{display:flex;align-items:center;gap:12px;padding:13px 18px;border-bottom:1px solid var(--line-soft);flex-wrap:wrap}
  .panel-head h2{margin:0;font-size:14px;font-weight:600;letter-spacing:.2px;display:flex;align-items:center;gap:8px}
  .panel-head h2 .ic{color:var(--muted)}
  .panel-head .right{margin-left:auto;display:flex;align-items:center;gap:8px;flex-wrap:wrap}
  .count-chip{font-size:11.5px;color:var(--muted);border:1px solid var(--line-soft);background:var(--panel-2);padding:2px 9px;border-radius:999px}
  .legend{display:inline-flex;align-items:center;gap:5px;font-size:11.5px;color:var(--muted)}

  /* pinned banner */
  .pin-banner{
    display:flex;align-items:center;gap:14px;padding:13px 18px;border-radius:var(--radius);
    border:1px solid #BFDBFE;background:linear-gradient(90deg,#EFF6FF,#FFFFFF 62%);
    box-shadow:var(--shadow);
  }
  .pin-banner.paused{border-color:#FDE68A;background:linear-gradient(90deg,#FFFBEB,#FFFFFF 62%)}
  .pin-icon{width:36px;height:36px;border-radius:10px;display:grid;place-items:center;flex:none;background:#DBEAFE;color:#2563EB;border:1px solid #BFDBFE}
  .pin-banner.paused .pin-icon{background:#FEF3C7;color:#D97706;border-color:#FDE68A}
  .pin-info{min-width:0;flex:1}
  .pin-title{display:flex;align-items:center;gap:8px;flex-wrap:wrap;font-size:13.5px;font-weight:600}
  .pin-title .who{font-family:var(--mono);font-size:13px;color:var(--text);font-weight:500}
  .pin-desc{color:#B45309;font-size:12px;margin-top:2px}
  .pin-quota{display:flex;flex-direction:column;gap:5px;width:200px;flex:none}
  .pin-quota .row{display:flex;justify-content:space-between;gap:8px;font-size:11.5px;color:var(--muted)}
  .pin-quota .row b{color:var(--text);font-family:var(--mono);font-weight:500}
  .pin-actions{display:flex;gap:8px;flex:none}

  .chip{
    display:inline-flex;align-items:center;gap:5px;height:22px;padding:0 8px;border-radius:999px;
    font-size:11px;font-weight:500;letter-spacing:.02em;white-space:nowrap;border:1px solid var(--line);
    background:var(--panel-2);color:var(--muted);
  }
  .chip.accent{color:#15803D;border-color:#BBF7D0;background:#F0FDF4}
  .chip.amber{color:#B45309;border-color:#FDE68A;background:#FFFBEB}
  .chip.red{color:#B91C1C;border-color:#FECACA;background:#FEF2F2}
  .chip.blue{color:#1D4ED8;border-color:#BFDBFE;background:#EFF6FF}
  .chip.violet{color:#6D28D9;border-color:#DDD6FE;background:#F5F3FF}
  .chip.plain{background:transparent}
  .chip .ic{width:12px;height:12px}

  /* alerts */
  .alert{display:flex;gap:10px;align-items:flex-start;padding:9px 14px;border-radius:12px;font-size:12.5px;line-height:1.5;
    border:1px solid #FDE68A;background:#FFFBEB;color:#92400E}
  .alert .ic{color:#D97706;margin-top:2px}
  .alert b{color:#78350F;font-weight:600}
  .alert.red{border-color:#FECACA;background:#FEF2F2;color:#991B1B}
  .alert.red .ic{color:#DC2626}
  .alert .alert-link{color:#1D4ED8;text-decoration:none;border-bottom:1px dashed #93C5FD;cursor:pointer;background:none;padding:0;font:inherit;margin-left:6px}
  .alert > div{flex:1;min-width:0}
  .alert-close{flex:none;display:inline-flex;align-items:center;justify-content:center;width:22px;height:22px;margin:-2px -4px 0 0;border:0;background:transparent;color:inherit;opacity:.55;cursor:pointer;border-radius:6px;padding:0}
  .alert-close:hover{opacity:1;background:rgba(15,23,42,.07)}
  .alert-close .ic{margin-top:0;width:14px;height:14px}

  /* kpi strip */
  .kpi-grid{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:12px}
  .kpi{position:relative;background:#FFFFFF;border:1px solid var(--line-soft);border-radius:var(--radius);padding:12px 15px;min-height:88px;display:flex;flex-direction:column;gap:3px;box-shadow:var(--shadow)}
  .kpi .k-label{display:flex;align-items:center;gap:7px;color:var(--muted);font-size:11.5px;letter-spacing:.03em}
  .kpi .k-label .ic{color:var(--faint)}
  .kpi .k-val{font-size:23px;font-weight:600;font-family:var(--mono);letter-spacing:-.02em;line-height:1.25;margin-top:2px;font-variant-numeric:tabular-nums}
  .kpi .k-val small{font-size:13px;color:var(--faint);font-weight:400;font-family:var(--sans);margin-left:2px}
  .kpi .k-sub{font-size:11.5px;color:var(--muted);margin-top:auto}
  .kpi .k-sub b{color:var(--text);font-weight:500}
  .kpi.accent-line::before{content:"";position:absolute;left:15px;right:15px;top:-1px;height:2px;border-radius:2px;background:linear-gradient(90deg,#22C55E,transparent)}
  .kpi.blue-line::before{content:"";position:absolute;left:15px;right:15px;top:-1px;height:2px;border-radius:2px;background:linear-gradient(90deg,#2563EB,transparent)}
  /* usage stats */
  .usage-grid{display:grid;grid-template-columns:minmax(230px,320px) 1fr;gap:16px;align-items:stretch}
  .usage-sum{display:flex;flex-direction:column;gap:6px;background:#FFFFFF;border:1px solid var(--line-soft);border-radius:var(--radius);padding:12px 15px;box-shadow:var(--shadow)}
  .u-row{display:flex;justify-content:space-between;align-items:baseline;font-size:12.5px;color:var(--muted)}
  .u-row b{color:var(--text);font-weight:500;font-family:var(--mono);font-variant-numeric:tabular-nums}
  .u-row.total{border-top:1px dashed var(--line-soft);padding-top:7px;margin-top:2px}
  .u-row.big{font-size:13.5px;color:var(--text)}
  .u-row.big b{font-size:16px;font-weight:600;color:#1D4ED8}
  .u-row.sub{font-size:11.5px;color:var(--faint);padding-left:10px}
  .u-row .mono{font-family:var(--mono)}
  .usage-cal{background:#FFFFFF;border:1px solid var(--line-soft);border-radius:var(--radius);padding:14px 16px 10px;box-shadow:var(--shadow);overflow-x:auto}
  .cal-inner{min-width:max-content}
  .cal-months{display:grid;grid-auto-flow:column;grid-auto-columns:14px;font-size:10px;color:var(--muted);height:13px;margin-bottom:3px;white-space:nowrap}
  .cal-grid{display:grid;grid-auto-flow:column;grid-template-rows:repeat(7,11px);grid-auto-columns:11px;gap:3px}
  .cal-grid i{width:11px;height:11px;border-radius:2.5px;background:#EBEDF0}
  .cal-grid i.l1{background:#9BE9A8}
  .cal-grid i.l2{background:#40C463}
  .cal-grid i.l3{background:#30A14E}
  .cal-grid i.l4{background:#216E39}
  .cal-grid i.fut{visibility:hidden}
  .cal-foot{display:flex;justify-content:flex-end;align-items:center;gap:4px;font-size:10px;color:var(--muted);margin-top:7px}
  .cal-foot i{width:10px;height:10px;border-radius:2.5px;display:inline-block}
  .seg{display:flex;gap:3px;margin-top:5px}
  .seg i{height:4px;border-radius:2px;flex:1;background:#E2E8F0;display:block}
  .seg i.ok{background:#22C55E}
  .seg i.fr{background:#F59E0B}
  .seg i.ex{background:#94A3B8}

  /* ---------- account list ---------- */
  .acct-head,.acct-card{
    display:grid;align-items:center;gap:10px 16px;
    grid-template-columns:34px minmax(200px,1.3fr) 112px minmax(165px,1fr) minmax(135px,.85fr) 82px 140px 168px;
  }
  .acct-head{padding:9px 18px;font-size:11px;color:var(--faint);letter-spacing:.06em;border-bottom:1px solid var(--line-soft);background:var(--panel-2)}
  .acct-list{display:flex;flex-direction:column}
  .acct-card{padding:13px 18px;border-bottom:1px solid var(--line-soft);position:relative;transition:background .15s}
  .acct-card:last-child{border-bottom:0}
  .acct-card:hover{background:#FAFBFD}
  .acct-card.frozen{background:#FFFCF4}
  .acct-card.frozen:hover{background:#FFF8E8}
  .acct-card.is-pinned{background:linear-gradient(90deg,rgba(37,99,235,.06),rgba(37,99,235,0) 42%);box-shadow:inset 3px 0 0 #2563EB}
  .acct-id{display:flex;align-items:center;gap:11px;min-width:0}
  .avatar{width:34px;height:34px;border-radius:10px;flex:none;display:grid;place-items:center;font-family:var(--mono);font-size:12px;font-weight:600;letter-spacing:.02em;background:#F1F5F9;color:#64748B;border:1px solid var(--line)}
  .acct-card.is-pinned .avatar{background:#DBEAFE;border-color:#BFDBFE;color:#1D4ED8}
  .acct-card.frozen .avatar{background:#FEF3C7;border-color:#FDE68A;color:#B45309}
  .acct-text{min-width:0}
  .acct-name{font-size:13.5px;font-weight:600;display:flex;align-items:center;gap:6px;flex-wrap:wrap;line-height:1.35}
  .acct-name .domain{font-family:var(--mono);font-size:12px;color:var(--faint);font-weight:400}
  .acct-prio{font-family:var(--mono);font-size:10.5px;color:var(--muted);border:1px solid var(--line);background:var(--panel-2);border-radius:5px;padding:0 5px;height:18px;display:inline-flex;align-items:center}
  .acct-tags{display:flex;align-items:center;gap:5px;flex-wrap:wrap;margin-top:5px}
  .acct-tags:empty{display:none}
  .tag{display:inline-flex;align-items:center;gap:4px;height:20px;padding:0 7px;border-radius:6px;font-size:10.5px;border:1px solid var(--line);background:var(--panel-2);color:var(--muted);white-space:nowrap}
  .tag .ic{width:11px;height:11px}
  .tag.blue{color:#1D4ED8;border-color:#BFDBFE;background:#EFF6FF}
  .tag.violet{color:#6D28D9;border-color:#DDD6FE;background:#F5F3FF}
  .tag.amber{color:#B45309;border-color:#FDE68A;background:#FFFBEB}
  .tag.accent{color:#15803D;border-color:#BBF7D0;background:#F0FDF4}
  .status-cell{display:flex;flex-direction:column;gap:3px}
  .status-cell .main-state{display:inline-flex;align-items:center;gap:7px;font-size:12.5px;font-weight:500}
  .status-cell .sub{font-size:11px;color:var(--faint);padding-left:14px}
  .status-cell.ok .main-state{color:#15803D}
  .status-cell.warn .main-state{color:#B45309}
  .status-cell.gray .main-state{color:#64748B}
  .status-cell.red .main-state{color:#B91C1C}
  .status-cell.blue .main-state{color:#1D4ED8}
  .status-cell.violet .main-state{color:#6D28D9}
  .status-cell.gray .sub{color:var(--faint)}
  .status-cell .dot{margin-right:0}

  .quota{display:flex;flex-direction:column;gap:5px;min-width:0}
  .q-top{display:flex;align-items:baseline;justify-content:space-between;gap:8px}
  .q-label{font-size:11px;color:var(--muted)}
  .q-val{font-family:var(--mono);font-size:15px;font-weight:600;font-variant-numeric:tabular-nums}
  .q-val.ok{color:#15803D}.q-val.warn{color:#D97706}.q-val.bad{color:#DC2626}.q-val.na{color:var(--faint);font-size:12px;font-weight:400}
  .q-val.zero{color:#94A3B8;font-size:12.5px;font-weight:500;font-family:var(--sans)}
  .q-bar{position:relative;height:6px;border-radius:99px;background:#E8EDF3;overflow:hidden}
  .q-bar i{display:block;height:100%;border-radius:99px;transition:width .35s ease}
  .q-bar i.ok{background:linear-gradient(90deg,#16A34A,#22C55E)}
  .q-bar i.warn{background:linear-gradient(90deg,#D97706,#F59E0B)}
  .q-bar i.bad{background:linear-gradient(90deg,#DC2626,#EF4444)}
  .q-bar i.gray{background:#CBD5E1}
  .q-sub{font-size:11px;color:var(--faint);display:flex;justify-content:flex-end;gap:6px;white-space:nowrap}
  .q-sub b{color:var(--muted);font-weight:400;font-family:var(--mono)}
  .quota.week .q-val{font-size:13.5px}
  .quota.week .q-bar{height:4px}

  .token-cell{font-size:12px;color:var(--text);font-family:var(--mono)}
  .metrics{display:flex;gap:10px}
  .metric{display:flex;flex-direction:column;line-height:1.3}
  .metric .n{font-family:var(--mono);font-size:12.5px;color:var(--text)}
  .metric .l{font-size:10.5px;color:var(--faint)}
  .metric.good .n{color:#15803D}
  .metric.warn .n{color:#B45309}
  .acct-actions{display:flex;align-items:center;justify-content:flex-end;gap:7px;flex-wrap:wrap}
  .cell-order{display:flex;flex-direction:column;align-items:center;gap:3px}
  .ord-btn{width:26px;height:22px;border:1px solid var(--line);background:#fff;border-radius:6px;display:inline-flex;align-items:center;justify-content:center;color:var(--muted);cursor:pointer;padding:0;transition:background .15s,border-color .15s,color .15s}
  .ord-btn:hover:not(:disabled){border-color:#93C5FD;color:#1D4ED8;background:#EFF6FF}
  .ord-btn:disabled{opacity:.35;cursor:not-allowed}
  .ord-btn .ic{width:13px;height:13px}
  .acct-rank{font-family:var(--mono);font-size:10.5px;font-weight:600;color:#1D4ED8;background:#EFF6FF;border:1px solid #BFDBFE;border-radius:5px;padding:0 5px;height:18px;display:inline-flex;align-items:center;cursor:pointer;transition:background .15s,border-color .15s}
  .acct-rank:hover{background:#DBEAFE;border-color:#93C5FD}
  .rank-input{width:48px;height:20px;border:1px solid #2563EB;border-radius:5px;font:600 11px var(--mono);padding:0 4px;color:#1D4ED8;background:#fff;outline:none;box-shadow:0 0 0 2px rgba(37,99,235,.15)}
  .seg-ctl{display:inline-flex;border:1px solid var(--line);border-radius:8px;background:#fff;padding:2px}
  .seg-btn{border:0;background:transparent;color:var(--muted);font-size:12px;height:24px;padding:0 9px;border-radius:6px;cursor:pointer;font-family:inherit}
  .seg-btn:hover{color:var(--text)}
  .seg-btn[aria-pressed="true"]{background:#EFF6FF;color:#1D4ED8;font-weight:500}
  .btn.mode-on{color:#1D4ED8;border-color:#BFDBFE;background:#EFF6FF}
  .btn.mode-on:hover{background:#E0EDFF;border-color:#93C5FD}

  /* ---------- logs ---------- */
  .toolbar{display:flex;align-items:center;gap:10px;padding:11px 18px;border-bottom:1px solid var(--line-soft);flex-wrap:wrap;background:#FCFDFE}
  .filter-chips{display:flex;gap:6px;flex-wrap:wrap}
  .fchip{display:inline-flex;align-items:center;gap:6px;height:29px;padding:0 10px;border-radius:8px;border:1px solid var(--line-soft);background:#FFFFFF;color:var(--muted);font-size:12px;cursor:pointer;transition:all .15s}
  .fchip:hover{background:var(--panel-2);color:var(--text)}
  .fchip[aria-pressed="true"]{background:#EFF6FF;color:#1D4ED8;border-color:#93C5FD}
  .fchip .num{font-family:var(--mono);font-size:11px;color:var(--faint)}
  .fchip[aria-pressed="true"] .num{color:#3B82F6}
  .search-wrap{position:relative;margin-left:auto}
  .search-wrap .ic{position:absolute;left:10px;top:50%;transform:translateY(-50%);color:var(--faint)}
  .search-wrap input{
    height:31px;width:210px;padding:0 10px 0 31px;border-radius:8px;border:1px solid var(--line-soft);
    background:#FFFFFF;color:var(--text);font:12.5px var(--sans);
  }
  .search-wrap input::placeholder{color:var(--faint)}
  .select{
    height:31px;border-radius:8px;border:1px solid var(--line-soft);background:#FFFFFF;
    color:var(--muted);font:12.5px var(--sans);padding:0 8px;max-width:160px;
  }
  .table-scroll{overflow-x:auto}
  table{width:100%;border-collapse:collapse;font-size:12.5px}
  th{
    text-align:left;font-weight:500;font-size:11px;letter-spacing:.05em;color:var(--faint);
    padding:9px 12px;background:var(--panel-2);border-bottom:1px solid var(--line-soft);white-space:nowrap;
  }
  th:first-child,td:first-child{padding-left:18px}
  th:last-child,td:last-child{padding-right:18px}
  td{padding:10px 12px;border-bottom:1px solid var(--line-soft);vertical-align:middle;white-space:nowrap}
  tbody tr:last-child td{border-bottom:0}
  tbody tr:hover td{background:#FAFBFD}
  td.mono,th.mono{font-family:var(--mono);font-variant-numeric:tabular-nums}
  td.num,th.num{text-align:right}
  .cell-muted{color:var(--muted)}
  .cell-faint{color:var(--faint)}
  .ev-id{color:var(--faint);font-family:var(--mono);font-size:11px}
  .ev-time{font-family:var(--mono);font-size:12px;color:var(--muted)}
  .ev-time .sess{display:block;font-size:10px;color:var(--faint);margin-top:1px}
  .model-tag{font-family:var(--mono);font-size:11.5px;color:#334155;background:#F1F5F9;border:1px solid #E2E8F0;padding:2px 6px;border-radius:6px}
  .state-200{color:#15803D}.state-bad{color:#DC2626}.state-warn{color:#B45309}
  .tags-cell{display:flex;gap:4px;flex-wrap:wrap;max-width:270px;white-space:normal}
  .dur-cell{display:flex;align-items:center;gap:8px;justify-content:flex-end}
  .dur-bar{width:48px;height:4px;border-radius:99px;background:#E2E8F0;overflow:hidden}
  .dur-bar i{display:block;height:100%;background:linear-gradient(90deg,#60A5FA,#2563EB);border-radius:99px}
  .empty-row td{text-align:center;color:var(--muted);padding:26px 12px}
  .panel-foot{padding:9px 18px;font-size:11.5px;color:var(--faint);border-top:1px solid var(--line-soft)}
  .panel-foot:empty{display:none}

  /* toast */
  .toast{
    position:fixed;right:24px;bottom:24px;z-index:80;max-width:420px;
    display:flex;align-items:flex-start;gap:9px;padding:11px 14px;border-radius:11px;
    background:#FFFFFF;border:1px solid #CBD5E1;color:var(--text);font-size:12.5px;line-height:1.5;
    box-shadow:0 10px 30px rgba(15,23,42,.16);opacity:0;transform:translateY(10px);pointer-events:none;transition:opacity .2s,transform .2s;
  }
  .toast.show{opacity:1;transform:translateY(0)}
  .toast.ok{border-color:#86EFAC}
  .toast.ok .ic{color:var(--accent)}
  .toast.bad{border-color:#FCA5A5}
  .toast.bad .ic{color:var(--red)}
  .toast.info{border-color:var(--line)}
  .toast.info .ic{color:var(--cyan)}
  .toast .ic{margin-top:2px}

  /* ---------- responsive ---------- */
  @media (max-width:1180px){
    .kpi-grid{grid-template-columns:repeat(3,minmax(0,1fr))}
    .acct-head{display:none}
    .acct-card{grid-template-columns:minmax(0,1.3fr) minmax(0,1fr) minmax(0,1fr) auto;gap:12px 18px;align-items:start}
    .acct-card .cell-5h{grid-column:2}
    .acct-card .cell-week{grid-column:3}
    .acct-card .cell-token{display:none}
    .acct-card .cell-metrics{grid-column:1 / span 2;flex-direction:row}
    .acct-card .cell-actions{grid-column:4;grid-row:1 / span 2;align-self:center}
    .acct-card .cell-order{grid-column:4;grid-row:3;flex-direction:row;align-self:end;justify-self:end}
  }
  @media (max-width:1020px){
    .sidebar{position:fixed;left:0;top:0;transform:translateX(-100%);transition:transform .2s ease}
    .sidebar.open{transform:translateX(0);box-shadow:0 0 40px rgba(15,23,42,.14)}
    .menu-btn{display:inline-flex}
    .content{padding:16px 18px 44px}
    .topbar{padding:12px 18px}
  }
  @media (max-width:760px){
    .kpi-grid{grid-template-columns:repeat(2,minmax(0,1fr))}
    .pin-banner{flex-wrap:wrap}
    .pin-quota{width:100%;order:3}
    .pin-actions{order:4;margin-left:auto}
    .acct-card{grid-template-columns:1fr 1fr}
    .acct-id{grid-column:1 / -1}
    .cell-status{grid-column:1 / -1}
    .acct-card .cell-5h,.acct-card .cell-week{grid-column:auto}
    .acct-card .cell-metrics{grid-column:1 / -1}
    .acct-card .cell-actions{grid-column:1 / -1;grid-row:auto;justify-content:flex-start}
    .acct-card .cell-order{grid-column:1 / -1;grid-row:auto;flex-direction:row;justify-content:flex-end}
    .search-wrap{margin-left:0;flex:1}
    .search-wrap input{width:100%}
  }
  @media (prefers-reduced-motion:reduce){
    *,*::before,*::after{animation:none!important;transition:none!important;scroll-behavior:auto!important}
  }
</style>
</head>
<body>
<svg xmlns="http://www.w3.org/2000/svg" style="display:none" aria-hidden="true">
  <symbol id="i-zap" viewBox="0 0 24 24"><path d="M13 2 4 14h7l-1 8 9-12h-7l1-8Z"/></symbol>
  <symbol id="i-grid" viewBox="0 0 24 24"><rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/></symbol>
  <symbol id="i-layers" viewBox="0 0 24 24"><path d="m12 3 9 5-9 5-9-5 9-5Z"/><path d="m3 13 9 5 9-5"/></symbol>
  <symbol id="i-list" viewBox="0 0 24 24"><path d="M8 6h13M8 12h13M8 18h13M3 6h.01M3 12h.01M3 18h.01"/></symbol>
  <symbol id="i-pin" viewBox="0 0 24 24"><path d="M12 17v5"/><path d="M9 10.8V4h6v6.8l2.4 2.9a1 1 0 0 1-.8 1.6H7.4a1 1 0 0 1-.8-1.6L9 10.8Z"/></symbol>
  <symbol id="i-refresh" viewBox="0 0 24 24"><path d="M21 12a9 9 0 1 1-2.6-6.4"/><path d="M21 3v6h-6"/></symbol>
  <symbol id="i-flame" viewBox="0 0 24 24"><path d="M12 22c4 0 7-2.7 7-6.5 0-2.8-1.7-4.6-3.3-6.2C14.3 7.9 13.4 6 13.2 3c-2 1.8-3.4 4-3.4 6.4 0 .9.2 1.7.4 2.4-1-.5-1.7-1.3-2.2-2.3C6.5 11.2 5 13.7 5 15.6 5 19.3 8 22 12 22Z"/></symbol>
  <symbol id="i-snow" viewBox="0 0 24 24"><path d="M12 2v20M4.2 6.5l15.6 11M19.8 6.5 4.2 17.5"/></symbol>
  <symbol id="i-search" viewBox="0 0 24 24"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></symbol>
  <symbol id="i-clock" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></symbol>
  <symbol id="i-info" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 8h.01"/></symbol>
  <symbol id="i-menu" viewBox="0 0 24 24"><path d="M4 7h16M4 12h16M4 17h16"/></symbol>
  <symbol id="i-x" viewBox="0 0 24 24"><path d="M6 6l12 12M18 6 6 18"/></symbol>
  <symbol id="i-up" viewBox="0 0 24 24"><path d="m6 15 6-6 6 6"/></symbol>
  <symbol id="i-down" viewBox="0 0 24 24"><path d="m6 9 6 6 6-6"/></symbol>
  <symbol id="i-activity" viewBox="0 0 24 24"><path d="M3 12h4l2.5-7 5 14 2.5-7h4"/></symbol>
  <symbol id="i-coins" viewBox="0 0 24 24"><circle cx="9" cy="9" r="6"/><path d="M15 8a6 6 0 1 1-7 7"/></symbol>
  <symbol id="i-users" viewBox="0 0 24 24"><circle cx="9" cy="8" r="3.5"/><path d="M2.5 20c.6-3.6 3.2-5.5 6.5-5.5s5.9 1.9 6.5 5.5"/><path d="M16 4.6a3.5 3.5 0 0 1 0 6.8M18 14.8c2 .7 3.3 2.5 3.7 5.2"/></symbol>
</svg>

<div class="app">
  <aside class="sidebar" id="sidebar">
    <div class="brand">
      <span class="brand-mark"><svg class="ic"><use href="#i-zap"/></svg></span>
      <div><div class="brand-name">Codex Pool</div><div class="brand-sub">透传代理控制台</div></div>
    </div>
    <nav class="nav" aria-label="主导航">
      <a href="#overview" class="active" data-nav="overview"><svg class="ic"><use href="#i-grid"/></svg>总览</a>
      <a href="#pool" data-nav="pool"><svg class="ic"><use href="#i-layers"/></svg>号池账号</a>
      <a href="#logs" data-nav="logs"><svg class="ic"><use href="#i-list"/></svg>请求日志</a>
    </nav>
    <div class="sidebar-foot">
      <div class="svc-row"><span><span class="dot" id="connDot"></span>代理 <span id="connPort">3070</span></span><b id="connState">—</b></div>
      <div class="svc-row" id="gwRow" style="display:none"><span><span class="dot gray" id="gwDot"></span>Agent2API <span id="gwPort">3065</span></span><b id="gwState">—</b></div>
      <div class="svc-row"><span><span class="dot warn"></span>冻结账号</span><b id="sbFrozen">—</b></div>
      <div class="ver-line"><span id="sbVer">—</span><span id="sbUptime">—</span></div>
    </div>
  </aside>

  <div class="main">
    <header class="topbar">
      <button class="btn ghost menu-btn" aria-label="打开菜单" onclick="document.getElementById('sidebar').classList.toggle('open')"><svg class="ic lg"><use href="#i-menu"/></svg></button>
      <h1>号池总览</h1>
      <div class="topbar-right">
        <span class="live-pill"><span class="pulse"></span>实时 · <span id="snapTime" class="mono">—</span></span>
        <button class="btn primary" id="refreshBtn" onclick="refreshPool(this)"><svg class="ic sm"><use href="#i-refresh"/></svg>刷新号池</button>
      </div>
    </header>

    <main class="content">
      <section id="overview" aria-label="概览">
        <div id="pinnedHost"></div>
      </section>
      <div id="alertHost"></div>
      <section aria-label="关键指标">
        <div class="kpi-grid" id="kpiHost"></div>
      </section>

      <section id="usagePanel" class="panel" aria-label="Token 用量统计">
        <div class="panel-head">
          <h2><svg class="ic"><use href="#i-coins"/></svg>Token 用量统计 <span class="count-chip">近 26 周 · 本机持久化</span></h2>
        </div>
        <div class="usage-grid" id="usageHost"></div>
      </section>

      <section id="pool" class="panel" aria-label="号池账号">
        <div class="panel-head">
          <h2><svg class="ic"><use href="#i-layers"/></svg>号池账号 <span class="count-chip" id="acctCount">—</span></h2>
          <div class="right">
            <div class="seg-ctl" role="group" aria-label="列表排序">
              <button class="seg-btn" id="sortWeek" aria-pressed="true" onclick="setSort('week')">周余量</button>
              <button class="seg-btn" id="sortOrder" aria-pressed="false" onclick="setSort('order')">消耗顺位</button>
            </div>
            <button class="btn sm" id="modeBtn" onclick="toggleOrderMode()">消耗：轮询</button>
          </div>
        </div>
        <div class="acct-head" aria-hidden="true">
          <span style="text-align:center">顺位</span><span>账号</span><span>状态</span><span>5h 余量</span><span>周余量</span><span>Token 到期</span><span>命中 / 成功 / 换号</span><span style="text-align:right">操作</span>
        </div>
        <div class="acct-list" id="acctHost"></div>
      </section>

      <section id="logs" class="panel" aria-label="请求日志">
        <div class="panel-head">
          <h2><svg class="ic"><use href="#i-list"/></svg>请求日志 <span class="count-chip" id="logCount">—</span></h2>
        </div>
        <div class="toolbar">
          <div class="filter-chips" id="statusChips" role="group" aria-label="按状态筛选"></div>
          <select class="select" id="acctSelect" aria-label="按账号筛选" onchange="fAcct=this.value;renderLogs()"></select>
          <div class="search-wrap">
            <svg class="ic sm"><use href="#i-search"/></svg>
            <input id="logSearch" type="search" placeholder="搜索模型 / 账号 / 错误" aria-label="搜索请求日志" oninput="fText=this.value;renderLogs()">
          </div>
        </div>
        <div class="table-scroll">
          <table>
            <thead><tr>
              <th>#</th><th>时间</th><th>模型</th><th>账号</th><th>状态</th><th>参数</th>
              <th class="num">耗时</th><th class="num">Tokens（入 / 出 / 缓存）</th><th class="num">体积</th><th>备注</th>
            </tr></thead>
            <tbody id="evHost"></tbody>
          </table>
        </div>
        <div class="panel-foot" id="logFoot"></div>
      </section>
    </main>
  </div>
</div>

<div class="toast" id="toast" role="status" aria-live="polite"><svg class="ic"><use href="#i-info"/></svg><span id="toastText"></span></div>

<script>
const $ = id => document.getElementById(id);
let state = null, fStatus = 'all', fAcct = 'all', fText = '', toastTimer = null, lastTs = 0, listSort = 'week', editingRank = null, rankCommitting = false;
const warmupBusy = new Set();
const dismissedAlerts = new Set();
function dismissAlert(key) { dismissedAlerts.add(key); renderAlerts(); }

const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const icon = (name, cls='ic') => `<svg class="${cls}"><use href="#i-${name}"/></svg>`;
const clamp = (v, a, b) => Math.max(a, Math.min(b, v));

function remain(used) { return used == null ? null : clamp(100 - used, 0, 100); }
function fmtShort(s) {
  if (s == null) return '-';
  s = Math.max(0, Math.floor(s));
  if (s >= 86400) { const d = Math.floor(s / 86400); const h = Math.floor((s % 86400) / 3600); return d + 'd ' + h + 'h'; }
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
  if (h > 0) return h + 'h' + String(m).padStart(2, '0') + 'm';
  return m + 'm' + String(s % 60).padStart(2, '0') + 's';
}
function fmtReset(s) { if (s == null) return '-'; return fmtShort(s) + ' 后重置'; }
function fmtTime(ts) { if (!ts) return '-'; return new Date(ts * 1000).toTimeString().slice(0, 8); }
function fmtDur(sec) { if (sec == null) return '—'; sec = Math.max(0, Math.floor(sec)); const h = Math.floor(sec / 3600), m = Math.floor(sec % 3600 / 60); return (h ? h + 'h ' : '') + m + 'm'; }
function fmtMs(ms) { if (ms == null) return '—'; return ms >= 1000 ? (ms / 1000).toFixed(1) + 's' : Math.round(ms) + 'ms'; }
function fmtExp(sec) { if (sec == null) return '—'; if (sec < 0) return '已过期'; const d = Math.floor(sec / 86400), h = Math.floor(sec % 86400 / 3600); return d + '天' + h + '时'; }
function fmtBytes(b) { if (b == null) return '—'; if (b >= 1048576) return (b / 1048576).toFixed(1) + ' MB'; if (b >= 1024) return (b / 1024).toFixed(1) + ' KB'; return b + ' B'; }
function fmtTok(n) { if (n == null) return '—'; if (n >= 1e6) return (n / 1e6).toFixed(2) + 'M'; if (n >= 1e3) return (n / 1e3).toFixed(1) + 'k'; return String(n); }
function nameOf(email) { return (email || '').split('@')[0]; }
function emailParts(email) {
  const em = String(email || '');
  const i = em.indexOf('@');
  return i > 0 ? { local: em.slice(0, i), domain: em.slice(i) } : { local: em, domain: '' };
}
function initials(email) {
  const n = nameOf(email).replace(/[^a-zA-Z0-9\u4e00-\u9fa5]/g, '');
  return (n.slice(0, 2) || '??').toUpperCase();
}

function toast(msg, tone='ok', ms=3000) {
  const t = $('toast');
  t.className = 'toast ' + tone;
  $('toastText').textContent = msg;
  t.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.remove('show'), ms);
}

/* ---------- status / sorting ---------- */
function weekRem(a) {
  const u = a && a.usage;
  if (!u || u.ok === false) return -1;
  const r = remain(u.usedWeek);
  return r == null ? -1 : r;
}
function orderedAccounts() {
  return (state.accounts || []).slice().sort((a, b) => (a.orderRank || 99) - (b.orderRank || 99) || (a.priority || 0) - (b.priority || 0));
}
function sortedAccounts() {
  if (listSort === 'order') return orderedAccounts();
  return (state.accounts || []).slice().sort((a, b) => weekRem(b) - weekRem(a) || (a.priority || 0) - (b.priority || 0));
}
function statusOf(a) {
  const u = a.usage || null;
  const hRem = u && u.ok !== false ? remain(u.used5h) : null;
  const wRem = u && u.ok !== false ? remain(u.usedWeek) : null;
  if (warmupBusy.has(a.email)) return { cls: 'violet', dot: 'violet', text: '预热中', sub: '' };
  if (a.expiresInSec != null && a.expiresInSec <= 0) return { cls: 'red', dot: 'red', text: '授权过期', sub: '需重新登录' };
  if (a.frozen) {
    const reason = String(a.frozenReason || '');
    const sub = a.nextProbeSec != null ? '探测 ' + fmtShort(a.nextProbeSec) + ' 后' : '等待探测';
    if (/配额|耗尽|limit|usage|week/i.test(reason)) return { cls: 'gray', dot: 'gray', text: wRem === 0 ? '周额度耗尽' : '额度耗尽', sub };
    if (/授权|401|登录|invalid|token/i.test(reason)) return { cls: 'red', dot: 'red', text: '授权失效', sub: '需重新登录' };
    return { cls: 'warn', dot: 'warn', text: '限流冷却', sub };
  }
  if (u && u.ok === false) return { cls: 'warn', dot: 'warn', text: '探测失败', sub: '稍后重试' };
  if (!u) return { cls: 'blue', dot: 'blue', text: '探测中', sub: '' };
  if (wRem === 0) return { cls: 'gray', dot: 'gray', text: '周额度耗尽', sub: fmtShort(u.resetWeekSec) + ' 后重置' };
  if (hRem === 0) return { cls: 'gray', dot: 'gray', text: '额度耗尽', sub: fmtShort(u.reset5hSec) + ' 后重置' };
  if (a.expiresInSec != null && a.expiresInSec < 86400) return { cls: 'warn', dot: 'warn', text: '即将过期', sub: fmtExp(a.expiresInSec) };
  return { cls: 'ok', dot: '', text: '可用', sub: '' };
}
function qMeta(u) {
  if (!u) return { cls: 'na', txt: '探测中' };
  if (u.ok === false) return { cls: 'na', txt: '失败' };
  const r = remain(u.used5h);
  if (r == null) return { cls: 'na', txt: '—' };
  return { cls: r <= 10 ? 'bad' : r <= 40 ? 'warn' : 'ok', txt: r + '%' };
}
function qMetaWeek(u) {
  if (!u || u.ok === false) return { cls: 'na', txt: '—' };
  const r = remain(u.usedWeek);
  if (r == null) return { cls: 'na', txt: '—' };
  return { cls: r <= 10 ? 'bad' : r <= 25 ? 'warn' : 'ok', txt: r + '%' };
}

/* ---------- pinned banner ---------- */
function renderPinned() {
  const host = $('pinnedHost');
  const pinned = state.pinned ? state.accounts.find(a => a.email === state.pinned) : null;
  if (!state.pinned || !pinned) {
    const who = state.pinned && !pinned
      ? `<div class="pin-info"><div class="pin-title">固定账号 <span class="who">${esc(state.pinned)}</span> 已不在号池</div></div>
         <div class="pin-actions"><button class="btn sm ghost" onclick="unpinAccount()">取消固定</button></div>`
      : '';
    host.innerHTML = who
      ? `<div class="pin-banner" style="border-color:var(--line);background:#FFFFFF"><div class="pin-icon" style="background:var(--panel-2);color:var(--muted);border-color:var(--line)">${icon('pin','ic lg')}</div>${who}</div>`
      : `<div class="pin-banner" style="border-color:var(--line-soft);background:#FFFFFF">
      <div class="pin-icon" style="background:var(--panel-2);color:var(--muted);border-color:var(--line)">${icon('layers','ic lg')}</div>
      <div class="pin-info"><div class="pin-title">未固定账号 · 按优先级轮询</div></div></div>`;
    return;
  }
  const u = pinned.usage || {};
  const q = qMeta(u);
  const rem = remain(u.used5h);
  const paused = !!pinned.frozen;
  host.innerHTML = `
    <div class="pin-banner ${paused ? 'paused' : ''}">
      <div class="pin-icon">${icon(paused ? 'snow' : 'pin', 'ic lg')}</div>
      <div class="pin-info">
        <div class="pin-title">${paused ? '固定账号冻结' : '固定消耗'}
          <span class="who">${esc(pinned.email)}</span>
          <span class="chip ${paused ? 'amber' : 'blue'}">${paused ? icon('snow','ic') + '冻结中' : icon('pin','ic') + '优先消耗'}</span>
        </div>
        ${paused ? '<div class="pin-desc">已由其他账号兜底，恢复后自动切回</div>' : ''}
      </div>
      <div class="pin-quota">
        <div class="row"><span>5h 余量 <b style="${rem === 0 ? 'color:var(--muted);font-family:var(--sans)' : ''}">${rem == null ? '—' : rem === 0 ? '额度耗尽' : rem + '%'}</b></span><span>${fmtShort(u.reset5hSec)} 后重置</span></div>
        <div class="q-bar"><i class="${rem === 0 ? 'gray' : q.cls}" style="width:${rem == null ? 0 : rem}%"></i></div>
      </div>
      <div class="pin-actions">
        <button class="btn sm ghost" onclick="unpinAccount()">取消固定</button>
      </div>
    </div>`;
}

/* ---------- alerts ---------- */
function alertClose(key) {
  return `<button class="alert-close" aria-label="关闭告警" title="关闭（刷新页面后恢复）" onclick="dismissAlert('${esc(key)}')">${icon('x','ic')}</button>`;
}
function renderAlerts() {
  const host = $('alertHost');
  const parts = [];
  const frozen = state.accounts.filter(a => a.frozen);
  if (frozen.length) {
    const key = 'frozen|' + frozen.map(a => a.email).sort().join(',');
    if (!dismissedAlerts.has(key)) {
      const items = frozen.map(a =>
        `<b>${esc(nameOf(a.email))}</b>（${a.nextProbeSec != null ? '探测 ' + fmtShort(a.nextProbeSec) + ' 后' : '等待探测'}）`
      ).join('、');
      parts.push(`<div class="alert" role="status">${icon('snow','ic')}
        <div><b>${frozen.length} 个账号冻结：</b>${items}<button class="alert-link" onclick="focusLogs('fail')">查看日志</button></div>${alertClose(key)}</div>`);
    }
  }
  const rl = state.reloginAccounts || [], exp = state.expiredAccounts || [], dual = state.dualHold || [];
  if (rl.length || exp.length) {
    const key = 'accounts|' + [...rl.map(a => a.email), ...exp.map(a => a.email)].sort().join(',');
    if (!dismissedAlerts.has(key)) {
      const bits = [];
      if (rl.length) bits.push('授权失效：' + rl.map(a => `<b>${esc(nameOf(a.email))}</b>`).join('、') + '（需重新登录）');
      if (exp.length) bits.push('Token 过期：' + exp.map(a => `<b>${esc(nameOf(a.email))}</b>`).join('、'));
      parts.push(`<div class="alert red" role="status">${icon('info','ic')}
        <div>${rl.length + exp.length} 个账号已剔除：${bits.join(' · ')}<span style="opacity:.75;margin-left:6px">重新登录后点「刷新号池」</span></div>${alertClose(key)}</div>`);
    }
  }
  if (dual.length) {
    const key = 'dual|' + dual.slice().sort().join(',');
    if (!dismissedAlerts.has(key)) {
      parts.push(`<div class="alert" role="status">${icon('info','ic')}
        <div><b>双向登录冲突：</b>${dual.map(e => `<b>${esc(nameOf(e))}</b>`).join('、')}<span style="opacity:.75;margin-left:6px">桌面端与号池共用 refresh token，桌面端退出该号或禁用后点「刷新号池」</span></div>${alertClose(key)}</div>`);
    }
  }
  if (state.accountsError && !dismissedAlerts.has('err|' + state.accountsError)) {
    parts.push(`<div class="alert red" role="status">${icon('info','ic')}<div>账号库读取失败：${esc(state.accountsError)}</div>${alertClose('err|' + state.accountsError)}</div>`);
  }
  host.innerHTML = parts.join('');
}

/* ---------- KPI ---------- */
function calcStats() {
  const accs = state.accounts || [], evs = state.events || [];
  const frozen = accs.filter(a => a.frozen).length;
  const okEv = evs.filter(e => e.status === 200).length;
  const avg = evs.length ? evs.reduce((s, e) => s + (e.durMs || 0), 0) / evs.length : 0;
  const avgT = evs.length ? evs.reduce((s, e) => s + (e.ttfbMs || 0), 0) / evs.length : 0;
  return { usable: accs.length - frozen, total: accs.length, frozen, okEv, evTotal: evs.length, okRate: evs.length ? Math.round(okEv / evs.length * 100) : 0, avg, avgT };
}
/* Cumulative token usage comes from the proxy's persisted usage_stats.json,
   NOT from the in-memory event buffer (which only holds the last 250 requests and resets on restart). */
function cumStats() {
  const s = state.usageStats || {};
  const tot = s.total || {}, td = s.today || {};
  const tin = tot.tokensIn || 0, tout = tot.tokensOut || 0;
  const cached = tot.tokensCached || 0;
  return {
    total: tot.tokensTotal != null ? tot.tokensTotal : tin + tout,
    today: td.tokensTotal != null ? td.tokensTotal : (td.tokensIn || 0) + (td.tokensOut || 0),
    requests: tot.requests || 0, todayRequests: td.requests || 0,
    cacheRate: tin ? Math.round(cached / tin * 1000) / 10 : 0,
    days: (s.days || []).length,
  };
}
function renderKpis() {
  const st = calcStats();
  const cs = cumStats();
  const pinned = state.pinned ? state.accounts.find(a => a.email === state.pinned) : null;
  const pu = pinned && pinned.usage || {};
  const prem = remain(pu.used5h);
  const segs = orderedAccounts().map(a => `<i class="${a.frozen ? (remain((a.usage || {}).used5h) === 0 || remain((a.usage || {}).usedWeek) === 0 ? 'ex' : 'fr') : 'ok'}"></i>`).join('');
  $('kpiHost').innerHTML = `
    <div class="kpi accent-line">
      <div class="k-label">${icon('users')}可用账号</div>
      <div class="k-val">${st.usable}<small>/ ${st.total}</small></div>
      <div class="seg" aria-hidden="true">${segs}</div>
      <div class="k-sub">${st.frozen ? st.frozen + ' 个冻结' : '全部可用'}</div>
    </div>
    <div class="kpi blue-line">
      <div class="k-label">${icon('pin')}固定消耗</div>
      <div class="k-val" style="font-family:var(--sans);font-size:17px;letter-spacing:0">${pinned ? esc(nameOf(pinned.email)) : '未固定'}</div>
      <div class="k-sub">${pinned
        ? (pinned.frozen ? '冻结 · 已兜底' : prem == null ? '探测中' : prem === 0 ? '额度耗尽' : `5h 余量 <b>${prem}%</b>`)
        : '按优先级轮询'}</div>
    </div>
    <div class="kpi">
      <div class="k-label">${icon('activity')}请求成功率</div>
      <div class="k-val" style="color:${st.okRate >= 95 ? '#15803D' : st.okRate >= 80 ? '#D97706' : '#DC2626'}">${st.okRate}<small>%</small></div>
      <div class="k-sub"><b>${st.okEv}</b> / ${st.evTotal} 成功 · 近 ${st.evTotal} 条</div>
    </div>
    <div class="kpi">
      <div class="k-label">${icon('clock')}平均耗时</div>
      <div class="k-val">${fmtMs(st.avg)}</div>
      <div class="k-sub">首字节 <b>${fmtMs(st.avgT)}</b></div>
    </div>
    <div class="kpi">
      <div class="k-label">${icon('coins')}累计 Token</div>
      <div class="k-val">${fmtTok(cs.total)}</div>
      <div class="k-sub">今日 <b>${fmtTok(cs.today)}</b> · 缓存命中 <b>${cs.cacheRate}%</b></div>
    </div>`;
}

function renderStats() {
  const host = $('usageHost');
  if (!host) return;
  const s = state.usageStats || {};
  const t = s.today || {}, tot = s.total || {};
  const days = s.days || [];
  const pad = n => String(n).padStart(2, '0');
  const key = dt => dt.getFullYear() + '-' + pad(dt.getMonth() + 1) + '-' + pad(dt.getDate());
  const byDate = {};
  days.forEach(d => { byDate[d.date] = d; });
  const today = new Date(); today.setHours(12, 0, 0, 0);
  const start = new Date(today); start.setDate(start.getDate() - start.getDay() - 25 * 7); // Sunday, 26 weeks ago
  const vmax = Math.max(1, ...days.map(d => d.tokensTotal != null ? d.tokensTotal : (d.tokensIn || 0) + (d.tokensOut || 0)));
  const lv = v => v <= 0 ? 0 : v <= vmax * 0.25 ? 1 : v <= vmax * 0.5 ? 2 : v <= vmax * 0.75 ? 3 : 4;
  const MON = ['1月','2月','3月','4月','5月','6月','7月','8月','9月','10月','11月','12月'];
  let months = '', cells = '', prevM = -1;
  for (let w = 0; w < 26; w++) {
    const col = new Date(start); col.setDate(start.getDate() + w * 7);
    const m = col.getMonth();
    months += `<span>${m !== prevM ? MON[m] : ''}</span>`;
    prevM = m;
    for (let r = 0; r < 7; r++) {
      const dt = new Date(col); dt.setDate(col.getDate() + r);
      if (dt > today) { cells += '<i class="fut"></i>'; continue; }
      const k = key(dt), d = byDate[k];
      const v = d ? (d.tokensTotal != null ? d.tokensTotal : (d.tokensIn || 0) + (d.tokensOut || 0)) : 0;
      cells += `<i class="l${lv(v)}" title="${k} · ${fmtTok(v)} tokens · ${d ? (d.requests || 0) : 0} 次请求"></i>`;
    }
  }
  const totTok = tot.tokensTotal != null ? tot.tokensTotal : (tot.tokensIn || 0) + (tot.tokensOut || 0);
  const todayTok = t.tokensTotal != null ? t.tokensTotal : (t.tokensIn || 0) + (t.tokensOut || 0);
  const mTot = s.modelTotals || {};
  const modelRows = Object.keys(mTot)
    .map(k => ({ k, v: mTot[k] || {} }))
    .sort((a, b) => (b.v.tokensTotal || 0) - (a.v.tokensTotal || 0))
    .slice(0, 5)
    .map(({ k, v }) => `<div class="u-row sub"><span class="mono">${esc(k)}</span><b>${fmtTok(v.tokensTotal || 0)}</b></div>`)
    .join('');
  host.innerHTML = `
    <div class="usage-sum">
      <div class="u-row big"><span>累计 tokens</span><b>${fmtTok(totTok)}</b></div>
      <div class="u-row"><span>今日 tokens</span><b>${fmtTok(todayTok)}</b></div>
      <div class="u-row"><span>今日请求</span><b>${t.requests || 0}</b></div>
      <div class="u-row"><span>成功 / 失败</span><b>${t.ok || 0} / ${t.fail || 0}</b></div>
      <div class="u-row"><span>今日输入</span><b>${fmtTok(t.tokensIn || 0)}</b></div>
      <div class="u-row"><span>今日输出</span><b>${fmtTok(t.tokensOut || 0)}</b></div>
      <div class="u-row"><span>缓存命中</span><b>${fmtTok(t.tokensCached || 0)}</b></div>
      <div class="u-row total"><span>累计输入 / 输出</span><b>${fmtTok(tot.tokensIn || 0)} / ${fmtTok(tot.tokensOut || 0)}</b></div>
      <div class="u-row total"><span>累计请求</span><b>${tot.requests || 0}</b></div>
      ${modelRows ? `<div class="u-row total"><span>按模型累计</span><b></b></div>${modelRows}` : ''}
    </div>
    <div class="usage-cal"><div class="cal-inner">
      <div class="cal-months">${months}</div>
      <div class="cal-grid">${cells}</div>
      <div class="cal-foot">少 <i style="background:#EBEDF0"></i><i style="background:#9BE9A8"></i><i style="background:#40C463"></i><i style="background:#30A14E"></i><i style="background:#216E39"></i> 多 · 近 26 周 · 悬停查看当日用量</div>
    </div></div>`;
}

/* ---------- accounts ---------- */
function quotalBlock(kind, u) {
  const is5 = kind === '5h';
  const m = is5 ? qMeta(u) : qMetaWeek(u);
  const used = is5 ? u?.used5h : u?.usedWeek;
  const reset = is5 ? u?.reset5hSec : u?.resetWeekSec;
  const rem = remain(used);
  if (rem == null) {
    return `<div class="quota ${is5 ? '' : 'week'}">
      <div class="q-top"><span class="q-label">${is5 ? '5h' : '周'}</span><span class="q-val na">${m.txt}</span></div>
      <div class="q-bar"><i class="ok" style="width:0%"></i></div>
    </div>`;
  }
  if (rem === 0) {
    return `<div class="quota ${is5 ? '' : 'week'}" title="已用 100%${reset != null ? ' · ' + fmtReset(reset) : ''}">
      <div class="q-top"><span class="q-label">${is5 ? '5h' : '周'}</span><span class="q-val zero">额度耗尽</span></div>
      <div class="q-bar"><i class="gray" style="width:0%"></i></div>
      <div class="q-sub"><b>${reset != null ? fmtShort(reset) + ' 后重置' : '—'}</b></div>
    </div>`;
  }
  return `<div class="quota ${is5 ? '' : 'week'}" title="剩余 ${rem}%（已用 ${used}%）${reset != null ? ' · ' + fmtReset(reset) : ''}">
    <div class="q-top"><span class="q-label">${is5 ? '5h' : '周'}</span><span class="q-val ${m.cls}">${rem}%</span></div>
    <div class="q-bar"><i class="${m.cls}" style="width:${rem}%"></i></div>
    <div class="q-sub"><b>${reset != null ? fmtShort(reset) + ' 后重置' : '—'}</b></div>
  </div>`;
}
function setSort(s) { if (listSort === s || !state) return; listSort = s; render(); }

async function toggleOrderMode() {
  if (!state || !state.orderMode) return;
  const want = state.orderMode === 'fill' ? 'rr' : 'fill';
  try {
    const r = await fetch('/api/order', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ mode: want }), cache: 'no-store' });
    const j = await r.json();
    if (!j.ok) toast('切换失败：' + (j.error || ('HTTP ' + r.status)), 'bad', 4200);
    else toast(want === 'fill' ? '已切换：顺位模式（第 1 顺位优先）' : '已切换：轮询模式', 'ok');
  } catch (e) {
    toast('切换失败：' + e.message, 'bad', 4200);
  }
  await refresh();
}

async function moveAccount(email, dir) {
  const list = orderedAccounts().map(a => a.email);
  const i = list.indexOf(email), j = i + dir;
  if (i < 0 || j < 0 || j >= list.length) return;
  [list[i], list[j]] = [list[j], list[i]];
  try {
    const r = await fetch('/api/order', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ order: list }), cache: 'no-store' });
    const jn = await r.json();
    if (!jn.ok) toast('调整失败：' + (jn.error || ('HTTP ' + r.status)), 'bad', 4200);
    else toast(`已调整：${nameOf(email)} → 顺位 #${j + 1}`, 'ok');
  } catch (e) {
    toast('调整失败：' + e.message, 'bad', 4200);
  }
  await refresh();
}

function editRank(email) {
  editingRank = { email };
  renderAccounts();
  const el = $('rankInput');
  if (el && el.focus) { el.focus(); if (el.select) el.select(); }
}
function rankKey(e) {
  if (e.key === 'Enter') { e.preventDefault(); commitRank(); }
  else if (e.key === 'Escape') { e.preventDefault(); editingRank = null; renderAccounts(); }
}
async function commitRank() {
  if (!editingRank || rankCommitting) return;
  const email = editingRank.email;
  const el = $('rankInput');
  const total = (state.accounts || []).length;
  const raw = el ? String(el.value).trim() : '';
  const want = raw === '' ? NaN : parseInt(raw, 10);
  editingRank = null;
  if (!Number.isFinite(want) || want < 1 || want > total) {
    renderAccounts();
    toast(`顺位范围 1 ~ ${total}`, 'bad', 2600);
    return;
  }
  const list = orderedAccounts().map(a => a.email);
  const from = list.indexOf(email), to = want - 1;
  if (from < 0 || from === to) { renderAccounts(); return; }
  list.splice(from, 1);
  list.splice(to, 0, email);
  rankCommitting = true;
  try {
    const r = await fetch('/api/order', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ order: list }), cache: 'no-store' });
    const j = await r.json();
    if (!j.ok) toast('调整失败：' + (j.error || ('HTTP ' + r.status)), 'bad', 4200);
    else toast(`已调整：${nameOf(email)} → 顺位 #${to + 1}`, 'ok');
  } catch (e) {
    toast('调整失败：' + e.message, 'bad', 4200);
  }
  rankCommitting = false;
  await refresh();
}

function renderAccounts() {
  const accs = sortedAccounts();
  const ranks = orderedAccounts();
  $('acctCount').textContent = accs.length + ' 个账号';
  $('sbFrozen').textContent = accs.filter(a => a.frozen).length;
  $('acctHost').innerHTML = accs.map(a => {
    const oi = ranks.findIndex(x => x.email === a.email);
    const rank = a.orderRank || (oi + 1);
    const isFirst = oi <= 0, isLast = oi >= ranks.length - 1;
    const u = a.usage || {};
    const p = emailParts(a.email);
    const isPinned = !!a.pinned || a.email === state.pinned;
    const frozen = !!a.frozen;
    const sticky = !!a.sticky;
    const wm = a.warmup;
    const busy = warmupBusy.has(a.email);
    const tags = [];
    if (isPinned) tags.push(`<span class="chip blue">${icon('pin','ic')}固定消耗</span>`);
    const tu = a.tokensUsed;
    if (tu && (tu.tokensTotal || tu.tokensIn)) {
      const tt = tu.tokensTotal != null ? tu.tokensTotal : (tu.tokensIn || 0) + (tu.tokensOut || 0);
      tags.push(`<span class="tag accent" title="本机持久化累计 · ${tu.requests || 0} 次请求 · 输入 ${fmtTok(tu.tokensIn || 0)} / 输出 ${fmtTok(tu.tokensOut || 0)} · 缓存 ${fmtTok(tu.tokensCached || 0)}">${icon('coins','ic')}累计 ${fmtTok(tt)}</span>`);
    }
    if (sticky) tags.push(`<span class="tag violet">粘性会话</span>`);
    if (wm && wm.ok) tags.push(`<span class="tag violet" title="已预热 · ${wm.startedNow ? '本次开始计时' : '原窗口计时中'} · ${remain(wm.used5h) ?? '-'}% 余量">${icon('flame','ic')}已预热 ${fmtTime(wm.at)}</span>`);
    else if (wm && !wm.ok) tags.push(`<span class="tag amber" title="${esc(wm.error || '预热失败')}">${icon('flame','ic')}预热失败 ${fmtTime(wm.at)}</span>`);
    const stt = statusOf(a);
    const statusCell = `<div class="status-cell ${stt.cls}"><span class="main-state"><i class="dot ${stt.dot}"></i>${stt.text}</span>${stt.sub ? `<span class="sub">${stt.sub}</span>` : ''}</div>`;
    const actionBtns = `
      <button class="btn sm ghost" onclick="warmupAccount('${esc(a.email)}', this)" ${frozen || busy ? 'disabled' : ''} title="${frozen ? '冻结中' : busy ? '预热中' : '用该账号发一条极小请求激活 5h 窗口'}">${icon('flame','ic sm')}${busy ? '预热中' : '预热'}</button>
      ${isPinned
        ? `<button class="btn sm pin-active" onclick="unpinAccount()" title="取消固定">${icon('pin','ic sm')}取消固定</button>`
        : `<button class="btn sm" onclick="pinAccount('${esc(a.email)}')" title="固定为优先消耗账号">${icon('pin','ic sm')}固定</button>`}`;
    return `<article class="acct-card ${frozen ? 'frozen' : ''} ${isPinned ? 'is-pinned' : ''}">
      <div class="cell-order">
        <button class="ord-btn" onclick="moveAccount('${esc(a.email)}', -1)" ${isFirst ? 'disabled' : ''} aria-label="顺位前移" title="顺位前移">${icon('up','ic sm')}</button>
        <button class="ord-btn" onclick="moveAccount('${esc(a.email)}', 1)" ${isLast ? 'disabled' : ''} aria-label="顺位后移" title="顺位后移">${icon('down','ic sm')}</button>
      </div>
      <div class="acct-id">
        <span class="avatar" aria-hidden="true">${esc(initials(a.email))}</span>
        <div class="acct-text">
          <div class="acct-name">${editingRank && editingRank.email === a.email
              ? `<input class="rank-input" id="rankInput" type="number" min="1" max="${ranks.length}" value="${rank}" onkeydown="rankKey(event)" onblur="commitRank()" aria-label="消耗顺位" title="输入 1~${ranks.length} 后回车保存">`
              : `<button type="button" class="acct-rank" onclick="editRank('${esc(a.email)}')" title="消耗顺位 #${rank}${isPinned ? ' · 固定账号优先' : ''} · 点击编辑（DB P${esc(a.priority)}）">#${rank}</button>`}${esc(p.local)}${p.domain ? `<span class="domain">${esc(p.domain)}</span>` : ''}</div>
          <div class="acct-tags">${tags.join('')}</div>
        </div>
      </div>
      <div class="cell-status">${statusCell}</div>
      <div class="cell-5h">${quotalBlock('5h', u)}</div>
      <div class="cell-week">${quotalBlock('week', u)}</div>
      <div class="cell-token token-cell">${fmtExp(a.expiresInSec)}</div>
      <div class="cell-metrics metrics">
        <span class="metric"><span class="n">${a.hits ?? 0}</span><span class="l">命中</span></span>
        <span class="metric good"><span class="n">${a.ok ?? 0}</span><span class="l">成功</span></span>
        <span class="metric warn"><span class="n">${a.rot ?? 0}</span><span class="l">换号</span></span>
      </div>
      <div class="cell-actions acct-actions">${actionBtns}</div>
    </article>`;
  }).join('') || `<div class="empty-row" style="padding:26px;text-align:center;color:var(--muted)">暂无账号</div>`;
}

/* ---------- logs ---------- */
function chipCounts() {
  const evs = state.events || [];
  return {
    all: evs.length,
    ok: evs.filter(e => e.status === 200).length,
    fail: evs.filter(e => e.status !== 200).length,
    rot: evs.filter(e => e.rotated).length,
    warmup: evs.filter(e => e.warmup).length,
  };
}
function renderChips() {
  const c = chipCounts();
  const defs = [['all', '全部', c.all], ['ok', '成功', c.ok], ['fail', '失败', c.fail], ['rot', '换号', c.rot], ['warmup', '预热', c.warmup]];
  $('statusChips').innerHTML = defs.map(([k, label, n]) =>
    `<button class="fchip" aria-pressed="${fStatus === k}" onclick="focusLogs('${k}')">${label}<span class="num">${n}</span></button>`).join('');
  const sel = $('acctSelect');
  const cur = fAcct;
  const emails = [...new Set((state.accounts || []).map(a => a.email).concat((state.events || []).map(e => e.account)).filter(Boolean))];
  const sig = emails.join('\n');
  if (sel.dataset.sig !== sig) {
    sel.innerHTML = `<option value="all">全部账号</option>` + emails.map(em => `<option value="${esc(em)}">${esc(nameOf(em) || em)}</option>`).join('');
    sel.dataset.sig = sig;
  }
  sel.value = emails.includes(cur) || cur === 'all' ? cur : 'all';
  if (sel.value !== cur) fAcct = sel.value;
}
function focusLogs(status) {
  fStatus = status;
  renderLogs();
  $('logs').scrollIntoView({ behavior: 'smooth', block: 'start' });
}
function renderLogs() {
  renderChips();
  const evs = state.events || [];
  const filtered = evs.filter(e => {
    if (fStatus === 'ok' && e.status !== 200) return false;
    if (fStatus === 'fail' && e.status === 200) return false;
    if (fStatus === 'rot' && !e.rotated) return false;
    if (fStatus === 'warmup' && !e.warmup) return false;
    if (fAcct !== 'all' && e.account !== fAcct) return false;
    if (fText.trim()) {
      const hay = (JSON.stringify(e) || '').toLowerCase();
      if (!hay.includes(fText.trim().toLowerCase())) return false;
    }
    return true;
  });
  const maxDur = Math.max(1, ...evs.map(e => e.durMs || 0));
  $('logCount').textContent = `${evs.length} 条`;
  $('evHost').innerHTML = filtered.map(e => {
    const ok = e.status === 200;
    const statusCls = ok ? 'state-200' : e.status === 429 ? 'state-warn' : 'state-bad';
    const paramTags = [];
    if (e.warmup) paramTags.push('<span class="tag violet">' + icon('flame','ic') + '预热</span>');
    else if (e.persistent) paramTags.push('<span class="tag blue">persistent</span>');
    if (e.effort) paramTags.push(`<span class="tag">${esc(e.effort)}</span>`);
    if (e.context) paramTags.push(`<span class="tag">context:${esc(e.context)}</span>`);
    const remarks = [];
    if (e.rotated && e.attempts && e.attempts.length > 1) {
      remarks.push(e.attempts.slice(0, -1).map(at => `<span class="tag amber">${icon('refresh','ic')}${esc(nameOf(at.email || ''))} ${esc(at.status)}</span>`).join(' '));
    }
    if (e.frozenSkips && e.frozenSkips.includes('ALL_FROZEN_FALLBACK')) remarks.push('<span class="tag red">全部冻结·兜底</span>');
    if (e.error) remarks.push(`<span class="tag red" title="${esc(e.error)}">${esc(String(e.error).slice(0, 60))}</span>`);
    const sess = (e.session || '').replace(/^(h:|b:)/, '').slice(0, 10);
    const tok = e.tokens ? `${fmtTok(e.tokens.input)} / ${fmtTok(e.tokens.output)} / ${fmtTok(e.tokens.cached ?? (e.tokens.input || 0))}` : '<span class="cell-faint">—</span>';
    return `<tr>
      <td class="ev-id">${e.id ?? '-'}</td>
      <td><span class="ev-time">${fmtTime(e.ts)}${sess ? `<span class="sess">${esc(sess)}</span>` : ''}</span></td>
      <td><span class="model-tag">${esc(e.model || '—')}</span></td>
      <td>${e.account ? `<span class="mono">${esc(nameOf(e.account))}</span>` : '<span class="cell-faint">—</span>'}</td>
      <td class="mono ${statusCls}">${esc(e.status ?? '—')}</td>
      <td><div class="tags-cell">${paramTags.join('') || '<span class="cell-faint">—</span>'}</div></td>
      <td class="num"><div class="dur-cell"><span class="dur-bar"><i style="width:${Math.max(6, Math.round((e.durMs || 0) / maxDur * 100))}%"></i></span><span>${fmtMs(e.durMs)}</span></div></td>
      <td class="num mono">${tok}</td>
      <td class="num mono">${fmtBytes(e.bytes)}</td>
      <td><div class="tags-cell">${remarks.join(' ') || '<span class="cell-faint">—</span>'}</div></td>
    </tr>`;
  }).join('') || `<tr class="empty-row"><td colspan="10">没有匹配的请求日志</td></tr>`;
  $('logFoot').textContent = `显示 ${filtered.length} / ${evs.length} 条`;
}

/* ---------- render all ---------- */
function setConn(ok) {
  const d = $('connDot');
  if (d) d.className = 'dot' + (ok ? '' : ' off');
  const s = $('connState');
  if (s) s.textContent = ok ? '在线' : '离线';
}
/* desktop app bridge: gateway row in the sidebar footer (only shown when driven by the app shell) */
window.__cpSetGw = function (text, level, port) {
  const row = $('gwRow'); if (!row) return;
  row.style.display = '';
  const st = $('gwState'); if (st) st.textContent = text;
  const pt = $('gwPort'); if (pt && port) pt.textContent = port;
  const d = $('gwDot');
  if (d) d.className = 'dot ' + (level === 'ok' ? '' : level === 'warn' ? 'warn' : level === 'info' ? 'blue' : 'red');
};
function render() {
  if (!state) return;
  renderPinned();
  renderAlerts();
  renderKpis();
  renderStats();
  renderAccounts();
  renderLogs();
  const _lp = String(state.listen || '').split(':').pop();
  if (_lp) { const cp = $('connPort'); if (cp) cp.textContent = _lp; }
  $('sbUptime').textContent = '已运行 ' + fmtDur(state.uptimeSec);
  $('sbVer').textContent = 'v' + esc(state.version || '');
  $('snapTime').textContent = new Date(lastTs || Date.now()).toTimeString().slice(0, 8);
  $('sortWeek').setAttribute('aria-pressed', String(listSort === 'week'));
  $('sortOrder').setAttribute('aria-pressed', String(listSort === 'order'));
  const fill = state.orderMode === 'fill';
  const mb = $('modeBtn');
  mb.textContent = fill ? '消耗：顺位' : '消耗：轮询';
  mb.classList.toggle('mode-on', fill);
  mb.title = fill ? '顺位模式：始终先用第 1 顺位，冻结/失败才顺延；点击切换为轮询' : '轮询模式：每次请求顺位起点后移一位；点击切换为顺位模式';
}

async function refresh() {
  try {
    const r = await fetch('/api/state', { cache: 'no-store' });
    if (!r.ok) throw new Error('HTTP ' + r.status);
    state = await r.json();
    lastTs = Date.now();
    setConn(true);
    render();
  } catch (e) {
    setConn(false);
    $('snapTime').textContent = '离线';
  }
}

/* ---------- actions ---------- */
async function setPinRequest(account) {
  try {
    const r = await fetch('/api/pin', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ account: account || '' }), cache: 'no-store' });
    const j = await r.json();
    if (!j.ok) {
      toast('固定失败：' + (j.error || ('HTTP ' + r.status)), 'bad', 4200);
    } else if (j.pinned) {
      const a = state && state.accounts.find(x => x.email === j.pinned);
      toast(a && a.frozen ? `已固定：${nameOf(j.pinned)}（冻结中，已兜底）` : `已固定：${nameOf(j.pinned)}`, 'ok');
    } else {
      toast('已取消固定', 'ok');
    }
  } catch (e) {
    toast('固定失败：' + e.message, 'bad', 4200);
  }
  await refresh();
}
function pinAccount(email) { setPinRequest(email); }
function unpinAccount() { setPinRequest(''); }

async function warmupAccount(email, btn) {
  if (warmupBusy.has(email)) return;
  const a = state && state.accounts.find(x => x.email === email);
  if (a && a.frozen) { toast(`预热失败：${nameOf(email)} 已冻结`, 'bad'); return; }
  warmupBusy.add(email);
  render();
  try {
    const r = await fetch('/api/warmup', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ account: email }), cache: 'no-store' });
    const j = await r.json();
    const res = (j.results || [])[0];
    if (!j.ok || !res || !res.ok) {
      toast(`预热失败：${nameOf(email)} · ${(res && res.error) || j.error || ('HTTP ' + r.status)}`, 'bad', 5200);
    } else {
      const u = res.usage || {};
      toast(`预热完成 · ${nameOf(email)} · ${res.startedNow ? '5h 计时开始' : '原窗口计时中'}（${fmtShort(u.reset5hSec)} 后重置）`, 'ok', 4200);
    }
  } catch (e) {
    toast('预热失败：' + e.message, 'bad', 5200);
  }
  warmupBusy.delete(email);
  await refresh();
}

async function refreshPool(btn) {
  if (btn) { btn.disabled = true; btn.classList.add('loading'); }
  try {
    const r = await fetch('/api/refresh', { method: 'POST', cache: 'no-store' });
    const j = await r.json();
    if (!j.ok) {
      toast('刷新失败：' + (j.error || ('HTTP ' + r.status)), 'bad', 5200);
    } else {
      const bits = [`${(j.accounts || []).length} 个账号`];
      if (j.added && j.added.length) bits.push('新增 ' + j.added.length);
      if (j.removed && j.removed.length) bits.push('移出 ' + j.removed.length);
      if (j.expired && j.expired.length) bits.push('过期 ' + j.expired.length);
      toast('已刷新 · ' + bits.join(' · '), 'ok', 4200);
    }
  } catch (e) {
    toast('刷新失败：' + e.message, 'bad', 5200);
  }
  if (btn) { btn.disabled = false; btn.classList.remove('loading'); }
  await refresh();
}

document.addEventListener('keydown', e => {
  if (e.key === 'Escape') $('sidebar').classList.remove('open');
});
document.querySelectorAll('.nav a[data-nav]').forEach(a => {
  a.addEventListener('click', () => {
    document.querySelectorAll('.nav a').forEach(x => x.classList.remove('active'));
    a.classList.add('active');
    $('sidebar').classList.remove('open');
  });
});

refresh();
setInterval(() => { if (!document.hidden) refresh(); }, 2000);
</script>
</body>
</html>
"""


if __name__ == "__main__":
    print(f"codex-pool-proxy v{VERSION} listening on http://{LISTEN_HOST}:{LISTEN_PORT} "
          f"(dashboard: http://{LISTEN_HOST}:{LISTEN_PORT}/ ; upstream={UPSTREAM_HOST}{UPSTREAM_PREFIX}; "
          f"egress_proxy={OUTBOUND_PROXY}; usage_interval={USAGE_INTERVAL}s; freeze_probe={FREEZE_PROBE_INTERVAL}s)", flush=True)
    load_order()
    load_pin()
    stats_load()
    load_accounts(force=True)
    threading.Thread(target=usage_loop, daemon=True).start()
    threading.Thread(target=_stats_flush_loop, daemon=True).start()
    atexit.register(stats_flush_sync)
    try:
        srv = http.server.ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), Handler)
    except OSError as e:
        log(f"listen failed on {LISTEN_HOST}:{LISTEN_PORT}: {e}")
        stats_flush_sync()
        raise
    srv.daemon_threads = True
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stats_flush_sync()
