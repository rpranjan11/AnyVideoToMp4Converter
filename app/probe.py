"""ffprobe JSON wrapper -> MediaInfo."""
from __future__ import annotations

import json
import logging
import os
import subprocess
from typing import Optional

from .models import MediaInfo, StreamInfo

log = logging.getLogger("avc")


class ProbeError(Exception):
    def __init__(self, kind: str, detail: str = ""):
        super().__init__(f"{kind}: {detail}")
        self.kind = kind          # missing | timeout | corrupt | no_ffprobe
        self.detail = detail


def _fps(rate: str) -> float:
    try:
        num, _, den = rate.partition("/")
        n, d = float(num), float(den or 1)
        return n / d if d else 0.0
    except (ValueError, ZeroDivisionError):
        return 0.0


def _bit_depth(stream: dict) -> int:
    raw = stream.get("bits_per_raw_sample")
    try:
        if raw:
            return int(raw)
    except ValueError:
        pass
    pix = stream.get("pix_fmt") or ""
    for depth in (16, 14, 12, 10):
        if str(depth) in pix:
            return depth
    return 8


def _rotation(stream: dict) -> int:
    for sd in stream.get("side_data_list") or []:
        if "rotation" in sd:
            try:
                return int(sd["rotation"]) % 360
            except (TypeError, ValueError):
                pass
    tags = stream.get("tags") or {}
    try:
        return int(tags.get("rotate", 0)) % 360
    except (TypeError, ValueError):
        return 0


def probe(path: str, ffprobe_path: Optional[str], timeout: float = 15.0) -> MediaInfo:
    if not ffprobe_path:
        raise ProbeError("no_ffprobe", "ffprobe binary is not available")
    if not os.path.exists(path):
        raise ProbeError("missing", path)

    cmd = [
        ffprobe_path, "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", "-show_chapters", path,
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ProbeError("timeout", f"analysis exceeded {timeout:.0f}s")
    except OSError as e:
        raise ProbeError("corrupt", str(e))

    if r.returncode != 0:
        raise ProbeError("corrupt", (r.stderr or "").strip()[-500:])
    try:
        data = json.loads(r.stdout or "{}")
    except ValueError:
        raise ProbeError("corrupt", "ffprobe produced unreadable output")

    fmt = data.get("format") or {}
    raw_streams = data.get("streams") or []
    if not raw_streams:
        raise ProbeError("corrupt", "no streams found")

    duration: Optional[float] = None
    try:
        duration = float(fmt["duration"])
    except (KeyError, TypeError, ValueError):
        durations = []
        for s in raw_streams:
            try:
                durations.append(float(s["duration"]))
            except (KeyError, TypeError, ValueError):
                pass
        duration = max(durations) if durations else None
    if duration is not None and duration <= 0:
        duration = None

    streams: list[StreamInfo] = []
    rotation = 0
    for s in raw_streams:
        stype = s.get("codec_type") or "data"
        disposition = s.get("disposition") or {}
        info = StreamInfo(
            index=int(s.get("index", len(streams))),
            type=stype,
            codec=(s.get("codec_name") or "").lower(),
            profile=str(s.get("profile") or ""),
            width=int(s.get("width") or 0),
            height=int(s.get("height") or 0),
            pix_fmt=(s.get("pix_fmt") or "").lower(),
            bit_depth=_bit_depth(s),
            color_primaries=(s.get("color_primaries") or "").lower(),
            color_trc=(s.get("color_transfer") or "").lower(),
            color_space=(s.get("color_space") or "").lower(),
            avg_fps=_fps(s.get("avg_frame_rate") or ""),
            channels=int(s.get("channels") or 0),
            channel_layout=(s.get("channel_layout") or "").lower(),
            language=((s.get("tags") or {}).get("language") or "").lower(),
            is_attached_pic=bool(disposition.get("attached_pic")),
            is_default=bool(disposition.get("default")),
        )
        if stype == "video" and not info.is_attached_pic and rotation == 0:
            rotation = _rotation(s)
        streams.append(info)

    try:
        size_bytes = int(fmt.get("size") or 0) or os.path.getsize(path)
    except OSError:
        size_bytes = 0

    return MediaInfo(
        path=path,
        size_bytes=size_bytes,
        container=(fmt.get("format_name") or "").split(",")[0],
        duration_s=duration,
        rotation=rotation,
        chapter_count=len(data.get("chapters") or []),
        streams=streams,
    )
