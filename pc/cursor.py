"""The real Windows mouse pointer, drawn onto streamed frames.

Screen capture leaves the pointer out, so we ask Windows which cursor is showing
(arrow, I-beam, hand, resize, busy, app-specific ones...), render it once with GDI,
and cache it by handle. Rendering it on a black and on a white background tells us
each pixel's colour and transparency, and which pixels invert the screen (the classic
I-beam does that), so all cursor kinds come out right.
"""
from __future__ import annotations

import ctypes
import sys

import numpy as np

if sys.platform == "win32":
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32

    class CURSORINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD),
                    ("hCursor", wintypes.HANDLE), ("ptScreenPos", wintypes.POINT)]

    class ICONINFO(ctypes.Structure):
        _fields_ = [("fIcon", wintypes.BOOL), ("xHotspot", wintypes.DWORD),
                    ("yHotspot", wintypes.DWORD), ("hbmMask", wintypes.HBITMAP),
                    ("hbmColor", wintypes.HBITMAP)]

    class BITMAP(ctypes.Structure):
        _fields_ = [("bmType", wintypes.LONG), ("bmWidth", wintypes.LONG),
                    ("bmHeight", wintypes.LONG), ("bmWidthBytes", wintypes.LONG),
                    ("bmPlanes", wintypes.WORD), ("bmBitsPixel", wintypes.WORD),
                    ("bmBits", ctypes.c_void_p)]

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                    ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                    ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                    ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                    ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                    ("biClrImportant", wintypes.DWORD)]

    user32.GetCursorInfo.argtypes = [ctypes.POINTER(CURSORINFO)]
    user32.GetIconInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(ICONINFO)]
    user32.DrawIconEx.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.HANDLE,
                                  ctypes.c_int, ctypes.c_int, wintypes.UINT, wintypes.HANDLE,
                                  wintypes.UINT]
    user32.GetDC.argtypes = [wintypes.HWND]
    user32.GetDC.restype = wintypes.HDC
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC
    gdi32.CreateDIBSection.argtypes = [wintypes.HDC, ctypes.POINTER(BITMAPINFOHEADER),
                                       wintypes.UINT, ctypes.POINTER(ctypes.c_void_p),
                                       wintypes.HANDLE, wintypes.DWORD]
    gdi32.CreateDIBSection.restype = wintypes.HBITMAP
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteDC.argtypes = [wintypes.HDC]
    gdi32.GetObjectW.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p]

CURSOR_SHOWING = 0x1
DI_NORMAL = 0x3


def cursor_state():
    """(x, y, handle) of the visible pointer in screen pixels, or None if hidden."""
    if sys.platform != "win32":
        return None
    ci = CURSORINFO()
    ci.cbSize = ctypes.sizeof(CURSORINFO)
    if not user32.GetCursorInfo(ctypes.byref(ci)) or not (ci.flags & CURSOR_SHOWING) or not ci.hCursor:
        return None
    return ci.ptScreenPos.x, ci.ptScreenPos.y, int(ci.hCursor)


class CursorShape:
    """colour (h, w, 3) float, alpha (h, w, 1) 0..1, invert mask (h, w), hotspot."""

    def __init__(self, color, alpha, invert, hot_x, hot_y):
        self.color, self.alpha, self.invert = color, alpha, invert
        self.hot_x, self.hot_y = hot_x, hot_y


