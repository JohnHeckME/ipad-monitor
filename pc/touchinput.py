"""Windows touch injection: iPad touches become real touchscreen input on the PC.

With touch input, Windows and apps treat the iPad like a touchscreen: a one-finger
swipe scrolls web pages and lists (with momentum), a tap clicks, press-and-hold is a
right-click, and dragging a window's title bar moves it. Text is selected the
touchscreen way: press-and-hold or double-tap a word, then drag the handles.

Uses InjectTouchInput (Windows 8+). No touchscreen hardware or admin rights needed.
"""
from __future__ import annotations

import ctypes
import sys
import threading
import time
from ctypes import wintypes

PT_TOUCH = 2
POINTER_FLAG_INRANGE = 0x00000002
POINTER_FLAG_INCONTACT = 0x00000004
POINTER_FLAG_DOWN = 0x00010000
POINTER_FLAG_UPDATE = 0x00020000
POINTER_FLAG_UP = 0x00040000
TOUCH_MASK_CONTACTAREA = 0x1
TOUCH_MASK_PRESSURE = 0x4
TOUCH_FEEDBACK_DEFAULT = 0x1

KEEPALIVE_S = 0.1   # Windows cancels a touch contact that stops getting updates
STUCK_S = 15.0      # lift a contact if the iPad goes silent this long (lost "up")


class POINTER_INFO(ctypes.Structure):
    _fields_ = [
        ("pointerType", ctypes.c_uint32),
        ("pointerId", ctypes.c_uint32),
        ("frameId", ctypes.c_uint32),
        ("pointerFlags", ctypes.c_uint32),
        ("sourceDevice", wintypes.HANDLE),
        ("hwndTarget", wintypes.HWND),
        ("ptPixelLocation", wintypes.POINT),
        ("ptHimetricLocation", wintypes.POINT),
        ("ptPixelLocationRaw", wintypes.POINT),
        ("ptHimetricLocationRaw", wintypes.POINT),
        ("dwTime", ctypes.c_uint32),
        ("historyCount", ctypes.c_uint32),
        ("InputData", ctypes.c_int32),
        ("dwKeyStates", ctypes.c_uint32),
        ("PerformanceCount", ctypes.c_uint64),
        ("ButtonChangeType", ctypes.c_int),
    ]


class POINTER_TOUCH_INFO(ctypes.Structure):
    _fields_ = [
        ("pointerInfo", POINTER_INFO),
        ("touchFlags", ctypes.c_uint32),
        ("touchMask", ctypes.c_uint32),
        ("rcContact", wintypes.RECT),
        ("rcContactRaw", wintypes.RECT),
        ("orientation", ctypes.c_uint32),
        ("pressure", ctypes.c_uint32),
    ]


_init_lock = threading.Lock()
_initialized = False


def _initialize(u32) -> None:
    global _initialized
    with _init_lock:
        if _initialized:
            return
        u32.InitializeTouchInjection.argtypes = [ctypes.c_uint32, wintypes.DWORD]
        u32.InitializeTouchInjection.restype = wintypes.BOOL
        u32.InjectTouchInput.argtypes = [ctypes.c_uint32, ctypes.POINTER(POINTER_TOUCH_INFO)]
        u32.InjectTouchInput.restype = wintypes.BOOL
        if not u32.InitializeTouchInjection(1, TOUCH_FEEDBACK_DEFAULT):
            raise OSError(ctypes.get_last_error(), "InitializeTouchInjection failed")
        _initialized = True


class TouchInjector:
    """One-finger touchscreen on the streamed monitor. Same handle() API as MouseInjector."""

    def __init__(self, mon: dict):
        if sys.platform != "win32":
            raise OSError("touch injection needs Windows")
        self.mon = mon
        self.u32 = ctypes.WinDLL("user32", use_last_error=True)
        try:  # physical pixels on every monitor, whatever the scaling (per-monitor v2)
            self.u32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        except (AttributeError, OSError):
            pass
        _initialize(self.u32)
        self.lock = threading.Lock()
        self.down = False
        self.pos = (0, 0)
        self.last_event = 0.0
        self.closed = threading.Event()
        threading.Thread(target=self._keepalive, daemon=True).start()

    def _inject(self, flags: int, x: int, y: int) -> bool:
        info = POINTER_TOUCH_INFO()
        info.pointerInfo.pointerType = PT_TOUCH
        info.pointerInfo.pointerId = 0
        info.pointerInfo.pointerFlags = flags
        info.pointerInfo.ptPixelLocation = wintypes.POINT(x, y)
        info.touchMask = TOUCH_MASK_CONTACTAREA | TOUCH_MASK_PRESSURE
        info.rcContact = wintypes.RECT(x - 2, y - 2, x + 2, y + 2)
        info.pressure = 512
        ok = bool(self.u32.InjectTouchInput(1, ctypes.byref(info)))
        if not ok:
            print(f"touch: InjectTouchInput failed (error {ctypes.get_last_error()})")
        return ok

    def handle(self, phase: int, x: float, y: float) -> None:
        m = self.mon
        px = int(m["left"] + min(max(x, 0.0), 0.9999) * m["width"])
        py = int(m["top"] + min(max(y, 0.0), 0.9999) * m["height"])
        with self.lock:
            self.last_event = time.monotonic()
            if phase == 0:
                if self.down:  # a lost "up": end the old contact first
                    self._inject(POINTER_FLAG_UP, *self.pos)
                self.down = self._inject(
                    POINTER_FLAG_DOWN | POINTER_FLAG_INRANGE | POINTER_FLAG_INCONTACT, px, py)
                self.pos = (px, py)
            elif phase == 1 and self.down:
                self._inject(POINTER_FLAG_UPDATE | POINTER_FLAG_INRANGE | POINTER_FLAG_INCONTACT, px, py)
                self.pos = (px, py)
            elif phase == 2 and self.down:
                self._inject(POINTER_FLAG_UP, px, py)
                self.down = False

    def _keepalive(self) -> None:
        # The iPad sends nothing while a finger rests still, but Windows needs updates
        # to keep the contact alive (that's what makes press-and-hold work).
        while not self.closed.wait(KEEPALIVE_S):
            with self.lock:
                if not self.down:
                    continue
                if time.monotonic() - self.last_event > STUCK_S:
                    self._inject(POINTER_FLAG_UP, *self.pos)
                    self.down = False
                else:
                    self._inject(POINTER_FLAG_UPDATE | POINTER_FLAG_INRANGE | POINTER_FLAG_INCONTACT,
                                 *self.pos)

    def close(self) -> None:
        """Lift any finger still down (e.g. the cable was pulled mid-swipe)."""
        with self.lock:
            if self.down:
                self._inject(POINTER_FLAG_UP, *self.pos)
                self.down = False
        self.closed.set()
