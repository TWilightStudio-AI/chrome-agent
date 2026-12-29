"""Off-screen window guard and foreground watcher (Windows).

Chrome clamps new windows and bubbles (translate, downloads, permission prompts) onto the visible
display, and ``--window-position`` is ignored by an already running Chrome. While the guard is armed,
an out-of-context WinEvent hook sees every top-level window of *our* browser process the moment it is
created or shown and moves it to the off-screen point with
``SetWindowPos(..., SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_NOOWNERZORDER)`` --
no activation, no z-order change, no focus change. Windows of other processes are never touched.

On other platforms every class here degrades to a harmless no-op so the module imports everywhere.
"""
import sys
import threading
import time

from .config import OFFSCREEN_POINT

IS_WINDOWS = sys.platform == "win32"

SWP_NOSIZE, SWP_NOZORDER, SWP_NOACTIVATE, SWP_NOOWNERZORDER = 0x0001, 0x0004, 0x0010, 0x0200
OFFSCREEN_SWP_FLAGS = SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_NOOWNERZORDER
EVENT_SYSTEM_FOREGROUND = 0x0003
EVENT_OBJECT_CREATE = 0x8000
EVENT_OBJECT_SHOW = 0x8002
EVENT_OBJECT_LOCATIONCHANGE = 0x800B
WINEVENT_OUTOFCONTEXT = 0x0000
WINEVENT_SKIPOWNPROCESS = 0x0002
OBJID_WINDOW = 0
GA_ROOT = 2
GW_OWNER = 4
WM_QUIT = 0x0012
CHROME_WINDOW_CLASS = "Chrome_WidgetWin_1"

if IS_WINDOWS:
    import ctypes
    import ctypes.wintypes as W

    u32 = ctypes.WinDLL("user32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    WinEventProc = ctypes.WINFUNCTYPE(None, W.HANDLE, W.DWORD, W.HWND, W.LONG, W.LONG, W.DWORD, W.DWORD)
    EnumProc = ctypes.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)
    u32.SetWinEventHook.restype = W.HANDLE
    u32.SetWinEventHook.argtypes = [W.DWORD, W.DWORD, W.HMODULE, WinEventProc, W.DWORD, W.DWORD, W.DWORD]
    u32.UnhookWinEvent.argtypes = [W.HANDLE]
    u32.GetAncestor.restype = W.HWND
    u32.GetAncestor.argtypes = [W.HWND, W.UINT]
    u32.GetWindow.restype = W.HWND
    u32.GetWindow.argtypes = [W.HWND, W.UINT]
    u32.GetForegroundWindow.restype = W.HWND
    u32.GetWindowThreadProcessId.argtypes = [W.HWND, ctypes.POINTER(W.DWORD)]
    u32.GetWindowRect.argtypes = [W.HWND, ctypes.POINTER(W.RECT)]
    u32.SetWindowPos.argtypes = [W.HWND, W.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                 W.UINT]
    u32.IsWindowVisible.argtypes = [W.HWND]
    u32.IsIconic.argtypes = [W.HWND]
    u32.GetClassNameW.argtypes = [W.HWND, W.LPWSTR, ctypes.c_int]
    u32.EnumWindows.argtypes = [EnumProc, W.LPARAM]
    u32.PostThreadMessageW.argtypes = [W.DWORD, W.UINT, W.WPARAM, W.LPARAM]
    u32.SetForegroundWindow.argtypes = [W.HWND]


def foreground_window():
    """(hwnd, pid) of the current foreground window; (0, 0) off Windows."""
    if not IS_WINDOWS:
        return 0, 0
    hwnd = u32.GetForegroundWindow()
    return int(hwnd or 0), pid_of(hwnd) if hwnd else 0


def pid_of(hwnd):
    pid = W.DWORD()
    u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def _rect(hwnd):
    r = W.RECT()
    u32.GetWindowRect(hwnd, ctypes.byref(r))
    return r.left, r.top, r.right, r.bottom


def _class(hwnd):
    buf = ctypes.create_unicode_buffer(128)
    u32.GetClassNameW(hwnd, buf, 128)
    return buf.value


def virtual_screen():
    """Rectangle covering all monitors (SM_XVIRTUALSCREEN etc.)."""
    if not IS_WINDOWS:
        return 0, 0, 0, 0
    x, y = u32.GetSystemMetrics(76), u32.GetSystemMetrics(77)
    return x, y, x + u32.GetSystemMetrics(78), y + u32.GetSystemMetrics(79)


def rect_on_screen(rect, screen=None):
    sx0, sy0, sx1, sy1 = screen or virtual_screen()
    left, top, right, bottom = rect
    return right > sx0 and left < sx1 and bottom > sy0 and top < sy1


def browser_windows(pids):
    """Top-level Chrome windows that belong to the given process ids."""
    if not IS_WINDOWS:
        return []
    pids = set(int(p) for p in pids)
    found = []

    @EnumProc
    def callback(hwnd, _lparam):
        if pid_of(hwnd) in pids and _class(hwnd) == CHROME_WINDOW_CLASS:
            found.append(int(hwnd))
        return True
    u32.EnumWindows(callback, 0)
    return found


def window_facts(hwnd):
    rect = _rect(hwnd)
    return {"hwnd": int(hwnd), "visible": bool(u32.IsWindowVisible(hwnd)), "iconic": bool(u32.IsIconic(hwnd)),
            "rect": list(rect), "on_screen": rect_on_screen(rect),
            "foreground": int(u32.GetForegroundWindow() or 0) == int(hwnd)}


def move_offscreen(hwnd, point=OFFSCREEN_POINT):
    if not IS_WINDOWS:
        return False
    return bool(u32.SetWindowPos(hwnd, None, int(point[0]), int(point[1]), 0, 0, OFFSCREEN_SWP_FLAGS))


