"""The decision engine: inspect a source and choose the cheapest valid path to a
browser-ready MP4.

The rule is simple and absolute: **never re-encode a stream a browser can already
decode, and never copy one it cannot.** Everything below is a consequence.

A stream is browser-safe when:

- Video: H.264 (AVC) in a web-decodable profile (Constrained Baseline / Baseline /
  Main / High), 8-bit 4:2:0, SDR. 10-bit, 4:2:2/4:4:4 and HDR transfer functions
  have no browser decoder, and High 10 / High 4:2:2 are rejected outright.
- Audio: AAC-LC with at most 5.1 channels. AC-3, E-AC-3, DTS, TrueHD, FLAC, Opus,
  Vorbis, MP3 and PCM are all either undecodable in a browser or illegal in MP4.
  HE-AAC (SBR) and HE-AACv2 (PS) are AAC but *not* LC, and are re-encoded.
- Subtitles: nothing embedded in MP4 is displayable by a browser, so text tracks
  are extracted to WebVTT sidecars and bitmap tracks are dropped. The optional
  embed setting additionally writes a mov_text track for native players; it never
  replaces a sidecar, because the sidecar is what browsers actually render.

That yields exactly four strategies:

    REMUX       video copy  + audio copy      "MKV/MP4, H.264, AAC-LC"
    VIDEO_ONLY  video encode + audio copy     "MKV, HEVC, AAC-LC"
    AUDIO_ONLY  video copy  + audio encode    "MP4, H.264, E-AC-3"
    FULL        video encode + audio encode   "MKV, HEVC, E-AC-3 Atmos"

REMUX and AUDIO_ONLY finish at disk speed for the video (no pixels are touched);
only VIDEO_ONLY and FULL are encode-bound. A remux is still performed rather than
copying the file byte-for-byte, because the output must be MP4 with `moov` at the
front (progressive streaming) and without a chapter track — both container-level
changes that cost only a stream copy.

Why encoding a compatible stream anyway would be wrong: re-encoding H.264 to
H.264 is generationally lossy, spends minutes-to-hours of machine time, and
produces a *larger* file at matching quality. Why copying an incompatible stream
would be worse: the file plays silently or not at all — measured in Chromium, an
MP4 whose only audio was E-AC-3 decoded 0 audio bytes and paused itself.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

from .ffmpeg_locator import Caps
from .models import MediaInfo, StreamInfo

AAC_LC_PROFILES = {"lc", "aac-lc", "aac lc", "low complexity"}
TEXT_SUB_CODECS = {"subrip", "srt", "ass", "ssa", "webvtt", "mov_text", "text"}
BITMAP_SUB_CODECS = {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub"}

# The only subtitle codec that may appear *inside* one of our MP4s, and the
# codec the optional embed setting produces. Shared with validate.py for the
# same reason MAX_KEYFRAME_GAP_S is: what the builder writes and what the
# validator accepts must never drift apart.
#
# Measured against the alternatives, on real engines:
#   mov_text (tx3g) — Chromium: 0 text tracks. Safari: track listed, 0 cues.
#                     AVFoundation: 2 selectable legible options, playable.
#   ttml     (stpp) — Chromium: 0 text tracks. AVFoundation: playable=false,
#                     no legible options at all. Never embedded.
#   webvtt   (wvtt) — the MP4 muxer rejects it outright ("codec not currently
#                     supported in container"), even with -tag:s wvtt forced.
# So embedding is native-player support only; browsers always use the sidecars.
EMBED_SUB_CODEC = "mov_text"
EMBEDDABLE_SUB_CODECS = {EMBED_SUB_CODEC}
HDR_TRCS = {"smpte2084", "arib-std-b67"}
SDR_420_8BIT = {"yuv420p", "yuvj420p"}
WEB_SAFE_H264_PROFILES = {"constrained baseline", "baseline", "main", "high"}
MAX_AUDIO_CHANNELS = 6

# Longest acceptable gap between keyframes. A browser can only seek to a
# keyframe, so this is the real seek granularity of the output.
#
# This single constant is shared by the decision engine and the validator on
# purpose. When only the validator knew about it, a source that was already
# browser-safe H.264 but carried a 10s GOP (typical of Blu-ray and WEB-DL rips)
# was copied by the engine and then rejected by the validator — the two
# disagreed and a perfectly convertible file was discarded. Copying is only
# valid when the copy can honour every promise the output makes.
MAX_KEYFRAME_GAP_S = 4.0

CODEC_NAMES = {
    "h264": "H.264", "hevc": "HEVC", "vp9": "VP9", "vp8": "VP8", "av1": "AV1",
    "mpeg4": "MPEG-4", "mpeg2video": "MPEG-2", "prores": "ProRes", "vc1": "VC-1",
    "aac": "AAC", "ac3": "AC-3", "eac3": "E-AC-3", "dts": "DTS", "truehd": "TrueHD",
    "mp3": "MP3", "opus": "Opus", "vorbis": "Vorbis", "flac": "FLAC", "alac": "ALAC",
    "subrip": "SRT", "ass": "ASS", "ssa": "SSA", "webvtt": "WebVTT",
    "mov_text": "MP4 text", "hdmv_pgs_subtitle": "PGS", "dvd_subtitle": "VobSub",
    "dvb_subtitle": "DVB", "xsub": "XSUB",
}


def display_codec(codec: str) -> str:
    return CODEC_NAMES.get((codec or "").lower(), (codec or "?").upper())


class Strategy(str, Enum):
    REMUX = "remux"
    VIDEO_ONLY = "video_only"
    AUDIO_ONLY = "audio_only"
    FULL = "full"


STRATEGY_LABELS = {
    Strategy.REMUX: "Remux only — copy video and audio",
    Strategy.VIDEO_ONLY: "Convert video only — copy audio",
    Strategy.AUDIO_ONLY: "Convert audio only — copy video",
    Strategy.FULL: "Full conversion — convert video and audio",
}


@dataclass
class TrackDecision:
    kind: str                 # video | audio | subtitle
    index: int                # source stream index
    source: str               # human description of the input stream
    action: str               # copy | transcode | extract | skip
    target: str = ""          # what it becomes
    reason: str = ""


@dataclass
class ConversionAnalysis:
    container: str = ""
    duration_s: Optional[float] = None
    size_bytes: int = 0

    video_codec: str = ""
    video_profile: str = ""
    resolution: str = ""
    fps: Optional[float] = None
    bit_depth: int = 8
    pix_fmt: str = ""
    dynamic_range: str = "SDR"        # SDR | HDR10 (PQ) | HLG
    video_compatible: bool = False

    audio_summary: str = ""
    subtitle_summary: str = ""
    embeds_subtitles: bool = False    # a mov_text track will be written as well

    decisions: list[TrackDecision] = field(default_factory=list)
    strategy: Strategy = Strategy.FULL
    strategy_label: str = ""
    video_action: str = "transcode"   # copy | transcode
    encoder: str = ""                 # hardware | software | ""
    needs_tonemap: bool = False

    source_browser_ready: bool = False   # every stream already web-safe
    blockers: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def touches_pixels(self) -> bool:
        return self.video_action == "transcode"

    @property
    def speed_note(self) -> str:
        return ("encode-bound" if self.touches_pixels
                else "stream copy — completes at disk speed")


def is_aac_lc(a: StreamInfo) -> bool:
    """True only for genuine AAC-LC. HE-AAC (SBR) and HE-AACv2 (PS) report
    profiles like 'HE-AAC'; an unknown profile is re-encoded rather than gambled on."""
    if a.codec != "aac":
        return False
    prof = (a.profile or "").strip().lower()
    return bool(prof) and prof in AAC_LC_PROFILES


def audio_is_web_safe(a: StreamInfo) -> tuple[bool, str]:
    if not is_aac_lc(a):
        if a.codec == "aac":
            return False, f"AAC '{a.profile or 'unknown profile'}' is not AAC-LC"
        return False, f"{display_codec(a.codec)} has no browser decoder"
    if a.channels > MAX_AUDIO_CHANNELS:
        return False, f"{a.channels} channels exceeds 5.1"
    layout = (a.channel_layout or "").strip().lower()
    if not layout or layout == "unknown":
        # An unknown layout survives a copy and then AVFoundation hides the track,
        # so Safari/iOS play silently. Re-encode to pin a standard layout.
        return False, "channel layout is unspecified"
    return True, ""


def video_is_web_safe(v: StreamInfo,
                      max_keyframe_gap_s: Optional[float] = None) -> tuple[bool, str]:
    """Can this video stream be copied as-is?

    `max_keyframe_gap_s` is the measured spacing of the source's keyframes. A
    stream may be a perfectly decodable H.264 and still be unusable as a copy,
    because copying preserves its keyframe structure and a browser can only seek
    to a keyframe.
    """
    if v.codec != "h264":
        return False, f"{display_codec(v.codec)} has no browser decoder"
    if v.color_trc in HDR_TRCS:
        return False, "HDR must be tone-mapped to SDR"
    if v.pix_fmt not in SDR_420_8BIT:
        return False, f"{v.pix_fmt or 'pixel format'} is not 8-bit 4:2:0"
    prof = (v.profile or "").strip().lower()
    if prof and prof not in WEB_SAFE_H264_PROFILES:
        return False, f"H.264 {v.profile} is not a browser-decodable profile"
    if max_keyframe_gap_s is not None and max_keyframe_gap_s > MAX_KEYFRAME_GAP_S:
        return False, (f"keyframes are {max_keyframe_gap_s:.1f}s apart; "
                       f"re-encoding for responsive seeking "
                       f"(want <= {MAX_KEYFRAME_GAP_S:.0f}s)")
    return True, ""


def dynamic_range_of(v: StreamInfo) -> str:
    if v.color_trc == "smpte2084":
        return "HDR10 (PQ)"
    if v.color_trc == "arib-std-b67":
        return "HLG"
    return "SDR"


def _audio_desc(a: StreamInfo) -> str:
    bits = [display_codec(a.codec)]
    if a.profile and a.codec == "aac":
        prof = a.profile.strip()
        # "LC" -> AAC-LC; "HE-AAC"/"HE-AACv2" already name themselves
        bits[0] = "AAC-LC" if prof.upper() == "LC" else (
            prof if prof.upper().startswith("HE") else f"AAC-{prof}")
    if a.channel_layout and a.channel_layout != "unknown":
        bits.append(a.channel_layout)
    elif a.channels:
        bits.append(f"{a.channels}ch")
    if a.language:
        bits.append(f"[{a.language}]")
    return " ".join(bits)


def container_name(container: str) -> str:
    """ffprobe reports MP4 as 'mov,mp4,m4a,...'; show the format users recognise."""
    first = (container or "").split(",")[0].strip().lower()
    return {"mov": "MP4", "matroska": "MKV", "matroska,webm": "MKV",
            "webm": "WebM", "avi": "AVI", "mpegts": "TS",
            "asf": "WMV", "flv": "FLV"}.get(first, first.upper())


def analyze(media: MediaInfo, caps: Caps, force_software: bool = False,
            embed_subtitles: bool = False) -> ConversionAnalysis:
    """Decide the cheapest valid path. Pure — no I/O, no side effects.

    `embed_subtitles` only changes how a text subtitle track is *described* and
    whether an extra mov_text copy is planned; the WebVTT sidecar is produced
    either way, so browser output is unaffected.
    """
    a = ConversionAnalysis(
        container=container_name(media.container),
        duration_s=media.duration_s,
        size_bytes=media.size_bytes,
    )
    v = media.video_stream
    if v is None:
        a.blockers.append("no video track")
        a.strategy_label = "Cannot convert — no video track"
        return a

    # ---------------- video ----------------
    a.video_codec = display_codec(v.codec)
    a.video_profile = v.profile or ""
    a.resolution = f"{v.width}×{v.height}" if v.width else ""
    a.fps = round(v.avg_fps, 3) if v.avg_fps else None
    a.bit_depth = v.bit_depth
    a.pix_fmt = v.pix_fmt
    a.dynamic_range = dynamic_range_of(v)
    ok, why = video_is_web_safe(v, media.max_keyframe_gap_s)
    a.video_compatible = ok

    if ok:
        a.video_action = "copy"
        a.decisions.append(TrackDecision(
            kind="video", index=v.index,
            source=f"{a.video_codec} {a.video_profile} {a.resolution}".strip(),
            action="copy", target="H.264 (unchanged)",
            reason="already a browser-decodable H.264 stream — re-encoding would "
                   "lose quality and cost time for nothing",
        ))
    else:
        a.video_action = "transcode"
        a.blockers.append(why)
        a.needs_tonemap = v.color_trc in HDR_TRCS
        a.encoder = ("software" if force_software or not caps.has_vt_h264
                     else "hardware")
        target = "H.264 High 8-bit 4:2:0"
        if a.needs_tonemap:
            target += " (tone-mapped to SDR)"
        a.decisions.append(TrackDecision(
            kind="video", index=v.index,
            source=f"{a.video_codec} {a.video_profile} {v.bit_depth}-bit "
                   f"{a.dynamic_range} {a.resolution}".strip(),
            action="transcode",
            target=f"{target} — {a.encoder} encoder",
            reason=why,
        ))

    for extra in media.extra_video_streams:
        a.decisions.append(TrackDecision(
            kind="video", index=extra.index, source=display_codec(extra.codec),
            action="skip", reason="HTML5 players use a single video track"))

    # ---------------- audio ----------------
    audio_parts = []
    any_audio_transcode = False
    for a_st in media.audio_streams:
        desc = _audio_desc(a_st)
        audio_parts.append(desc)
        safe, why_a = audio_is_web_safe(a_st)
        if safe:
            a.decisions.append(TrackDecision(
                kind="audio", index=a_st.index, source=desc, action="copy",
                target="AAC-LC (unchanged)",
                reason="already AAC-LC with a standard channel layout"))
        else:
            any_audio_transcode = True
            ch = min(a_st.channels, MAX_AUDIO_CHANNELS) if a_st.channels else 2
            a.decisions.append(TrackDecision(
                kind="audio", index=a_st.index, source=desc, action="transcode",
                target=f"AAC-LC {'5.1' if ch > 2 else 'stereo' if ch == 2 else 'mono'}",
                reason=why_a))
            if a_st.channels > MAX_AUDIO_CHANNELS:
                a.warnings.append(
                    f"audio track {a_st.index} downmixed from {a_st.channels} channels to 5.1")
    a.audio_summary = " · ".join(audio_parts) if audio_parts else "no audio"
    if not media.audio_streams:
        a.warnings.append("source has no audio track")

    # ---------------- subtitles ----------------
    sub_parts, n_text, n_bitmap = [], 0, 0
    for s in media.subtitle_streams:
        name = display_codec(s.codec)
        if s.codec in TEXT_SUB_CODECS:
            n_text += 1
            sub_parts.append(f"{name} [{s.language or 'und'}]")
            a.decisions.append(TrackDecision(
                kind="subtitle", index=s.index, source=name,
                action="extract + embed" if embed_subtitles else "extract",
                target=("WebVTT sidecar (.vtt) + embedded MP4 text track"
                        if embed_subtitles else "WebVTT sidecar (.vtt)"),
                reason=("browsers cannot render subtitles embedded in MP4, so "
                        "<track> still uses the external WebVTT file; the "
                        "embedded track is for QuickTime, iPhone and Apple TV"
                        if embed_subtitles else
                        "browsers cannot render subtitles embedded in MP4; "
                        "<track> needs an external WebVTT file")))
        elif s.codec in BITMAP_SUB_CODECS:
            n_bitmap += 1
            a.decisions.append(TrackDecision(
                kind="subtitle", index=s.index, source=name, action="skip",
                reason="bitmap subtitles are images and cannot become WebVTT"))
        else:
            a.decisions.append(TrackDecision(
                kind="subtitle", index=s.index, source=name, action="skip",
                reason="unsupported subtitle format"))
    if n_bitmap:
        sub_parts.append(f"{n_bitmap} bitmap (skipped)")
    a.subtitle_summary = " · ".join(sub_parts) if sub_parts else "none"
    a.embeds_subtitles = bool(embed_subtitles and n_text)

    # ---------------- strategy ----------------
    if a.video_action == "copy" and not any_audio_transcode:
        a.strategy = Strategy.REMUX
    elif a.video_action == "copy":
        a.strategy = Strategy.AUDIO_ONLY
    elif not any_audio_transcode:
        a.strategy = Strategy.VIDEO_ONLY
    else:
        a.strategy = Strategy.FULL
    a.strategy_label = STRATEGY_LABELS[a.strategy]
    a.source_browser_ready = (a.strategy == Strategy.REMUX)

    if media.chapter_count:
        a.warnings.append(
            f"{media.chapter_count} chapter marker(s) dropped so player skip "
            "buttons seek normally")
    if n_bitmap:
        a.warnings.append(
            f"{n_bitmap} bitmap subtitle track(s) skipped (cannot become WebVTT)")
    if a.needs_tonemap:
        a.warnings.append("HDR source tone-mapped to SDR (BT.709) for browser playback")
    hostile = sorted({display_codec(s.codec) for s in media.audio_streams
                      if not audio_is_web_safe(s)[0] and s.codec != "aac"})
    if hostile:
        a.warnings.append(
            f"{'/'.join(hostile)} audio converted to AAC-LC (browsers cannot decode it)")
    return a
