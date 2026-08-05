"""Aggregate throughput of N simultaneous conversions, hardware vs software.

This is the measurement that actually decides the default encoder. A single
software encode is only modestly slower than hardware on a many-core Mac, because
libx264 spreads across every core. But the queue runs 2-4 files at once, and
software encodes then fight each other for the same cores while hardware encodes
run on the dedicated media engine and leave the CPU alone.

    .venv/bin/python tools/benchmark_concurrency.py <source> [clip_seconds] [n]
"""
from __future__ import annotations

import os
import resource
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.command_builder import build_command
from app.ffmpeg_locator import detect_caps, locate
from app.probe import probe

OUT_DIR = os.environ.get("BENCH_OUT", "/tmp/avc-bench-conc")


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(2)
    source = sys.argv[1]
    seconds = int(sys.argv[2]) if len(sys.argv) > 2 else 90
    n = int(sys.argv[3]) if len(sys.argv) > 3 else 2

    os.makedirs(OUT_DIR, exist_ok=True)
    binaries = locate()
    caps = detect_caps(binaries)

    clip = os.path.join(OUT_DIR, "clip.mkv")
    if not os.path.exists(clip):
        subprocess.run(
            [binaries.ffmpeg, "-hide_banner", "-v", "error", "-y", "-t", str(seconds),
             "-i", source, "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", clip],
            check=True)
    media = probe(clip, binaries.ffprobe)
    total_media = (media.duration_s or 0) * n

    print(f"clip {media.duration_s:.0f}s × {n} concurrent  "
          f"({total_media:.0f}s of video total)  cores={os.cpu_count()}\n")

    results = []
    for label, force_sw in (("hardware (VideoToolbox)", False), ("software (libx264)", True)):
        argvs = []
        for i in range(n):
            dest = os.path.join(OUT_DIR, f"{'sw' if force_sw else 'hw'}_{i}.mp4")
            argvs.append(build_command(media, caps, binaries.ffmpeg, dest,
                                       force_software=force_sw).argv)
        cpu0 = resource.getrusage(resource.RUSAGE_CHILDREN)
        t0 = time.monotonic()
        procs = [subprocess.Popen(a, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL) for a in argvs]
        codes = [p.wait() for p in procs]
        wall = time.monotonic() - t0
        ru = resource.getrusage(resource.RUSAGE_CHILDREN)
        cpu = (ru.ru_utime + ru.ru_stime) - (cpu0.ru_utime + cpu0.ru_stime)
        ok = all(c == 0 for c in codes)
        results.append((label, wall, cpu, total_media / wall if wall else 0, ok))
        print(f"{label:<26} wall {wall:6.1f}s  aggregate {total_media / wall:6.2f}x  "
              f"CPU {cpu:7.1f}s  ~{cpu / wall:4.1f} cores  {'ok' if ok else 'FAILED'}")

    if len(results) == 2:
        hw, sw = results[0], results[1]
        print(f"\nwith {n} running at once, hardware is {sw[1] / hw[1]:.1f}x faster "
              f"in wall time and uses {sw[2] / hw[2]:.1f}x less CPU")


if __name__ == "__main__":
    main()
