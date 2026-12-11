"""Windows touch injection: iPad touches become real touchscreen input on the PC.

With touch input, Windows and apps treat the iPad like a touchscreen: a one-finger
swipe scrolls web pages and lists (with momentum), two fingers pinch to zoom
(browsers, maps, photos, PDFs), a tap clicks, press-and-hold is a
right-click, and dragging a window's title bar moves it. Text is selected the
touchscreen way: press-and-hold or double-tap a word, then drag the handles.

The Apple Pencil becomes a Windows pen with pressure and tilt (synthetic pointer
device, Windows 10 1809+), so OneNote, Krita, Photoshop and other Windows Ink apps
draw pressure-sensitive strokes while a finger still scrolls.

Uses InjectTouchInput (Windows 8+) and InjectSyntheticPointerInput for the pen.
No touchscreen or pen hardware and no admin rights needed.
"""
from __future__ import annotations

import ctypes
import sys
import threading
import time
from ctypes import wintypes

PT_TOUCH = 2
PT_PEN = 3
PEN_MASK_PRESSURE = 0x1
PEN_MASK_TILT_X = 0x4
PEN_MASK_TILT_Y = 0x8
POINTER_FEEDBACK_DEFAULT = 1
POINTER_FLAG_INRANGE = 0x00000002
POINTER_FLAG_INCONTACT = 0x00000004
POINTER_FLAG_DOWN = 0x00010000
POINTER_FLAG_UPDATE = 0x00020000
POINTER_FLAG_UP = 0x00040000
TOUCH_MASK_CONTACTAREA = 0x1
TOUCH_MASK_PRESSURE = 0x4
TOUCH_FEEDBACK_DEFAULT = 0x1

MAX_CONTACTS = 5    # fingers at once (two for pinch zoom and two-finger pan)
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


class POINTER_PEN_INFO(ctypes.Structure):
    _fields_ = [
        ("pointerInfo", POINTER_INFO),
        ("penFlags", ctypes.c_uint32),
        ("penMask", ctypes.c_uint32),
        ("pressure", ctypes.c_uint32),
        ("rotation", ctypes.c_uint32),
        ("tiltX", ctypes.c_int32),
        ("tiltY", ctypes.c_int32),
    ]


class _POINTER_TYPE_UNION(ctypes.Union):
    _fields_ = [("touchInfo", POINTER_TOUCH_INFO), ("penInfo", POINTER_PEN_INFO)]


class POINTER_TYPE_INFO(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", ctypes.c_uint32), ("u", _POINTER_TYPE_UNION)]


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
        if not u32.InitializeTouchInjection(MAX_CONTACTS, TOUCH_FEEDBACK_DEFAULT):
            raise OSError(ctypes.get_last_error(), "InitializeTouchInjection failed")
        _initialized = True


class PenInjector:
    """Apple Pencil as a Windows pen: pressure 0-1024 and tilt. Caller holds the lock."""

    def __init__(self, u32):
        self.u32 = u32
        u32.CreateSyntheticPointerDevice.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32]
        u32.CreateSyntheticPointerDevice.restype = wintypes.HANDLE
        u32.InjectSyntheticPointerInput.argtypes = [wintypes.HANDLE, ctypes.POINTER(POINTER_TYPE_INFO),
                                                    ctypes.c_uint32]
        u32.InjectSyntheticPointerInput.restype = wintypes.BOOL
        self.device = u32.CreateSyntheticPointerDevice(PT_PEN, 1, POINTER_FEEDBACK_DEFAULT)
        if not self.device:
            raise OSError(ctypes.get_last_error(), "CreateSyntheticPointerDevice failed")
        self.down = False
        self.last = (0, 0, 0, 0, 0)  # x, y, pressure, tiltX, tiltY

    def inject(self, flags: int, x: int, y: int, pressure: int, tx: int, ty: int) -> bool:
        info = POINTER_TYPE_INFO()
        info.type = PT_PEN
        pen = info.penInfo
        pen.pointerInfo.pointerType = PT_PEN
        pen.pointerInfo.pointerFlags = flags
        pen.pointerInfo.ptPixelLocation = wintypes.POINT(x, y)
        pen.penMask = PEN_MASK_PRESSURE | PEN_MASK_TILT_X | PEN_MASK_TILT_Y
        pen.pressure = pressure
        pen.tiltX, pen.tiltY = tx, ty
        ok = bool(self.u32.InjectSyntheticPointerInput(self.device, ctypes.byref(info), 1))
        if not ok:
            print(f"pen: InjectSyntheticPointerInput failed (error {ctypes.get_last_error()})")
        return ok

    def handle(self, phase: int, px: int, py: int, pressure: float, tilt_x: float, tilt_y: float) -> None:
        p = int(min(max(pressure, 0.0), 1.0) * 1024)
        tx = int(max(-90, min(90, tilt_x)))
        ty = int(max(-90, min(90, tilt_y)))
        contact = POINTER_FLAG_INRANGE | POINTER_FLAG_INCONTACT
        if phase == 0:
            if self.down:
                self.lift()
            # Hover in first so apps see the pen arrive, then touch down.
            self.inject(POINTER_FLAG_UPDATE | POINTER_FLAG_INRANGE, px, py, 0, tx, ty)
            self.down = self.inject(POINTER_FLAG_DOWN | contact, px, py, max(p, 1), tx, ty)
        elif phase == 1 and self.down:
            self.inject(POINTER_FLAG_UPDATE | contact, px, py, max(p, 1), tx, ty)
        elif phase == 2 and self.down:
            self.last = (px, py, 0, tx, ty)
            self.lift()
            return
        self.last = (px, py, p, tx, ty)

    def keepalive(self) -> None:
        if self.down:
            x, y, p, tx, ty = self.last
            self.inject(POINTER_FLAG_UPDATE | POINTER_FLAG_INRANGE | POINTER_FLAG_INCONTACT,
                        x, y, max(p, 1), tx, ty)

    def lift(self) -> None:
        if not self.down:
            return
        x, y, _, tx, ty = self.last
        self.inject(POINTER_FLAG_UP | POINTER_FLAG_INRANGE, x, y, 0, tx, ty)
        self.inject(POINTER_FLAG_UPDATE, x, y, 0, tx, ty)  # leave hover range
        self.down = False


