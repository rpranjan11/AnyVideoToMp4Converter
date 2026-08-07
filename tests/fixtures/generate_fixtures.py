"""Deterministic synthetic video fixtures, generated with the bundled ffmpeg.

Generated files land in tests/fixtures/generated/ (gitignored) and are cached
between runs. Every generator tolerates being re-run.
"""
from __future__ import annotations

import os
import shutil
import subprocess

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
OUT = os.path.join(HERE, "generated")
FFMPEG = os.path.join(REPO, "bin", "ffmpeg")
FFPROBE = os.path.join(REPO, "bin", "ffprobe")

APOSTROPHE_NAME = "it's a tëst 🎬 [50%].mkv"


def have_binaries() -> bool:
    return os.path.isfile(FFMPEG) and os.path.isfile(FFPROBE)


def _run(args: list[str], timeout: int = 180):
    r = subprocess.run(
        [FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *args],
        capture_output=True, text=True, timeout=timeout,
    )
    if r.returncode != 0:
        raise RuntimeError(f"fixture generation failed: {args}\n{r.stderr[-2000:]}")


def _p(name: str) -> str:
    return os.path.join(OUT, name)


def _testsrc(duration: float, size: str = "640x360", rate: int = 30) -> list[str]:
    return ["-f", "lavfi", "-i", f"testsrc2=duration={duration}:size={size}:rate={rate}"]


def _sine(duration: float) -> list[str]:
    return ["-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}"]


def gen_h264aac():
    out = _p("h264aac.mp4")
    if not os.path.exists(out):
        _run([*_testsrc(8), *_sine(8),
              "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28",
              "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k",
              "-movflags", "+faststart", out])
    return out


def gen_corrupt():
    """MP4 with moov at the END, truncated -> 'moov atom not found'."""
    out = _p("corrupt.mp4")
    if not os.path.exists(out):
        whole = _p("_nofaststart.mp4")
        _run([*_testsrc(8), *_sine(8),
              "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28",
              "-pix_fmt", "yuv420p", "-c:a", "aac", whole])
        size = os.path.getsize(whole)
        with open(whole, "rb") as f:
            data = f.read(int(size * 0.45))
        with open(out, "wb") as f:
            f.write(data)
    return out


def gen_hevc10_subs():
    """HEVC 10-bit + AAC + SRT subtitles + chapters, in MKV."""
    out = _p("hevc10_subs.mkv")
    if not os.path.exists(out):
        srt = _p("_subs.srt")
        with open(srt, "w", encoding="utf-8") as f:
            f.write("1\n00:00:01,000 --> 00:00:03,000\nHello from the fixture\n\n"
                    "2\n00:00:04,000 --> 00:00:06,000\nSecond subtitle\n")
        meta = _p("_chapters.ffmeta")
        with open(meta, "w", encoding="utf-8") as f:
            f.write(";FFMETADATA1\ntitle=Fixture Movie\n\n"
                    "[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=4000\ntitle=Intro\n\n"
                    "[CHAPTER]\nTIMEBASE=1/1000\nSTART=4000\nEND=8000\ntitle=Outro\n")
        _run([*_testsrc(8), *_sine(8), "-i", srt, "-i", meta,
              "-map", "0:v", "-map", "1:a", "-map", "2:s", "-map_metadata", "3",
              "-map_chapters", "3",
              "-c:v", "libx265", "-preset", "ultrafast", "-crf", "30",
              "-pix_fmt", "yuv420p10le", "-tag:v", "hvc1",
              "-c:a", "aac", "-c:s", "srt", out])
    return out


def gen_multisub():
    """H.264 + AAC-LC + two language-tagged SRT tracks, in MKV.

    Browser-ready streams on purpose: it remuxes, so a test can compare the
    embed-on and embed-off outputs without an encoder in the way. Non-ASCII text
    is deliberate — tx3g must carry it intact.
    """
    out = _p("multisub.mkv")
    if not os.path.exists(out):
        en = _p("_multisub_en.srt")
        with open(en, "w", encoding="utf-8") as f:
            f.write("1\n00:00:01,000 --> 00:00:04,000\nHello in English\n\n"
                    "2\n00:00:05,000 --> 00:00:07,000\nAccents: café naïve\n")
        es = _p("_multisub_es.srt")
        with open(es, "w", encoding="utf-8") as f:
            f.write("1\n00:00:01,500 --> 00:00:04,500\nHola en español\n")
        _run([*_testsrc(8), *_sine(8), "-i", en, "-i", es,
              "-map", "0:v", "-map", "1:a", "-map", "2:s", "-map", "3:s",
              "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28",
              "-pix_fmt", "yuv420p", "-g", "60",
              "-c:a", "aac", "-profile:a", "aac_low", "-ch_layout:a", "stereo",
              "-c:s", "srt",
              "-metadata:s:s:0", "language=eng", "-metadata:s:s:1", "language=spa",
              out])
    return out


def gen_vp9():
    out = _p("vp9opus.webm")
    if not os.path.exists(out):
        _run([*_testsrc(4, "320x180"), *_sine(4),
              "-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8",
              "-b:v", "200k", "-c:a", "libopus", "-b:a", "64k", out])
    return out


