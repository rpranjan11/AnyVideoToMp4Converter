"""Locate bundled ffmpeg/ffprobe binaries and detect encoder capabilities."""
from __future__ import annotations

import logging
import os
import platform
import shutil
import subprocess
import sys
from dataclasses import dataclass
from typing import Optional

log = logging.getLogger("avc")


@dataclass(frozen=True)
class Binaries:
    ffmpeg: str
    ffprobe: Optional[str]  # None only if nothing found anywhere


@dataclass(frozen=True)
class Caps:
    arch: str
    has_vt_h264: bool
    has_aac_at: bool
    has_libx264: bool
    vt_constant_quality: bool  # -q:v mode; Apple Silicon only
    encoders_raw: str = ""


def _candidate_dirs() -> list[str]:
    dirs = []
    if hasattr(sys, "_MEIPASS"):
        dirs.append(os.path.join(sys._MEIPASS, "bin"))
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    dirs.append(os.path.join(repo_root, "bin"))
    return dirs


def _find(name: str) -> Optional[str]:
    for d in _candidate_dirs():
        p = os.path.join(d, name)
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return shutil.which(name)


def locate() -> Binaries:
    ffmpeg = _find("ffmpeg")
    if not ffmpeg:
        raise FileNotFoundError(
            "ffmpeg binary not found (bundled bin/ffmpeg missing and none on PATH)"
        )
    ffprobe = _find("ffprobe")
    if not ffprobe:
        log.warning("ffprobe not found; media analysis will fail until it is installed")
    return Binaries(ffmpeg=ffmpeg, ffprobe=ffprobe)


_caps_cache: Optional[Caps] = None


def detect_caps(binaries: Binaries) -> Caps:
    global _caps_cache
    if _caps_cache is not None:
        return _caps_cache

    raw = ""
    try:
        r = subprocess.run(
            [binaries.ffmpeg, "-hide_banner", "-encoders"],
            capture_output=True, text=True, timeout=15,
        )
        raw = r.stdout or ""
    except (OSError, subprocess.SubprocessError) as e:
        log.error("encoder detection failed: %s", e)

    arch = platform.machine()
    caps = Caps(
        arch=arch,
        has_vt_h264=" h264_videotoolbox " in raw,
        has_aac_at=" aac_at " in raw,
        has_libx264=" libx264 " in raw,
        vt_constant_quality=(" h264_videotoolbox " in raw and arch == "arm64"),
        encoders_raw=raw,
    )
    log.info(
        "caps: arch=%s vt_h264=%s aac_at=%s libx264=%s vt_cq=%s (ffmpeg=%s ffprobe=%s)",
        caps.arch, caps.has_vt_h264, caps.has_aac_at, caps.has_libx264,
        caps.vt_constant_quality, binaries.ffmpeg, binaries.ffprobe,
    )
    _caps_cache = caps
    return caps
