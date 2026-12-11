"""Low-latency H.264 encoding with the PC's hardware encoder, via PyAV (FFmpeg).

Tries AMD (AMF), NVIDIA (NVENC), Intel (Quick Sync), then the x264 software encoder.
Hardware encoders run on a separate video engine on the GPU, not the 3D engine, so
they add very little to the load you see in Task Manager's 3D graph.

Output is Annex B (start-code separated NAL units), one access unit per frame,
no B-frames, and SPS/PPS in front of every IDR frame so the iPad can (re)start
decoding at any keyframe.
"""
from __future__ import annotations

from fractions import Fraction

import numpy as np

ENCODERS = ["h264_amf", "h264_nvenc", "h264_qsv", "libx264"]

_OPTIONS = {
    # AMD: ultra-low-latency preset, speed over quality, constant bitrate, IDR headers.
    "h264_amf": {"usage": "ultralowlatency", "quality": "speed", "rc": "cbr",
                 "header_insertion_mode": "idr"},
    # NVIDIA: fastest preset, ultra-low-latency tuning, no lookahead / reorder delay.
    "h264_nvenc": {"preset": "p1", "tune": "ull", "zerolatency": "1", "delay": "0",
                   "rc": "cbr", "forced-idr": "1"},
    # Intel Quick Sync.
    "h264_qsv": {"preset": "veryfast", "async_depth": "1", "forced_idr": "1"},
    # Software fallback.
    "libx264": {"preset": "ultrafast", "tune": "zerolatency", "forced-idr": "1"},
}


def _nal_units(data: bytes) -> list[tuple[int, int]]:
    """(start, end) of each NAL payload in an Annex B buffer."""
    starts = []
    i, n = 0, len(data)
    while True:
        j = data.find(b"\x00\x00\x01", i)
        if j < 0:
            break
        starts.append(j + 3)
        i = j + 3
    out = []
    for k, s in enumerate(starts):
        e = starts[k + 1] - 3 if k + 1 < len(starts) else n
        # a 4-byte start code leaves one extra zero before the next 00 00 01
        while k + 1 < len(starts) and e > s and data[e - 1] == 0:
            e -= 1
        out.append((s, e))
    return out


class H264Encoder:
    def __init__(self, width: int, height: int, fps: int, bitrate: int, name: str | None = None):
        import av  # imported here so JPEG mode works without PyAV installed
        self.av = av
        errors = []
        for n in ([name] if name else ENCODERS):
            try:
                self._open(n, width, height, fps, bitrate)
                self.name = n
                return
            except Exception as e:  # noqa: BLE001
                errors.append(f"{n}: {e}")
        raise RuntimeError("no H.264 encoder worked (" + "; ".join(errors) + ")")

    def _open(self, n: str, w: int, h: int, fps: int, bitrate: int) -> None:
        av = self.av
        codec = av.codec.Codec(n, "w")
        fmts = [f.name for f in (codec.video_formats or [])]
        # Feed BGRA straight in when the encoder converts colour on the GPU.
        for f in ("bgra", "bgr0", "nv12", "yuv420p"):
            if f in fmts:
                self.in_fmt = f
                break
        else:
            self.in_fmt = "yuv420p"
        ctx = av.codec.CodecContext.create(codec)
        ctx.width, ctx.height = w, h
        ctx.pix_fmt = self.in_fmt
        ctx.time_base = Fraction(1, fps)
        ctx.framerate = Fraction(fps, 1)
        ctx.bit_rate = bitrate
        ctx.gop_size = fps * 10          # a keyframe every 10 s, or when the iPad asks
        ctx.max_b_frames = 0
        ctx.options = dict(_OPTIONS.get(n, {}))
        ctx.open()
        self.ctx = ctx
        self.pts = 0
        self.sps_pps = b""
        # Prove the encoder really works (e.g. h264_nvenc exists but there is no NVIDIA GPU).
        self.encode(np.zeros((h, w, 4), np.uint8), keyframe=True)

    def encode(self, bgra: np.ndarray, keyframe: bool = False) -> bytes:
        av = self.av
        frame = av.VideoFrame.from_ndarray(np.ascontiguousarray(bgra), format="bgra")
        if self.in_fmt != "bgra":
            frame = frame.reformat(format=self.in_fmt)
        frame.pts = self.pts
        self.pts += 1
        if keyframe:
            try:
                frame.pict_type = av.video.frame.PictureType.I
            except AttributeError:
                frame.pict_type = "I"
        data = b"".join(bytes(p) for p in self.ctx.encode(frame))
        return self._ensure_headers(data)

    def _ensure_headers(self, data: bytes) -> bytes:
        """Remember SPS/PPS, and put them in front of any IDR frame that lacks them."""
        if not data:
            return data
        types = {}
        for s, e in _nal_units(data):
            if e > s:
                types.setdefault(data[s] & 0x1F, (s, e))
        if 7 in types and 8 in types:
            sps, pps = types[7], types[8]
            self.sps_pps = (b"\x00\x00\x00\x01" + data[sps[0]:sps[1]] +
                            b"\x00\x00\x00\x01" + data[pps[0]:pps[1]])
        elif 5 in types and self.sps_pps:
            data = self.sps_pps + data
        return data
