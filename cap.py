import ctypes, ctypes.wintypes as wt, sys, time
from PIL import Image

u = ctypes.windll.user32
g = ctypes.windll.gdi32

u.FindWindowW.restype = wt.HWND
u.FindWindowW.argtypes = [wt.LPCWSTR, wt.LPCWSTR]
u.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
u.IsIconic.argtypes = [wt.HWND]
u.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
u.GetDC.argtypes = [wt.HWND]; u.GetDC.restype = ctypes.c_void_p
u.ReleaseDC.argtypes = [wt.HWND, ctypes.c_void_p]
u.SendMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
u.SendMessageW.restype = ctypes.c_void_p
u.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
u.ClientToScreen.argtypes = [wt.HWND, ctypes.POINTER(wt.POINT)]
g.CreateCompatibleDC.argtypes = [ctypes.c_void_p]; g.CreateCompatibleDC.restype = ctypes.c_void_p
g.CreateCompatibleBitmap.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]; g.CreateCompatibleBitmap.restype = wt.HBITMAP
g.SelectObject.argtypes = [ctypes.c_void_p, wt.HGDIOBJ]; g.SelectObject.restype = wt.HGDIOBJ
g.DeleteObject.argtypes = [wt.HGDIOBJ]
g.DeleteDC.argtypes = [ctypes.c_void_p]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wt.DWORD), ("biWidth", ctypes.c_long), ("biHeight", ctypes.c_long),
                ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
                ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", ctypes.c_long), ("biYPelsPerMeter", ctypes.c_long),
                ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD)]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wt.DWORD * 3)]


g.GetDIBits.argtypes = [ctypes.c_void_p, wt.HBITMAP, wt.UINT, wt.UINT, ctypes.c_void_p, ctypes.POINTER(BITMAPINFO), wt.UINT]
g.GetDIBits.restype = ctypes.c_int


def capture(hwnd, path):
    if u.IsIconic(hwnd):
        u.ShowWindow(hwnd, 9)  # SW_RESTORE
        time.sleep(0.4)
    rc = wt.RECT()
    u.GetClientRect(hwnd, ctypes.byref(rc))
    W, H = rc.right, rc.bottom
    sdc = u.GetDC(hwnd)
    mdc = g.CreateCompatibleDC(sdc)
    bmp = g.CreateCompatibleBitmap(sdc, W, H)
    old = g.SelectObject(mdc, bmp)
    u.PrintWindow.argtypes = [wt.HWND, ctypes.c_void_p, wt.UINT]
    u.PrintWindow.restype = wt.BOOL
    ok = u.PrintWindow(hwnd, mdc, 2)
    g.SelectObject(mdc, old)
    bmi = BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = W
    bmi.bmiHeader.biHeight = -H
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bmi.bmiHeader.biCompression = 0
    buf = ctypes.create_string_buffer(W * H * 4)
    r = g.GetDIBits(mdc, bmp, 0, H, ctypes.cast(buf, ctypes.c_void_p), ctypes.byref(bmi), 0)
    if r == 0:
        print("GetDIBits failed")
    g.DeleteObject(bmp)
    g.DeleteDC(mdc)
    u.ReleaseDC(hwnd, sdc)
    im = Image.frombuffer("RGBA", (W, H), buf.raw, "raw", "BGRA", 0, 1).convert("RGB")
    im.save(path)
    print("saved", path, W, H)


if __name__ == "__main__":
    h = u.FindWindowW("CodexPoolAppWnd", None)
    if not h:
        print("window not found")
        sys.exit(1)
    if len(sys.argv) > 2:
        # optional crop: x y w h
        rc = wt.RECT(); u.GetWindowRect(h, ctypes.byref(rc))
        tmp = sys.argv[1] + ".tmp.png"
        capture(h, tmp)
        from PIL import Image as I
        im = I.open(tmp)
        x, y, w, hh = map(int, sys.argv[2:6])
        im.crop((x, y, x + w, y + hh)).save(sys.argv[1])
        print("cropped", sys.argv[1])
        import os; os.remove(tmp)
    else:
        capture(h, sys.argv[1])
