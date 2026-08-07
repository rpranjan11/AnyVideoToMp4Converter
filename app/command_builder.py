"""Pure MediaInfo + Caps -> ffmpeg argv. No I/O here: this is the unit-test surface.

The target is a video that plays in an HTML5 <video> element in every modern
browser, streams over plain HTTP, and seeks instantly. Correctness and
compatibility outrank encoding speed; every rule below exists for a measured
reason.

Video — H.264 (AVC), High profile, 8-bit yuv420p:
- H.264 High is the only codec/profile combination every target browser decodes
  in hardware. 10-bit and 4:2:2/4:4:4 are not decodable in browsers at all, so
  anything else is converted rather than copied.
- A source that is already H.264 8-bit 4:2:0 SDR is stream-copied (disk speed,
  zero quality loss); everything else is hardware-encoded via VideoToolbox with
  a libx264 fallback.
- Explicit ~2s GOP. libavcodec's 12-frame default wasted ~12% bitrate for no
  seeking benefit; libx264's 250-frame default left up to 10s between keyframes,
  which makes browser scrubbing feel stuck (a browser can only seek to a keyframe).

Audio — always AAC-LC:
- Browsers cannot decode AC-3, E-AC-3, DTS or TrueHD. Measured in Chromium: an
  MP4 whose only audio track was E-AC-3 loaded its metadata and reported
  readyState=4, but decoded 0 audio bytes, starved the video decoder, and the
  element paused itself — which reads exactly like "seeking restarts playback".
  Those codecs are therefore always transcoded, never copied.
- Even AAC is only copied when it is genuinely AAC-LC. HE-AAC/HE-AACv2 (SBR/PS)
  are re-encoded to LC, which is the profile every browser supports natively.
- Channel layouts above 5.1 are downmixed to 5.1; browser multichannel support
  beyond that is unreliable.

Subtitles — WebVTT sidecars, always:
- Browsers cannot render subtitles embedded in a progressive MP4. Measured:
  Chromium exposes 0 textTracks for a mov_text (tx3g) track and 0 for TTML
  (stpp); Safari lists a tx3g track but hands JavaScript 0 cues. The browser
  path is therefore always an external .vtt file used with <track>, written in
  the same ffmpeg pass (no second demux of a 20GB file).
- Bitmap subtitles (PGS/VobSub) are images and cannot become WebVTT; they are
  skipped with a warning.
- Optionally (embed_subtitles), a mov_text track is *also* written into the MP4.
  That track is for native players only — AVFoundation exposes it as a real
  selectable subtitle option, so QuickTime, iPhone and Apple TV can show it —
  and it never replaces a sidecar. It is inert in browsers: an output carrying
  both renders exactly one subtitle line, from the sidecar, in Chromium and
  Safari alike. TTML/stpp is never written (invisible to browsers *and*
  playable=false in AVFoundation) and WebVTT-in-MP4 is not writable at all: the
  muxer rejects it, even with -tag:s wvtt forced.

Container:
- +faststart puts moov before mdat so playback and seeking start before the file
  has finished downloading — mandatory for HTTP progressive streaming.
- Chapters are NOT written. ffmpeg stores MP4 chapters as a QuickTime chapter
  *track* (a `text` track linked via `tref chap`), which (a) makes QuickTime and
  VLC repurpose their skip buttons into chapter jumps, so "back" lands on
  00:00, and (b) carries a tkhd duration taken from the source's chapter range
  rather than the media written — a 300s conversion produced a chapter track
  claiming 1811s and AVFoundation then reported the movie as 1811s while ffprobe
  said 300s. Set keep_chapters=True (settings.json) to restore the old behavior.
"""
from __future__ import annotations

import os

from .analysis import (
    BITMAP_SUB_CODECS, EMBED_SUB_CODEC, MAX_AUDIO_CHANNELS, SDR_420_8BIT,
    TEXT_SUB_CODECS, ConversionAnalysis, analyze,
)
from .ffmpeg_locator import Caps
from .models import (
    ConversionPlan, EmbeddedSubtitle, MediaInfo, StreamInfo, SubtitleSidecar,
)

# ffmpeg-recognized values we pass through as color metadata on encode
_SAFE_PRIMARIES = {"bt709", "bt470m", "bt470bg", "smpte170m", "smpte240m", "bt2020"}
_SAFE_TRC = {"bt709", "smpte170m", "smpte240m", "gamma22", "gamma28", "srgb"}
_SAFE_SPACE = {"bt709", "bt470bg", "smpte170m", "smpte240m", "bt2020nc", "bt2020ncl"}

