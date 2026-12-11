"""iPad Monitor, PC side: capture a screen and stream it to the iPad app.

Usage (Windows):
    python sender.py --list                 # show monitors and connected iPads
    python sender.py --monitor 2            # stream monitor 2 over the USB cable
    python sender.py --monitor 2 --wifi 192.168.1.50   # same, over Wi-Fi (for testing)

Wire format, both directions:  1 byte type | 4 bytes big-endian length | payload
    PC -> iPad   type 1  JPEG frame
    iPad -> PC   type 2  touch: 1 byte phase (0 down, 1 move, 2 up), then two
                          big-endian float32 x, y in 0..1 of the screen
"""
from __future__ import annotations

import argparse
import io
import socket
import struct
import sys
import threading
import time

import mss

_MSS = getattr(mss, "MSS", None) or mss.mss  # mss 10.2 renamed mss.mss to mss.MSS
from PIL import Image, ImageDraw

import usbmux

PORT = 5050
MSG_FRAME = 1
MSG_TOUCH = 2
_HDR = struct.Struct(">BI")
_TOUCH = struct.Struct(">Bff")


# ---------------------------------------------------------------- input (touch -> mouse)
class MouseInjector:
    """Turns iPad touches into Windows mouse events on the streamed monitor."""

    def __init__(self, mon: dict):
        self.mon = mon
        self.ok = sys.platform == "win32"
        if self.ok:
            import ctypes
            self.u32 = ctypes.windll.user32
            self.u32.SetProcessDPIAware()

    def handle(self, phase: int, x: float, y: float) -> None:
        if not self.ok:
            return
        px = int(self.mon["left"] + x * self.mon["width"])
        py = int(self.mon["top"] + y * self.mon["height"])
        self.u32.SetCursorPos(px, py)
        if phase == 0:
            self.u32.mouse_event(0x0002, 0, 0, 0, 0)  # LEFTDOWN
        elif phase == 2:
            self.u32.mouse_event(0x0004, 0, 0, 0, 0)  # LEFTUP


def _recv_exact(s: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = s.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("iPad disconnected")
        buf += chunk
    return bytes(buf)


def reader(sock: socket.socket, injector: MouseInjector, stop: threading.Event) -> None:
    try:
        while not stop.is_set():
            kind, length = _HDR.unpack(_recv_exact(sock, _HDR.size))
            payload = _recv_exact(sock, length)
            if kind == MSG_TOUCH and length == _TOUCH.size:
                injector.handle(*_TOUCH.unpack(payload))
    except (ConnectionError, OSError):
        pass
    stop.set()


# ---------------------------------------------------------------- mouse pointer overlay
# Screen capture APIs leave the pointer out, so we draw one ourselves.
_ARROW = [(0, 0), (0, 17), (4, 13), (7, 20), (10, 19), (7, 12), (12, 12)]


def cursor_pos() -> tuple[int, int] | None:
    if sys.platform != "win32":
        return None
    import ctypes
    import ctypes.wintypes
    pt = ctypes.wintypes.POINT()
    if not ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
        return None
    return pt.x, pt.y


def draw_cursor(img: Image.Image, mon: dict, pos: tuple[int, int] | None) -> None:
    if pos is None:
        return
    x, y = pos[0] - mon["left"], pos[1] - mon["top"]
    if not (0 <= x < mon["width"] and 0 <= y < mon["height"]):
        return
    k = max(1.0, mon["height"] / 1080) * 1.4  # scale arrow with screen size
    pts = [(x + px * k, y + py * k) for px, py in _ARROW]
    d = ImageDraw.Draw(img)
    d.polygon(pts, fill="white", outline="black", width=max(1, int(k)))


# ---------------------------------------------------------------- capture + send
def stream(sock: socket.socket, monitor_index: int, fps: int, quality: int, scale: float,
           touch: bool) -> None:
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass  # unix-socket usbmux (macOS/Linux) has no Nagle to turn off
    with _MSS() as sct:
        mon = sct.monitors[monitor_index]
        print(f"Streaming monitor {monitor_index}: {mon['width']}x{mon['height']} "
              f"at up to {fps} fps, JPEG quality {quality}. Ctrl+C to stop.")
        stop = threading.Event()
        if touch:
            threading.Thread(target=reader, args=(sock, MouseInjector(mon), stop),
                             daemon=True).start()

        interval = 1.0 / fps
        last_raw = None
        last_pos = None
        sent = 0
        t_report = time.monotonic()
        while not stop.is_set():
            t0 = time.monotonic()
            shot = sct.grab(mon)
            raw = shot.bgra
            pos = cursor_pos()
            if raw != last_raw or pos != last_pos:  # skip identical frames when idle
                last_raw, last_pos = raw, pos
                img = Image.frombuffer("RGB", shot.size, raw, "raw", "BGRX", 0, 1).copy()
                draw_cursor(img, mon, pos)
                if scale != 1.0:
                    img = img.resize((int(img.width * scale), int(img.height * scale)),
                                     Image.BILINEAR)
                buf = io.BytesIO()
                img.save(buf, "JPEG", quality=quality)
                data = buf.getvalue()
                sock.sendall(_HDR.pack(MSG_FRAME, len(data)) + data)
                sent += 1
            now = time.monotonic()
            if now - t_report >= 5:
                print(f"  {sent / (now - t_report):.1f} fps sent")
                sent, t_report = 0, now
            time.sleep(max(0.0, interval - (time.monotonic() - t0)))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list", action="store_true", help="list monitors and iPads, then exit")
    ap.add_argument("--monitor", type=int, default=2, help="monitor number from --list (default 2)")
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--quality", type=int, default=70, help="JPEG quality 1-95")
    ap.add_argument("--scale", type=float, default=1.0, help="downscale factor, e.g. 0.75")
    ap.add_argument("--wifi", metavar="IP", help="connect over the network instead of USB")
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--no-touch", action="store_true", help="ignore touches from the iPad")
    args = ap.parse_args()

    if args.list:
        with _MSS() as sct:
            for i, m in enumerate(sct.monitors):
                label = "all screens combined" if i == 0 else ""
                print(f"monitor {i}: {m['width']}x{m['height']} at ({m['left']},{m['top']}) {label}")
        try:
            for d in usbmux.list_devices():
                print(f"iPad: serial {d.get('SerialNumber')} via {d.get('ConnectionType')}")
        except Exception as e:  # noqa: BLE001
            print(f"usbmux: {e}")
        return

    while True:
        try:
            if args.wifi:
                sock = socket.create_connection((args.wifi, args.port), timeout=5)
                sock.settimeout(None)
            else:
                sock = usbmux.connect(args.port)
            print("Connected to iPad.")
            stream(sock, args.monitor, args.fps, args.quality, args.scale, not args.no_touch)
        except KeyboardInterrupt:
            return
        except (OSError, usbmux.UsbmuxError) as e:
            print(f"Not connected ({e}). Retrying in 2 s...")
            time.sleep(2)


if __name__ == "__main__":
    main()
