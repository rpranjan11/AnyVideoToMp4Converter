"""Real SIGSTOP/SIGCONT verification against a live ffmpeg encode."""
import os
import subprocess
import time

import pytest

from app.command_builder import build_command
from app.destinations import temp_for
from app.ffmpeg_locator import Binaries, detect_caps
from app.probe import probe
from app.runner import FfmpegRunner
from tests.fixtures.generate_fixtures import FFMPEG, FFPROBE

from tests.integration.harness import RunHarness, ffprobe_json

pytestmark = pytest.mark.integration

BINS = Binaries(ffmpeg=FFMPEG, ffprobe=FFPROBE)


def ps_state(pid: int) -> str:
    try:
        return subprocess.check_output(
            ["ps", "-o", "stat=", "-p", str(pid)], text=True
        ).strip()
    except subprocess.CalledProcessError:
        return ""


def start_slow_encode(fixtures, tmp_path, name="out.mp4"):
    """Software-encode the 25s/720p fixture: slow enough to pause mid-flight."""
    caps = detect_caps(BINS)
    media = probe(fixtures["mpeg4_long"], FFPROBE)
    dest = str(tmp_path / name)
    temp = temp_for(dest, "deadbeef12345678")
    plan = build_command(media, caps, FFMPEG, temp, force_software=True)
    h = RunHarness()
    runner = FfmpegRunner(plan.argv, media.duration_s, h.on_progress, h.on_exit)
    runner.start()
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if any(p.percent and p.percent > 3 for p in h.progress):
            return runner, h, temp, dest, media
        if h.done.is_set():
            raise AssertionError(f"encode ended too fast to pause:\n{h.result.stderr_tail}")
        time.sleep(0.05)
    raise AssertionError("no progress observed within 30s")


def test_pause_freezes_resume_finishes(fixtures, tmp_path):
    runner, h, temp, dest, media = start_slow_encode(fixtures, tmp_path)
    pid = runner._proc.pid

    assert runner.pause()
    time.sleep(0.4)
    assert ps_state(pid).startswith("T"), "paused ffmpeg should be in stopped state"
    assert runner.is_paused

    frozen_at = len(h.progress)
    time.sleep(1.0)
    assert len(h.progress) <= frozen_at + 1, "progress should stop while paused"

    assert runner.resume()
    result = h.wait(timeout=300)
    assert result.returncode == 0, result.stderr_tail

    os.rename(temp, dest)
    info = ffprobe_json(dest)
    assert abs(float(info["format"]["duration"]) - media.duration_s) < 0.5
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    assert v["codec_name"] == "h264"


def test_cancel_while_paused_kills_process(fixtures, tmp_path):
    runner, h, temp, dest, _ = start_slow_encode(fixtures, tmp_path, "out2.mp4")
    pid = runner._proc.pid

    assert runner.pause()
    time.sleep(0.3)
    assert ps_state(pid).startswith("T")

    runner.cancel()  # must SIGCONT before SIGTERM or the process never dies
    result = h.wait(timeout=15)
    assert result.was_canceled
    assert result.returncode != 0
    time.sleep(0.2)
    assert ps_state(pid) in ("", "Z"), "process should be gone after cancel"
