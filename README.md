# iPad Monitor (personal build)

Use an iPad as a second screen for a Windows PC over the charging cable.

## How it works

A cable alone can't do this: iPads don't accept video input over USB-C or Lightning. So there are two programs.

```
Windows PC                                            iPad
┌─────────────────────────────┐   USB cable   ┌──────────────────────┐
│ virtual monitor (driver)    │               │ iPad Monitor app     │
│   ↓ screen capture (mss)    │               │  listens on :5050    │
│ sender.py → JPEG frames ────┼── usbmux ────►│  decodes + shows     │
│ mouse events ◄──────────────┼── touches ────┤  sends touches back  │
└─────────────────────────────┘               └──────────────────────┘
```

* **The wired link** is Apple's usbmux service ("Apple Mobile Device Service"), which iTunes or the Apple Devices app installs on Windows. It lets a PC program open a TCP connection to a port on the iPad, carried over the cable. `pc/usbmux.py` speaks that protocol directly, so no extra tools are needed.
* **The second monitor** comes from a virtual display driver. Windows only shows a real "extend" screen if it thinks a monitor is attached. The open-source [Virtual Display Driver](https://github.com/VirtualDrivers/Virtual-Display-Driver) (IddCx) adds one. Without it, the app mirrors an existing screen, which is fine for a first test.
* **The iPad app** (`ios/`) is a small SwiftUI app that listens on port 5050, shows incoming frames full screen, keeps the screen awake, and sends touches back to the PC.
* **Touch input** (`pc/touchinput.py`): the sender injects iPad touches as real Windows touchscreen input, so the iPad behaves like a touch monitor. Swipe to scroll pages and lists (with momentum), pinch with two fingers to zoom (browsers, maps, photos, PDFs), tap to click, press and hold for right-click, drag a title bar to move a window. To select text, press and hold or double-tap a word, then drag the handles. The **Apple Pencil** becomes a Windows pen with pressure and tilt (1st-gen Pencil; the USB-C Pencil has no pressure), so OneNote, Krita, Photoshop and other pen-aware apps draw pressure-sensitive strokes while a finger still scrolls. `--input mouse` brings back the old behavior where a drag is a mouse drag (handy for drawing or dragging files).

## Setup

### 1. PC side (Windows)
1. Install **Apple Devices** (Microsoft Store) or iTunes. Plug in the iPad, unlock it, tap **Trust**.
2. `pip install -r pc/requirements.txt`
3. `python pc/sender.py --list` shows your monitors and should list the iPad.

### 2. iPad app
Apple only lets you install your own app if it's signed. Pick one:

* **No Mac (recommended for you):** push this folder to a private GitHub repo. `.github/workflows/build-ipa.yml` builds an unsigned `.ipa` on a GitHub-hosted Mac. Download it and install it with [Sideloadly](https://sideloadly.io) on Windows using your Apple ID. With a free Apple ID the app expires after 7 days and you re-install it; a paid developer account ($99/yr) makes it last a year. You'll need to turn on Developer Mode on the iPad (Settings → Privacy & Security).
* **With a Mac:** `brew install xcodegen`, run `xcodegen` in `ios/`, open the project in Xcode, choose your team, and press Run with the iPad plugged in.

### 3. Run it
1. Open **iPad Monitor** on the iPad. It says "Waiting for PC".
2. On the PC: `python pc/sender.py --monitor 1` (mirror) or `--monitor 2` (the virtual display, once installed).
3. Tuning: `--fps 60` (default for H.264), `--bitrate 20` (Mbit/s), `--encoder h264_amf|h264_nvenc|h264_qsv|libx264`, `--codec jpeg` to force the old mode, `--half` if it stutters, `--input mouse` for mouse-style drags instead of touch. Every 5 s the sender prints fps and how many ms capture, encode and send take.
4. `--wifi <iPad IP>` connects over the network instead, handy for testing.

## Phased plan

| Phase | What | Status |
|---|---|---|
| 1 | Mirror a PC screen to the iPad over USB, JPEG frames, tap-to-click | Built here, PC side tested against a simulated iPad |
| 2 | Real second monitor: install Virtual Display Driver, set it to 2360×1640 to match the iPad 10th gen | Needs your OK to install a driver |
| 3 | Smoother video: H.264 at up to 60 fps, hardware encoder on the PC (AMD AMF, NVIDIA NVENC, Intel QSV, x264 fallback), hardware decode on the iPad. JPEG stays as fallback for older app versions | Done (v0.3) |
| 4 | Polish: tray app / `.exe` with PyInstaller, auto-start. Touch scrolling, pinch zoom, press-and-hold right-click and Apple Pencil pressure/tilt are done (v0.4) | Planned |

## Limits to expect
* The iPad 10th gen's USB-C port runs at USB 2 speed (480 Mbps). JPEG streaming gives roughly 20 to 30 fps at full resolution; `--half` helps. Fine for documents and chat, not for games. Phase 3 fixes most of that.
* The iPad app must be open and in front. iPadOS doesn't let it run in the background.
* Ready-made tools that already do this, if you ever just want it working: Duet Display, Splashtop Wired XDisplay, spacedesk.
