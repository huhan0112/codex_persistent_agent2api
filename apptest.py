import ctypes, ctypes.wintypes as wt, sys, time
from PIL import ImageGrab
u = ctypes.windll.user32
u.GetWindowRect.argtypes=[wt.HWND, ctypes.POINTER(wt.RECT)]
u.ClientToScreen.argtypes=[wt.HWND, ctypes.POINTER(wt.POINT)]
u.FindWindowW.restype = wt.HWND
u.FindWindowW.argtypes=[wt.LPCWSTR, wt.LPCWSTR]

def find(cls='CodexPoolAppWnd'):
    h = u.FindWindowW(cls, None)
    return h

def geometry(h):
    r = wt.RECT(); u.GetWindowRect(h, ctypes.byref(r))
    pt = wt.POINT(0,0); u.ClientToScreen(h, ctypes.byref(pt))
    return r, (pt.x, pt.y)

def click(h, x, y, hold=0.05):
    lp = (int(y) << 16) | (int(x) & 0xFFFF)
    u.PostMessageW(h, 0x0200, 0, lp)
    time.sleep(0.05)
    u.PostMessageW(h, 0x0201, 1, lp)
    time.sleep(hold)
    u.PostMessageW(h, 0x0202, 0, lp)
    time.sleep(0.35)

def wheel(h, delta, x=600, y=400):
    # WM_MOUSEWHEEL lparam is screen coords
    r, (cx0, cy0) = geometry(h)
    sx, sy = cx0 + x, cy0 + y
    wp = (int(delta) & 0xFFFF) << 16
    lp = (int(sy) << 16) | (int(sx) & 0xFFFF)
    u.PostMessageW(h, 0x020A, ctypes.c_void_p(wp).value, lp)
    time.sleep(0.3)

def shot(h, path):
    import cap
    cap.capture(h, path)


def key(h, vk):
    u.PostMessageW(h, 0x0100, vk, 0)
    time.sleep(0.05)

if __name__ == '__main__':
    cmd = sys.argv[1]
    h = find()
    print('hwnd', h, geometry(h) if h else None)
    if cmd == 'shot':
        shot(h, sys.argv[2])
    elif cmd == 'click':
        click(h, int(sys.argv[2]), int(sys.argv[3]))
        if len(sys.argv) > 5: shot(h, sys.argv[5])
    elif cmd == 'wheel':
        wheel(h, int(sys.argv[2]), int(sys.argv[3]) if len(sys.argv)>3 else 600, int(sys.argv[4]) if len(sys.argv)>4 else 400)
        if len(sys.argv) > 5: shot(h, sys.argv[5])