def _render(handle: int) -> CursorShape | None:
    ii = ICONINFO()
    if not user32.GetIconInfo(handle, ctypes.byref(ii)):
        return None
    try:
        bm = BITMAP()
        src = ii.hbmColor or ii.hbmMask
        gdi32.GetObjectW(src, ctypes.sizeof(BITMAP), ctypes.byref(bm))
        w = bm.bmWidth
        h = bm.bmHeight if ii.hbmColor else bm.bmHeight // 2  # mono mask holds AND + XOR halves
        if w <= 0 or h <= 0 or w > 512 or h > 512:
            return None

        def draw_on(bg: int) -> np.ndarray:
            screen = user32.GetDC(None)
            dc = gdi32.CreateCompatibleDC(screen)
            bih = BITMAPINFOHEADER()
            bih.biSize = ctypes.sizeof(BITMAPINFOHEADER)
            bih.biWidth, bih.biHeight = w, -h          # negative = top-down rows
            bih.biPlanes, bih.biBitCount = 1, 32
            bits = ctypes.c_void_p()
            dib = gdi32.CreateDIBSection(dc, ctypes.byref(bih), 0, ctypes.byref(bits), None, 0)
            old = gdi32.SelectObject(dc, dib)
            try:
                ctypes.memset(bits, bg, w * h * 4)
                user32.DrawIconEx(dc, 0, 0, handle, w, h, 0, None, DI_NORMAL)
                buf = (ctypes.c_uint8 * (w * h * 4)).from_address(bits.value)
                return np.frombuffer(buf, np.uint8).reshape(h, w, 4)[:, :, :3].astype(np.float32)
            finally:
                gdi32.SelectObject(dc, old)
                gdi32.DeleteObject(dib)
                gdi32.DeleteDC(dc)
                user32.ReleaseDC(None, screen)

        on_black, on_white = draw_on(0), draw_on(255)
    finally:
        if ii.hbmMask:
            gdi32.DeleteObject(ii.hbmMask)
        if ii.hbmColor:
            gdi32.DeleteObject(ii.hbmColor)

    diff = (on_white - on_black).mean(axis=2)                  # 255 = transparent, 0 = opaque
    invert = diff < -128                                        # white on black, black on white
    alpha = np.clip(1.0 - diff / 255.0, 0.0, 1.0)
    alpha[invert] = 0.0
    color = np.where(alpha[..., None] > 0.01, on_black / np.maximum(alpha[..., None], 0.01), 0)
    return CursorShape(np.clip(color, 0, 255), alpha[..., None], invert, int(ii.xHotspot), int(ii.yHotspot))


class CursorOverlay:
    def __init__(self):
        self.cache: dict[int, CursorShape | None] = {}

    def shape(self, handle: int) -> CursorShape | None:
        if handle not in self.cache:
            try:
                self.cache[handle] = _render(handle)
            except Exception:  # noqa: BLE001
                self.cache[handle] = None
        return self.cache[handle]

    def draw(self, frame: np.ndarray, mon: dict, state):
        """Blend the pointer into a BGRA frame in place. Returns the covered pixels so the
        caller can restore them, or None if nothing was drawn (or no real shape is known)."""
        if state is None:
            return None
        x, y, handle = state
        shp = self.shape(handle)
        if shp is None:
            return False  # caller falls back to the plain arrow
        x0 = x - mon["left"] - shp.hot_x
        y0 = y - mon["top"] - shp.hot_y
        H, W = frame.shape[:2]
        h, w = shp.alpha.shape[:2]
        # clip to the frame
        sx0, sy0 = max(0, -x0), max(0, -y0)
        fx0, fy0 = max(0, x0), max(0, y0)
        fx1, fy1 = min(W, x0 + w), min(H, y0 + h)
        if fx1 <= fx0 or fy1 <= fy0:
            return None
        cw, ch = fx1 - fx0, fy1 - fy0
        saved = (fy0, fx0, frame[fy0:fy1, fx0:fx1].copy())
        region = frame[fy0:fy1, fx0:fx1, :3]
        a = shp.alpha[sy0:sy0 + ch, sx0:sx0 + cw]
        col = shp.color[sy0:sy0 + ch, sx0:sx0 + cw]
        out = region.astype(np.float32) * (1.0 - a) + col * a
        inv = shp.invert[sy0:sy0 + ch, sx0:sx0 + cw]
        out[inv] = 255.0 - region[inv]
        region[:] = out.astype(np.uint8)
        return saved