TONEMAP_VF = (
    "zscale=t=linear:npl=100,tonemap=hable:desat=0,"
    "zscale=p=bt709:t=bt709:m=bt709:r=tv,format=yuv420p"
)

# Intel VideoToolbox has no constant-quality mode: width -> bitrate ladder
_BITRATE_LADDER = [(3840, 18_000_000), (2560, 10_000_000), (1920, 7_000_000), (1280, 4_000_000)]
_BITRATE_FLOOR = 2_500_000

# Target seconds between keyframes on the encode paths (browser seek granularity).
GOP_SECONDS = 2.0
GOP_MIN, GOP_MAX = 12, 600
DEFAULT_FPS = 30.0

# AAC signals channel configurations 1-6 natively. Encoding a non-standard input
# layout (e.g. "5.1(side)", common in E-AC-3) without pinning the output layout
# produces an MP4 whose audio track has channel_layout=unknown — ffprobe still
# shows the track, but AVFoundation refuses to expose it at all, so Safari and
# iOS play the file silently. Always pin the output to a standard layout.
AAC_STANDARD_LAYOUTS = {1: "mono", 2: "stereo", 3: "3.0", 4: "4.0", 5: "5.0", 6: "5.1"}


def aac_layout_for(channels: int) -> str:
    """Standard AAC channel configuration for a given source channel count."""
    if channels <= 0:
        return AAC_STANDARD_LAYOUTS[2]
    return AAC_STANDARD_LAYOUTS.get(min(channels, MAX_AUDIO_CHANNELS),
                                    AAC_STANDARD_LAYOUTS[MAX_AUDIO_CHANNELS])


class BuildError(Exception):
    pass


def gop_size(v: StreamInfo) -> int:
    """Frames between keyframes, ~GOP_SECONDS of video. Bounded so that broken or
    absurd frame rates in the probe can never produce a pathological GOP."""
    fps = v.avg_fps if 1.0 <= (v.avg_fps or 0) <= 480.0 else DEFAULT_FPS
    return max(GOP_MIN, min(GOP_MAX, round(fps * GOP_SECONDS)))


def _audio_bitrate(channels: int) -> str:
    if channels <= 1:
        return "128k"
    if channels == 2:
        return "160k"
    return "320k"          # 5.1 AAC-LC needs the headroom


def _intel_vt_bitrate(v: StreamInfo) -> int:
    bitrate = _BITRATE_FLOOR
    for width, b in _BITRATE_LADDER:
        if v.width >= width:
            bitrate = b
            break
    if v.avg_fps > 40:
        bitrate = int(bitrate * 1.25)
    return bitrate


def vtt_path_for(dest_mp4: str, occurrence: int, language: str) -> str:
    """Sidecar name: '<stem>.<lang>.vtt'. `occurrence` is how many earlier tracks
    already used this language, so numbering only appears when it repeats."""
    stem = os.path.splitext(dest_mp4)[0]
    lang = (language or "und").strip() or "und"
    suffix = lang if occurrence == 0 else f"{lang}.{occurrence + 1}"
    return f"{stem}.{suffix}.vtt"


