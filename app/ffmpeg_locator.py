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

PROBE_TIMEOUT_S = 30


def reset_caps_cache() -> None:
    """Forget the detected capabilities (tests re-detect with different fakes)."""
    global _caps_cache
    _caps_cache = None


def _encode_probe(ffmpeg: str, source: list[str], codec_args: list[str]) -> bool:
    """Encode a fraction of a second of synthetic media and report whether the
    encoder actually worked.

    Being listed by `ffmpeg -encoders` only means the encoder was compiled in, not
    that it can run here. A virtualised Mac (CI runners, some VMs) lists
    h264_videotoolbox and then fails at session creation with
    "Error setting bitrate property: -12900". Trusting the list produced a failed
    first attempt for every file and a slow software retry; probing once at
    startup costs ~100ms and lets the very first conversion pick the right path.
    """
    argv = [ffmpeg, "-hide_banner", "-nostdin", "-v", "error", *source,
            *codec_args, "-f", "null", "-"]
    try:
        r = subprocess.run(argv, capture_output=True, text=True,
                           errors="replace", timeout=PROBE_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("encoder probe could not run: %s", e)
        return False
    if r.returncode != 0:
        log.info("encoder probe failed (%s): %s", " ".join(codec_args),
                 (r.stderr or "").strip().splitlines()[-1:] or "no output")
    return r.returncode == 0


_VIDEO_SOURCE = ["-f", "lavfi", "-i", "color=c=black:s=128x128:r=25:d=0.5"]
_AUDIO_SOURCE = ["-f", "lavfi", "-i", "sine=frequency=440:duration=0.5"]


def _probe_videotoolbox(ffmpeg: str, arch: str) -> tuple[bool, bool]:
    """Return (usable, constant_quality). Mirrors the real encode flags."""
    base = ["-c:v", "h264_videotoolbox", "-allow_sw", "1", "-profile:v", "high",
            "-frames:v", "5"]
    if arch == "arm64" and _encode_probe(ffmpeg, _VIDEO_SOURCE, base + ["-q:v", "65"]):
        return True, True
    # Constant quality is Apple-Silicon only; fall back to the bitrate ladder.
    if _encode_probe(ffmpeg, _VIDEO_SOURCE, base + ["-b:v", "1M"]):
        return True, False
    return False, False


def detect_caps(binaries: Binaries, probe: bool = True) -> Caps:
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
    vt_listed = " h264_videotoolbox " in raw
    aac_at_listed = " aac_at " in raw

    if vt_listed and probe:
        vt_usable, vt_cq = _probe_videotoolbox(binaries.ffmpeg, arch)
        if not vt_usable:
            log.warning("h264_videotoolbox is present but not usable here; "
                        "the software encoder will be used")
    else:
        vt_usable, vt_cq = vt_listed, (vt_listed and arch == "arm64")

    aac_at_usable = aac_at_listed
    if aac_at_listed and probe:
        aac_at_usable = _encode_probe(
            binaries.ffmpeg, _AUDIO_SOURCE, ["-c:a", "aac_at", "-b:a", "128k"])
        if not aac_at_usable:
            log.warning("aac_at is present but not usable here; "
                        "the native AAC encoder will be used")

    caps = Caps(
        arch=arch,
        has_vt_h264=vt_usable,
        has_aac_at=aac_at_usable,
        has_libx264=" libx264 " in raw,
        vt_constant_quality=vt_cq,
        encoders_raw=raw,
    )
    log.info(
        "caps: arch=%s vt_h264=%s aac_at=%s libx264=%s vt_cq=%s (ffmpeg=%s ffprobe=%s)",
        caps.arch, caps.has_vt_h264, caps.has_aac_at, caps.has_libx264,
        caps.vt_constant_quality, binaries.ffmpeg, binaries.ffprobe,
    )
    _caps_cache = caps
    return caps