def gen_prores():
    out = _p("prores.mov")
    if not os.path.exists(out):
        _run([*_testsrc(4), *_sine(4),
              "-c:v", "prores", "-c:a", "pcm_s16le", out])
    return out


def gen_multiaudio():
    """h264 video + aac stereo + ac3 5.1 + mp3 stereo in MKV."""
    out = _p("multiaudio.mkv")
    if not os.path.exists(out):
        _run([*_testsrc(6), *_sine(6),
              "-f", "lavfi", "-i", "aevalsrc=0.1*sin(440*2*PI*t):s=48000:c=5.1:d=6",
              *_sine(6),
              "-map", "0:v", "-map", "1:a", "-map", "2:a", "-map", "3:a",
              "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28",
              "-pix_fmt", "yuv420p",
              "-c:a:0", "aac", "-c:a:1", "ac3", "-c:a:2", "libmp3lame", out])
    return out


def gen_cover():
    """h264+aac MP4 with an attached_pic cover-art stream."""
    out = _p("cover.mp4")
    if not os.path.exists(out):
        base = gen_h264aac()
        jpg = _p("_cover.jpg")
        _run([*_testsrc(0.1), "-frames:v", "1", jpg])
        _run(["-i", base, "-i", jpg,
              "-map", "0", "-map", "1",
              "-c:v:0", "copy", "-c:a", "copy", "-c:v:1", "mjpeg",
              "-disposition:v:1", "attached_pic", out])
    return out


def gen_apostrophe():
    out = _p(APOSTROPHE_NAME)
    if not os.path.exists(out):
        shutil.copyfile(gen_hevc10_subs(), out)
    return out


def gen_mpeg4_long():
    """25s 720p mpeg4 — forces the encode path and takes long enough to pause."""
    out = _p("mpeg4_long.mkv")
    if not os.path.exists(out):
        _run([*_testsrc(25, "1280x720"), *_sine(25),
              "-c:v", "mpeg4", "-q:v", "6", "-c:a", "aac", out])
    return out


def gen_side_51():
    """E-AC-3 with a 5.1(side) layout — the layout that silently loses audio in
    Safari/iOS when the output layout is not pinned."""
    out = _p("eac3_side51.mkv")
    if not os.path.exists(out):
        _run([*_testsrc(4, "320x180"),
              "-f", "lavfi", "-i",
              "aevalsrc=0.1*sin(440*2*PI*t):s=48000:c=5.1(side):d=4",
              "-map", "0:v", "-map", "1:a",
              "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30",
              "-pix_fmt", "yuv420p", "-c:a", "eac3", out])
    return out



def gen_sparse_keyframes():
    """Browser-safe H.264 carrying a 10s GOP, as Blu-ray and WEB-DL rips do.

    Copying such a stream preserves that spacing, so the output would only be
    seekable in 10s steps. Regression fixture for the Oppenheimer failure.
    """
    out = _p("h264_sparse_keyframes.mkv")
    if not os.path.exists(out):
        _run([*_testsrc(24, "320x180"), *_sine(24),
              "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30",
              "-pix_fmt", "yuv420p", "-profile:v", "high",
              "-g", "250", "-keyint_min", "250", "-sc_threshold", "0",
              "-c:a", "aac", "-profile:a", "aac_low", out])
    return out


def gen_hdr():
    """HEVC 10-bit tagged as HDR10 (PQ / BT.2020) -> must trigger tone mapping."""
    out = _p("hdr_pq.mkv")
    if not os.path.exists(out):
        _run([*_testsrc(4), *_sine(4),
              "-c:v", "libx265", "-preset", "ultrafast", "-crf", "30",
              "-pix_fmt", "yuv420p10le",
              "-x265-params", "colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc",
              "-c:a", "aac", out])
    return out


def gen_rotated():
    """Portrait-rotated h264 (display matrix side data). Optional: returns None
    if this ffmpeg build lacks -display_rotation."""
    out = _p("rotated.mp4")
    if not os.path.exists(out):
        try:
            _run(["-display_rotation", "90", "-i", gen_h264aac(), "-c", "copy", out])
        except RuntimeError:
            return None
    return out


def ensure_all() -> dict:
    os.makedirs(OUT, exist_ok=True)
    return {
        "h264aac": gen_h264aac(),
        "corrupt": gen_corrupt(),
        "hevc10_subs": gen_hevc10_subs(),
        "multisub": gen_multisub(),
        "vp9": gen_vp9(),
        "prores": gen_prores(),
        "multiaudio": gen_multiaudio(),
        "cover": gen_cover(),
        "apostrophe": gen_apostrophe(),
        "mpeg4_long": gen_mpeg4_long(),
        "side51": gen_side_51(),
        "sparse_kf": gen_sparse_keyframes(),
        "hdr": gen_hdr(),
        "rotated": gen_rotated(),
    }


if __name__ == "__main__":
    for name, path in ensure_all().items():
        print(f"{name}: {path}")