def build_command(
    media: MediaInfo,
    caps: Caps,
    ffmpeg_path: str,
    temp_dest: str,
    force_software: bool = False,
    keep_chapters: bool = False,
    write_vtt: bool = True,
    embed_subtitles: bool = False,
    analysis: ConversionAnalysis | None = None,
) -> ConversionPlan:
    """Emit ffmpeg argv for the strategy chosen by the decision engine.

    All "should this stream be copied or converted?" logic lives in analysis.py;
    this function only turns those decisions into flags, so the command can never
    disagree with what the UI told the user it would do.

    `embed_subtitles` adds a mov_text track to the MP4 for native players. It is
    purely additive: the WebVTT sidecars, which are what browsers render, are
    written exactly as they are with the setting off.
    """
    v = media.video_stream
    if v is None:
        raise BuildError("no video stream")

    plan_analysis = analysis or analyze(media, caps, force_software=force_software)
    warnings: list[str] = []
    if media.extra_video_streams:
        warnings.append(
            f"{len(media.extra_video_streams)} extra video track(s) dropped "
            "(HTML5 players use a single video track)"
        )

    remux = plan_analysis.video_action == "copy"
    is_hdr = plan_analysis.needs_tonemap

    argv: list[str] = [
        ffmpeg_path, "-hide_banner", "-nostdin",
        "-loglevel", "error", "-nostats", "-y", "-progress", "pipe:1",
    ]
    if not remux:
        argv += ["-hwaccel", "videotoolbox"]
    argv += ["-i", media.path]

    # ---------------- main MP4 output ----------------
    argv += ["-map", f"0:{v.index}"]
    audio = media.audio_streams
    for a in audio:
        argv += ["-map", f"0:{a.index}"]

    argv += ["-map_metadata", "0"]
    argv += ["-map_chapters", "0" if keep_chapters else "-1"]
    if media.chapter_count and not keep_chapters:
        warnings.append(
            f"{media.chapter_count} chapter marker(s) dropped so player skip "
            "buttons seek normally"
        )

    # --- video ---
    needs_tonemap = False
    if remux:
        video_mode = "copy"
        argv += ["-c:v", "copy"]
    else:
        gop = gop_size(v)
        if force_software or not caps.has_vt_h264:
            video_mode = "x264"
            argv += ["-c:v", "libx264", "-crf", "18", "-preset", "fast",
                     "-profile:v", "high", "-pix_fmt", "yuv420p",
                     "-g", str(gop), "-keyint_min", str(max(1, gop // 2))]
        elif caps.vt_constant_quality:
            video_mode = "vt"
            argv += ["-c:v", "h264_videotoolbox", "-q:v", "65", "-allow_sw", "1",
                     "-profile:v", "high", "-g", str(gop)]
        else:
            video_mode = "vt"
            b = _intel_vt_bitrate(v)
            argv += ["-c:v", "h264_videotoolbox", "-b:v", str(b),
                     "-maxrate", str(int(b * 1.5)), "-bufsize", str(b * 2),
                     "-allow_sw", "1", "-profile:v", "high", "-g", str(gop)]

        if is_hdr:
            needs_tonemap = True
            argv += ["-vf", TONEMAP_VF,
                     "-color_primaries", "bt709", "-color_trc", "bt709",
                     "-colorspace", "bt709"]
            warnings.append("HDR source tone-mapped to SDR (BT.709) for browser playback")
        else:
            if v.pix_fmt not in SDR_420_8BIT:
                argv += ["-vf", "format=yuv420p"]
            if v.color_primaries in _SAFE_PRIMARIES:
                argv += ["-color_primaries", v.color_primaries]
            if v.color_trc in _SAFE_TRC:
                argv += ["-color_trc", v.color_trc]
            if v.color_space in _SAFE_SPACE:
                argv += ["-colorspace", v.color_space]

    # --- audio: always land on AAC-LC ---
    # Which tracks are copyable was already decided by the engine.
    audio_copy = {d.index: (d.action == "copy")
                  for d in plan_analysis.decisions if d.kind == "audio"}
    audio_modes: list[str] = []
    transcoded_hostile: list[str] = []
    for out_idx, a in enumerate(audio):
        if audio_copy.get(a.index, False):
            argv += [f"-c:a:{out_idx}", "copy"]
            audio_modes.append("copy")
            continue
        use_at = caps.has_aac_at and 0 < a.channels <= 2
        enc = "aac_at" if use_at else "aac"
        argv += [f"-c:a:{out_idx}", enc]
        if not use_at:
            argv += [f"-profile:a:{out_idx}", "aac_low"]   # guarantee AAC-LC
        # Pin a standard layout: normalises odd layouts and downmixes >5.1 in one go.
        layout = aac_layout_for(a.channels)
        argv += [f"-ch_layout:a:{out_idx}", layout]
        channels = min(a.channels, MAX_AUDIO_CHANNELS) if a.channels > 0 else 2
        if a.channels > MAX_AUDIO_CHANNELS:
            warnings.append(
                f"audio track {out_idx + 1} downmixed from {a.channels} channels to 5.1"
            )
        argv += [f"-b:a:{out_idx}", _audio_bitrate(channels)]
        audio_modes.append(enc)
        if a.codec != "aac":
            transcoded_hostile.append(a.codec)

    if transcoded_hostile:
        uniq = sorted(set(transcoded_hostile))
        warnings.append(
            f"{'/'.join(uniq).upper()} audio converted to AAC-LC "
            "(browsers cannot decode it)"
        )
    if not audio:
        warnings.append("source has no audio track")

    # ---------------- subtitle classification ----------------
    # Done before the main output is closed: an embedded track is an option *on
    # that output*, and ffmpeg requires every output option to precede the output
    # filename.
    skipped_bitmap = 0
    skipped_other = 0
    text_subs = []
    for s in media.subtitle_streams:
        if s.codec in TEXT_SUB_CODECS:
            text_subs.append(s)
        elif s.codec in BITMAP_SUB_CODECS:
            skipped_bitmap += 1
        else:
            skipped_other += 1

    # ---------------- optional embedded mov_text tracks ----------------
    # Native-player support only. Browsers never see these (Chromium reports zero
    # text tracks; Safari lists the track but hands JavaScript zero cues), which
    # is exactly why the WebVTT sidecars below are still written unconditionally.
    embedded_subs: list[EmbeddedSubtitle] = []
    if embed_subtitles:
        for out_idx, s in enumerate(text_subs):
            lang = (s.language or "und").strip() or "und"
            argv += ["-map", f"0:{s.index}",
                     f"-c:s:{out_idx}", EMBED_SUB_CODEC,
                     # -map_metadata carries most tags, but the language is what
                     # a native player's subtitle menu is labelled with, so pin
                     # it explicitly rather than relying on the copy.
                     f"-metadata:s:s:{out_idx}", f"language={lang}"]
            embedded_subs.append(EmbeddedSubtitle(
                index=out_idx, source_index=s.index, language=lang,
                codec=EMBED_SUB_CODEC,
            ))

    argv += ["-movflags", "+faststart", "-f", "mp4", temp_dest]

    # ---------------- WebVTT sidecar outputs ----------------
    # Extra outputs in the SAME command: the input is demuxed once, so this costs
    # nothing extra even on a 20GB file.
    sidecars: list[SubtitleSidecar] = []
    if write_vtt:
        seen_lang: dict[str, int] = {}
        for i, s in enumerate(text_subs):
            lang = (s.language or "und").strip() or "und"
            occurrence = seen_lang.get(lang, 0)
            seen_lang[lang] = occurrence + 1
            temp_vtt = vtt_path_for(temp_dest, occurrence, lang)
            argv += ["-map", f"0:{s.index}", "-c:s", "webvtt", "-f", "webvtt", temp_vtt]
            sidecars.append(SubtitleSidecar(
                temp=temp_vtt, dest="", language=lang,
                index=i, occurrence=occurrence, is_default=s.is_default,
            ))
    elif text_subs and not embedded_subs:
        skipped_other += len(text_subs)

    if skipped_bitmap:
        warnings.append(
            f"{skipped_bitmap} bitmap subtitle track(s) skipped "
            "(images cannot become WebVTT)"
        )
    if skipped_other:
        warnings.append(f"{skipped_other} subtitle track(s) skipped (unsupported format)")

    return ConversionPlan(
        argv=argv,
        video_mode=video_mode,
        audio_modes=audio_modes,
        subtitle_modes=["webvtt"] * len(sidecars),
        sidecars=sidecars,
        embedded_subs=embedded_subs,
        needs_tonemap=needs_tonemap,
        warnings=warnings,
        summary=_summary(video_mode, needs_tonemap, audio_modes,
                         len(sidecars), len(embedded_subs)),
        analysis=plan_analysis,
    )


def _summary(video_mode: str, tonemap: bool, audio_modes: list[str], n_vtt: int,
             n_embedded: int = 0) -> str:
    if video_mode == "copy":
        parts = ["Remux video"]
    elif video_mode == "vt":
        parts = ["Encode video (hardware)" + (" + tone-map" if tonemap else "")]
    else:
        parts = ["Encode video (software)" + (" + tone-map" if tonemap else "")]

    n = len(audio_modes)
    if n:
        copied = sum(1 for m in audio_modes if m == "copy")
        if copied == n:
            parts.append(f"copy {n} audio" if n > 1 else "copy audio")
        elif copied == 0:
            parts.append(f"{n} audio → AAC-LC" if n > 1 else "audio → AAC-LC")
        else:
            parts.append(f"copy {copied}, {n - copied} → AAC-LC")
    if n_vtt:
        parts.append(f"{n_vtt} WebVTT subtitle{'s' if n_vtt > 1 else ''}")
    if n_embedded:
        parts.append(f"+{n_embedded} embedded subtitle track"
                     f"{'s' if n_embedded > 1 else ''}")
    return " · ".join(parts)
