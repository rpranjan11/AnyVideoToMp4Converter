"""Post-conversion compliance check.

Runs against the temp file *before* it is published, so a structurally broken or
browser-incompatible MP4 is rejected instead of silently handed to the user.
Everything checked here is something that actually breaks HTML5 playback or
seeking, not stylistic preference.
"""
from __future__ import annotations

import json
import logging
import os
import struct
import subprocess
from dataclasses import dataclass, field
from typing import Optional

from .analysis import (
    EMBEDDABLE_SUB_CODECS, MAX_KEYFRAME_GAP_S, WEB_SAFE_H264_PROFILES, is_aac_lc,
)
from .models import MediaInfo, StreamInfo

log = logging.getLogger("avc")

DURATION_TOLERANCE_S = 2.0
DURATION_TOLERANCE_FRAC = 0.01     # 1% for long programmes
# Top-level boxes are few (ftyp/moov/mdat/free), so bound the walk by box count,
# never by byte offset: a long programme's moov can be tens of MB, and an earlier
# byte cap made this function fail to find mdat and reject valid files.
MAX_TOP_LEVEL_BOXES = 64


SEEK_SCAN_SECONDS = 90
# MAX_KEYFRAME_GAP_S is defined in analysis.py and imported above: the engine
# must decide with the same threshold this validator enforces, or it can produce
# output it will then reject.


@dataclass
class ValidationResult:
    problems: list[str] = field(default_factory=list)
    duration_s: Optional[float] = None
    faststart: bool = False
    video_codec: str = ""
    video_profile: str = ""
    audio_codecs: list[str] = field(default_factory=list)
    keyframes_seen: int = 0
    max_keyframe_gap_s: Optional[float] = None
    seekable: bool = False
    # Languages of the mov_text tracks found inside the MP4, in track order.
    # Empty unless the embed_subtitles setting was on for this conversion.
    embedded_sub_langs: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems

    def report_lines(self) -> list[tuple[bool, str]]:
        """The user-facing compatibility checklist."""
        aud = ", ".join(sorted(set(self.audio_codecs))) or "no audio"
        gap = (f"keyframe every {self.max_keyframe_gap_s:.1f}s"
               if self.max_keyframe_gap_s is not None else "keyframe index present")
        lines = [
            (self.ok, "Browser compatible"),
            (self.faststart, "Fast start (moov at front)"),
            (self.seekable, f"Seeking verified — {gap}"),
            (self.video_codec == "h264",
             f"H.264{f' {self.video_profile}' if self.video_profile else ''}"),
            (bool(self.audio_codecs) and all(c == "AAC-LC" for c in self.audio_codecs),
             f"Audio: {aud}"),
            (self.faststart and self.ok, "Progressive download ready"),
        ]
        # Named for what it is. Browsers ignore this track entirely — the WebVTT
        # sidecars listed separately on the card are what they render — so the
        # line must not read as a browser-subtitle capability.
        if self.embedded_sub_langs:
            n = len(self.embedded_sub_langs)
            langs = ", ".join(self.embedded_sub_langs)
            lines.append((True, f"Embedded subtitles for native players: "
                                f"{n} MP4 text track{'s' if n > 1 else ''} ({langs})"))
        return lines


