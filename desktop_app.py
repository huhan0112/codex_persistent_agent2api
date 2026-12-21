#!/usr/bin/env python3
"""Codex Pool desktop app: native Win32/GDI application (no browser, no web engine).

Double-click behaviour:
  - opens ONE native window showing the pool dashboard (accounts, quota, order, logs)
  - runs the Codex pool proxy (3070) in-process, or attaches to one already listening
  - starts Agent2API (3065) if it is not already running and agent2api.exe can be found
  - closing the window stops what this program started (pre-existing services are left alone)

Config: config.json next to the exe (see config.example.json) / env vars.
Runtime files (pinned_account.json, order.json, proxy.log) live next to the exe.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import os
import pathlib
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.request

FROZEN = getattr(sys, "frozen", False)
APP_DIR = os.path.dirname(os.path.abspath(sys.executable if FROZEN else __file__))
RES_DIR = getattr(sys, "_MEIPASS", APP_DIR)

# windowed exe has no stdout/stderr -> redirect logs to proxy.log next to the exe
if FROZEN or sys.stdout is None or sys.stderr is None:
    try:
        _lf = open(os.path.join(APP_DIR, "proxy.log"), "a", encoding="utf-8", buffering=1)
        sys.stdout = _lf
        sys.stderr = _lf
    except Exception:
        pass
if not FROZEN:
    sys.path.insert(0, APP_DIR)


def _log(msg: str) -> None:
    try:
        print(time.strftime("%H:%M:%S"), msg, flush=True)
    except Exception:
        pass


# ---------------------------------------------------------------- services config (reuse pool.py)
import pool  # noqa: E402

os.environ["PROXY_PORT"] = str(pool.PROXY_PORT)
os.environ["OUTBOUND_PROXY"] = pool.OUTBOUND_PROXY
if pool.NODE_DIR and pool.NODE_DIR.lower() not in os.environ.get("PATH", "").lower():
    os.environ["PATH"] = pool.NODE_DIR + os.pathsep + os.environ.get("PATH", "")

import proxy  # noqa: E402

proxy.NODE_DUMP = pathlib.Path(RES_DIR) / "dump_accounts.js"
proxy.PIN_FILE = pathlib.Path(APP_DIR) / "pinned_account.json"
proxy.ORDER_FILE = pathlib.Path(APP_DIR) / "order.json"
proxy.STATS_FILE = pathlib.Path(APP_DIR) / "usage_stats.json"
proxy.stats_load()

PROXY_PORT = proxy.LISTEN_PORT
GW_PORT = pool.GATEWAY_PORT
PROXY_URL = f"http://127.0.0.1:{PROXY_PORT}"
AGENT_TARGET = next(t for t in pool.TARGETS if t["port"] == GW_PORT)
AGENT_EXE = pool.AGENT2API_EXE
TITLE = "Codex Pool 号池控制台"
MUTEX_NAME = "Local\\CodexPoolDesktopApp_v1"

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
STOP = threading.Event()
PROXY_SERVER = None
PROXY_OWNED = False
AGENT_PROC = None
AGENT_STARTED_BY_US = False
HWND_MAIN = None
_cleaned = False
_mutex_handle = None

# shared between worker threads and the UI thread
STATUS = {
    "gateway": "启动中…",
    "gwLevel": "info",
    "proxyOk": False,
    "state": None,
    "err": "",
    "conn": False,
}


# ---------------------------------------------------------------- single instance
def _already_running() -> bool:
    global _mutex_handle
    if os.name != "nt":
        return False
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.restype = ctypes.c_void_p
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        h = k32.CreateMutexW(None, False, MUTEX_NAME)
        if h and ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            u32 = ctypes.WinDLL("user32", use_last_error=True)
            u32.FindWindowW.argtypes = [wt.LPCWSTR, wt.LPCWSTR]
            u32.FindWindowW.restype = wt.HWND
            u32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
            u32.SetForegroundWindow.argtypes = [wt.HWND]
            prev = u32.FindWindowW("CodexPoolAppWnd", None)
            if prev:
                u32.ShowWindow(prev, 9)
                u32.SetForegroundWindow(prev)
            return True
        _mutex_handle = h
    except Exception:
        pass
    return False


# ---------------------------------------------------------------- service helpers
def port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.6):
            return True
    except OSError:
        return False


def http_json(url: str, data: bytes | None = None, timeout: float = 3.0):
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers)
    with _OPENER.open(req, timeout=timeout) as r:
        return r.status, json.loads(r.read().decode("utf-8", "replace"))


def start_proxy_inprocess():
    proxy.load_order()
    proxy.load_pin()
    proxy.load_accounts(force=True)
    threading.Thread(target=proxy.usage_loop, daemon=True).start()
    # background flusher for the persisted cumulative token stats
    threading.Thread(target=proxy._stats_flush_loop, daemon=True).start()
    import http.server
    srv = http.server.ThreadingHTTPServer((proxy.LISTEN_HOST, proxy.LISTEN_PORT), proxy.Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    _log(f"proxy listening on http://127.0.0.1:{PROXY_PORT}")
    return srv


def spawn_agent() -> None:
    global AGENT_PROC, AGENT_STARTED_BY_US
    if not AGENT_EXE:
        return
    try:
        logf = open(os.path.join(APP_DIR, "agent2api-watchdog.log"), "ab")
        flags = 0
        if os.name == "nt":
            flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        AGENT_PROC = subprocess.Popen(
            [AGENT_EXE],
            cwd=os.path.dirname(AGENT_EXE),
            env=pool.CLEAN_ENV,
            stdin=subprocess.DEVNULL,
            stdout=logf,
            stderr=subprocess.STDOUT,
            creationflags=flags,
        )
        AGENT_STARTED_BY_US = True
        logf.close()
        try:
            pool.init_job()
            pool.assign_to_job(AGENT_PROC)
        except Exception:
            pass
        _log(f"agent2api started pid={AGENT_PROC.pid}")
    except Exception as e:
        _log(f"agent2api start failed: {e}")


def post_ui(msg: int) -> None:
    h = HWND_MAIN
    if h:
        try:
            user32.PostMessageW(h, msg, 0, 0)
        except Exception:
            pass


def services_thread() -> None:
    """Starts/attaches proxy, supervises Agent2API, polls /api/state."""
    global PROXY_SERVER, PROXY_OWNED
    started_at = time.time()
    try:
        if port_open(PROXY_PORT):
            PROXY_OWNED = False
            _log(f"port {PROXY_PORT} already in use -> attach to existing proxy")
        else:
            PROXY_SERVER = start_proxy_inprocess()
            PROXY_OWNED = True
    except Exception as e:
        STATUS["err"] = f"{type(e).__name__}: {e}"
        _log(f"proxy start failed: {STATUS['err']}")
    if not STATUS["err"]:
        ok = False
        deadline = time.time() + 20
        while time.time() < deadline and not STOP.is_set():
            try:
                st, _ = http_json(PROXY_URL + "/health", timeout=1.5)
                if st == 200:
                    ok = True
                    break
            except Exception:
                pass
            time.sleep(0.25)
        if not ok:
            STATUS["err"] = "号池代理启动超时"
    post_ui(WM_APP_STATE)

    agent_fails = 0
    agent_next_try = 0.0
    while not STOP.is_set():
        # ---- Agent2API gateway supervision
        try:
            st = pool.http_ok(AGENT_TARGET)
        except Exception:
            st = "down"
        if st in ("up", "resp", "slow"):
            agent_fails = 0
            STATUS["gateway"] = "在线"
            STATUS["gwLevel"] = "ok"
        else:
            agent_fails += 1
            STATUS["gwLevel"] = "warn"
            if AGENT_EXE:
                alive = AGENT_PROC is not None and AGENT_PROC.poll() is None
                if agent_fails < 2:
                    STATUS["gateway"] = "离线"
                elif alive or time.time() < agent_next_try:
                    STATUS["gateway"] = "离线 · 启动中…"
                else:
                    STATUS["gateway"] = "离线 · 正在拉起…"
                if agent_fails >= 2 and not alive and time.time() >= agent_next_try:
                    spawn_agent()
                    agent_next_try = time.time() + 12
            else:
                STATUS["gateway"] = "未找到 agent2api.exe"
        # ---- proxy state
        try:
            _, d = http_json(PROXY_URL + "/api/state", timeout=2.5)
            STATUS["state"] = d
            STATUS["conn"] = True
            STATUS["proxyOk"] = True
        except Exception:
            STATUS["conn"] = False
            if PROXY_OWNED and time.time() - started_at < 20 and not STATUS["err"]:
                pass
            else:
                STATUS["proxyOk"] = False
        post_ui(WM_APP_STATE)
        STOP.wait(1.5)


def cleanup() -> None:
    global AGENT_PROC, _cleaned
    if _cleaned:
        return
    _cleaned = True
    STOP.set()
    try:
        if AGENT_STARTED_BY_US and AGENT_PROC is not None and AGENT_PROC.poll() is None:
            _log(f"stopping agent2api pid={AGENT_PROC.pid}")
            AGENT_PROC.terminate()
            try:
                AGENT_PROC.wait(timeout=4)
            except Exception:
                AGENT_PROC.kill()
    except Exception:
        pass
    try:
        if PROXY_OWNED and PROXY_SERVER is not None:
            _log("shutting down proxy server")
            PROXY_SERVER.shutdown()
            PROXY_SERVER.server_close()
    except Exception:
        pass
    try:
        # last chance to persist cumulative token stats before the process exits
        proxy.stats_flush_sync()
    except Exception:
        pass
    _log("cleanup done")


# ================================================================ Win32 / GDI plumbing
user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

WS_OVERLAPPEDWINDOW = 0x00CF0000
WS_CHILD = 0x40000000
WS_VISIBLE = 0x10000000
WS_TABSTOP = 0x00010000
WS_POPUP = 0x80000000
WS_CAPTION = 0x00C00000
WS_SYSMENU = 0x00080000
WS_BORDER = 0x00800000
WS_EX_APPWINDOW = 0x00040000
ES_NUMBER = 0x2000
ES_AUTOHSCROLL = 0x0080
ES_LEFT = 0x0000
BS_DEFPUSHBUTTON = 0x0001
BS_PUSHBUTTON = 0x0000
WM_CREATE = 0x0001
WM_DESTROY = 0x0002
WM_SIZE = 0x0005
WM_PAINT = 0x000F
WM_CLOSE = 0x0010
WM_ERASEBKGND = 0x0014
WM_SETCURSOR = 0x0020
WM_GETMINMAXINFO = 0x0024
WM_KEYDOWN = 0x0100
WM_COMMAND = 0x0111
WM_TIMER = 0x0113
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_MOUSEWHEEL = 0x020A
WM_SETFONT = 0x0030
WM_APP_STATE = 0x8001
WM_APP_TOAST = 0x8002
WM_APP_ACTION_DONE = 0x8003

SW_SHOW = 5
SW_RESTORE = 9
VK_RETURN = 13
VK_ESCAPE = 27
IDC_ARROW = 32512
IDC_HAND = 32649
DT_LEFT = 0x0000
DT_CENTER = 0x0001
DT_RIGHT = 0x0002
DT_VCENTER = 0x0004
DT_SINGLELINE = 0x0020
DT_END_ELLIPSIS = 0x8000
DT_NOPREFIX = 0x0800
DT_WORDBREAK = 0x0010
DT_CALCRECT = 0x0400
SRCCOPY = 0x00CC0020
NULL_BRUSH_STOCK = 5
NULL_PEN_STOCK = 8


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.UINT), ("style", wt.UINT), ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
        ("hInstance", wt.HINSTANCE), ("hIcon", wt.HICON), ("hCursor", wt.HANDLE),
        ("hbrBackground", wt.HBRUSH), ("lpszMenuName", wt.LPCWSTR),
        ("lpszClassName", wt.LPCWSTR), ("hIconSm", wt.HICON),
    ]


class PAINTSTRUCT(ctypes.Structure):
    _fields_ = [("hdc", wt.HDC), ("fErase", wt.BOOL), ("rcPaint", wt.RECT),
                ("fRestore", wt.BOOL), ("fIncUpdate", wt.BOOL), ("rgbReserved", ctypes.c_byte * 32)]


class MINMAXINFO(ctypes.Structure):
    _fields_ = [("ptReserve", wt.POINT), ("ptMaxSize", wt.POINT), ("ptMaxTrackSize", wt.POINT),
                ("ptMinTrackSize", wt.POINT), ("ptMaxTrackSize2", wt.POINT)]


HDC = ctypes.c_void_p
def _proto(fn, args, res=None):
    fn.argtypes = args
    fn.restype = res
    return fn

user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]; user32.DefWindowProcW.restype = LRESULT
user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]; user32.RegisterClassExW.restype = wt.ATOM
user32.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID]; user32.CreateWindowExW.restype = wt.HWND
user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
user32.UpdateWindow.argtypes = [wt.HWND]
user32.SetForegroundWindow.argtypes = [wt.HWND]
user32.DestroyWindow.argtypes = [wt.HWND]
user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.SendMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]; user32.SendMessageW.restype = LRESULT
user32.SetWindowTextW.argtypes = [wt.HWND, wt.LPCWSTR]
user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]; user32.GetWindowTextW.restype = ctypes.c_int
user32.SetTimer.argtypes = [wt.HWND, ctypes.c_size_t, wt.UINT, ctypes.c_void_p]; user32.SetTimer.restype = ctypes.c_size_t
user32.KillTimer.argtypes = [wt.HWND, ctypes.c_size_t]
user32.GetSystemMetrics.argtypes = [ctypes.c_int]
user32.LoadCursorW.argtypes = [wt.HINSTANCE, ctypes.c_void_p]; user32.LoadCursorW.restype = wt.HANDLE
user32.SetCursor.argtypes = [wt.HANDLE]; user32.SetCursor.restype = wt.HANDLE
user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]; user32.GetMessageW.restype = ctypes.c_int
user32.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]; user32.DispatchMessageW.restype = LRESULT
user32.BeginPaint.argtypes = [wt.HWND, ctypes.POINTER(PAINTSTRUCT)]; user32.BeginPaint.restype = HDC
user32.EndPaint.argtypes = [wt.HWND, ctypes.POINTER(PAINTSTRUCT)]
user32.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
user32.InvalidateRect.argtypes = [wt.HWND, ctypes.c_void_p, wt.BOOL]
user32.DrawTextW.argtypes = [HDC, wt.LPCWSTR, ctypes.c_int, ctypes.POINTER(wt.RECT), wt.UINT]; user32.DrawTextW.restype = ctypes.c_int
user32.LoadCursorW.restype = wt.HANDLE
user32.FindWindowW.argtypes = [wt.LPCWSTR, wt.LPCWSTR]; user32.FindWindowW.restype = wt.HWND
user32.EnableWindow.argtypes = [wt.HWND, wt.BOOL]
user32.SetFocus.argtypes = [wt.HWND]
user32.MessageBoxW.argtypes = [wt.HWND, wt.LPCWSTR, wt.LPCWSTR, wt.UINT]; user32.MessageBoxW.restype = ctypes.c_int
user32.GetDpiForSystem.argtypes = []; user32.GetDpiForSystem.restype = wt.UINT
user32.SetProcessDPIAware.argtypes = []
user32.GetDC.argtypes = [wt.HWND]; user32.GetDC.restype = HDC
user32.ReleaseDC.argtypes = [wt.HWND, HDC]; user32.ReleaseDC.restype = ctypes.c_int
user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]; kernel32.GetModuleHandleW.restype = wt.HINSTANCE

gdi32.CreateCompatibleDC.argtypes = [HDC]; gdi32.CreateCompatibleDC.restype = HDC
gdi32.CreateCompatibleBitmap.argtypes = [HDC, ctypes.c_int, ctypes.c_int]; gdi32.CreateCompatibleBitmap.restype = wt.HBITMAP
gdi32.SelectObject.argtypes = [HDC, wt.HGDIOBJ]; gdi32.SelectObject.restype = wt.HGDIOBJ
gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]; gdi32.DeleteObject.restype = wt.BOOL
gdi32.DeleteDC.argtypes = [HDC]; gdi32.DeleteDC.restype = wt.BOOL
gdi32.BitBlt.argtypes = [HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, HDC, ctypes.c_int, ctypes.c_int, wt.DWORD]; gdi32.BitBlt.restype = wt.BOOL
gdi32.CreateSolidBrush.argtypes = [wt.COLORREF]; gdi32.CreateSolidBrush.restype = wt.HBRUSH
gdi32.CreatePen.argtypes = [ctypes.c_int, ctypes.c_int, wt.COLORREF]; gdi32.CreatePen.restype = wt.HPEN
gdi32.RoundRect.argtypes = [HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]; gdi32.RoundRect.restype = wt.BOOL
gdi32.Rectangle.argtypes = [HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]; gdi32.Rectangle.restype = wt.BOOL
gdi32.Ellipse.argtypes = [HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]; gdi32.Ellipse.restype = wt.BOOL
gdi32.MoveToEx.argtypes = [HDC, ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
gdi32.LineTo.argtypes = [HDC, ctypes.c_int, ctypes.c_int]
gdi32.Polygon.argtypes = [HDC, ctypes.POINTER(wt.POINT), ctypes.c_int]; gdi32.Polygon.restype = wt.BOOL
gdi32.SetTextColor.argtypes = [HDC, wt.COLORREF]; gdi32.SetTextColor.restype = wt.COLORREF
gdi32.SetBkMode.argtypes = [HDC, ctypes.c_int]
gdi32.SetBkColor.argtypes = [HDC, wt.COLORREF]
gdi32.GetTextExtentPoint32W.argtypes = [HDC, wt.LPCWSTR, ctypes.c_int, ctypes.POINTER(wt.SIZE)]; gdi32.GetTextExtentPoint32W.restype = wt.BOOL
gdi32.SaveDC.argtypes = [HDC]; gdi32.SaveDC.restype = ctypes.c_int
gdi32.RestoreDC.argtypes = [HDC, ctypes.c_int]
gdi32.IntersectClipRect.argtypes = [HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]; gdi32.IntersectClipRect.restype = ctypes.c_int
gdi32.OffsetViewportOrgEx.argtypes = [HDC, ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
gdi32.CreateFontW.argtypes = [ctypes.c_int] * 5 + [wt.DWORD] * 8 + [wt.LPCWSTR]; gdi32.CreateFontW.restype = wt.HFONT
gdi32.GetStockObject.argtypes = [ctypes.c_int]; gdi32.GetStockObject.restype = wt.HGDIOBJ


def rgb(r: int, g: int, b: int) -> int:
    return r | (g << 8) | (b << 16)


# palette (same as the white dashboard)
C_BG = rgb(245, 247, 250)
C_PANEL = rgb(255, 255, 255)
C_LINE = rgb(221, 227, 234)
C_LINE_SOFT = rgb(233, 238, 244)
C_TEXT = rgb(15, 23, 42)
C_TEXT2 = rgb(51, 65, 85)
C_MUTED = rgb(91, 103, 121)
C_FAINT = rgb(148, 163, 184)
C_GREEN = rgb(22, 163, 74)
C_GREEN_D = rgb(21, 128, 61)
C_GREEN_BG = rgb(232, 247, 239)
C_BLUE = rgb(37, 99, 235)
C_BLUE_D = rgb(29, 78, 216)
C_BLUE_BG = rgb(239, 246, 255)
C_BLUE_LINE = rgb(191, 219, 254)
C_AMBER = rgb(217, 119, 6)
C_AMBER_T = rgb(180, 83, 9)
C_AMBER_BG = rgb(255, 251, 235)
C_AMBER_LINE = rgb(253, 230, 138)
C_RED = rgb(220, 38, 38)
C_RED_T = rgb(185, 28, 28)
C_RED_BG = rgb(254, 242, 242)
C_RED_LINE = rgb(254, 202, 202)
C_VIOLET = rgb(124, 58, 237)
C_VIOLET_BG = rgb(245, 243, 255)
C_SLATE_BG = rgb(248, 250, 252)
C_TRACK = rgb(232, 237, 243)
C_CHIP_BG = rgb(241, 245, 249)
C_HOVER = rgb(241, 245, 249)

LEVEL_COLOR = {
    "ok": C_GREEN, "warn": C_AMBER, "red": C_RED, "gray": C_FAINT,
    "blue": C_BLUE, "violet": C_VIOLET,
    "": C_GREEN,
}

SCALE = 1.0


def S(v: float) -> int:
    return int(round(v * SCALE))


# ------------------------------------------------ GDI+ (antialiased shapes + smooth text)
class RectF(ctypes.Structure):
    _fields_ = [("X", ctypes.c_float), ("Y", ctypes.c_float), ("Width", ctypes.c_float), ("Height", ctypes.c_float)]


class PointF(ctypes.Structure):
    _fields_ = [("X", ctypes.c_float), ("Y", ctypes.c_float)]


class GdiplusStartupInput(ctypes.Structure):
    _fields_ = [("GdiplusVersion", ctypes.c_uint32), ("DebugEventCallback", ctypes.c_void_p),
                ("SuppressBackgroundThread", ctypes.c_int), ("SuppressExternalCodecs", ctypes.c_int)]


gdiplus = ctypes.WinDLL("gdiplus")
_vp = ctypes.c_void_p
gdiplus.GdiplusStartup.argtypes = [ctypes.POINTER(ctypes.c_size_t), ctypes.POINTER(GdiplusStartupInput), _vp]
gdiplus.GdiplusStartup.restype = ctypes.c_int
gdiplus.GdipCreateFromHDC.argtypes = [_vp, ctypes.POINTER(_vp)]
gdiplus.GdipDeleteGraphics.argtypes = [_vp]
gdiplus.GdipSetSmoothingMode.argtypes = [_vp, ctypes.c_int]
gdiplus.GdipSetTextRenderingHint.argtypes = [_vp, ctypes.c_int]
gdiplus.GdipSetPixelOffsetMode.argtypes = [_vp, ctypes.c_int]
gdiplus.GdipCreateSolidFill.argtypes = [ctypes.c_uint32, ctypes.POINTER(_vp)]
gdiplus.GdipFillPath.argtypes = [_vp, _vp, _vp]
gdiplus.GdipDrawPath.argtypes = [_vp, _vp, _vp]
gdiplus.GdipFillRectangle.argtypes = [_vp, _vp, ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float]
gdiplus.GdipDrawRectangle.argtypes = [_vp, _vp, ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float]
gdiplus.GdipFillEllipse.argtypes = [_vp, _vp, ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float]
gdiplus.GdipDrawLine.argtypes = [_vp, _vp, ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float]
gdiplus.GdipCreatePen1.argtypes = [ctypes.c_uint32, ctypes.c_float, ctypes.c_int, ctypes.POINTER(_vp)]
gdiplus.GdipCreatePath.argtypes = [ctypes.c_int, ctypes.POINTER(_vp)]
gdiplus.GdipAddPathArc.argtypes = [_vp, ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float]
gdiplus.GdipAddPathRectangle.argtypes = [_vp, ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float]
gdiplus.GdipClosePathFigure.argtypes = [_vp]
gdiplus.GdipDeletePath.argtypes = [_vp]
gdiplus.GdipCreateFontFamilyFromName.argtypes = [ctypes.c_wchar_p, _vp, ctypes.POINTER(_vp)]
gdiplus.GdipCreateFont.argtypes = [_vp, ctypes.c_float, ctypes.c_int, ctypes.c_int, ctypes.POINTER(_vp)]
gdiplus.GdipCreateStringFormat.argtypes = [ctypes.c_int, ctypes.c_ushort, ctypes.POINTER(_vp)]
gdiplus.GdipSetStringFormatAlign.argtypes = [_vp, ctypes.c_int]
gdiplus.GdipSetStringFormatLineAlign.argtypes = [_vp, ctypes.c_int]
gdiplus.GdipSetStringFormatFlags.argtypes = [_vp, ctypes.c_int]
gdiplus.GdipSetStringFormatTrimming.argtypes = [_vp, ctypes.c_int]
gdiplus.GdipDrawString.argtypes = [_vp, ctypes.c_wchar_p, ctypes.c_int, _vp, ctypes.POINTER(RectF), _vp, _vp]
gdiplus.GdipMeasureString.argtypes = [_vp, ctypes.c_wchar_p, ctypes.c_int, _vp, ctypes.POINTER(RectF), _vp, ctypes.POINTER(RectF), ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int)]
gdiplus.GdipFillPolygon.argtypes = [_vp, _vp, ctypes.POINTER(PointF), ctypes.c_int, ctypes.c_int]
gdiplus.GdipTranslateWorldTransform.argtypes = [_vp, ctypes.c_float, ctypes.c_float, ctypes.c_int]

_gp_token = ctypes.c_size_t(0)
_gp_ok = False
_gp_family = None
_cur_g = None
_cur_mdc = None
_gp_fonts = {}
_gp_brushes = {}
_gp_pens = {}
_gp_formats = {}


def gp_startup() -> bool:
    global _gp_ok, _gp_family
    try:
        inp = GdiplusStartupInput(1, None, 0, 0)
        st = gdiplus.GdiplusStartup(ctypes.byref(_gp_token), ctypes.byref(inp), None)
        if st != 0:
            _log(f"GdiplusStartup failed status={st}")
            return False
        _gp_ok = True
        for name in ("Microsoft YaHei UI", "Microsoft YaHei", "SimSun"):
            fam = _vp()
            if gdiplus.GdipCreateFontFamilyFromName(name, None, ctypes.byref(fam)) == 0 and fam.value:
                _gp_family = fam
                break
        if _gp_family is None:
            _log("GDI+ font family not found")
            _gp_ok = False
        return _gp_ok
    except Exception as e:
        _log(f"GDI+ init failed: {type(e).__name__}: {e}")
        _gp_ok = False
        return False


_gp_begin_needed = []


def gp_begin(mdc):
    global _cur_g, _cur_mdc
    _cur_mdc = mdc
    if not _gp_ok:
        _cur_g = None
        return
    g = _vp()
    if gdiplus.GdipCreateFromHDC(mdc, ctypes.byref(g)) == 0:
        _cur_g = g
        gdiplus.GdipSetSmoothingMode(g, 4)        # SmoothingModeAntiAlias
        gdiplus.GdipSetTextRenderingHint(g, 3)    # TextRenderingHintAntiAliasGridFit
        gdiplus.GdipSetPixelOffsetMode(g, 3)      # PixelOffsetModeHighQuality
    else:
        _cur_g = None


def gp_end():
    global _cur_g, _cur_mdc
    if _cur_g is not None:
        try:
            gdiplus.GdipDeleteGraphics(_cur_g)
        except Exception:
            pass
    _cur_g = None
    _cur_mdc = None


def argb(color: int) -> int:
    return 0xFF000000 | ((color & 0xFF) << 16) | (color & 0xFF00) | ((color >> 16) & 0xFF)


def gp_brush(color: int):
    b = _gp_brushes.get(color)
    if b is None:
        b = _vp()
        gdiplus.GdipCreateSolidFill(argb(color), ctypes.byref(b))
        _gp_brushes[color] = b
    return b


def gp_pen(color: int, width: float = 1.0):
    key = (color, round(width, 2))
    p = _gp_pens.get(key)
    if p is None:
        p = _vp()
        gdiplus.GdipCreatePen1(argb(color), float(width), 2, ctypes.byref(p))
        _gp_pens[key] = p
    return p


def gp_font(px: float, bold: bool = False):
    key = (round(px * 2) / 2.0, bool(bold))
    f = _gp_fonts.get(key)
    if f is None:
        f = _vp()
        gdiplus.GdipCreateFont(_gp_family, float(max(1.0, px * SCALE)), 1 if bold else 0, 2, ctypes.byref(f))
        _gp_fonts[key] = f
    return f


def gp_format(halign: int, valign: int, flags: int, trimming: int):
    key = (halign, valign, flags, trimming)
    fmt = _gp_formats.get(key)
    if fmt is None:
        fmt = _vp()
        gdiplus.GdipCreateStringFormat(0, 0, ctypes.byref(fmt))
        gdiplus.GdipSetStringFormatAlign(fmt, halign)
        gdiplus.GdipSetStringFormatLineAlign(fmt, valign)
        gdiplus.GdipSetStringFormatFlags(fmt, flags)
        gdiplus.GdipSetStringFormatTrimming(fmt, trimming)
        _gp_formats[key] = fmt
    return fmt


def _round_path(x, y, w, h, r):
    path = _vp()
    gdiplus.GdipCreatePath(0, ctypes.byref(path))
    r = max(0.0, float(r))
    if r <= 0.05 or w <= 0 or h <= 0:
        gdiplus.GdipAddPathRectangle(path, x, y, w, h)
        return path
    d = 2 * r
    if d > w:
        d = w
    if d > h:
        d = h
    r = d / 2.0
    gdiplus.GdipAddPathArc(path, x, y, d, d, 180.0, 90.0)
    gdiplus.GdipAddPathArc(path, x + w - d, y, d, d, 270.0, 90.0)
    gdiplus.GdipAddPathArc(path, x + w - d, y + h - d, d, d, 0.0, 90.0)
    gdiplus.GdipAddPathArc(path, x, y + h - d, d, d, 90.0, 90.0)
    gdiplus.GdipClosePathFigure(path)
    return path


# ------------------------------------------------ drawing primitives (GDI+ backed)
_fonts = {}


def F(px: float, bold: bool = False):
    return gp_font(px, bold)


def GF(px: float, bold: bool = False):
    """GDI HFONT for native child controls (dialog edit/buttons)."""
    key = (round(px), bold)
    f = _fonts.get(key)
    if f is None:
        f = gdi32.CreateFontW(-max(1, S(px)), 0, 0, 0, 700 if bold else 400, 0, 0, 0, 1, 0, 0, 5, 0, "Microsoft YaHei UI")
        _fonts[key] = f
    return f


def brush(color: int):
    b = _brushes.get(color)
    if b is None:
        b = gdi32.CreateSolidBrush(color)
        _brushes[color] = b
    return b


_brushes = {}


def fill_round(dc, x, y, w, h, color, radius=0, border=None, bw=1):
    if w <= 0 or h <= 0 or _cur_g is None:
        return
    g = _cur_g
    r = float(S(radius)) if radius else 0.0
    x, y, w, h = float(x), float(y), float(w), float(h)
    if r > 0.05:
        path = _round_path(x, y, w, h, r)
        gdiplus.GdipFillPath(g, gp_brush(color), path)
        gdiplus.GdipDeletePath(path)
    else:
        gdiplus.GdipFillRectangle(g, gp_brush(color), x, y, w, h)
    if border is None:
        return
    # 1px strokes are centred on half-pixel coordinates so they stay crisp
    bw_ = float(max(1.0, float(bw)))
    ins = 0.5 if bw_ <= 1.0 else 0.0
    bw_in = max(1.0, w - 2 * ins)
    bh_in = max(1.0, h - 2 * ins)
    if r > 0.05:
        path = _round_path(x + ins, y + ins, bw_in, bh_in, max(0.5, r - ins))
        gdiplus.GdipDrawPath(g, gp_pen(border, bw_), path)
        gdiplus.GdipDeletePath(path)
    else:
        gdiplus.GdipDrawRectangle(g, gp_pen(border, bw_), x + ins, y + ins, bw_in, bh_in)


def fill_circle(dc, x, y, d, color):
    if _cur_g is None or d <= 0:
        return
    gdiplus.GdipFillEllipse(_cur_g, gp_brush(color), float(x), float(y), float(d), float(d))


def hline(dc, x, y, w, color):
    if _cur_g is None:
        return
    yy = float(int(y)) + 0.5
    gdiplus.GdipDrawLine(_cur_g, gp_pen(color, 1.0), float(x), yy, float(x + w), yy)


def text(dc, s, x, y, w, h, color, font, flags=DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX):
    if _cur_g is None or not s:
        return
    s = str(s)
    if flags & DT_WORDBREAK:
        fmt = gp_format(1 if flags & DT_CENTER else 0, 0, 0x4000, 0)
    else:
        halign = 1 if flags & DT_CENTER else (2 if flags & DT_RIGHT else 0)
        valign = 1 if flags & DT_VCENTER else 0
        if flags & DT_END_ELLIPSIS:
            fmt = gp_format(halign, valign, 0x1000 | 0x4000, 3)
        else:
            fmt = gp_format(halign, valign, 0x1000, 0)
    r = RectF(float(x), float(y), float(w), float(h))
    gdiplus.GdipDrawString(_cur_g, s, len(s), font, ctypes.byref(r), fmt, gp_brush(color))


def text_w(dc, s, font) -> int:
    if _cur_g is None:
        return 0
    s = str(s)
    r = RectF(0.0, 0.0, 8192.0, 200.0)
    fmt = gp_format(0, 0, 0x1000 | 0x4000, 0)
    out = RectF()
    gdiplus.GdipMeasureString(_cur_g, s, len(s), font, ctypes.byref(r), fmt, ctypes.byref(out), None, None)
    return int(round(out.Width))


def text_h(dc, s, font, width) -> int:
    if _cur_g is None:
        return 0
    s = str(s)
    r = RectF(0.0, 0.0, float(width), 4096.0)
    fmt = gp_format(0, 0, 0x4000, 0)
    out = RectF()
    gdiplus.GdipMeasureString(_cur_g, s, len(s), font, ctypes.byref(r), fmt, ctypes.byref(out), None, None)
    return int(round(out.Height))


# ------------------------------------------------------- formatting helpers (mirror dashboard JS)
def remain(used):
    if used is None:
        return None
    try:
        v = 100 - float(used)
    except (TypeError, ValueError):
        return None
    return int(max(0, min(100, round(v))))


def fmt_short(s):
    if s is None:
        return "-"
    s = max(0, int(s))
    if s >= 86400:
        return f"{s // 86400}d {(s % 86400) // 3600}h"
    h, m = s // 3600, (s % 3600) // 60
    if h > 0:
        return f"{h}h{m:02d}m"
    return f"{m}m{s % 60:02d}s"


def fmt_time(ts):
    if not ts:
        return "-"
    try:
        return time.strftime("%H:%M:%S", time.localtime(float(ts)))
    except Exception:
        return "-"


def fmt_dur(sec):
    if sec is None:
        return "—"
    sec = max(0, int(sec))
    h, m = sec // 3600, (sec % 3600) // 60
    return (f"{h}h " if h else "") + f"{m}m"


def fmt_ms(ms):
    if ms is None:
        return "—"
    return f"{ms / 1000:.1f}s" if ms >= 1000 else f"{int(round(ms))}ms"


def fmt_exp(sec):
    if sec is None:
        return "—"
    if sec < 0:
        return "已过期"
    return f"{sec // 86400}天{(sec % 86400) // 3600}时"


def fmt_bytes(b):
    if b is None:
        return "—"
    if b >= 1048576:
        return f"{b / 1048576:.1f} MB"
    if b >= 1024:
        return f"{b / 1024:.1f} KB"
    return f"{int(b)} B"


def fmt_tok(n):
    if n is None:
        return "—"
    if n >= 1e6:
        return f"{n / 1e6:.2f}M"
    if n >= 1e3:
        return f"{n / 1e3:.1f}k"
    return str(int(n))


def name_of(email):
    return (email or "").split("@")[0]


def email_parts(email):
    em = str(email or "")
    i = em.find("@")
    if i > 0:
        return em[:i], em[i:]
    return em, ""


def initials(email):
    n = re.sub(r"[^A-Za-z0-9\u4e00-\u9fa5]", "", name_of(email))
    return (n[:2] or "??").upper()


AVATAR_COLORS = [
    rgb(37, 99, 235), rgb(124, 58, 237), rgb(13, 148, 136),
    rgb(8, 145, 178), rgb(217, 119, 6), rgb(219, 39, 119),
]


def avatar_color(email):
    n = sum(ord(c) for c in (email or "")) % len(AVATAR_COLORS)
    return AVATAR_COLORS[n]


def _clamp(v, a, b):
    return max(a, min(b, v))


def week_rem(a):
    u = a.get("usage")
    if not u or u.get("ok") is False:
        return -1
    r = remain(u.get("usedWeek"))
    return -1 if r is None else r


def ordered_accounts(st):
    return sorted(st.get("accounts") or [],
                  key=lambda a: ((a.get("orderRank") or 99), (a.get("priority") or 0)))


def sorted_accounts(st, list_sort):
    if list_sort == "order":
        return ordered_accounts(st)
    return sorted(st.get("accounts") or [], key=lambda a: (-week_rem(a), (a.get("priority") or 0)))


def status_of(a, warmup_busy):
    u = a.get("usage") or None
    ok = bool(u) and u.get("ok") is not False
    h_rem = remain(u.get("used5h")) if ok else None
    w_rem = remain(u.get("usedWeek")) if ok else None
    if a["email"] in warmup_busy:
        return ("violet", "预热中", "")
    exp = a.get("expiresInSec")
    if exp is not None and exp <= 0:
        return ("red", "授权过期", "需重新登录")
    if a.get("frozen"):
        reason = str(a.get("frozenReason") or "")
        sub = f"探测 {fmt_short(a.get('nextProbeSec'))} 后" if a.get("nextProbeSec") is not None else "等待探测"
        if re.search(r"配额|耗尽|limit|usage|week", reason, re.I):
            return ("gray", "周额度耗尽" if w_rem == 0 else "额度耗尽", sub)
        if re.search(r"授权|401|登录|invalid|token", reason, re.I):
            return ("red", "授权失效", "需重新登录")
        return ("warn", "限流冷却", sub)
    if u and u.get("ok") is False:
        return ("warn", "探测失败", "稍后重试")
    if not u:
        return ("blue", "探测中", "")
    if w_rem == 0:
        return ("gray", "周额度耗尽", f"{fmt_short(u.get('resetWeekSec'))} 后重置")
    if h_rem == 0:
        return ("gray", "额度耗尽", f"{fmt_short(u.get('reset5hSec'))} 后重置")
    if exp is not None and exp < 86400:
        return ("warn", "即将过期", fmt_exp(exp))
    return ("ok", "可用", "")


def calc_stats(st):
    accs = st.get("accounts") or []
    evs = st.get("events") or []
    frozen = sum(1 for a in accs if a.get("frozen"))
    ok_ev = sum(1 for e in evs if e.get("status") == 200)
    avg = (sum(float(e.get("durMs") or 0) for e in evs) / len(evs)) if evs else 0
    avg_t = (sum(float(e.get("ttfbMs") or 0) for e in evs) / len(evs)) if evs else 0
    tin = tout = cache = 0
    for e in evs:
        tk = e.get("tokens")
        if tk:
            tin += tk.get("input") or 0
            tout += tk.get("output") or 0
            cache += tk.get("cached") or 0
    cache_rate = round(cache / tin * 100, 1) if tin else 0
    ok_rate = round(ok_ev / len(evs) * 100) if evs else 0
    return {"usable": len(accs) - frozen, "total": len(accs), "frozen": frozen, "okEv": ok_ev,
            "evTotal": len(evs), "okRate": ok_rate, "avg": avg, "avgT": avg_t,
            "tin": tin, "tout": tout, "cache": cache, "cacheRate": cache_rate}


# ================================================================ App UI (immediate-mode painting + hit regions)
class AppUI:
    def __init__(self):
        self.page = "overview"
        self.scroll = 0
        self.list_sort = "week"
        self.f_status = "all"
        self.f_acct = "all"
        self.hits = []
        self.hover = None
        self.toast = None          # (msg, tone, until)
        self.warmup_busy = set()
        self.dismissed = set()
        self.max_scroll = 0
        self.content_h = 0
        self._toast_queue = []
        self._lock = threading.Lock()
        self.hfont = None
        self.has_state = False

    # ------------------------------------------------ thread-safe helpers
    def notify(self, msg, tone="ok", ms=3200):
        with self._lock:
            self._toast_queue.append((msg, tone, ms))
        post_ui(WM_APP_TOAST)

    def drain_toasts(self):
        with self._lock:
            items = self._toast_queue[:]
            self._toast_queue.clear()
        for msg, tone, ms in items:
            self.toast = (msg, tone, time.time() + ms / 1000.0)

    # ------------------------------------------------ actions (run on UI thread)
    def add_hit(self, x, y, w, h, kind, arg=None):
        self.hits.append((int(x), int(y), int(w), int(h), kind, arg))

    def invalidate(self, hwnd):
        user32.InvalidateRect(hwnd, None, False)

    def on_wheel(self, delta, hwnd):
        self.scroll = _clamp(self.scroll - int(delta / 120.0 * S(84)), 0, self.max_scroll)
        self.invalidate(hwnd)

    def on_mouse_move(self, x, y, hwnd):
        hv = None
        for (hx, hy, hw, hh, kind, arg) in reversed(self.hits):
            if hx <= x < hx + hw and hy <= y < hy + hh:
                hv = (kind, arg)
                break
        if hv != self.hover:
            self.hover = hv
            self.invalidate(hwnd)

    def on_click(self, x, y, hwnd):
        for (hx, hy, hw, hh, kind, arg) in reversed(self.hits):
            if hx <= x < hx + hw and hy <= y < hy + hh:
                self.dispatch(kind, arg, hwnd)
                return

    def dispatch(self, kind, arg, hwnd):
        st = STATUS.get("state")
        if kind == "nav":
            self.page = arg
            self.scroll = 0
            self.invalidate(hwnd)
        elif kind == "sort":
            self.list_sort = arg
            self.invalidate(hwnd)
        elif kind == "mode":
            if not st:
                return
            want = "rr" if st.get("orderMode") == "fill" else "fill"
            self.run_action("toggle_mode", {"mode": want})
        elif kind == "move":
            if not st:
                return
            email, d = arg
            lst = [a["email"] for a in ordered_accounts(st)]
            i = lst.index(email)
            j = i + d
            if 0 <= j < len(lst):
                lst[i], lst[j] = lst[j], lst[i]
                self.run_action("order", {"order": lst}, ok_msg=f"已调整：{name_of(email)} → 顺位 #{j + 1}")
        elif kind == "rank":
            if not st:
                return
            total = len(st.get("accounts") or [])
            ordered = ordered_accounts(st)
            cur = next((i + 1 for i, a in enumerate(ordered) if a["email"] == arg), 1)
            res = run_rank_dialog(hwnd, f"将「{name_of(arg)}」调整到第几顺位？（1 ~ {total}）", str(cur), total)
            if res is not None:
                lst = [a["email"] for a in ordered]
                if 0 < res <= len(lst):
                    frm = lst.index(arg) if arg in lst else -1
                    to = res - 1
                    if frm >= 0 and frm != to:
                        lst.pop(frm)
                        lst.insert(to, arg)
                        self.run_action("order", {"order": lst}, ok_msg=f"已调整：{name_of(arg)} → 顺位 #{to + 1}")
                    elif frm < 0:
                        pass
        elif kind == "pin":
            if not st:
                return
            if st.get("pinned") == arg:
                self.run_action("pin", {"account": ""}, ok_msg="已取消固定")
            else:
                self.run_action("pin", {"account": arg}, ok_msg=f"已固定：{name_of(arg)}")
        elif kind == "unpin":
            self.run_action("pin", {"account": ""}, ok_msg="已取消固定")
        elif kind == "warmup":
            if arg in self.warmup_busy:
                return
            self.warmup_busy.add(arg)
            self.invalidate(hwnd)
            self.run_action("warmup", {"account": arg, "model": proxy.WARMUP_MODEL}, warmup_email=arg)
        elif kind == "refresh_pool":
            self.run_action("refresh", {})
        elif kind == "dismiss":
            self.dismissed.add(arg)
            self.invalidate(hwnd)
        elif kind == "logs_fail":
            self.page = "logs"
            self.f_status = "fail"
            self.scroll = 0
            self.invalidate(hwnd)
        elif kind == "lstatus":
            self.f_status = arg
            self.scroll = 0
            self.invalidate(hwnd)
        elif kind == "lacct":
            self.f_acct = arg
            self.scroll = 0
            self.invalidate(hwnd)

    def run_action(self, action, payload, ok_msg=None, warmup_email=None):
        def worker():
            msg, tone, ok = None, "ok", False
            try:
                if action in ("order", "pin", "warmup", "toggle_mode"):
                    path = {"order": "/api/order", "pin": "/api/pin", "warmup": "/api/warmup", "toggle_mode": "/api/order"}[action]
                    _, j = http_json(PROXY_URL + path, data=json.dumps(payload).encode("utf-8"), timeout=60)
                    ok = bool(j.get("ok"))
                    if not ok:
                        msg, tone = f"失败：{j.get('error') or 'unknown'}", "bad"
                    elif warmup_email is not None:
                        msg, tone = self._warmup_msg(warmup_email, j), "ok"
                    elif ok_msg:
                        msg, tone = ok_msg, "ok"
                    elif action == "toggle_mode":
                        msg = "已切换：顺位模式（第 1 顺位优先）" if payload.get("mode") == "fill" else "已切换：轮询模式"
                        tone = "ok"
                elif action == "refresh":
                    _, j = http_json(PROXY_URL + "/api/refresh", data=b"{}", timeout=120)
                    ok = bool(j.get("ok"))
                    if ok:
                        bits = [f"{len(j.get('accounts') or [])} 个账号"]
                        if j.get("added"):
                            bits.append(f"新增 {len(j['added'])}")
                        if j.get("removed"):
                            bits.append(f"移出 {len(j['removed'])}")
                        if j.get("expired"):
                            bits.append(f"过期 {len(j['expired'])}")
                        msg, tone = "已刷新 · " + " · ".join(bits), "ok"
                    else:
                        msg, tone = f"刷新失败：{j.get('error') or 'unknown'}", "bad"
            except Exception as e:
                msg, tone = f"请求失败：{type(e).__name__}: {e}", "bad"
            finally:
                if warmup_email is not None:
                    self.warmup_busy.discard(warmup_email)
                if msg:
                    self.notify(msg, tone, 4200 if tone == "bad" else 3200)
                # refresh state right away so the UI reflects the change without waiting for the poll
                try:
                    _, d = http_json(PROXY_URL + "/api/state", timeout=3)
                    STATUS["state"] = d
                    STATUS["conn"] = True
                except Exception:
                    pass
                post_ui(WM_APP_STATE)
        threading.Thread(target=worker, daemon=True).start()

    def _warmup_msg(self, email, j):
        res = j.get("result") or j.get("warmup") or {}
        if isinstance(res, dict) and (res.get("ok") is False):
            return f"预热失败：{name_of(email)} · {res.get('error') or 'unknown'}"
        started = res.get("startedNow") if isinstance(res, dict) else None
        return f"预热完成 · {name_of(email)}" + (" · 5h 计时开始" if started else "")

    # ------------------------------------------------ painting helpers
    def btn(self, dc, x, y, w, h, label, kind, arg, style="ghost", enabled=True, font=None, radius=8, fs=12):
        font = font or F(fs)
        hovered = enabled and self.hover == (kind, arg)
        if style == "primary":
            bg = C_GREEN_D if hovered else C_GREEN
            fill_round(dc, x, y, w, h, bg, radius)
            fg = rgb(255, 255, 255)
        elif style == "pin":
            fill_round(dc, x, y, w, h, rgb(219, 234, 254) if hovered else C_BLUE_BG, radius, border=C_BLUE_LINE)
            fg = C_BLUE
        elif style == "pill-on":
            fill_round(dc, x, y, w, h, C_BLUE_BG, radius, border=C_BLUE_LINE)
            fg = C_BLUE
        elif style == "pill":
            fill_round(dc, x, y, w, h, C_HOVER if hovered else C_PANEL, radius, border=C_LINE)
            fg = C_TEXT2
        elif style == "seg-on":
            fill_round(dc, x, y, w, h, C_PANEL, radius, border=C_LINE)
            fg = C_TEXT
        elif style == "seg":
            fill_round(dc, x, y, w, h, C_HOVER if hovered else C_BG, radius, border=C_LINE_SOFT)
            fg = C_MUTED
        elif style == "chip-on":
            fill_round(dc, x, y, w, h, C_BLUE_BG, radius, border=C_BLUE_LINE)
            fg = C_BLUE
        elif style == "chip-on-green":
            fill_round(dc, x, y, w, h, C_GREEN_BG, radius, border=rgb(134, 239, 172))
            fg = C_GREEN_D
        else:  # ghost
            if not enabled:
                fill_round(dc, x, y, w, h, C_SLATE_BG, radius, border=C_LINE_SOFT)
                fg = C_FAINT
            else:
                fill_round(dc, x, y, w, h, C_HOVER if hovered else C_PANEL, radius, border=C_LINE)
                fg = C_TEXT2
        text(dc, label, x, y, w, h, fg, font, DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX)
        if enabled:
            self.add_hit(x, y, w, h, kind, arg)
        return w

    def chip(self, dc, x, y, label, bg, fg, border=None, h=None, fs=10.5, bold=True):
        h = h or S(18)
        f = F(fs, bold)
        tw_ = text_w(dc, label, f)
        w = tw_ + S(12)
        fill_round(dc, x, y, w, h, bg, 5, border=border)
        text(dc, label, x, y, w, h, fg, f, DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX)
        return w

    def draw_brand_mark(self, dc, x, y, d):
        if _cur_g is None:
            return
        pts = [(0.56, 0.12), (0.22, 0.56), (0.46, 0.56), (0.40, 0.88), (0.78, 0.42), (0.52, 0.42), (0.62, 0.12)]
        arr = (PointF * len(pts))()
        for i, (px, py) in enumerate(pts):
            arr[i].X = float(x + px * d)
            arr[i].Y = float(y + py * d)
        gdiplus.GdipFillPolygon(_cur_g, gp_brush(rgb(255, 255, 255)), arr, len(pts), 0)

    # ------------------------------------------------ sidebar / topbar
    def paint_sidebar(self, dc, H):
        sw = S(216)
        fill_round(dc, 0, 0, sw, H, C_PANEL, 0)
        if _cur_g is not None:
            gdiplus.GdipDrawLine(_cur_g, gp_pen(C_LINE, 1.0), sw + 0.5, 0.0, sw + 0.5, float(H))

        self.draw_brand_mark(dc, S(18), S(20), S(34))
        text(dc, "Codex Pool", S(62), S(18), S(140), S(22), C_TEXT, F(16, True))
        text(dc, "透传代理控制台", S(62), S(40), S(140), S(16), C_MUTED, F(11))

        navs = [("overview", "号池总览"), ("logs", "请求日志")]
        y = S(92)
        for key, label in navs:
            active = self.page == key
            rect_h = S(40)
            bg = rgb(232, 247, 239) if active else (C_HOVER if self.hover == ("nav", key) else C_PANEL)
            fill_round(dc, S(12), y, sw - S(24), rect_h, bg, 8)
            if active:
                fill_circle(dc, S(24), y + rect_h / 2 - S(3), S(6), C_GREEN)
            else:
                fill_circle(dc, S(24), y + rect_h / 2 - S(3), S(6), C_FAINT)
            text(dc, label, S(38), y, sw - S(50), rect_h, C_GREEN_D if active else C_TEXT2,
                 F(13, active))
            self.add_hit(S(12), y, sw - S(24), rect_h, "nav", key)
            y += rect_h + S(4)

        # footer box
        box_h = S(118)
        bx, by, bw = S(12), H - S(12) - box_h, sw - S(24)
        fill_round(dc, bx, by, bw, box_h, C_SLATE_BG, 10, border=C_LINE)
        st = STATUS.get("state") or {}
        listen = str(st.get("listen") or f"127.0.0.1:{PROXY_PORT}")
        port_txt = listen.split(":")[-1]
        rows = []
        conn = STATUS.get("conn")
        rows.append((f"代理 {port_txt}", "在线" if conn else "离线", C_GREEN if conn else C_RED))
        gw = STATUS.get("gateway", "")
        lvl = STATUS.get("gwLevel", "info")
        if lvl == "ok":
            gtxt, gcol = "在线", C_GREEN
        elif "未找到" in gw:
            gtxt, gcol = "未找到", C_AMBER
        elif "启动" in gw or "拉起" in gw:
            gtxt, gcol = "启动中", C_AMBER
        else:
            gtxt, gcol = "离线", C_RED
        rows.append((f"Agent2API {GW_PORT}", gtxt, gcol))
        frozen_n = sum(1 for a in (st.get("accounts") or []) if a.get("frozen"))
        rows.append(("冻结账号", str(frozen_n) if st else "—", C_TEXT if st else C_FAINT))
        ry = by + S(12)
        for label, val, col in rows:
            dot_col = col if val in ("在线", "离线", "启动中", "未找到") else C_FAINT
            fill_circle(dc, bx + S(12), ry + S(10), S(6), dot_col)
            text(dc, label, bx + S(26), ry, S(110), S(20), C_MUTED, F(11.5))
            text(dc, val, bx + S(26), ry, bw - S(38), S(20), col, F(11.5, True), DT_RIGHT | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX)
            ry += S(22)
        if _cur_g is not None:
            _sy = float(ry + S(2)) + 0.5
            gdiplus.GdipDrawLine(_cur_g, gp_pen(C_LINE_SOFT, 1.0), float(bx + S(10)), _sy, float(bx + bw - S(10)), _sy)
        ver = st.get("version") or ""
        up = fmt_dur(st.get("uptimeSec"))
        line = f"v{ver} · 已运行 {up}" if st else "等待号池服务…"
        text(dc, line, bx, ry + S(6), bw, S(18), C_MUTED, F(10.5), DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX)
        return sw

    def paint_topbar(self, dc, W, H, sw):
        th = S(56)
        mx = sw + 1
        title = "号池总览" if self.page == "overview" else "请求日志"
        text(dc, title, mx + S(24), 0, S(300), th, C_TEXT, F(20, True))
        # refresh button
        bw, bh = S(104), S(32)
        bx = W - S(24) - bw
        by = (th - bh) // 2
        self.btn(dc, bx, by, bw, bh, "刷新号池", "refresh_pool", None, style="primary", fs=12.5)
        # live pill text
        conn = STATUS.get("conn")
        st = STATUS.get("state") or {}
        ts = fmt_time(st.get("now")) if st else "--:--:--"
        lx = bx - S(176)
        if conn:
            fill_circle(dc, lx, th // 2 - S(3), S(6), C_GREEN)
            text(dc, f"实时 · {ts}", lx + S(12), 0, S(160), th, C_MUTED, F(11.5))
        else:
            fill_circle(dc, lx, th // 2 - S(3), S(6), C_RED)
            text(dc, "连接断开", lx + S(12), 0, S(160), th, C_RED_T, F(11.5))
        hline(dc, mx, th - 1, W - mx, C_LINE_SOFT)
        return th

    # ------------------------------------------------ overview pieces
    def draw_pinned(self, dc, x, y, w, hwnd):
        st = STATUS["state"]
        pinned_email = st.get("pinned")
        pinned = next((a for a in (st.get("accounts") or []) if a["email"] == pinned_email), None) if pinned_email else None
        h = S(66)
        if not pinned:
            fill_round(dc, x, y, w, h, C_PANEL, 12, border=C_LINE)
            fill_round(dc, x + S(14), y + (h - S(36)) // 2, S(36), S(36), C_CHIP_BG, 10, border=C_LINE_SOFT)
            fill_circle(dc, x + S(27), y + h // 2 - S(5), S(10), C_FAINT)
            if pinned_email:
                text(dc, f"固定账号 {pinned_email} 已不在号池", x + S(62), y, w - S(170), h, C_TEXT2, F(14, True))
            else:
                text(dc, "未固定账号 · 按优先级轮询", x + S(62), y + S(8), w - S(150), S(24), C_TEXT2, F(14, True))
                text(dc, "在账号行点击「固定」可让所有请求优先走该账号", x + S(62), y + S(34), w - S(150), S(20), C_MUTED, F(11))
            if pinned_email:
                self.btn(dc, x + w - S(12) - S(84), y + (h - S(28)) // 2, S(84), S(28), "取消固定", "unpin", None, fs=12)
            return h
        paused = bool(pinned.get("frozen"))
        bg = C_AMBER_BG if paused else C_BLUE_BG
        border = C_AMBER_LINE if paused else C_BLUE_LINE
        fill_round(dc, x, y, w, h, bg, 12, border=border)
        fill_round(dc, x + S(14), y + (h - S(36)) // 2, S(36), S(36), rgb(254, 243, 199) if paused else rgb(219, 234, 254), 10)
        fill_circle(dc, x + S(27), y + h // 2 - S(5), S(10), C_AMBER if paused else C_BLUE)
        # title line
        title = "固定账号冻结 " if paused else "固定消耗 "
        f14 = F(14.5, True)
        tx = x + S(62)
        tw_ = text_w(dc, title, f14)
        text(dc, title, tx, y + S(10), tw_ + S(4), S(22), C_TEXT if not paused else C_AMBER_T, f14)
        fname = F(14.5, True)
        nx = tx + tw_ + S(4)
        nw = text_w(dc, pinned_email, fname)
        text(dc, pinned_email, nx, y + S(10), nw + S(4), S(22), C_BLUE_D if not paused else C_AMBER_T, fname)
        cx = nx + nw + S(8)
        if paused:
            self.chip(dc, cx, y + S(13), "冻结中", rgb(254, 243, 199), C_AMBER_T, C_AMBER_LINE, h=S(19))
            text(dc, "已由其他账号兜底，恢复后自动切回", tx, y + S(34), S(360), S(20), C_AMBER_T, F(11.5))
        else:
            self.chip(dc, cx, y + S(13), "优先消耗", rgb(219, 234, 254), C_BLUE, C_BLUE_LINE, h=S(19))
            text(dc, f"所有请求优先使用该账号（冻结时探测间隔 {st.get('pinProbeSec', 60)}s）", tx, y + S(34), S(380), S(20), C_MUTED, F(11.5))
        # right: quota + unpin button
        btn_w = S(84)
        bx = x + w - S(12) - btn_w
        self.btn(dc, bx, y + (h - S(28)) // 2, btn_w, S(28), "取消固定", "unpin", None, fs=12)
        u = pinned.get("usage") or {}
        rem = remain(u.get("used5h")) if u.get("ok") is not False else None
        q_w = S(170)
        qx = bx - S(14) - q_w
        val = "额度耗尽" if rem == 0 else (f"{rem}%" if rem is not None else "—")
        vcol = C_FAINT if rem == 0 else (C_AMBER_T if rem is not None and rem <= 40 else C_TEXT)
        text(dc, "5h 余量", qx, y + S(12), q_w, S(18), C_MUTED, F(11))
        text(dc, val, qx, y + S(10), q_w, S(20), vcol, F(12.5, True), DT_RIGHT | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX)
        bar_col = C_FAINT if rem == 0 else (C_RED if rem is not None and rem <= 10 else (C_AMBER if rem is not None and rem <= 40 else C_GREEN))
        fill_round(dc, qx, y + S(32), q_w, S(6), C_TRACK, 3)
        if rem:
            fill_round(dc, qx, y + S(32), max(S(3), int(q_w * rem / 100)), S(6), bar_col, 3)
        text(dc, f"{(fmt_short(u.get('reset5hSec')) + ' 后重置') if u else '等待探测'}", qx, y + S(42), q_w, S(16), C_MUTED, F(10.5))
        return h

    def build_alerts(self):
        st = STATUS["state"] or {}
        out = []
        frozen = [a for a in (st.get("accounts") or []) if a.get("frozen")]
        if frozen:
            key = "frozen|" + ",".join(sorted(a["email"] for a in frozen))
            if key not in self.dismissed:
                items = "、".join(
                    f"{name_of(a['email'])}（{(('探测 ' + fmt_short(a.get('nextProbeSec')) + ' 后') if a.get('nextProbeSec') is not None else '等待探测')}）"
                    for a in frozen)
                out.append({"key": key, "tone": "amber",
                            "text": f"{len(frozen)} 个账号冻结：{items}", "link": "查看日志"})
        rl = st.get("reloginAccounts") or []
        exp = st.get("expiredAccounts") or []
        if rl or exp:
            key = "accounts|" + ",".join(sorted([a["email"] for a in rl] + [a["email"] for a in exp]))
            if key not in self.dismissed:
                bits = []
                if rl:
                    bits.append("授权失效：" + "、".join(name_of(a["email"]) for a in rl) + "（需重新登录）")
                if exp:
                    bits.append("Token 过期：" + "、".join(name_of(a["email"]) for a in exp))
                out.append({"key": key, "tone": "red",
                            "text": f"{len(rl) + len(exp)} 个账号已剔除：" + " · ".join(bits) + "　重新登录后点「刷新号池」"})
        dual = st.get("dualHold") or []
        if dual:
            key = "dual|" + ",".join(sorted(dual))
            if key not in self.dismissed:
                out.append({"key": key, "tone": "amber",
                            "text": "双向登录冲突：" + "、".join(name_of(e) for e in dual) + "　桌面端与号池共用 refresh token，桌面端退出该号或禁用后点「刷新号池」"})
        err = st.get("accountsError")
        if err and ("err|" + str(err)) not in self.dismissed:
            out.append({"key": "err|" + str(err), "tone": "red", "text": f"账号库读取失败：{err}"})
        return out

    def draw_alerts(self, dc, x, y, w, hwnd, alerts):
        if not alerts:
            return 0
        h = S(40)
        total = 0
        for al in alerts:
            amber = al["tone"] == "amber"
            fill_round(dc, x, y, w, h, C_AMBER_BG if amber else C_RED_BG, 10, border=C_AMBER_LINE if amber else C_RED_LINE)
            fill_circle(dc, x + S(14), y + h // 2 - S(3), S(6), C_AMBER if amber else C_RED)
            right_pad = S(12)
            close_x = x + w - S(10) - S(24)
            self.btn(dc, close_x, y + (h - S(24)) // 2, S(24), S(24), "✕", "dismiss", al["key"], style="ghost", radius=6, fs=11)
            if al.get("link"):
                lx = close_x - S(8) - S(62)
                hovered = self.hover == ("logs_fail", None)
                text(dc, al["link"], lx, y, S(62), h, C_BLUE_D if hovered else C_BLUE, F(12, True))
                self.add_hit(lx, y, S(62), h, "logs_fail", None)
                right_pad = w - (lx - x) + S(8)
            text(dc, al["text"], x + S(28), y, w - S(28) - right_pad, h,
                 C_AMBER_T if amber else C_RED_T, F(12), DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS | DT_NOPREFIX)
            y += h + S(8)
            total += h + S(8)
        return total

    def draw_kpis(self, dc, x, y, w, hwnd):
        st = STATUS["state"]
        s = calc_stats(st)
        gap = S(10)
        cw = (w - gap * 4) // 5
        ch = S(102)
        pinned_email = st.get("pinned")
        pinned = next((a for a in (st.get("accounts") or []) if a["email"] == pinned_email), None) if pinned_email else None
        cards = []
        # card 0: usable
        segs = []
        for a in ordered_accounts(st):
            if a.get("frozen"):
                u = a.get("usage") or {}
                r5, rw = remain(u.get("used5h")), remain(u.get("usedWeek"))
                segs.append("ex" if (r5 == 0 or rw == 0) else "fr")
            else:
                segs.append("ok")
        sub0 = f"{s['frozen']} 个冻结" if s["frozen"] else "全部可用"
        cards.append(("可用账号", str(s["usable"]), f"/ {s['total']}", "", sub0, C_TEXT, C_TEXT, segs))
        # card 1: pinned
        pu = (pinned or {}).get("usage") or {}
        prem = remain(pu.get("used5h")) if pu.get("ok") is not False else None
        if pinned:
            psub = "冻结 · 已兜底" if pinned.get("frozen") else ("探测中" if prem is None else ("额度耗尽" if prem == 0 else f"5h 余量 {prem}%"))
            pval, pcol = name_of(pinned["email"]), C_BLUE_D
        else:
            psub, pval, pcol = "按优先级轮询", "未固定", C_MUTED
        cards.append(("固定消耗", pval, "", "", psub, pcol, C_MUTED, None))
        # card 2: ok rate
        rate = s["okRate"]
        rcol = C_GREEN_D if rate >= 95 and s["evTotal"] else (C_AMBER if rate >= 80 else (C_RED if s["evTotal"] else C_MUTED))
        cards.append(("请求成功率", f"{rate}", "%", "", f"{s['okEv']} / {s['evTotal']} 成功 · 近 {s['evTotal']} 条", rcol, C_MUTED, None))
        # card 3: avg
        cards.append(("平均耗时", fmt_ms(s["avg"]) if s["evTotal"] else "—", "", "", f"首字节 {fmt_ms(s['avgT']) if s['evTotal'] else '—'}", C_TEXT, C_MUTED, None))
        # card 4: tokens — cumulative, persisted in usage_stats.json (not the 250-event buffer)
        us = st.get("usageStats") or {}
        utot = us.get("total") or {}
        cum = utot.get("tokensTotal")
        if cum is None:
            cum = (utot.get("tokensIn") or 0) + (utot.get("tokensOut") or 0)
        cards.append(("累计 Token", fmt_tok(cum), "", "", f"缓存命中 {s['cacheRate']}%", C_TEXT, C_MUTED, None))
        for i, (label, val, small, _s, sub, vcol, _c, segs) in enumerate(cards):
            cx = x + i * (cw + gap)
            fill_round(dc, cx, y, cw, ch, C_PANEL, 12, border=C_LINE)
            fill_circle(dc, cx + S(14), y + S(18), S(6), [C_GREEN, C_BLUE, C_AMBER, C_VIOLET, C_GREEN][i])
            text(dc, label, cx + S(26), y + S(10), cw - S(36), S(20), C_MUTED, F(12))
            if i == 1:
                text(dc, val, cx + S(14), y + S(30), cw - S(28), S(30), vcol, F(16, True), DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS | DT_NOPREFIX)
            else:
                f_big = F(26, True)
                vw = text_w(dc, val, f_big)
                text(dc, val, cx + S(14), y + S(30), vw + S(6), S(34), vcol, f_big)
                if small:
                    text(dc, small, cx + S(14) + vw + S(4), y + S(40), cw - S(28) - vw, S(22), C_MUTED, F(12))
            if segs is not None:
                sx = cx + S(14)
                for seg in segs[:28]:
                    col = C_GREEN if seg == "ok" else (C_FAINT if seg == "ex" else C_AMBER)
                    fill_round(dc, sx, y + S(68), S(8), S(5), col, 2)
                    sx += S(11)
            if i == 1 and prem is not None and pinned and not pinned.get("frozen"):
                bw_ = S(60)
                fill_round(dc, cx + cw - S(14) - bw_, y + S(42), bw_, S(5), C_TRACK, 2)
                if prem:
                    fill_round(dc, cx + cw - S(14) - bw_, y + S(42), max(S(2), int(bw_ * prem / 100)), S(5), C_GREEN, 2)
            sub_col = C_AMBER_T if (i == 1 and pinned and pinned.get("frozen")) else (C_GREEN_D if (i == 2 and s["evTotal"] and rate >= 95) else (C_AMBER_T if i == 2 and rate >= 80 else (C_RED_T if i == 2 and rate < 80 and s["evTotal"] else C_MUTED)))
            text(dc, sub, cx + S(14), y + S(72), cw - S(28), S(20), sub_col, F(11.5))
        return ch

    # ------------------------------------------------ accounts panel
    def card_cols(self, inner_x, inner_w):
        gap = S(8)
        co = S(28)
        cs = S(104)
        cq = S(132)
        ct = S(70)
        cm = S(110)
        ca = S(146)
        ax = inner_x + co + gap
        aw = inner_w - co - cs - cq * 2 - ct - cm - ca - gap * 7
        sx = ax + aw + gap
        q5x = sx + cs + gap
        qwx = q5x + cq + gap
        tx = qwx + cq + gap
        mx = tx + ct + gap
        acx = mx + cm + gap
        return {"order": inner_x, "acct": ax, "acct_w": aw, "status": sx, "q5": q5x, "qw": qwx,
                "tok": tx, "met": mx, "act": acx, "co": co, "cs": cs, "cq": cq, "ct": ct, "cm": cm, "ca": ca}

    def draw_quota(self, dc, x, y, w, label, used, reset, ok_flag, is_week):
        h = S(54)
        if not ok_flag:
            vtxt, vcol = ("失败" if ok_flag is False else "探测中"), C_FAINT
            rem = None
        else:
            rem = remain(used)
            vtxt = "—" if rem is None else ("额度耗尽" if rem == 0 else f"{rem}%")
            if rem is None:
                vcol = C_FAINT
            elif rem == 0:
                vcol = C_FAINT
            elif rem <= (10 if is_week else 10):
                vcol = C_RED_T
            elif rem <= (25 if is_week else 40):
                vcol = C_AMBER_T
            else:
                vcol = C_GREEN_D
        text(dc, label, x, y, S(20), S(16), C_MUTED, F(10.5))
        text(dc, vtxt, x, y, w, S(18), vcol, F(12.5, True), DT_RIGHT | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX)
        fill_round(dc, x, y + S(20), w, S(6), C_TRACK, 3)
        if rem:
            bar_col = C_RED if rem <= 10 else (C_AMBER if rem <= (25 if is_week else 40) else C_GREEN)
            fill_round(dc, x, y + S(20), max(S(2), int(w * rem / 100)), S(6), bar_col, 3)
        sub = f"{fmt_short(reset)} 后重置" if reset is not None else "—"
        if rem is None and ok_flag is True:
            sub = ""
        text(dc, sub, x, y + S(31), w, S(16), C_MUTED, F(10.5), DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS | DT_NOPREFIX)
        return h

    def draw_account_card(self, dc, x, y, card_w, a, st, ranks_emails, hwnd):
        ch = S(72)
        frozen = bool(a.get("frozen"))
        is_pinned = bool(a.get("pinned")) or a.get("email") == st.get("pinned")
        bg = C_SLATE_BG if frozen else (rgb(248, 251, 255) if is_pinned else C_PANEL)
        border = C_BLUE_LINE if is_pinned and not frozen else (C_LINE_SOFT if frozen else C_LINE)
        fill_round(dc, x, y, card_w, ch, bg, 10, border=border)
        pad = S(12)
        cols = self.card_cols(x + pad, card_w - pad * 2)
        cy = y + ch // 2
        email = a["email"]
        oi = ranks_emails.index(email) if email in ranks_emails else 0
        rank = a.get("orderRank") or (oi + 1)
        is_first, is_last = oi <= 0, oi >= len(ranks_emails) - 1
        # ---- order buttons
        ox = cols["order"]
        bw_, bh_ = S(24), S(22)
        self.btn(dc, ox, cy - bh_ - S(2), bw_, bh_, "▲", "move", (email, -1), style="ghost", enabled=not is_first, radius=5, fs=9)
        self.btn(dc, ox, cy + S(2), bw_, bh_, "▼", "move", (email, 1), style="ghost", enabled=not is_last, radius=5, fs=9)
        # ---- account cell
        ax = cols["acct"]
        aw = max(S(120), cols["acct_w"])
        fill_circle(dc, ax, cy - S(15), S(30), avatar_color(email))
        text(dc, initials(email), ax, cy - S(15), S(30), S(30), rgb(255, 255, 255), F(11, True), DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX)
        tx = ax + S(38)
        tw_avail = max(S(80), aw - S(38))
        # rank pill + name
        f_rk = F(11.5, True)
        rk_txt = f"#{rank}"
        rk_w = S(30)
        self.btn(dc, tx, y + S(12), rk_w, S(20), rk_txt, "rank", email, style="pill-on", radius=6, fs=11.5)
        local, domain = email_parts(email)
        f_name = F(13.5, True)
        nx = tx + rk_w + S(6)
        avail = max(S(40), tw_avail - rk_w - S(6))
        local_draw = local
        lw = text_w(dc, local_draw, f_name)
        if lw > avail:
            # ellipsize local
            while local_draw and text_w(dc, local_draw + "…", f_name) > avail:
                local_draw = local_draw[:-1]
            local_draw = local_draw + "…"
            lw = text_w(dc, local_draw, f_name)
            domain = ""
        text(dc, local_draw, nx, y + S(12), lw + S(4), S(20), C_TEXT, f_name)
        if domain:
            dx = nx + lw + S(2)
            dw = avail - lw - S(2)
            if dw > S(20):
                text(dc, domain, dx, y + S(12), dw, S(20), C_FAINT, F(11))
        # ---- tags row
        tg_x = tx
        tg_y = y + S(38)
        th_ = S(18)
        def add_tag(label, bgc, fgc, bdc):
            nonlocal tg_x
            if tg_x > tx + tw_avail - S(20):
                return
            f10 = F(10, True)
            wch = min(tw_avail - (tg_x - tx), text_w(dc, label, f10) + S(12))
            if wch < S(24):
                return
            if bqc := bgc:
                fill_round(dc, tg_x, tg_y, wch, th_, bgc, 5, border=bdc)
            text(dc, label, tg_x, tg_y, wch - S(2), th_, fgc, f10, DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS | DT_NOPREFIX)
            tg_x += wch + S(5)
        if is_pinned:
            add_tag("固定消耗", C_BLUE_BG, C_BLUE, C_BLUE_LINE)
        if a.get("sticky"):
            add_tag("粘性会话", C_VIOLET_BG, C_VIOLET, rgb(221, 214, 254))
        wm = a.get("warmup")
        if isinstance(wm, dict) and wm.get("ok"):
            add_tag(f"已预热 {fmt_time(wm.get('at'))}", C_VIOLET_BG, C_VIOLET, rgb(221, 214, 254))
        elif isinstance(wm, dict) and wm:
            add_tag(f"预热失败 {fmt_time(wm.get('at'))}", C_AMBER_BG, C_AMBER_T, C_AMBER_LINE)
        # ---- status
        lvl, stxt, ssub = status_of(a, self.warmup_busy)
        scol = LEVEL_COLOR.get(lvl, C_GREEN)
        sx = cols["status"]
        fill_circle(dc, sx, cy - S(16), S(7), scol)
        text(dc, stxt, sx + S(12), cy - S(24), cols["cs"] - S(12), S(20), scol, F(12.5, True), DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS | DT_NOPREFIX)
        if ssub:
            text(dc, ssub, sx, cy + S(0), cols["cs"], S(18), C_MUTED, F(10.5), DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS | DT_NOPREFIX)
        # ---- quotas
        u = a.get("usage") or {}
        uok = None if not u else (u.get("ok") is not False)
        qy = cy - S(54) // 2
        self.draw_quota(dc, cols["q5"], qy, cols["cq"], "5h", u.get("used5h"), u.get("reset5hSec"), uok, False)
        self.draw_quota(dc, cols["qw"], qy, cols["cq"], "周", u.get("usedWeek"), u.get("resetWeekSec"), uok, True)
        # ---- token expiry
        exp = a.get("expiresInSec")
        ecol = C_RED_T if (exp is not None and exp <= 0) else (C_AMBER_T if (exp is not None and exp < 86400) else C_TEXT2)
        text(dc, fmt_exp(exp), cols["tok"], cy - S(10), cols["ct"], S(20), ecol, F(12), DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS | DT_NOPREFIX)
        # ---- metrics
        mx = cols["met"]
        mw = cols["cm"] // 3
        tu = a.get("tokensUsed") or {}
        cum = tu.get("tokensTotal")
        if cum is None:
            cum = (tu.get("tokensIn") or 0) + (tu.get("tokensOut") or 0)
        metrics = [(str(a.get("hits") or 0), "命中", C_TEXT), (fmt_tok(cum) if cum else "0", "累计", C_BLUE_D), (str(a.get("rot") or 0), "换号", C_AMBER_T)]
        for i, (num, lab, col) in enumerate(metrics):
            text(dc, num, mx + i * mw, cy - S(20), mw, S(20), col, F(12.5, True), DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX)
            text(dc, lab, mx + i * mw, cy + S(2), mw, S(14), C_FAINT, F(9.5), DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX)
        # ---- actions
        acx = cols["act"]
        w1, w2 = S(62), S(76)
        bh2 = S(28)
        busy = email in self.warmup_busy
        self.btn(dc, acx, cy - bh2 // 2, w1, bh2, "预热中" if busy else "预热", "warmup", email,
                 style="ghost", enabled=(not frozen and not busy), radius=7, fs=11.5)
        if is_pinned:
            self.btn(dc, acx + w1 + S(6), cy - bh2 // 2, w2, bh2, "取消固定", "pin", email, style="pin", radius=7, fs=11.5)
        else:
            self.btn(dc, acx + w1 + S(6), cy - bh2 // 2, w2, bh2, "固定", "pin", email, style="ghost", radius=7, fs=11.5)
        return ch

    def draw_usage_stats(self, dc, x, y, w, hwnd):
        """Historical per-day token usage card (data from proxy persisted usage_stats.json)."""
        st = STATUS["state"] or {}
        us = st.get("usageStats") or {}
        h = S(118)
        fill_round(dc, x, y, w, h, C_PANEL, 12, border=C_LINE)
        text(dc, "Token 用量统计", x + S(16), y + S(10), S(220), S(20), C_TEXT, F(13, True))
        text(dc, "按天累计 · 本机持久化", x + w - S(166), y + S(13), S(150), S(16), C_FAINT, F(10),
             DT_RIGHT | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX)
        today = us.get("today") or {}
        tot = us.get("total") or {}
        days = us.get("days") or []
        cum_total = tot.get("tokensTotal")
        if cum_total is None:
            cum_total = (tot.get("tokensIn") or 0) + (tot.get("tokensOut") or 0)
        cum_today = today.get("tokensTotal")
        if cum_today is None:
            cum_today = (today.get("tokensIn") or 0) + (today.get("tokensOut") or 0)
        rows = [("累计 tokens", fmt_tok(cum_total)),
                ("今日 tokens", fmt_tok(cum_today)),
                ("今日请求", str(today.get("requests") or 0)),
                ("成功 / 失败", f"{today.get('ok') or 0} / {today.get('fail') or 0}"),
                ("累计请求", str(tot.get("requests") or 0))]
        ry = y + S(38)
        for label, val in rows:
            text(dc, label, x + S(16), ry, S(150), S(16), C_MUTED, F(10.5))
            text(dc, val, x + S(16), ry, S(190), S(16), C_TEXT2, F(11, True),
                 DT_RIGHT | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX)
            ry += S(17)
        cx0 = x + S(230)
        cx1 = x + w - S(20)
        if not days:
            text(dc, "暂无数据 · 收到请求后开始按天统计（重启不丢，存 usage_stats.json）",
                 cx0, y + S(20), cx1 - cx0, h - S(36), C_FAINT, F(11),
                 DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX)
            return h
        vals = [(d.get("tokensTotal") if d.get("tokensTotal") is not None
                 else (d.get("tokensIn") or 0) + (d.get("tokensOut") or 0)) for d in days]
        vmax = max(1, max(vals))
        today_key = time.strftime("%Y-%m-%d")
        base_y = y + h - S(22)
        n = len(days)
        gap = S(6)
        bw = min(S(20), max(S(4), (cx1 - cx0 - gap * (n - 1)) // n))
        total_w = bw * n + gap * (n - 1)
        bx = cx0 + max(0, (cx1 - cx0 - total_w) // 2)
        for d, v in zip(days, vals):
            bh = max(S(3), int((h - S(46)) * v / vmax))
            is_today = d.get("date") == today_key
            col = C_BLUE if is_today else C_GREEN
            if v == 0:
                col = C_TRACK
            fill_round(dc, bx, base_y - bh, bw, bh, col, 3)
            text(dc, (d.get("date") or "")[5:], bx - S(6), base_y + S(4), bw + S(12), S(12),
                 C_BLUE_D if is_today else C_FAINT, F(8.5),
                 DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX)
            bx += bw + gap
        return h

    def draw_overview(self, dc, x, y, w, hwnd, top_clip):
        st = STATUS["state"]
        h = self.draw_pinned(dc, x, y, w, hwnd)
        y += h + S(10)
        alerts = self.build_alerts()
        ah = self.draw_alerts(dc, x, y, w, hwnd, alerts)
        if ah:
            y += ah + S(2)
        kh = self.draw_kpis(dc, x, y, w, hwnd)
        y += kh + S(12)
        y += self.draw_usage_stats(dc, x, y, w, hwnd) + S(12)
        # accounts header
        ord_accs = ordered_accounts(st)
        ranks_emails = [a["email"] for a in ord_accs]
        hdr_h = S(30)
        text(dc, "号池账号", x, y, S(120), hdr_h, C_TEXT, F(15, True))
        cnt = f"{len(st.get('accounts') or [])} 个账号"
        cwv = text_w(dc, "号池账号", F(15, True))
        text(dc, cnt, x + cwv + S(8), y, S(90), hdr_h, C_MUTED, F(11.5))
        # right controls
        mode_w, seg_w = S(112), S(74)
        rb_x = x + w - mode_w
        fill = st.get("orderMode") == "fill"
        self.btn(dc, rb_x, y + (hdr_h - S(28)) // 2, mode_w, S(28), "消耗：顺位" if fill else "消耗：轮询", "mode", None,
                 style="pill-on" if fill else "pill", radius=8, fs=11.5)
        seg2_x = rb_x - S(10) - seg_w
        seg1_x = seg2_x - seg_w
        self.btn(dc, seg1_x, y + (hdr_h - S(28)) // 2, seg_w, S(28), "按周额度", "sort", "week",
                 style="seg-on" if self.list_sort == "week" else "seg", radius=8, fs=11.5)
        self.btn(dc, seg2_x, y + (hdr_h - S(28)) // 2, seg_w, S(28), "按顺位", "sort", "order",
                 style="seg-on" if self.list_sort == "order" else "seg", radius=8, fs=11.5)
        y += hdr_h + S(2)
        # column labels
        cols = self.card_cols(x + S(12), w - S(24))
        lbl_h = S(22)
        fl = F(10.5)
        text(dc, "顺位", cols["order"], y, cols["co"] + S(2), lbl_h, C_FAINT, fl, DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX)
        text(dc, "账号", cols["acct"], y, S(60), lbl_h, C_FAINT, fl)
        text(dc, "状态", cols["status"], y, cols["cs"], lbl_h, C_FAINT, fl)
        text(dc, "5h 余量", cols["q5"], y, cols["cq"], lbl_h, C_FAINT, fl)
        text(dc, "周余量", cols["qw"], y, cols["cq"], lbl_h, C_FAINT, fl)
        text(dc, "Token 到期", cols["tok"], y, cols["ct"], lbl_h, C_FAINT, fl, DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX)
        text(dc, "命中 / 累计 / 换号", cols["met"], y, cols["cm"], lbl_h, C_FAINT, fl, DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX)
        text(dc, "操作", cols["act"], y, cols["ca"], lbl_h, C_FAINT, fl)
        y += lbl_h + S(2)
        accs = sorted_accounts(st, self.list_sort)
        if not accs:
            fill_round(dc, x, y, w, S(70), C_PANEL, 10, border=C_LINE)
            text(dc, "暂无账号", x, y, w, S(70), C_MUTED, F(12), DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX)
            y += S(70)
        for a in accs:
            ch = self.draw_account_card(dc, x, y, w, a, st, ranks_emails, hwnd)
            y += ch + S(8)
        return y

    # ------------------------------------------------ logs page
    def draw_logs(self, dc, x, y, w, hwnd):
        st = STATUS["state"]
        evs = st.get("events") or []
        counts = {
            "all": len(evs),
            "ok": sum(1 for e in evs if e.get("status") == 200),
            "fail": sum(1 for e in evs if e.get("status") != 200),
            "rot": sum(1 for e in evs if e.get("rotated")),
            "warmup": sum(1 for e in evs if e.get("warmup")),
        }
        defs = [("all", "全部", counts["all"]), ("ok", "成功", counts["ok"]), ("fail", "失败", counts["fail"]),
                ("rot", "换号", counts["rot"]), ("warmup", "预热", counts["warmup"])]
        cx = x
        ch_h = S(28)
        for k, label, n in defs:
            f12 = F(11.5, k == self.f_status)
            lbl = f"{label} {n}"
            wch = text_w(dc, lbl, f12) + S(22)
            self.btn(dc, cx, y, wch, ch_h, lbl, "lstatus", k, style="chip-on" if self.f_status == k else "chip", radius=15, fs=11.5)
            cx += wch + S(8)
        y += ch_h + S(10)
        # account filter
        text(dc, "账号", x, y, S(34), ch_h, C_MUTED, F(11.5))
        cx = x + S(36)
        emails = []
        for a in (st.get("accounts") or []):
            if a["email"] not in emails:
                emails.append(a["email"])
        for e in evs:
            if e.get("account") and e["account"] not in emails:
                emails.append(e["account"])
        opts = [("all", "全部")] + [(em, name_of(em)) for em in emails]
        if self.f_acct not in [o[0] for o in opts]:
            self.f_acct = "all"
        for key, label in opts:
            wch = text_w(dc, label, F(11.5)) + S(18)
            self.btn(dc, cx, y, wch, S(26), label, "lacct", key, style="chip-on-green" if self.f_acct == key else "chip", radius=13, fs=11.5)
            cx += wch + S(6)
        y += S(26) + S(10)
        # table columns
        colw = self.log_cols(w)
        cols = [("ID", colw[0]), ("时间", colw[1]), ("模型", colw[2]), ("账号", colw[3]), ("状态", colw[4]),
                ("参数", colw[5]), ("耗时", colw[6]), ("Tokens 入/出/缓存", colw[7]), ("体积", colw[8]), ("备注", colw[9])]
        hh = S(28)
        fill_round(dc, x, y, w, hh, C_SLATE_BG, 8, border=C_LINE_SOFT)
        cx = x
        for name, cw_ in cols:
            text(dc, name, cx + S(8), y, cw_ - S(10), hh, C_MUTED, F(10.5), DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS | DT_NOPREFIX)
            cx += cw_
        y += hh + S(4)
        # filter events
        fstatus, facct = self.f_status, self.f_acct
        filtered = []
        for e in evs:
            s_ = e.get("status")
            if fstatus == "ok" and s_ != 200:
                continue
            if fstatus == "fail" and s_ == 200:
                continue
            if fstatus == "rot" and not e.get("rotated"):
                continue
            if fstatus == "warmup" and not e.get("warmup"):
                continue
            if facct != "all" and e.get("account") != facct:
                continue
            filtered.append(e)
        row_h = S(34)
        vis_top = S(56)
        vis_bottom = self._paint_h
        if not filtered:
            fill_round(dc, x, y, w, S(60), C_PANEL, 10, border=C_LINE)
            text(dc, "没有匹配的请求日志", x, y, w, S(60), C_MUTED, F(12), DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX)
            y += S(60)
        else:
            # skip offscreen rows quickly (painting is clipped to the visible region anyway)
            r_idx = 0
            for e in filtered:
                ry = y + r_idx * row_h
                r_idx += 1
                if (ry + row_h < vis_top + self.scroll - S(40)) or (ry > vis_bottom + self.scroll + row_h):
                    continue
                self._draw_log_row(dc, x, ry, w, colw, e)
            y += len(filtered) * row_h
        text(dc, f"显示 {len(filtered)} / {len(evs)} 条", x, y + S(6), w, S(18), C_MUTED, F(11))
        y += S(26)
        return y

    def log_cols(self, w):
        fixed = [S(34), S(86), S(104), S(82), S(40), S(116), S(84), S(104), S(56)]
        rest = max(S(100), w - sum(fixed))
        return fixed + [rest]

    def _draw_log_row(self, dc, x, y, w, colw, e):
        row_h = S(34)
        ok = e.get("status") == 200
        s_ = e.get("status")
        sc = C_GREEN_D if ok else (C_AMBER_T if s_ == 429 else C_RED_T)
        # bottom separator
        hline(dc, x, y + row_h, w, C_LINE_SOFT)
        cx = x
        # id
        text(dc, str(e.get("id") if e.get("id") is not None else "-"), cx + S(8), y, colw[0] - S(8), row_h, C_FAINT, F(11))
        cx += colw[0]
        # time + session
        text(dc, fmt_time(e.get("ts")), cx + S(8), y + S(2), colw[1] - S(8), S(18), C_TEXT2, F(11.5))
        sess = re.sub(r"^[hb]:", "", str(e.get("session") or ""))[:10]
        if sess:
            text(dc, sess, cx + S(8), y + S(17), colw[1] - S(8), S(14), C_FAINT, F(9.5))
        cx += colw[1]
        # model tag
        model = str(e.get("model") or "—")
        fm = F(10.5)
        mw = min(text_w(dc, model, fm) + S(12), colw[2] - S(10))
        bg_m = C_CHIP_BG
        fill_round(dc, cx + S(6), y + (row_h - S(20)) // 2, mw, S(20), bg_m, 5)
        text(dc, model, cx + S(6), y + (row_h - S(20)) // 2, mw - S(4), S(20), C_TEXT2, fm, DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS | DT_NOPREFIX)
        cx += colw[2]
        # account
        acct = e.get("account")
        text(dc, name_of(acct) if acct else "—", cx + S(8), y, colw[3] - S(8), row_h, C_TEXT2 if acct else C_FAINT, F(11.5), DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS | DT_NOPREFIX)
        cx += colw[3]
        # status
        text(dc, str(s_ if s_ is not None else "—"), cx + S(8), y, colw[4] - S(8), row_h, sc, F(12, True))
        cx += colw[4]
        # params
        px = cx + S(8)
        pe = px + colw[5] - S(12)
        def seg(label, col):
            nonlocal px
            if px >= pe:
                return
            ww = min(text_w(dc, label, F(10.5)) + S(2), pe - px)
            text(dc, label, px, y, ww, row_h, col, F(10.5), DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS | DT_NOPREFIX)
            px += ww + S(6)
        drew = False
        if e.get("warmup"):
            seg("预热", C_VIOLET); drew = True
        elif e.get("persistent"):
            seg("persistent", C_BLUE); drew = True
        if e.get("effort"):
            seg(str(e["effort"]), C_TEXT2); drew = True
        if e.get("context"):
            seg("context:" + str(e["context"]), C_TEXT2); drew = True
        if not drew:
            seg("—", C_FAINT)
        cx += colw[5]
        # duration
        text(dc, fmt_ms(e.get("durMs")), cx + S(4), y, colw[6] - S(12), row_h, C_TEXT2, F(11.5), DT_RIGHT | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX)
        cx += colw[6]
        # tokens
        tk = e.get("tokens")
        if tk:
            tok = f"{fmt_tok(tk.get('input'))} / {fmt_tok(tk.get('output'))} / {fmt_tok(tk.get('cached') if tk.get('cached') is not None else (tk.get('input') or 0))}"
            tcol = C_TEXT2
        else:
            tok, tcol = "—", C_FAINT
        text(dc, tok, cx + S(6), y, colw[7] - S(10), row_h, tcol, F(11), DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS | DT_NOPREFIX)
        cx += colw[7]
        # bytes
        text(dc, fmt_bytes(e.get("bytes")) if e.get("bytes") is not None else "—", cx + S(4), y, colw[8] - S(10), row_h, C_TEXT2, F(11), DT_RIGHT | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX)
        cx += colw[8]
        # remarks
        rx = cx + S(8)
        re_ = x + w - S(6)
        def rem_seg(label, col):
            nonlocal rx
            if rx >= re_:
                return
            ww = min(text_w(dc, label, F(10.5, True)) + S(2), re_ - rx)
            text(dc, label, rx, y, ww, row_h, col, F(10.5, True), DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS | DT_NOPREFIX)
            rx += ww + S(6)
        rdrew = False
        if e.get("rotated") and e.get("attempts") and len(e["attempts"]) > 1:
            for at in e["attempts"][:-1]:
                rem_seg(f"{name_of(at.get('email') or '')} {at.get('status')}", C_AMBER_T); rdrew = True
        if e.get("frozenSkips") and "ALL_FROZEN_FALLBACK" in (e.get("frozenSkips") or []):
            rem_seg("全部冻结·兜底", C_RED_T); rdrew = True
        if e.get("error"):
            rem_seg(str(e["error"])[:60], C_RED_T); rdrew = True
        if not rdrew:
            rem_seg("—", C_FAINT)

    # ------------------------------------------------ frame paint
    def paint(self, hwnd, target=None):
        rc = wt.RECT()
        user32.GetClientRect(hwnd, ctypes.byref(rc))
        W, H = rc.right, rc.bottom
        if W <= 0 or H <= 0:
            return
        if target is None:
            self.hits = []
            self._paint_h = H
        sdc = target if target is not None else user32.GetDC(hwnd)
        if not sdc:
            return
        mdc = gdi32.CreateCompatibleDC(sdc)
        bmp = gdi32.CreateCompatibleBitmap(sdc, W, H)
        old_bmp = gdi32.SelectObject(mdc, bmp)
        gp_begin(mdc)
        try:
            fill_round(mdc, 0, 0, W, H, C_BG, 0)
            sw = S(216)
            th = S(56)
            mx = sw + 1
            cx, cw = mx + S(24), W - mx - S(48)
            st = STATUS.get("state")
            top_y = th + S(16)
            if st is None:
                # loading / error card
                if STATUS.get("err"):
                    card_w, card_h = S(470), S(158)
                    bx, by = (W - card_w) // 2, (H - card_h) // 2
                    fill_round(mdc, bx, by, card_w, card_h, C_PANEL, 12, border=C_RED_LINE)
                    text(mdc, "号池代理启动失败", bx + S(24), by + S(18), card_w - S(48), S(26), C_RED_T, F(16, True))
                    text(mdc, STATUS["err"], bx + S(24), by + S(50), card_w - S(48), S(44), C_TEXT2, F(12), DT_LEFT | DT_WORDBREAK | DT_NOPREFIX)
                    text(mdc, f"请查看日志 {os.path.join(APP_DIR, 'proxy.log')}，修正后重新打开本程序。", bx + S(24), by + S(102), card_w - S(48), S(36), C_MUTED, F(11), DT_LEFT | DT_WORDBREAK | DT_NOPREFIX)
                else:
                    card_w, card_h = S(420), S(148)
                    bx, by = (W - S(216) - card_w) // 2 + S(108), (H - card_h) // 2
                    fill_round(mdc, bx, by, card_w, card_h, C_PANEL, 12, border=C_LINE)
                    self.draw_brand_mark(mdc, bx + S(24), by + S(22), S(34))
                    text(mdc, "Codex Pool", bx + S(68), by + S(20), card_w - S(90), S(22), C_TEXT, F(16, True))
                    text(mdc, "号池控制台", bx + S(68), by + S(42), card_w - S(90), S(16), C_MUTED, F(11))
                    text(mdc, "正在启动号池服务…", bx + S(24), by + S(72), card_w - S(48), S(24), C_TEXT, F(14, True))
                    text(mdc, "首次启动需要读取 Agent2API 账号数据库，通常 2–3 秒。", bx + S(24), by + S(98), card_w - S(48), S(20), C_MUTED, F(11.5))
            else:
                # scrolled content: translate the GDI+ world instead of using DC clipping,
                # then repaint sidebar + topbar on top so overflow never leaks out.
                if _cur_g is not None:
                    gdiplus.GdipTranslateWorldTransform(_cur_g, 0.0, float(-self.scroll), 0)
                if self.page == "overview":
                    end_y = self.draw_overview(mdc, cx, top_y, cw, hwnd, th)
                else:
                    end_y = self.draw_logs(mdc, cx, top_y, cw, hwnd)
                if _cur_g is not None:
                    gdiplus.GdipTranslateWorldTransform(_cur_g, 0.0, float(self.scroll), 0)
                self.content_h = (end_y - top_y) + S(16)
                self.max_scroll = max(0, self.content_h - (H - th - S(8)))
                if self.scroll > self.max_scroll:
                    self.scroll = self.max_scroll
            self.paint_sidebar(mdc, H)
            self.paint_topbar(mdc, W, H, sw)
            # toast overlay
            if st is not None and self.toast and time.time() < self.toast[2]:
                msg, tone, _ = self.toast
                ft = F(12.5, True)
                tw_ = min(text_w(mdc, msg, ft) + S(36), W - S(60))
                th_ = S(38)
                tx, ty = (W - tw_) // 2, H - S(30) - th_
                bg = C_RED if tone == "bad" else C_TEXT
                fill_round(mdc, tx, ty, tw_, th_, bg, 19)
                text(mdc, msg, tx + S(10), ty, tw_ - S(20), th_, rgb(255, 255, 255), ft, DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS | DT_NOPREFIX)
            gp_end()
            gdi32.BitBlt(sdc, 0, 0, W, H, mdc, 0, 0, SRCCOPY)
        finally:
            gp_end()
            gdi32.SelectObject(mdc, old_bmp)
            gdi32.DeleteObject(bmp)
            gdi32.DeleteDC(mdc)
            if target is None:
                user32.ReleaseDC(hwnd, sdc)


# ================================================================ modal rank dialog
DIALOG_CLASS = "CodexRankDlgWnd"
_dlg_ref = None
_dlg_state = {}


def _dlg_wndproc(hwnd, msg, wparam, lparam):
    try:
        if msg == WM_COMMAND:
            cid = wparam & 0xFFFF
            if cid == 1:  # OK
                buf = ctypes.create_unicode_buffer(64)
                user32.GetWindowTextW(_dlg_state.get("edit"), buf, 64)
                raw = buf.value.strip()
                max_n = _dlg_state.get("max", 1)
                try:
                    val = int(raw)
                except ValueError:
                    val = None
                if val is None or val < 1 or val > max_n:
                    user32.MessageBoxW(hwnd, f"请输入 1 ~ {max_n} 的数字", "编辑消耗顺位", 0x30)
                    user32.SetFocus(_dlg_state.get("edit"))
                    return 0
                _dlg_state["result"] = val
                user32.DestroyWindow(hwnd)
                return 0
            if cid == 2:  # Cancel
                _dlg_state["result"] = None
                user32.DestroyWindow(hwnd)
                return 0
        elif msg == WM_CLOSE:
            _dlg_state["result"] = None
            user32.DestroyWindow(hwnd)
            return 0
        elif msg == WM_DESTROY:
            user32.PostQuitMessage(0)
            return 0
    except Exception:
        pass
    return user32.DefWindowProcW(hwnd, msg, wparam, lparam)


def run_rank_dialog(parent, prompt, initial, max_n):
    global _dlg_ref
    try:
        hinst = kernel32.GetModuleHandleW(None)
        if _dlg_ref is None:
            _dlg_ref = WNDPROC(_dlg_wndproc)
            wc = WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
            wc.lpfnWndProc = _dlg_ref
            wc.hInstance = hinst
            wc.hCursor = user32.LoadCursorW(None, ctypes.c_void_p(IDC_ARROW))
            wc.hbrBackground = brush(C_PANEL)
            wc.lpszClassName = DIALOG_CLASS
            user32.RegisterClassExW(ctypes.byref(wc))
        pr = wt.RECT()
        user32.GetWindowRect(parent, ctypes.byref(pr))
        dw, dh = S(384), S(164)
        dx, dy = pr.left + (pr.right - pr.left - dw) // 2, pr.top + (pr.bottom - pr.top - dh) // 2
        dlg = user32.CreateWindowExW(0, DIALOG_CLASS, "编辑消耗顺位", WS_POPUP | WS_CAPTION | WS_SYSMENU,
                                     dx, dy, dw, dh, parent, None, hinst, None)
        if not dlg:
            return None
        f14 = GF(13.5)
        lbl = user32.CreateWindowExW(0, "STATIC", prompt, WS_CHILD | WS_VISIBLE | ES_LEFT,
                                     S(18), S(16), dw - S(36), S(44), dlg, None, hinst, None)
        user32.SendMessageW(lbl, WM_SETFONT, f14, 1)
        edit = user32.CreateWindowExW(0x200, "EDIT", initial, WS_CHILD | WS_VISIBLE | WS_TABSTOP | ES_NUMBER | ES_AUTOHSCROLL | WS_BORDER,
                                      S(18), S(62), S(120), S(28), dlg, ctypes.c_void_p(101), hinst, None)
        user32.SendMessageW(edit, WM_SETFONT, GF(14, True), 1)
        okb = user32.CreateWindowExW(0, "BUTTON", "确定", WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_DEFPUSHBUTTON,
                                     dw - S(176), S(112), S(72), S(30), dlg, ctypes.c_void_p(1), hinst, None)
        cnb = user32.CreateWindowExW(0, "BUTTON", "取消", WS_CHILD | WS_VISIBLE | WS_TABSTOP | BS_PUSHBUTTON,
                                     dw - S(94), S(112), S(72), S(30), dlg, ctypes.c_void_p(2), hinst, None)
        user32.SendMessageW(okb, WM_SETFONT, GF(12.5), 1)
        user32.SendMessageW(cnb, WM_SETFONT, GF(12.5), 1)
        _dlg_state.clear()
        _dlg_state.update({"edit": edit, "result": None, "max": int(max_n)})
        user32.EnableWindow(parent, False)
        user32.ShowWindow(dlg, SW_SHOW)
        user32.UpdateWindow(dlg)
        user32.SetForegroundWindow(dlg)
        user32.SetFocus(edit)
        user32.SendMessageW(edit, 0x00B1, 0, -1)  # EM_SETSEL(0, -1) select all
        msg = wt.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == WM_KEYDOWN and msg.hWnd in (edit, dlg):
                if msg.wParam == VK_RETURN:
                    user32.SendMessageW(dlg, WM_COMMAND, 1, 0)
                    continue
                if msg.wParam == VK_ESCAPE:
                    user32.SendMessageW(dlg, WM_COMMAND, 2, 0)
                    continue
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        user32.EnableWindow(parent, True)
        user32.SetForegroundWindow(parent)
        return _dlg_state.get("result")
    except Exception as e:
        _log(f"rank dialog failed: {type(e).__name__}: {e}")
        try:
            user32.DestroyWindow(dlg)
        except Exception:
            pass
        try:
            user32.EnableWindow(parent, True)
            user32.SetForegroundWindow(parent)
        except Exception:
            pass
        return None


# ================================================================ window
UI = AppUI()
_wndproc_ref = None
_hbrush_bg = None


def _loword(l):
    return l & 0xFFFF


def _hiword(l):
    return (l >> 16) & 0xFFFF


def _signed_hiword(l):
    v = (l >> 16) & 0xFFFF
    return v - 0x10000 if v >= 0x8000 else v


def _wndproc(hwnd, msg, wparam, lparam):
    global HWND_MAIN
    try:
        if msg == WM_PAINT:
            ps = PAINTSTRUCT()
            hdc = user32.BeginPaint(hwnd, ctypes.byref(ps))
            try:
                UI.paint(hwnd)
            finally:
                user32.EndPaint(hwnd, ctypes.byref(ps))
            return 0
        if msg == WM_ERASEBKGND:
            return 1
        if msg == 0x0318:  # WM_PRINTCLIENT -> paint into caller-supplied HDC
            try:
                UI.paint(hwnd, wparam)
            except Exception as e:
                _log(f"printclient error: {type(e).__name__}: {e}")
            return 0
        if msg == WM_SIZE:
            user32.InvalidateRect(hwnd, None, False)
            return 0
        if msg == WM_GETMINMAXINFO:
            mmi = ctypes.cast(lparam, ctypes.POINTER(MINMAXINFO)).contents
            mmi.ptMinTrackSize.x = S(1120)
            mmi.ptMinTrackSize.y = S(700)
            return 0
        if msg == WM_LBUTTONDOWN:
            UI.on_click(_loword(lparam), _hiword(lparam), hwnd)
            return 0
        if msg == WM_MOUSEMOVE:
            UI.on_mouse_move(_loword(lparam), _hiword(lparam), hwnd)
            return 0
        if msg == WM_MOUSEWHEEL:
            delta = _signed_hiword(wparam)
            UI.on_wheel(delta, hwnd)
            return 0
        if msg == WM_SETCURSOR:
            if _loword(lparam) == 1:  # HTCLIENT
                hc = user32.LoadCursorW(None, ctypes.c_void_p(IDC_HAND if UI.hover else IDC_ARROW))
                user32.SetCursor(hc)
                return 1
        if msg == WM_TIMER:
            if UI.toast and time.time() >= UI.toast[2]:
                UI.toast = None
                user32.InvalidateRect(hwnd, None, False)
            return 0
        if msg == WM_APP_STATE:
            UI.drain_toasts()
            user32.InvalidateRect(hwnd, None, False)
            return 0
        if msg == WM_APP_TOAST:
            UI.drain_toasts()
            user32.InvalidateRect(hwnd, None, False)
            return 0
        if msg == WM_CLOSE:
            _log("window close requested -> cleanup")
            try:
                cleanup()
            finally:
                user32.DestroyWindow(hwnd)
            return 0
        if msg == WM_DESTROY:
            HWND_MAIN = None
            user32.PostQuitMessage(0)
            return 0
    except Exception as e:
        _log(f"wndproc error: {type(e).__name__}: {e}")
    return user32.DefWindowProcW(hwnd, msg, wparam, lparam)


def run_gui() -> int:
    global HWND_MAIN, _wndproc_ref, _hbrush_bg, SCALE
    try:
        user32.SetProcessDPIAware()
        dpi = user32.GetDpiForSystem()
        SCALE = max(1.0, dpi / 96.0)
    except Exception:
        SCALE = 1.0
    if not gp_startup():
        _log("GDI+ startup failed; UI rendering will be unavailable")
    hinst = kernel32.GetModuleHandleW(None)
    _hbrush_bg = brush(C_BG)
    _wndproc_ref = WNDPROC(_wndproc)
    wc = WNDCLASSEXW()
    wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
    wc.lpfnWndProc = _wndproc_ref
    wc.hInstance = hinst
    wc.hCursor = user32.LoadCursorW(None, ctypes.c_void_p(IDC_ARROW))
    wc.hbrBackground = _hbrush_bg
    wc.lpszClassName = "CodexPoolAppWnd"
    if not user32.RegisterClassExW(ctypes.byref(wc)):
        _log(f"RegisterClassExW failed err={ctypes.get_last_error()}")
        return 2
    W, H = S(1380), S(900)
    sw, sh = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
    x, y = max(0, (sw - W) // 2), max(0, (sh - H) // 2)
    HWND_MAIN = user32.CreateWindowExW(0, "CodexPoolAppWnd", TITLE, WS_OVERLAPPEDWINDOW,
                                       x, y, W, H, None, None, hinst, None)
    if not HWND_MAIN:
        _log(f"CreateWindowExW failed err={ctypes.get_last_error()}")
        return 3
    threading.Thread(target=services_thread, daemon=True).start()
    user32.SetTimer(HWND_MAIN, 1, 250, None)
    user32.ShowWindow(HWND_MAIN, SW_SHOW)
    user32.UpdateWindow(HWND_MAIN)
    try:
        user32.SetForegroundWindow(HWND_MAIN)
    except Exception:
        pass
    msg = wt.MSG()
    while True:
        r = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
        if r <= 0:
            break
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))
    return 0


if __name__ == "__main__":
    if _already_running():
        _log("another instance is already running -> focused existing window")
        sys.exit(0)
    try:
        rc = run_gui()
    except Exception as exc:
        _log(f"fatal: {type(exc).__name__}: {exc}")
        try:
            cleanup()
        except Exception:
            pass
        rc = 1
    sys.exit(rc)
