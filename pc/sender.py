"""iPad Monitor, PC side: capture a screen and stream it to the iPad app.

Usage (Windows):
    python sender.py --list                 # show monitors and connected iPads
    python sender.py --monitor 2            # stream monitor 2 over the USB cable
    python sender.py --monitor 2 --wifi 192.168.1.50   # same, over Wi-Fi (for testing)

Wire format, both directions:  1 byte type | 4 bytes big-endian length | payload
    PC -> iPad   type 1  JPEG frame
    iPad -> PC   type 2  touch: 1 byte phase (0 down, 1 move, 2 up), then two
                          big-endian float32 x, y in 0..1 of the screen. Injected as
                          Windows touch input (swipe scrolls), or as mouse with --input mouse
    iPad -> PC   type 7  Apple Pencil: phase, x, y, then float32 pressure 0..1 and
                          tilt x, y in degrees. Injected as a Windows pen
    iPad -> PC   type 9  finger: 1 byte finger id (0-4), 1 byte phase, float32 x, y.
                          Several fingers at once, so pinch zoom works
    iPad -> PC   type 3  ack: done with one frame (empty payload)
    iPad -> PC   type 4  hello: app supports acks (1 byte version)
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
import numpy as np

_MSS = getattr(mss, "MSS", None) or mss.mss  # mss 10.2 renamed mss.mss to mss.MSS
from PIL import Image, ImageDraw

try:
    import simplejpeg  # libjpeg-turbo, several times faster than Pillow
except ImportError:  # pragma: no cover
    simplejpeg = None

import cursor as cursor_mod
import usbmux

PORT = 5050
MSG_FRAME = 1
MSG_TOUCH = 2
MSG_ACK = 3     # iPad -> PC: finished with one frame
MSG_HELLO = 4   # iPad -> PC: app supports acks (payload: version; 2+ = H.264 too)
MSG_H264 = 5    # PC -> iPad: one H.264 access unit, Annex B
MSG_KEYFRAME = 6  # iPad -> PC: decoder lost sync, please send a keyframe
MSG_PEN = 7     # iPad -> PC: Apple Pencil with pressure and tilt
MSG_FINGER = 9  # iPad -> PC: one of several fingers (pinch zoom etc.)
MSG_HEARTBEAT = 8  # iPad -> PC: once a second (app protocol version 3+)
LINK_TIMEOUT = 4.0  # seconds of silence from a v3+ app before we drop the link and reconnect
MAX_IN_FLIGHT = 2  # frames sent but not yet shown; bounds latency to ~2 frames
_HDR = struct.Struct(">BI")
_TOUCH = struct.Struct(">Bff")
_PEN = struct.Struct(">Bfffff")
_FINGER = struct.Struct(">BBff")  # finger id 0-4, phase, x, y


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

    def handle_pen(self, phase: int, x: float, y: float, *_pen) -> None:
        self.handle(phase, x, y)

    def handle_finger(self, cid: int, phase: int, x: float, y: float) -> None:
        if cid == 0:  # a mouse has one pointer: follow the first finger only
            self.handle(phase, x, y)

    def close(self) -> None:
        pass


def make_injector(mon: dict, mode: str):
    """touch (default): the iPad acts as a touchscreen, so swipes scroll.
    mouse: the old behavior, a drag is a mouse drag. off: ignore touches."""
    if mode == "off":
        return None
    if mode == "touch":
        try:
            from touchinput import TouchInjector
            inj = TouchInjector(mon)
            print("Input: touch (swipe to scroll, tap to click, hold for right-click)")
            return inj
        except OSError as e:
            print(f"Touch injection unavailable ({e}); using mouse input instead.")
    print("Input: mouse (drag = mouse drag)")
    return MouseInjector(mon)


def _recv_exact(s: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = s.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("iPad disconnected")
        buf += chunk
    return bytes(buf)


class Flow:
    """Credit-based flow control. Without it, frames pile up in socket and USB buffers
    whenever the iPad is slower than the PC, and what you see lags behind (e.g. the
    pointer taking a second to cross screens). Old app versions never say hello, so
    flow control stays off for them."""

    def __init__(self):
        self.enabled = False
        self.version = 0
        self.keyframe_requested = False
        self.in_flight = 0
        self.cv = threading.Condition()
        self.hello_seen = threading.Event()

    def has_credit(self) -> bool:
        with self.cv:
            return not self.enabled or self.in_flight < MAX_IN_FLIGHT

    def take_credit(self) -> None:
        with self.cv:
            self.in_flight += 1

    def hello(self, version: int = 1):
        self.version = version
        self.hello_seen.set()
        with self.cv:
            self.enabled = True
            self.in_flight = 0
            self.cv.notify_all()

    def ack(self):
        with self.cv:
            self.in_flight = max(0, self.in_flight - 1)
            self.cv.notify_all()

    def wait_for_credit(self, stop: threading.Event):
        with self.cv:
            while self.enabled and self.in_flight >= MAX_IN_FLIGHT and not stop.is_set():
                self.cv.wait(0.5)
            self.in_flight += 1


def reader(sock: socket.socket, injector, flow: Flow,
           stop: threading.Event) -> None:
    try:
        while not stop.is_set():
            kind, length = _HDR.unpack(_recv_exact(sock, _HDR.size))
            payload = _recv_exact(sock, length) if length else b""
            if kind == MSG_ACK:
                flow.ack()
            elif kind == MSG_HELLO:
                flow.hello(payload[0] if payload else 1)
                if flow.version >= 3:
                    # The app now sends a heartbeat every second, so silence means the link
                    # is dead (iPad asleep, app killed, cable pulled mid-transfer). This also
                    # bounds how long a send can block.
                    sock.settimeout(LINK_TIMEOUT)
            elif kind == MSG_KEYFRAME:
                flow.keyframe_requested = True
            elif kind == MSG_TOUCH and length == _TOUCH.size and injector:
                injector.handle(*_TOUCH.unpack(payload))
            elif kind == MSG_PEN and length == _PEN.size and injector:
                injector.handle_pen(*_PEN.unpack(payload))
            elif kind == MSG_FINGER and length == _FINGER.size and injector:
                injector.handle_finger(*_FINGER.unpack(payload))
    except (ConnectionError, OSError):
        pass  # includes socket.timeout: no heartbeat for LINK_TIMEOUT seconds
    if injector:
        injector.close()
    stop.set()


# ---------------------------------------------------------------- mouse pointer overlay
# Screen capture APIs leave the pointer out, so we draw one ourselves, straight
# into the numpy frame (much cheaper than going through PIL every frame).
_ARROW = [(0, 0), (0, 17), (4, 13), (7, 20), (10, 19), (7, 12), (12, 12)]


def cursor_pos():
    """(x, y, cursor handle) of the visible pointer, or None when Windows hides it.
    Including the handle means a shape change (arrow -> I-beam) also sends a new frame."""
    return cursor_mod.cursor_state()


_overlay = cursor_mod.CursorOverlay()


def make_cursor_masks(screen_h: int) -> tuple[np.ndarray, np.ndarray]:
    """Boolean masks (fill, outline) for an arrow sized for this screen."""
    k = max(1.0, screen_h / 1080) * 1.4
    pts = [(px * k, py * k) for px, py in _ARROW]
    w, h = int(13 * k) + 2, int(21 * k) + 2
    fill = Image.new("L", (w, h), 0)
    ImageDraw.Draw(fill).polygon(pts, fill=255)
    both = Image.new("L", (w, h), 0)
    ImageDraw.Draw(both).polygon(pts, fill=255, outline=255, width=max(1, int(k)))
    f = np.array(fill) > 0
    b = np.array(both) > 0
    inner = Image.new("L", (w, h), 0)
    ImageDraw.Draw(inner).polygon(pts, fill=0, outline=255, width=max(1, int(k)))
    return f & ~(np.array(inner) > 0), b


def draw_cursor(frame: np.ndarray, mon: dict, pos: tuple[int, int] | None,
                masks: tuple[np.ndarray, np.ndarray]) -> None:
    """Draw in place on an HxWx4 BGRA frame."""
    if pos is None:
        return
    x, y = pos[0] - mon["left"], pos[1] - mon["top"]
    H, W = frame.shape[:2]
    if not (0 <= x < W and 0 <= y < H):
        return
    fill, outline = masks
    h, w = min(outline.shape[0], H - y), min(outline.shape[1], W - x)
    region = frame[y:y + h, x:x + w, :3]
    region[outline[:h, :w]] = 0
    region[fill[:h, :w]] = 255


def draw_cursor_saving(frame: np.ndarray, mon: dict, pos, masks):
    """Draw the pointer in place and return what it covered, so the caller can put the
    pixels back afterwards instead of copying the whole 15 MB frame every time."""
    if pos is None:
        return None
    saved = _overlay.draw(frame, mon, pos)   # the real Windows cursor, any shape
    if saved is not False:
        return saved
    x, y = pos[0] - mon["left"], pos[1] - mon["top"]   # unknown shape: plain arrow
    H, W = frame.shape[:2]
    if not (0 <= x < W and 0 <= y < H):
        return None
    h, w = min(masks[1].shape[0], H - y), min(masks[1].shape[1], W - x)
    saved = (y, x, frame[y:y + h, x:x + w].copy())
    draw_cursor(frame, mon, pos, masks)
    return saved


def restore_patch(frame: np.ndarray, saved) -> None:
    if saved is not None:
        y, x, patch = saved
        frame[y:y + patch.shape[0], x:x + patch.shape[1]] = patch


# ---------------------------------------------------------------- screen capture
def _monitor_rect(hmonitor) -> tuple[int, int]:
    import ctypes
    import ctypes.wintypes

    class MONITORINFO(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_ulong), ("rcMonitor", ctypes.wintypes.RECT),
                    ("rcWork", ctypes.wintypes.RECT), ("dwFlags", ctypes.c_ulong)]
    mi = MONITORINFO()
    mi.cbSize = ctypes.sizeof(MONITORINFO)
    ctypes.windll.user32.GetMonitorInfoW(hmonitor, ctypes.byref(mi))
    return mi.rcMonitor.left, mi.rcMonitor.top


class DxgiCapture:
    """Desktop Duplication via dxcam: GPU copy, only returns frames when the screen changed.

    Windows can revoke duplication (UAC prompt, resolution change, full-screen app). dxcam
    sometimes never recovers from that and just returns no frames, so if nothing has come
    in for a few seconds we recreate the capture. On a truly static screen that costs one
    extra frame every few seconds, which is harmless."""

    name = "DXGI"
    STALE_AFTER = 3.0

    def __init__(self, mon: dict):
        self.mon = mon
        self.cam = None
        self.last = None
        self._open()

    def _open(self) -> None:
        import dxcam
        if self.cam is not None:
            try:
                self.cam.release()
            except Exception:  # noqa: BLE001
                pass
            self.cam = None
        factory = getattr(dxcam, "__factory")
        for d_idx, outputs in enumerate(factory.outputs):
            for o_idx, out in enumerate(outputs):
                try:
                    if _monitor_rect(out.hmonitor) == (self.mon["left"], self.mon["top"]):
                        self.cam = dxcam.create(device_idx=d_idx, output_idx=o_idx,
                                                output_color="BGRA", processor_backend="numpy")
                        self.last_new = time.monotonic()
                        return
                except Exception:  # noqa: BLE001
                    continue
        raise RuntimeError("monitor not found among DXGI outputs")

    def close(self) -> None:
        if self.cam is not None:
            try:
                self.cam.release()
            except Exception:  # noqa: BLE001
                pass
            self.cam = None

    def grab(self) -> tuple[np.ndarray | None, bool]:
        """Returns (frame, changed). frame is the latest known frame."""
        try:
            f = self.cam.grab()
        except Exception as e:  # noqa: BLE001
            print(f"  capture error ({e}); restarting capture")
            f = None
            self.last_new = 0.0
        now = time.monotonic()
        if f is not None:
            self.last, self.last_new = f, now
            return f, True
        if now - self.last_new > self.STALE_AFTER:
            try:
                self._open()
            except Exception as e:  # noqa: BLE001
                print(f"  capture restart failed ({e}); will retry")
                self.last_new = now
        return self.last, False


class MssCapture:
    """GDI fallback (slower, but works everywhere)."""

    name = "GDI (mss)"

    def __init__(self, mon: dict):
        self.sct = _MSS()
        self.mon = mon
        self.last_raw = None

    def close(self) -> None:
        self.sct.close()

    def grab(self) -> tuple[np.ndarray | None, bool]:
        shot = self.sct.grab(self.mon)
        raw = shot.bgra
        changed = raw != self.last_raw
        self.last_raw = raw
        return np.frombuffer(raw, np.uint8).reshape(shot.height, shot.width, 4), changed


def make_capture(mon: dict, force_mss: bool):
    if sys.platform == "win32" and not force_mss:
        try:
            return DxgiCapture(mon)
        except Exception as e:  # noqa: BLE001
            print(f"DXGI capture unavailable ({e}); falling back to GDI.")
    return MssCapture(mon)


# ---------------------------------------------------------------- JPEG encoding
def encode(frame: np.ndarray, quality: int, half: bool) -> bytes:
    if half:
        frame = frame[::2, ::2]
    frame = np.ascontiguousarray(frame)
    if simplejpeg is not None:
        return simplejpeg.encode_jpeg(frame, quality=quality, colorspace="BGRA",
                                      colorsubsampling="420", fastdct=True)
    img = Image.frombuffer("RGB", (frame.shape[1], frame.shape[0]), frame.tobytes(),
                           "raw", "BGRX", 0, 1)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality)
    return buf.getvalue()


# ---------------------------------------------------------------- capture + send
def stream(sock: socket.socket, monitor_index: int, fps: int | None, quality: int, half: bool,
           input_mode: str, force_mss: bool, codec: str = "auto", bitrate: int = 20_000_000,
           encoder: str | None = None) -> None:
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1 << 20)
    except OSError:
        pass  # unix-socket usbmux (macOS/Linux)
    with _MSS() as sct:
        mon = dict(sct.monitors[monitor_index])
    cap = make_capture(mon, force_mss)
    try:
        _stream_with(cap, sock, mon, monitor_index, fps, quality, half, input_mode,
                     codec, bitrate, encoder)
    finally:
        cap.close()


def _stream_with(cap, sock, mon, monitor_index, fps, quality, half, input_mode,
                 codec, bitrate, encoder) -> None:

    stop = threading.Event()
    flow = Flow()
    threading.Thread(target=reader, args=(sock, make_injector(mon, input_mode), flow, stop),
                     daemon=True).start()
    flow.hello_seen.wait(1.5)  # the app says hello right after connecting; old apps never do

    if codec != "jpeg" and flow.version >= 2:
        try:
            w, h = (mon["width"] + 1) // 2 if half else mon["width"], \
                   (mon["height"] + 1) // 2 if half else mon["height"]
            import h264
            enc = h264.H264Encoder(w, h, fps or 60, bitrate, encoder)
        except Exception as e:  # noqa: BLE001
            print(f"H.264 unavailable ({e}); using JPEG.")
        else:
            return stream_h264(sock, cap, mon, enc, fps or 60, half, flow, stop, monitor_index, bitrate)
    else:
        why = ("forced with --codec jpeg" if codec == "jpeg" else
               f"iPad app protocol v{flow.version}, H.264 needs v2+; update the iPad app"
               if flow.hello_seen.is_set() else "no hello from the iPad app within 1.5 s")
        print(f"Using JPEG: {why}.")
    fps = fps or 30
    print(f"Streaming monitor {monitor_index}: {mon['width']}x{mon['height']}"
          f"{' at half size' if half else ''}, up to {fps} fps, JPEG q{quality}, "
          f"capture {cap.name}, encoder {'libjpeg-turbo' if simplejpeg else 'Pillow'}"
          f"{', low-latency acks on' if flow.enabled else ''}. Ctrl+C to stop.")

    # Sender thread: always sends the newest encoded frame, never queues stale ones.
    slot: list[bytes | None] = [None]
    cv = threading.Condition()
    stats = {"send_ms": 0.0, "bytes": 0, "sent": 0}

    def send_loop() -> None:
        try:
            while not stop.is_set():
                with cv:
                    while slot[0] is None and not stop.is_set():
                        cv.wait(0.5)
                    data, slot[0] = slot[0], None
                if data is None:
                    continue
                flow.wait_for_credit(stop)
                with cv:  # a newer frame may have arrived while we waited: send that one
                    if slot[0] is not None:
                        data, slot[0] = slot[0], None
                t = time.perf_counter()
                sock.sendall(_HDR.pack(MSG_FRAME, len(data)) + data)
                stats["send_ms"] += (time.perf_counter() - t) * 1000
                stats["bytes"] += len(data)
                stats["sent"] += 1
        except OSError:
            pass
        stop.set()

    threading.Thread(target=send_loop, daemon=True).start()

    masks = make_cursor_masks(mon["height"])
    interval = 1.0 / fps
    last_pos = None
    cap_ms = enc_ms = 0.0
    encoded = dropped = 0
    t_report = time.monotonic()
    while not stop.is_set():
        t0 = time.perf_counter()
        frame, changed = cap.grab()
        pos = cursor_pos()
        if pos is not None and not (0 <= pos[0] - mon["left"] < mon["width"]
                                    and 0 <= pos[1] - mon["top"] < mon["height"]):
            pos = None  # pointer is on another screen: its moves don't need a new frame
        t1 = time.perf_counter()
        cap_ms += (t1 - t0) * 1000
        if frame is not None and (changed or pos != last_pos):
            last_pos = pos
            if pos is not None:
                frame = frame.copy()  # don't draw into the capture's cached frame
                draw_cursor_saving(frame, mon, pos, masks)
            data = encode(frame, quality, half)
            enc_ms += (time.perf_counter() - t1) * 1000
            encoded += 1
            with cv:
                if slot[0] is not None:
                    dropped += 1
                slot[0] = data
                cv.notify()
        now = time.monotonic()
        if now - t_report >= 5:
            dt = now - t_report
            n = max(encoded, 1)
            sent = max(stats["sent"], 1)
            print(f"  {stats['sent'] / dt:5.1f} fps sent | capture {cap_ms / max(1, encoded + 1):5.1f} ms"
                  f" | encode {enc_ms / n:5.1f} ms | send {stats['send_ms'] / sent:5.1f} ms"
                  f" | {stats['bytes'] / sent / 1024:6.0f} KB/frame"
                  f" | {stats['bytes'] * 8 / dt / 1e6:5.1f} Mbit/s | dropped {dropped}")
            cap_ms = enc_ms = 0.0
            encoded = dropped = 0
            stats.update(send_ms=0.0, bytes=0, sent=0)
            t_report = now
        time.sleep(max(0.0, interval - (time.perf_counter() - t0)))


def stream_h264(sock, cap, mon, enc, fps, half, flow, stop, monitor_index, bitrate) -> None:
    """Two threads, so capturing the next frame overlaps with encoding this one:
    capture (~6-9 ms) + encode (~11 ms) in series capped out around 50 fps."""
    print(f"Streaming monitor {monitor_index}: {mon['width']}x{mon['height']}"
          f"{' at half size' if half else ''}, up to {fps} fps, H.264 {bitrate / 1e6:.0f} Mbit/s "
          f"via {enc.name} (input {enc.in_fmt}), capture {cap.name}, pipelined. Ctrl+C to stop.")
    masks = make_cursor_masks(mon["height"])
    interval = 1.0 / fps
    latest: list = [None]          # newest (frame, pointer) waiting to be encoded
    have_frame = threading.Condition()
    st = {"cap_ms": 0.0, "grabs": 0, "enc_ms": 0.0, "encoded": 0, "bytes": 0, "skipped": 0}

    def capture_loop() -> None:
        last_pos = None
        next_t = time.perf_counter()
        try:
            while not stop.is_set():
                t0 = time.perf_counter()
                frame, changed = cap.grab()
                pos = cursor_pos()
                if pos is not None and not (0 <= pos[0] - mon["left"] < mon["width"]
                                            and 0 <= pos[1] - mon["top"] < mon["height"]):
                    pos = None
                st["cap_ms"] += (time.perf_counter() - t0) * 1000
                st["grabs"] += 1
                if frame is not None and (changed or pos != last_pos):
                    last_pos = pos
                    with have_frame:
                        if latest[0] is not None:
                            st["skipped"] += 1  # encoder busy: newer frame replaces it
                        latest[0] = (frame, pos)
                        have_frame.notify()
                # Fixed-rate pacing (not "sleep the remainder"), so jitter doesn't add up.
                next_t += interval
                delay = next_t - time.perf_counter()
                if delay > 0:
                    time.sleep(delay)
                else:
                    next_t = time.perf_counter()
        except Exception as e:  # noqa: BLE001
            print(f"  capture stopped ({type(e).__name__}: {e})")
            stop.set()

    threading.Thread(target=capture_loop, daemon=True).start()

    force_key = True
    t_report = time.monotonic()
    while not stop.is_set():
        with have_frame:
            if latest[0] is None:
                have_frame.wait(0.25)
        if flow.keyframe_requested:
            flow.keyframe_requested = False
            force_key = True
        # H.264 frames depend on each other, so never drop one after encoding it:
        # wait for the iPad to have room, then encode the newest frame.
        if latest[0] is not None and flow.has_credit():
            with have_frame:
                item, latest[0] = latest[0], None
            frame, pos = item
            t1 = time.perf_counter()
            saved = draw_cursor_saving(frame, mon, pos, masks)
            try:
                data = enc.encode(frame[::2, ::2] if half else frame, keyframe=force_key)
            finally:
                restore_patch(frame, saved)  # the capture may hand this frame out again
            st["enc_ms"] += (time.perf_counter() - t1) * 1000
            st["encoded"] += 1
            force_key = False
            if data:
                flow.take_credit()
                sock.sendall(_HDR.pack(MSG_H264, len(data)) + data)
                st["bytes"] += len(data)
        elif latest[0] is not None:
            time.sleep(0.001)  # waiting for an ack from the iPad
        now = time.monotonic()
        if now - t_report >= 5:
            dt = now - t_report
            n = max(st["encoded"], 1)
            print(f"  {st['encoded'] / dt:5.1f} fps sent | capture {st['cap_ms'] / max(st['grabs'], 1):5.1f} ms"
                  f" | encode {st['enc_ms'] / n:5.1f} ms | {st['bytes'] / n / 1024:6.0f} KB/frame"
                  f" | {st['bytes'] * 8 / dt / 1e6:5.1f} Mbit/s | skipped {st['skipped']}")
            st.update(cap_ms=0.0, grabs=0, enc_ms=0.0, encoded=0, bytes=0, skipped=0)
            t_report = now
    stop.set()


def main() -> None:
    # Print each line immediately, even when output goes to a file or pipe (log files were
    # minutes behind because Python buffers redirected output).
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except AttributeError:
        pass
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list", action="store_true", help="list monitors and iPads, then exit")
    ap.add_argument("--monitor", type=int, default=2, help="monitor number from --list (default 2)")
    ap.add_argument("--fps", type=int, default=None, help="frame cap (default 60 for H.264, 30 for JPEG)")
    ap.add_argument("--quality", type=int, default=70, help="JPEG quality 1-95")
    ap.add_argument("--half", action="store_true", help="send at half resolution (4x less data)")
    ap.add_argument("--gdi", action="store_true", help="force the slower GDI capture")
    ap.add_argument("--codec", choices=["auto", "h264", "jpeg"], default="auto",
                    help="auto = H.264 if the iPad app supports it, else JPEG")
    ap.add_argument("--bitrate", type=float, default=20, help="H.264 bitrate in Mbit/s (default 20)")
    ap.add_argument("--encoder", choices=["h264_amf", "h264_nvenc", "h264_qsv", "libx264"],
                    help="force one H.264 encoder (default: first that works, AMD first)")
    ap.add_argument("--wifi", metavar="IP", help="connect over the network instead of USB")
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--input", choices=["touch", "mouse", "off"], default="touch",
                    help="touch (default): iPad acts as a touchscreen, swipes scroll; "
                         "mouse: drags are mouse drags; off: ignore touches")
    ap.add_argument("--no-touch", action="store_true", help="same as --input off")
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

    # Only one sender at a time: two would keep stealing the iPad connection from each other.
    lock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        lock.bind(("127.0.0.1", 50505))
        lock.listen(1)
    except OSError:
        print("iPad Monitor sender is already running in another window. Close this one.")
        return

    # Reconnect forever: cable unplugged, iPad locked or app in background, laptop asleep,
    # Apple's USB service restarting... Print each problem once, not every retry.
    last_msg = None
    while True:
        sock = None
        try:
            if args.wifi:
                sock = socket.create_connection((args.wifi, args.port), timeout=5)
                sock.settimeout(None)
            else:
                sock = usbmux.connect(args.port)
            print(f"{time.strftime('%H:%M:%S')} Connected to iPad.")
            last_msg = None
            input_mode = "off" if args.no_touch else args.input
            stream(sock, args.monitor, args.fps, args.quality, args.half, input_mode, args.gdi,
                   args.codec, int(args.bitrate * 1e6), args.encoder)
            msg = "iPad disconnected. Waiting for it to come back..."
        except KeyboardInterrupt:
            return
        except (OSError, usbmux.UsbmuxError) as e:
            msg = f"Waiting for iPad ({e})"
        except Exception as e:  # noqa: BLE001  never let one bad moment end the program
            msg = f"Stream error ({type(e).__name__}: {e}). Restarting..."
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
        if msg != last_msg:
            print(msg)
            last_msg = msg
        try:
            time.sleep(1)
        except KeyboardInterrupt:
            return


if __name__ == "__main__":
    main()