def _moov_before_mdat(path: str) -> Optional[bool]:
    """Walk top-level boxes; True when moov precedes mdat (progressive streaming)."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            pos = 0
            moov = mdat = None
            for _ in range(MAX_TOP_LEVEL_BOXES):
                if pos >= size - 8:
                    break
                f.seek(pos)
                hdr = f.read(8)
                if len(hdr) < 8:
                    break
                bsize, typ = struct.unpack(">I4s", hdr)
                if bsize == 1:
                    ext = f.read(8)
                    if len(ext) < 8:
                        break
                    bsize = struct.unpack(">Q", ext)[0]
                elif bsize == 0:
                    bsize = size - pos
                if bsize < 8:
                    break
                if typ == b"moov" and moov is None:
                    moov = pos
                elif typ == b"mdat" and mdat is None:
                    mdat = pos
                if moov is not None and mdat is not None:
                    break
                pos += bsize
            if moov is None or mdat is None:
                return None
            return moov < mdat
    except OSError:
        return None


def scan_keyframes(path: str, ffprobe_path: str, seconds: int = SEEK_SCAN_SECONDS,
                   timeout: float = 120.0) -> list[float]:
    """Keyframe timestamps in the first `seconds` of video.

    A browser can only seek to a keyframe, so this is what actually determines
    whether the scrubber feels instant. Bounded by -read_intervals so the cost is
    the same for a 30-second clip and a 20GB feature.
    """
    try:
        r = subprocess.run(
            [ffprobe_path, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "packet=pts_time,flags",
             "-read_intervals", f"%+{seconds}", "-of", "csv=p=0", path],
            capture_output=True, text=True, timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    out = []
    for line in (r.stdout or "").splitlines():
        parts = line.split(",")
        if len(parts) >= 2 and "K" in parts[1]:
            try:
                out.append(float(parts[0]))
            except ValueError:
                pass
    return sorted(out)


def probe_output(path: str, ffprobe_path: str, timeout: float = 120.0) -> dict:
    r = subprocess.run(
        [ffprobe_path, "-v", "error", "-print_format", "json",
         "-show_format", "-show_streams", "-show_chapters", path],
        capture_output=True, text=True, timeout=timeout,
    )
    if r.returncode != 0:
        raise ValueError((r.stderr or "ffprobe failed").strip()[-400:])
    return json.loads(r.stdout or "{}")


def validate_output(
    path: str,
    ffprobe_path: Optional[str],
    source: Optional[MediaInfo] = None,
) -> ValidationResult:
    res = ValidationResult()
    if not ffprobe_path:
        return res                      # cannot validate; don't block the job
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        res.problems.append("output file is missing or empty")
        return res

    try:
        info = probe_output(path, ffprobe_path)
    except (ValueError, OSError, subprocess.SubprocessError, json.JSONDecodeError) as e:
        res.problems.append(f"output is not a readable MP4 ({e})")
        return res

    fmt = info.get("format") or {}
    streams = info.get("streams") or []
    if not streams:
        res.problems.append("output contains no streams")
        return res

    # ---- duration ----
    try:
        duration = float(fmt.get("duration"))
        res.duration_s = duration
    except (TypeError, ValueError):
        duration = None
        res.problems.append("output has no readable duration")
    if duration is not None and duration <= 0:
        res.problems.append("output duration is zero")
    if duration and source and source.duration_s:
        tol = max(DURATION_TOLERANCE_S, source.duration_s * DURATION_TOLERANCE_FRAC)
        if abs(duration - source.duration_s) > tol:
            res.problems.append(
                f"duration mismatch: {duration:.1f}s vs source {source.duration_s:.1f}s"
            )

    # ---- video ----
    videos = [s for s in streams if s.get("codec_type") == "video"
              and not (s.get("disposition") or {}).get("attached_pic")]
    if not videos:
        res.problems.append("output has no video track")
    else:
        v = videos[0]
        res.video_codec = v.get("codec_name") or ""
        res.video_profile = v.get("profile") or ""
        if v.get("codec_name") != "h264":
            res.problems.append(f"video is {v.get('codec_name')}, browsers need H.264")
        if v.get("pix_fmt") not in ("yuv420p", "yuvj420p"):
            res.problems.append(
                f"pixel format {v.get('pix_fmt')} is not browser-decodable (need 8-bit 4:2:0)"
            )
        prof = (v.get("profile") or "").strip().lower()
        if prof and prof not in WEB_SAFE_H264_PROFILES:
            res.problems.append(f"H.264 profile '{v.get('profile')}' is not web-safe")
        try:
            if int(v.get("nb_frames") or 0) <= 0 and duration:
                res.problems.append("video track has no frame index")
        except (TypeError, ValueError):
            pass
        for key in ("start_time",):
            try:
                st = float(v.get(key) or 0)
                if st < -0.5 or st > 10.0:
                    res.problems.append(f"video {key} is out of range ({st:.2f}s)")
            except (TypeError, ValueError):
                res.problems.append(f"video {key} is not a number")
        if len(videos) > 1:
            res.problems.append(f"{len(videos)} video tracks (HTML5 expects one)")

    # ---- audio ----
    audios = [s for s in streams if s.get("codec_type") == "audio"]
    for i, a in enumerate(audios):
        if a.get("codec_name") != "aac":
            res.audio_codecs.append((a.get("codec_name") or "?").upper())
            res.problems.append(
                f"audio track {i + 1} is {a.get('codec_name')}, browsers need AAC"
            )
            continue
        res.audio_codecs.append(
            "AAC-LC" if (a.get("profile") or "").strip().upper() == "LC"
            else f"AAC-{a.get('profile') or '?'}")
        si = StreamInfo(index=i, type="audio", codec="aac",
                        profile=str(a.get("profile") or ""),
                        channels=int(a.get("channels") or 0))
        if not is_aac_lc(si):
            res.problems.append(
                f"audio track {i + 1} is AAC '{a.get('profile')}', not AAC-LC"
            )
        if int(a.get("channels") or 0) > 6:
            res.problems.append(f"audio track {i + 1} has more than 5.1 channels")
        # An unknown/unspecified channel layout still probes fine but AVFoundation
        # will not expose the track, so Safari and iOS play the file silently.
        layout = (a.get("channel_layout") or "").strip().lower()
        if not layout or layout == "unknown":
            res.problems.append(
                f"audio track {i + 1} has no channel layout — Safari/iOS would "
                "drop this track and play the file silently"
            )

    # ---- embedded subtitles ----
    # Only mov_text may live inside one of our MP4s. Anything else here is a
    # track no native player can use — TTML/stpp probes cleanly but AVFoundation
    # reports playable=false and offers no legible option at all — so it is
    # rejected rather than silently shipped. Browsers are unaffected either way;
    # they render the WebVTT sidecars.
    subs = [s for s in streams if s.get("codec_type") == "subtitle"]
    for i, s in enumerate(subs):
        codec = (s.get("codec_name") or "").strip().lower()
        if codec in EMBEDDABLE_SUB_CODECS:
            lang = ((s.get("tags") or {}).get("language") or "und").strip() or "und"
            res.embedded_sub_langs.append(lang)
        else:
            res.problems.append(
                f"embedded subtitle track {i + 1} is '{codec or 'unknown'}', "
                f"which native players cannot use (only "
                f"{'/'.join(sorted(EMBEDDABLE_SUB_CODECS))} may be embedded)"
            )

    # ---- container hygiene ----
    data_tracks = [s for s in streams
                   if s.get("codec_type") not in ("video", "audio", "subtitle")]
    if data_tracks:
        res.problems.append(
            f"{len(data_tracks)} non-media track(s) present "
            f"({', '.join(sorted({d.get('codec_type', '?') for d in data_tracks}))})"
        )
    if info.get("chapters"):
        res.problems.append("chapter track present (breaks player skip buttons)")

    fs = _moov_before_mdat(path)
    res.faststart = bool(fs)
    if fs is None:
        res.problems.append("MP4 structure unreadable (moov/mdat not found)")
    elif not fs:
        res.problems.append("moov atom is not at the front (breaks progressive streaming)")

    # ---- seeking: browsers can only seek to a keyframe ----
    kf = scan_keyframes(path, ffprobe_path)
    res.keyframes_seen = len(kf)
    if len(kf) >= 2:
        gaps = [kf[i + 1] - kf[i] for i in range(len(kf) - 1)]
        res.max_keyframe_gap_s = max(gaps)
        if res.max_keyframe_gap_s > MAX_KEYFRAME_GAP_S:
            res.problems.append(
                f"keyframes up to {res.max_keyframe_gap_s:.1f}s apart — scrubbing "
                f"would feel stuck (want <= {MAX_KEYFRAME_GAP_S:.0f}s)"
            )
        else:
            res.seekable = True
    elif duration and duration > SEEK_SCAN_SECONDS / 2 and len(kf) < 2:
        res.problems.append(
            "fewer than two keyframes in the opening minutes — the file cannot be "
            "seeked reliably"
        )
    else:
        # Short clip: one keyframe at the start is legitimate.
        res.seekable = len(kf) >= 1

    return res
