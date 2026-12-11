"""Minimal usbmuxd client: open a TCP tunnel to a port on an iPad over the USB cable.

Apple's usbmux service is what iTunes / Finder use to talk to iOS devices over USB.
On Windows it is the "Apple Mobile Device Service", installed with iTunes or the
Apple Devices app, and it listens on 127.0.0.1:27015. On macOS and Linux it is the
unix socket /var/run/usbmuxd.

The iPad app listens on a TCP port (5050 by default). We ask usbmuxd to "Connect"
to that port on the device; after a successful reply the same socket becomes a
raw byte pipe to the iPad app, carried over the cable. No Wi-Fi involved.
"""
from __future__ import annotations

import plistlib
import socket
import struct
import sys

USBMUX_TCP = ("127.0.0.1", 27015)
USBMUX_UNIX = "/var/run/usbmuxd"
_HEADER = struct.Struct("<IIII")  # length, version, message type, tag
_VERSION_PLIST = 1
_MSG_PLIST = 8


class UsbmuxError(RuntimeError):
    pass


def _open_mux() -> socket.socket:
    if sys.platform == "win32":
        try:
            return socket.create_connection(USBMUX_TCP, timeout=5)
        except OSError as e:
            raise UsbmuxError(
                "Cannot reach Apple Mobile Device Service on 127.0.0.1:27015. "
                "Install iTunes or the Apple Devices app from the Microsoft Store, "
                "plug in the iPad, unlock it and tap 'Trust'."
            ) from e
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(5)
    s.connect(USBMUX_UNIX)
    return s


def _recv_exact(s: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = s.recv(n - len(buf))
        if not chunk:
            raise UsbmuxError("usbmuxd closed the connection")
        buf += chunk
    return bytes(buf)


def _send(s: socket.socket, payload: dict, tag: int) -> None:
    payload = {"ClientVersionString": "ipad-monitor", "ProgName": "ipad-monitor", **payload}
    body = plistlib.dumps(payload, fmt=plistlib.FMT_XML)
    s.sendall(_HEADER.pack(_HEADER.size + len(body), _VERSION_PLIST, _MSG_PLIST, tag) + body)


def _recv(s: socket.socket) -> dict:
    length, _version, _msg, _tag = _HEADER.unpack(_recv_exact(s, _HEADER.size))
    return plistlib.loads(_recv_exact(s, length - _HEADER.size))


def list_devices() -> list[dict]:
    """Return the Properties dict of every iOS device usbmuxd currently sees."""
    s = _open_mux()
    try:
        _send(s, {"MessageType": "ListDevices"}, tag=1)
        reply = _recv(s)
    finally:
        s.close()
    return [d["Properties"] for d in reply.get("DeviceList", [])]


def connect(port: int, serial: str | None = None) -> socket.socket:
    """Open a tunnelled TCP socket to `port` on the iPad. Returns a plain socket."""
    devices = [d for d in list_devices() if d.get("ConnectionType") == "USB"]
    if serial:
        devices = [d for d in devices if d.get("SerialNumber") == serial]
    if not devices:
        raise UsbmuxError("No iPad found over USB. Is it plugged in, unlocked and trusted?")
    dev = devices[0]

    s = _open_mux()
    # usbmuxd wants the port in network byte order, stored in a host int.
    _send(s, {"MessageType": "Connect", "DeviceID": dev["DeviceID"],
              "PortNumber": socket.htons(port)}, tag=2)
    reply = _recv(s)
    code = reply.get("Number", -1)
    if code != 0:
        s.close()
        hint = " (is the iPad Monitor app open on the iPad?)" if code == 3 else ""
        raise UsbmuxError(f"usbmuxd refused the connection, code {code}{hint}")
    s.settimeout(None)
    return s


if __name__ == "__main__":
    for d in list_devices():
        print(d.get("SerialNumber"), d.get("ConnectionType"), "id", d.get("DeviceID"))
