"""One ffmpeg process lifecycle: spawn, live progress, pause/resume, cancel.

Both pipes are ALWAYS drained by dedicated threads — an unread pipe is how the
old implementation deadlocked ffmpeg after ~6 minutes of -stats output.

Pause is SIGSTOP / SIGCONT: the process freezes at its exact position with zero
CPU and resumes instantly. Cancel of a paused process must SIGCONT first —
SIGTERM stays pended on a stopped process and it would never die.
"""
from __future__ import annotations

import collections
import logging
import os
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

from .models import Progress

log = logging.getLogger("avc")

STDERR_TAIL_LINES = 200
CANCEL_GRACE_S = 2.0


@dataclass
class RunResult:
    returncode: int
    stderr_tail: str
    was_canceled: bool
    wall_time_s: float
    final_speed_x: float


SPEED_WINDOW_S = 6.0        # rolling window for instantaneous throughput


def parse_progress_block(
    block: dict,
    duration_s: Optional[float],
    elapsed_s: float,
    stage: str,
    speed_x: Optional[float] = None,
    fps: Optional[float] = None,
) -> Progress:
    """Pure parser for one -progress key=value block (unit-tested).

    ffmpeg's own `speed=` and `fps=` are cumulative — computed against wall-clock
    since the process started — so any pause permanently depresses them and they
    only crawl back asymptotically. Measured: real throughput was 11.85x before a
    15s pause and 11.87x after, while ffmpeg reported 11.70x then 6.92x. Callers
    pass their own windowed measurements; the ffmpeg values are only a fallback
    for the first moments of a run.
    """

    def _f(key: str) -> float:
        raw = (block.get(key) or "").strip().rstrip("x")
        try:
            return float(raw)
        except ValueError:
            return 0.0

    out_time_s = max(0.0, _f("out_time_us") / 1e6)
    if out_time_s == 0.0:
        out_time_s = max(0.0, _f("out_time_ms") / 1e6)  # ffmpeg's out_time_ms is µs too
    effective_speed = speed_x if speed_x is not None else _f("speed")
    effective_fps = fps if fps is not None else _f("fps")
    total_size = int(_f("total_size"))

    percent: Optional[float] = None
    eta: Optional[float] = None
    if duration_s and duration_s > 0:
        percent = min(99.9, (out_time_s / duration_s) * 100.0)
        if effective_speed and effective_speed > 0.05:
            eta = max(0.0, (duration_s - out_time_s) / effective_speed)

    return Progress(
        percent=percent, out_time_s=out_time_s, fps=effective_fps,
        speed_x=effective_speed, total_size=total_size,
        eta_s=eta, elapsed_s=elapsed_s, stage=stage,
    )