class TouchInjector:
    """Multi-finger touchscreen on the streamed monitor. Same handle() API as MouseInjector.

    Windows wants every frame to list all fingers that are down, so each change is
    injected together with the other fingers' current positions.
    """

    CONTACT = POINTER_FLAG_INRANGE | POINTER_FLAG_INCONTACT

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
        self.contacts: dict[int, tuple[int, int]] = {}  # finger id -> pixel position
        self.last_event = 0.0
        self.closed = threading.Event()
        try:
            self.pen: PenInjector | None = PenInjector(self.u32)
        except (AttributeError, OSError) as e:  # Windows older than 10 1809
            print(f"Pencil pressure unavailable ({e}); the Pencil will act like a finger.")
            self.pen = None
        self.pen_event = 0.0
        threading.Thread(target=self._keepalive, daemon=True).start()

    def _frame(self, changes: dict[int, tuple[int, int, int]]) -> bool:
        """Inject one frame: `changes` maps finger id -> (flags, x, y); every other
        finger that is down is repeated as an update at its last position."""
        rows = dict(changes)
        for cid, (x, y) in self.contacts.items():
            rows.setdefault(cid, (POINTER_FLAG_UPDATE | self.CONTACT, x, y))
        if not rows:
            return True
        arr = (POINTER_TOUCH_INFO * len(rows))()
        for info, (cid, (flags, x, y)) in zip(arr, sorted(rows.items())):
            info.pointerInfo.pointerType = PT_TOUCH
            info.pointerInfo.pointerId = cid
            info.pointerInfo.pointerFlags = flags
            info.pointerInfo.ptPixelLocation = wintypes.POINT(x, y)
            info.touchMask = TOUCH_MASK_CONTACTAREA | TOUCH_MASK_PRESSURE
            info.rcContact = wintypes.RECT(x - 2, y - 2, x + 2, y + 2)
            info.pressure = 512
        ok = bool(self.u32.InjectTouchInput(len(rows), arr))
        if not ok:
            print(f"touch: InjectTouchInput failed (error {ctypes.get_last_error()})")
        return ok

    def handle(self, phase: int, x: float, y: float) -> None:
        """Single-finger messages from older iPad apps: finger 0."""
        self.handle_finger(0, phase, x, y)

    def handle_finger(self, cid: int, phase: int, x: float, y: float) -> None:
        if not 0 <= cid < MAX_CONTACTS:
            return
        px, py = self._point(x, y)
        with self.lock:
            self.last_event = time.monotonic()
            if phase == 0:
                if cid in self.contacts:  # a lost "up": end the old contact first
                    self._frame({cid: (POINTER_FLAG_UP, *self.contacts.pop(cid))})
                if self._frame({cid: (POINTER_FLAG_DOWN | self.CONTACT, px, py)}):
                    self.contacts[cid] = (px, py)
            elif phase == 1 and cid in self.contacts:
                self.contacts[cid] = (px, py)
                self._frame({cid: (POINTER_FLAG_UPDATE | self.CONTACT, px, py)})
            elif phase == 2 and cid in self.contacts:
                del self.contacts[cid]
                self._frame({cid: (POINTER_FLAG_UP, px, py)})

    def _lift_all(self) -> None:
        ups = {cid: (POINTER_FLAG_UP, x, y) for cid, (x, y) in self.contacts.items()}
        self.contacts.clear()
        self._frame(ups)

    def _point(self, x: float, y: float) -> tuple[int, int]:
        m = self.mon
        return (int(m["left"] + min(max(x, 0.0), 0.9999) * m["width"]),
                int(m["top"] + min(max(y, 0.0), 0.9999) * m["height"]))

    def handle_pen(self, phase: int, x: float, y: float, pressure: float,
                   tilt_x: float, tilt_y: float) -> None:
        if self.pen is None:
            self.handle_finger(MAX_CONTACTS - 1, phase, x, y)
            return
        with self.lock:
            self.pen_event = time.monotonic()
            self.pen.handle(phase, *self._point(x, y), pressure, tilt_x, tilt_y)

    def _keepalive(self) -> None:
        # The iPad sends nothing while a finger rests still, but Windows needs updates
        # to keep the contact alive (that's what makes press-and-hold work).
        while not self.closed.wait(KEEPALIVE_S):
            with self.lock:
                if self.pen and self.pen.down:
                    if time.monotonic() - self.pen_event > STUCK_S:
                        self.pen.lift()
                    else:
                        self.pen.keepalive()
                if not self.contacts:
                    continue
                if time.monotonic() - self.last_event > STUCK_S:
                    self._lift_all()
                else:
                    self._frame({})

    def close(self) -> None:
        """Lift any finger or pen still down (e.g. the cable was pulled mid-swipe)."""
        with self.lock:
            if self.pen:
                self.pen.lift()
            self._lift_all()
        self.closed.set()
