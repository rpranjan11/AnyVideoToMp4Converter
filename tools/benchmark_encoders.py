"""Measure hardware (VideoToolbox) vs software (libx264) encoding.

Reports wall time, throughput, CPU seconds consumed, CPU load relative to wall
time, output size and — where the encoders are comparable — quality (SSIM).

On GPU measurement: macOS exposes GPU/media-engine utilisation only through
`powermetrics`, which requires root. Rather than ask for a password, this uses
CPU-seconds-per-second-of-video as the proxy for how much work was offloaded:
VideoToolbox runs the encode on the dedicated media engine, so its CPU cost
collapses to demux/decode/mux overhead while throughput rises.

    .venv/bin/python tools/benchmark_encoders.py <source> [seconds]
"""
from __future__ import annotations

import os
import resource
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.analysis import analyze
from app.command_builder import build_command
from app.ffmpeg_locator import detect_caps, locate
from app.probe import probe
from app.validate import validate_output

OUT_DIR = os.environ.get("BENCH_OUT", "/tmp/avc-bench")


def child_cpu_seconds() -> float:
    r = resource.getrusage(resource.RUSAGE_CHILDREN)
    return r.ru_utime + r.ru_stime


def run(argv: list[str]) -> tuple[float, float]:
    """Return (wall seconds, CPU seconds consumed by the child)."""
    cpu0 = child_cpu_seconds()
    t0 = time.monotonic()
    p = subprocess.run(argv, capture_output=True, text=True)
    wall = time.monotonic() - t0
    cpu = child_cpu_seconds() - cpu0
    if p.returncode != 0:
        raise RuntimeError(f"ffmpeg failed ({p.returncode}):\n{p.stderr[-1500:]}")
    return wall, cpu


def ssim_against(binaries, reference: str, encoded: str) -> float | None:
    """Mean SSIM of the encode vs the decoded source (1.0 = identical)."""
    try:
        # the ssim filter prints its summary at info level, so -v error hides it
        p = subprocess.run(
            [binaries.ffmpeg, "-hide_banner", "-nostdin", "-v", "info",
             "-i", encoded, "-i", reference,
             "-lavfi", "[0:v][1:v]ssim", "-f", "null", "-"],
            capture_output=True, text=True, timeout=1800)
    except (OSError, subprocess.SubprocessError):
        return None
    for line in (p.stderr or "").splitlines():
        if "All:" in line:
            try:
                return float(line.split("All:")[1].split()[0])
            except (IndexError, ValueError):
                return None
    return None


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(2)
    source = sys.argv[1]
    seconds = int(sys.argv[2]) if len(sys.argv) > 2 else 120

    os.makedirs(OUT_DIR, exist_ok=True)
    binaries = locate()
    caps = detect_caps(binaries)

    clip = os.path.join(OUT_DIR, "clip.mkv")
    if not os.path.exists(clip):
        print(f"cutting a {seconds}s clip …", flush=True)
        subprocess.run(
            [binaries.ffmpeg, "-hide_banner", "-v", "error", "-y", "-t", str(seconds),
             "-i", source, "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", clip],
            check=True)

    media = probe(clip, binaries.ffprobe)
    plan_analysis = analyze(media, caps)
    print(f"\nsource : {os.path.basename(source)[:64]}")
    print(f"clip   : {media.duration_s:.1f}s  {plan_analysis.video_codec} "
          f"{plan_analysis.resolution}  {plan_analysis.bit_depth}-bit")
    print(f"machine: {caps.arch}  vt_h264={caps.has_vt_h264}\n")

    # decoded reference for SSIM (same source frames both encoders saw)
    ref = os.path.join(OUT_DIR, "ref.mkv")
    if not os.path.exists(ref):
        subprocess.run(
            [binaries.ffmpeg, "-hide_banner", "-v", "error", "-y", "-i", clip,
             "-map", "0:v:0", "-c:v", "ffv1", "-pix_fmt", "yuv420p", ref],
            check=True)

    rows = []
    for label, force_sw in (("hardware (VideoToolbox)", False), ("software (libx264)", True)):
        if force_sw and not caps.has_libx264:
            continue
        if not force_sw and not caps.has_vt_h264:
            continue
        dest = os.path.join(OUT_DIR, f"out_{'sw' if force_sw else 'hw'}.mp4")
        plan = build_command(media, caps, binaries.ffmpeg, dest, force_software=force_sw)
        print(f"running {label} …", flush=True)
        wall, cpu = run(plan.argv)
        size = os.path.getsize(dest)
        speed = (media.duration_s or 0) / wall if wall else 0
        report = validate_output(dest, binaries.ffprobe, media)
        ssim = ssim_against(binaries, ref, dest)
        rows.append({
            "label": label, "wall": wall, "cpu": cpu, "speed": speed, "size": size,
            "cpu_per_s": cpu / (media.duration_s or 1),
            "cores": cpu / wall if wall else 0,
            "valid": report.ok, "ssim": ssim,
        })

    print(f"\n{'encoder':<26}{'wall':>9}{'speed':>9}{'CPU s':>9}{'~cores':>8}"
          f"{'size':>10}{'SSIM':>8}  valid")
    print("-" * 88)
    for r in rows:
        ssim_txt = f"{r['ssim']:.4f}" if r["ssim"] is not None else "n/a"
        print(f"{r['label']:<26}{r['wall']:>8.1f}s{r['speed']:>8.2f}x{r['cpu']:>8.1f}s"
              f"{r['cores']:>8.1f}{r['size'] / 1e6:>9.1f}M{ssim_txt:>8}"
              f"  {'yes' if r['valid'] else 'NO'}")

    if len(rows) == 2:
        hw, sw = rows[0], rows[1]
        print(f"\nhardware is {sw['wall'] / hw['wall']:.1f}x faster in wall time and "
              f"uses {sw['cpu'] / hw['cpu']:.1f}x less CPU")
        print(f"hardware output is {hw['size'] / sw['size']:.2f}x the size of software")
        print(f"CPU seconds per second of video: hardware {hw['cpu_per_s']:.3f}, "
              f"software {sw['cpu_per_s']:.3f}")


if __name__ == "__main__":
    main()