class FfmpegRunner:
    def __init__(
        self,
        argv: list[str],
        duration_s: Optional[float],
        on_progress: Callable[[Progress], None],
        on_exit: Callable[[RunResult], None],
        stage: str = "converting",
    ):
        self._argv = argv
        self._duration = duration_s
        self._on_progress = on_progress
        self._on_exit = on_exit
        self._stage = stage

        self._proc: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()
        self._stderr_tail: collections.deque[str] = collections.deque(maxlen=STDERR_TAIL_LINES)
        self._started_mono = 0.0
        self._paused_since: Optional[float] = None
        self._paused_total = 0.0
        self._canceled = False
        self._finalizing = False
        self._last_speed = 0.0
        # rolling (wall, out_time, frame) samples for instantaneous speed/fps
        self._samples: collections.deque[tuple[float, float, float]] = collections.deque(maxlen=64)

    # ---- lifecycle -------------------------------------------------------

    def start(self):
        """Spawn ffmpeg and the reader/waiter threads. Raises OSError on spawn failure."""
        self._proc = subprocess.Popen(
            self._argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            text=True,
            errors="replace",
            bufsize=1,
        )
        self._started_mono = time.monotonic()
        self._t_out = threading.Thread(target=self._read_stdout, name="ff-out", daemon=True)
        self._t_err = threading.Thread(target=self._read_stderr, name="ff-err", daemon=True)
        self._t_out.start()
        self._t_err.start()
        threading.Thread(target=self._wait, name="ff-wait", daemon=True).start()

    def elapsed_s(self) -> float:
        with self._lock:
            if not self._started_mono:
                return 0.0
            pause_run = 0.0
            if self._paused_since is not None:
                pause_run = time.monotonic() - self._paused_since
            return max(0.0, time.monotonic() - self._started_mono - self._paused_total - pause_run)

    # ---- controls --------------------------------------------------------

    def pause(self) -> bool:
        with self._lock:
            if self._proc is None or self._proc.poll() is not None or self._paused_since is not None:
                return False
            try:
                os.kill(self._proc.pid, signal.SIGSTOP)
            except (OSError, ProcessLookupError):
                return False
            self._paused_since = time.monotonic()
            return True

    def resume(self) -> bool:
        with self._lock:
            return self._resume_locked()

    def _resume_locked(self) -> bool:
        if self._proc is None or self._paused_since is None:
            return False
        try:
            os.kill(self._proc.pid, signal.SIGCONT)
        except (OSError, ProcessLookupError):
            return False
        self._paused_total += time.monotonic() - self._paused_since
        self._paused_since = None
        return True

    def cancel(self):
        """SIGCONT if paused, then SIGTERM, then SIGKILL after a grace period."""
        with self._lock:
            self._canceled = True
            proc = self._proc
            if proc is None or proc.poll() is not None:
                return
            if self._paused_since is not None:
                self._resume_locked()
            try:
                proc.terminate()
            except (OSError, ProcessLookupError):
                return
        threading.Thread(target=self._kill_after_grace, name="ff-kill", daemon=True).start()

    def _kill_after_grace(self):
        try:
            self._proc.wait(timeout=CANCEL_GRACE_S)
        except subprocess.TimeoutExpired:
            try:
                self._proc.kill()
            except (OSError, ProcessLookupError):
                pass
        except OSError:
            pass

    @property
    def is_paused(self) -> bool:
        with self._lock:
            return self._paused_since is not None

    @property
    def was_canceled(self) -> bool:
        with self._lock:
            return self._canceled

    # ---- pipe readers ----------------------------------------------------

    def _read_stdout(self):
        block: dict = {}
        try:
            for line in self._proc.stdout:
                key, sep, value = line.strip().partition("=")
                if not sep:
                    continue
                block[key] = value
                if key == "progress":
                    self._emit(block)
                    block = {}
        except (ValueError, OSError):
            pass  # pipe closed mid-read during cancel

    def _windowed_rates(self, out_time_s: float, frame: float):
        """Instantaneous (speed, fps) over the last SPEED_WINDOW_S of *running*
        time. elapsed_s() already excludes paused time, so a SIGSTOP gap simply
        does not appear in the window and the rate stays truthful."""
        now = self.elapsed_s()
        self._samples.append((now, out_time_s, frame))
        cutoff = now - SPEED_WINDOW_S
        while len(self._samples) > 2 and self._samples[0][0] < cutoff:
            self._samples.popleft()
        if len(self._samples) < 2:
            return None, None
        t0, o0, f0 = self._samples[0]
        t1, o1, f1 = self._samples[-1]
        dt = t1 - t0
        if dt < 0.75:
            return None, None
        speed = max(0.0, (o1 - o0) / dt)
        fps = max(0.0, (f1 - f0) / dt) if f1 >= f0 else None
        return speed, fps

    def _emit(self, block: dict):
        stage = self._stage
        if block.get("progress") == "end":
            with self._lock:
                self._finalizing = self._proc.poll() is None
            if self._finalizing:
                stage = "finalizing"

        def _num(key: str) -> float:
            raw = (block.get(key) or "").strip().rstrip("x")
            try:
                return float(raw)
            except ValueError:
                return 0.0

        out_time = max(0.0, _num("out_time_us") / 1e6) or max(0.0, _num("out_time_ms") / 1e6)
        speed, fps = self._windowed_rates(out_time, _num("frame"))
        progress = parse_progress_block(block, self._duration, self.elapsed_s(), stage,
                                        speed_x=speed, fps=fps)
        if progress.speed_x:
            self._last_speed = progress.speed_x
        try:
            self._on_progress(progress)
        except Exception:
            log.exception("on_progress callback failed")

    def _read_stderr(self):
        try:
            for line in self._proc.stderr:
                line = line.rstrip()
                if line:
                    self._stderr_tail.append(line)
        except (ValueError, OSError):
            pass

    def _wait(self):
        rc = self._proc.wait()
        # readers exit at EOF once the process is gone and buffers drain
        self._t_out.join(timeout=3.0)
        self._t_err.join(timeout=3.0)
        result = RunResult(
            returncode=rc,
            stderr_tail="\n".join(self._stderr_tail),
            was_canceled=self.was_canceled,
            wall_time_s=max(0.0, time.monotonic() - self._started_mono),
            final_speed_x=self._last_speed,
        )
        try:
            self._on_exit(result)
        except Exception:
            log.exception("on_exit callback failed")