def restore_foreground(original_hwnd, original_pid, intruder_pid):
    """Hand the foreground back if (and only if) our browser took it from the original window."""
    if not IS_WINDOWS:
        return False
    current, pid = foreground_window()
    if pid != intruder_pid or not original_hwnd or pid_of(original_hwnd) != original_pid:
        return False
    u32.SetForegroundWindow(original_hwnd)
    deadline = time.monotonic() + 0.3  # the switch is asynchronous; give it a moment
    while time.monotonic() < deadline:
        if foreground_window()[0] == original_hwnd:
            return True
        time.sleep(0.01)
    return foreground_window()[0] == original_hwnd


class OffscreenGuard(object):
    """Keep every new window of our browser process off-screen.

    * new windows (did not exist when the guard was armed) are moved at EVENT_OBJECT_CREATE,
      i.e. before they are ever painted on the display, and adopted;
    * windows owned by adopted windows (Chrome bubbles) are moved for the life of the guard;
    * pre-existing windows, minimized windows and windows of other processes are never touched.
    ``.moved`` records (hwnd, rect_when_seen, ms_after_start, reason).
    """

    def __init__(self, pids, point=OFFSCREEN_POINT):
        self.pids = set(int(p) for p in pids)
        self.point = point
        self.moved = []
        self.adopted = set()
        self._existing = set()
        self._thread = None
        self._tid = None
        self._ready = threading.Event()
        self._lock = threading.Lock()
        self._t0 = time.monotonic()
        self.foreground_before = foreground_window()

    def start(self):
        if not IS_WINDOWS:
            return self
        self._existing = set(browser_windows(self.pids))
        self._thread = threading.Thread(target=self._loop, name="chrome-agent-offscreen", daemon=True)
        self._thread.start()
        self._ready.wait(5)
        return self

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()
        return False

    def add_pid(self, pid):
        self.pids.add(int(pid))

    def _owned_by_adopted(self, hwnd):
        owner = u32.GetWindow(hwnd, GW_OWNER)
        hops = 0
        while owner and hops < 8:
            if int(owner) in self.adopted:
                return True
            owner = u32.GetWindow(owner, GW_OWNER)
            hops += 1
        return False

    def handle(self, hwnd, created=False):
        if not hwnd:
            return
        h = int(hwnd)
        root = u32.GetAncestor(hwnd, GA_ROOT)
        if not root or int(root) != h:
            return
        if pid_of(hwnd) not in self.pids or _class(hwnd) != CHROME_WINDOW_CLASS:
            return
        if h in self.adopted:
            why = "adopted"
        elif h not in self._existing:
            why = "new"
        elif self._owned_by_adopted(hwnd):
            why = "owned"
        else:
            return
        if u32.IsIconic(hwnd):
            return
        if not created and not u32.IsWindowVisible(hwnd):
            return
        rect = _rect(hwnd)
        with self._lock:
            if why == "new":
                self.adopted.add(h)
        if not rect_on_screen(rect):
            return
        move_offscreen(hwnd, self.point)
        with self._lock:
            self.moved.append((h, list(rect), int((time.monotonic() - self._t0) * 1000),
                               why + ("/create" if created else "")))

    def sweep(self):
        for hwnd in browser_windows(self.pids):
            try:
                self.handle(hwnd)
            except Exception:
                pass

    def _loop(self):
        self._tid = k32.GetCurrentThreadId()

        def proc(_hook, event, hwnd, id_object, id_child, _thread, _time):
            if id_object == OBJID_WINDOW and id_child == 0:
                try:
                    self.handle(hwnd, created=(event == EVENT_OBJECT_CREATE))
                except Exception:
                    pass
        self._proc = WinEventProc(proc)  # keep a reference alive
        hooks = [u32.SetWinEventHook(ev, ev, None, self._proc, 0, 0,
                                     WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS)
                 for ev in (EVENT_OBJECT_CREATE, EVENT_OBJECT_SHOW, EVENT_OBJECT_LOCATIONCHANGE)]
        self._ready.set()
        msg = W.MSG()
        while u32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            u32.TranslateMessage(ctypes.byref(msg))
            u32.DispatchMessageW(ctypes.byref(msg))
        for hook in hooks:
            if hook:
                u32.UnhookWinEvent(hook)

    def stop(self):
        if not IS_WINDOWS:
            return self
        self.sweep()
        if self._tid:
            u32.PostThreadMessageW(self._tid, WM_QUIT, 0, 0)
            self._tid = None
        if self._thread:
            self._thread.join(3)
            self._thread = None
        return self


class ForegroundWatch(object):
    """Record the foreground window before an operation; afterwards report whether it changed and,
    if our browser took it, hand it back to the original window."""

    def __init__(self, browser_pids=()):
        self.pids = set(int(p) for p in browser_pids)
        self.before = foreground_window()
        self.after = None
        self.restored = False

    def finish(self):
        self.after = foreground_window()
        if IS_WINDOWS and self.after != self.before and self.after[1] in self.pids:
            self.restored = restore_foreground(self.before[0], self.before[1], self.after[1])
            self.after = foreground_window()
        return self.report()

    def report(self):
        if not IS_WINDOWS:
            # the foreground window is only observable on Windows; do not claim what was not measured
            return {"foreground_before": None, "foreground_after": None, "foreground_unchanged": None,
                    "foreground_restored": False}
        return {"foreground_before": self.before[0], "foreground_after": (self.after or self.before)[0],
                "foreground_unchanged": (self.after or self.before) == self.before,
                "foreground_restored": self.restored}
