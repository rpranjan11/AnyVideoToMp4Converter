"""Job store, dispatcher, probe pool, and the UI push loop.

Concurrency model:
- One RLock guards all job state; runner callbacks re-enter manager methods.
- A dispatcher thread grants "slots" (max = user concurrency setting):
  RESUMING jobs are granted first (resume feels instant), then READY jobs in
  queue order. Paused jobs hold no slot, so pausing never stalls the queue.
- A probe pool (3 workers) analyzes files at add time — adding 1000 files
  never spawns 1000 ffprobe processes.
- A pusher thread flushes dirty job state to the UI at 5 Hz as JSON deltas.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Optional

from . import __version__
from .analysis import analyze
from .command_builder import BuildError, build_command, vtt_path_for
from .destinations import (
    TempRegistry, cleanup_temp, finalize, resolve_destination, temp_for,
)
from .validate import validate_output
from .errors import (
    CORRUPT_INPUT, MISSING_INPUT, NO_VIDEO, PROBE_FAILED, VALIDATION_FAILED,
    classify, message_for,
)
from .ffmpeg_locator import Binaries, Caps
from .models import (
    ACTIVE_STATES, TERMINAL_STATES, ErrorInfo, Job, JobState, Progress,
)
from .probe import ProbeError, probe as default_probe
from .runner import FfmpegRunner, RunResult
from .settings import Settings

log = logging.getLogger("avc")

PUSH_INTERVAL_S = 0.2
SNAPSHOT_CHUNK = 200
# Upper bound on jobs carried by a single delta push — see _drain_locked.
MAX_JOBS_PER_PUSH = 150

_STATE_TEXT = {
    JobState.QUEUED: "Queued",
    JobState.PROBING: "Analyzing…",
    JobState.PAUSED: "Paused",
    JobState.RESUMING: "Resuming…",
    JobState.DONE: "Finished",
    JobState.ERROR: "Error",
    JobState.CANCELED: "Canceled",
}

_PROBE_ERROR_CODES = {
    "missing": MISSING_INPUT,
    "corrupt": CORRUPT_INPUT,
    "timeout": PROBE_FAILED,
    "no_ffprobe": PROBE_FAILED,
}


class QueueManager:
    def __init__(
        self,
        binaries: Binaries,
        caps: Caps,
        settings: Settings,
        push_fn: Optional[Callable[[str], None]] = None,
        runner_factory: Callable = FfmpegRunner,
        probe_fn: Callable = default_probe,
        validate_fn: Callable = validate_output,
        temp_registry: Optional[TempRegistry] = None,
        probe_workers: int = 3,
        start_threads: bool = True,
    ):
        self._binaries = binaries
        self._caps = caps
        self._settings = settings
        self._push_fn = push_fn
        self._runner_factory = runner_factory
        self._probe_fn = probe_fn
        self._validate_fn = validate_fn
        self._registry = temp_registry or TempRegistry()

        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._jobs: dict[str, Job] = {}
        self._order: list[str] = []
        self._runners: dict[str, object] = {}
        self._running = False
        self._active_slots = 0
        self._shutdown = False
        self._ui_ready = False

        self._dirty: set[str] = set()
        self._removed: set[str] = set()
        self._order_dirty = False
        self._queue_dirty = False
        self._push_seq = 0

        self._completed_speeds: list[float] = []
        self._caffeinate: Optional[subprocess.Popen] = None

        self._probe_pool = ThreadPoolExecutor(
            max_workers=probe_workers, thread_name_prefix="probe"
        )
        if start_threads:
            threading.Thread(target=self._dispatch_loop, name="dispatch", daemon=True).start()
            threading.Thread(target=self._push_loop, name="push", daemon=True).start()

    # ------------------------------------------------------------------ add

    def add_paths(self, paths: list[str]) -> int:
        added = 0
        with self._lock:
            existing = {
                os.path.realpath(j.path)
                for j in self._jobs.values()
                if j.state not in TERMINAL_STATES
            }
            for p in paths or []:
                if not p or not isinstance(p, str):
                    continue
                rp = os.path.realpath(p)
                if os.path.isdir(rp) or rp in existing:
                    continue
                existing.add(rp)
                job = Job(path=rp)
                self._jobs[job.id] = job
                self._order.append(job.id)
                self._dirty.add(job.id)
                self._probe_pool.submit(self._probe_task, job.id)
                added += 1
            if added:
                self._order_dirty = True
                self._queue_dirty = True
        if added:
            log.info("added %d file(s) to the queue", added)
        return added

    def _probe_task(self, job_id: str):
        """Analyse one file. Any failure must leave the job in ERROR *with a
        message* — never stuck in PROBING and never blank."""
        try:
            self._probe_task_inner(job_id)
        except Exception:
            log.exception("probe task crashed for job %s", job_id)
            with self._cond:
                job = self._jobs.get(job_id)
                if job is not None and job.state in (JobState.QUEUED, JobState.PROBING):
                    job.state = JobState.ERROR
                    job.error = ErrorInfo(
                        code=PROBE_FAILED, message=message_for(PROBE_FAILED),
                        detail_tail="internal error while analysing this file "
                                    "(see the log for details)",
                    )
                    self._dirty.add(job_id)
                    self._queue_dirty = True
                self._cond.notify_all()

    def _probe_task_inner(self, job_id: str):
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.state != JobState.QUEUED:
                return
            job.state = JobState.PROBING
            self._dirty.add(job_id)
        try:
            media = self._probe_fn(job.path, self._binaries.ffprobe)
            err = None
        except ProbeError as e:
            media, err = None, e
        except Exception as e:  # never let a probe crash the pool
            log.exception("probe crashed for %s", job.path)
            media, err = None, ProbeError("corrupt", str(e))

        with self._cond:
            job = self._jobs.get(job_id)
            if job is None or job.state != JobState.PROBING:
                return  # canceled/removed while probing
            if err is not None:
                job.state = JobState.ERROR
                code = _PROBE_ERROR_CODES.get(err.kind, PROBE_FAILED)
                job.error = ErrorInfo(
                    code=code,
                    message=message_for(code, "The file could not be analyzed."),
                    detail_tail=err.detail,
                )
                log.warning("probe failed for %s: %s (%s)", job.name, err.kind, code)
            elif media.video_stream is None:
                job.state = JobState.ERROR
                job.error = ErrorInfo(code=NO_VIDEO, message=message_for(NO_VIDEO))
            else:
                job.media = media
                # Decide the strategy now so the card can show what will happen
                # before the user presses Start.
                job.analysis = analyze(media, self._caps)
                job.warnings = list(job.analysis.warnings)
                job.state = JobState.READY
                job.dest = resolve_destination(job.path, self._reserved_dests(job.id))
            self._dirty.add(job_id)
            self._queue_dirty = True
            self._cond.notify_all()

    # ------------------------------------------------------------ queue ops

    def start_queue(self):
        with self._cond:
            self._running = True
            self._queue_dirty = True
            self._cond.notify_all()
        log.info("queue started")

    def stop_queue(self):
        """Stop dispatching new conversions; running ones continue."""
        with self._cond:
            self._running = False
            self._queue_dirty = True
            self._cond.notify_all()
        log.info("queue stopped (running conversions continue)")

    def set_concurrency(self, n: int) -> int:
        n = self._settings.set_concurrency(n)
        with self._cond:
            self._queue_dirty = True
            self._cond.notify_all()
        log.info("concurrency set to %d", n)
        return n

    def set_embed_subtitles(self, on: bool) -> bool:
        """Takes effect for jobs started from now on; a running job keeps the
        command it was launched with."""
        on = self._settings.set_embed_subtitles(on)
        with self._cond:
            self._queue_dirty = True
            self._cond.notify_all()
        log.info("embed subtitles set to %s", on)
        return on

    def reorder(self, ids: list[str]):
        with self._lock:
            if set(ids) == set(self._order):
                self._order = list(ids)
                self._order_dirty = True
                self._cond.notify_all()

    # -------------------------------------------------------------- job ops

    def pause_job(self, job_id: str):
        with self._cond:
            job = self._jobs.get(job_id)
            runner = self._runners.get(job_id)
            if job is None or runner is None or job.state != JobState.CONVERTING:
                return
            if runner.pause():
                job.state = JobState.PAUSED
                if job.holds_slot:
                    job.holds_slot = False
                    self._active_slots -= 1
                self._dirty.add(job_id)
                self._queue_dirty = True
                self._cond.notify_all()  # freed slot -> next job can start
                log.info("paused %s", job.name)

    def resume_job(self, job_id: str):
        with self._cond:
            job = self._jobs.get(job_id)
            if job is None or job.state != JobState.PAUSED:
                return
            job.state = JobState.RESUMING
            self._dirty.add(job_id)
            self._queue_dirty = True
            self._cond.notify_all()  # dispatcher grants with priority

    def cancel_job(self, job_id: str):
        with self._cond:
            job = self._jobs.get(job_id)
            if job is None or job.state in TERMINAL_STATES:
                return
            prev = job.state
            job.state = JobState.CANCELED
            job.finished_at = time.time()
            runner = self._runners.get(job_id)
            self._dirty.add(job_id)
            self._queue_dirty = True
            if runner is not None and prev in (
                JobState.CONVERTING, JobState.PAUSED, JobState.RESUMING
            ):
                runner.cancel()  # on_exit does slot release + temp cleanup
            else:
                self._cond.notify_all()
            log.info("canceled %s (was %s)", job.name, prev.value)

    def retry_job(self, job_id: str):
        """Start over. Cancelled jobs are retriable too — the user asked for the
        work, then changed their mind, and may change it back."""
        with self._cond:
            job = self._jobs.get(job_id)
            if job is None or job.state not in (JobState.ERROR, JobState.CANCELED):
                return
            job.attempt += 1
            job.reset_attempt_state()
            if job.media is not None:
                job.state = JobState.READY
            else:
                job.state = JobState.QUEUED
                self._probe_pool.submit(self._probe_task, job.id)
            self._dirty.add(job_id)
            self._queue_dirty = True
            self._cond.notify_all()

    def remove_job(self, job_id: str):
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.state not in TERMINAL_STATES:
                return
            del self._jobs[job_id]
            self._order.remove(job_id)
            self._removed.add(job_id)
            self._order_dirty = True
            self._queue_dirty = True

    def clear_finished(self):
        with self._lock:
            for jid in list(self._order):
                j = self._jobs.get(jid)
                if j and j.state in (JobState.DONE, JobState.CANCELED):
                    del self._jobs[jid]
                    self._order.remove(jid)
                    self._removed.add(jid)
            self._order_dirty = True
            self._queue_dirty = True

    def cancel_all(self):
        with self._lock:
            ids = [j.id for j in self._jobs.values() if j.state not in TERMINAL_STATES]
        for jid in ids:
            self.cancel_job(jid)

    def active_count(self) -> int:
        with self._lock:
            return sum(1 for j in self._jobs.values() if j.state in ACTIVE_STATES)

    # ----------------------------------------------------------- dispatcher

    def _dispatch_loop(self):
        while True:
            with self._cond:
                if self._shutdown:
                    return
                self._dispatch_locked()
                self._cond.wait(timeout=0.5)

    def _dispatch_locked(self):
        concurrency = self._settings.concurrency
        while self._active_slots < concurrency:
            job = self._next_grantable()
            if job is None:
                break
            if job.state == JobState.RESUMING:
                runner = self._runners.get(job.id)
                if runner is None or not runner.resume():
                    # process died while paused; on_exit will handle it
                    job.state = JobState.CONVERTING
                    self._dirty.add(job.id)
                    continue
                job.state = JobState.CONVERTING
                job.holds_slot = True
                self._active_slots += 1
                self._dirty.add(job.id)
                log.info("resumed %s", job.name)
            else:
                self._start_job_locked(job)
        self._update_caffeinate_locked()

    def _next_grantable(self) -> Optional[Job]:
        # RESUMING first (even when the queue is stopped: the file was in flight)
        for jid in self._order:
            j = self._jobs.get(jid)
            if j and j.state == JobState.RESUMING:
                return j
        if not self._running:
            return None
        for jid in self._order:
            j = self._jobs.get(jid)
            if j and j.state == JobState.READY:
                return j
        return None

    def _reserved_dests(self, exclude_id: str) -> set[str]:
        return {
            j.dest for j in self._jobs.values()
            if j.id != exclude_id and j.dest and j.state not in TERMINAL_STATES
        }

    def _start_job_locked(self, job: Job):
        # Each attempt starts from a clean slate, so nothing from an earlier
        # attempt (or from before a pause) can linger in the UI.
        job.reset_attempt_state()
        job.dest = resolve_destination(job.path, self._reserved_dests(job.id))
        job.temp = temp_for(job.dest, job.id)
        try:
            embed_subs = self._settings.embed_subtitles
            job.plan = build_command(
                job.media, self._caps, self._binaries.ffmpeg, job.temp,
                force_software=job.force_sw,
                keep_chapters=self._settings.keep_chapters,
                embed_subtitles=embed_subs,
                analysis=analyze(job.media, self._caps, force_software=job.force_sw,
                                 embed_subtitles=embed_subs),
            )
        except BuildError as e:
            job.state = JobState.ERROR
            job.error = ErrorInfo(code=NO_VIDEO, message="No video track was found in this file.",
                                  detail_tail=str(e))
            self._dirty.add(job.id)
            return

        job.analysis = job.plan.analysis or job.analysis
        job.warnings = list(job.plan.warnings)
        if job.force_sw:
            job.warnings.insert(
                0, "Hardware encoder was unavailable — using the software encoder")

        stage = "tonemapping" if job.plan.needs_tonemap else "converting"
        runner = self._runner_factory(
            argv=job.plan.argv,
            duration_s=job.media.duration_s,
            on_progress=lambda p, jid=job.id: self._on_progress(jid, p),
            on_exit=lambda r, jid=job.id: self._on_exit(jid, r),
            stage=stage,
        )
        self._registry.add(job.temp)
        try:
            runner.start()
        except OSError as e:
            log.error("spawn failed for %s: %s", job.name, e)
            self._registry.remove(job.temp)
            cleanup_temp(job.temp)
            job.state = JobState.ERROR
            job.error = classify(-1, "", exc=e)
            self._dirty.add(job.id)
            return

        self._runners[job.id] = runner
        job.state = JobState.CONVERTING
        job.started_at = time.time()
        job.holds_slot = True
        self._active_slots += 1
        self._dirty.add(job.id)
        self._queue_dirty = True
        log.info("start [%s attempt %d] %s", job.plan.video_mode, job.attempt, job.name)
        log.debug("argv: %s", " ".join(job.plan.argv))

    # ------------------------------------------------------------ callbacks

    def _on_progress(self, job_id: str, progress: Progress):
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.state not in (JobState.CONVERTING, JobState.PAUSED):
                return
            job.progress = progress
            self._dirty.add(job_id)
            self._queue_dirty = True

    def _on_exit(self, job_id: str, result: RunResult):
        # Phase 1 (locked): release the slot and handle the non-success paths.
        with self._cond:
            job = self._jobs.get(job_id)
            self._runners.pop(job_id, None)
            if job is None:
                return
            if job.holds_slot:
                job.holds_slot = False
                self._active_slots -= 1
            job.finished_at = time.time()
            self._dirty.add(job_id)
            self._queue_dirty = True

            if job.state == JobState.CANCELED or result.was_canceled:
                self._registry.remove(job.temp)
                cleanup_temp(job.temp)
                self._cleanup_sidecars(job)
                if job.state != JobState.CANCELED:
                    job.state = JobState.CANCELED
                self._cond.notify_all()
                return
            if result.returncode != 0:
                self._finish_failure_locked(job, result)
                self._cond.notify_all()
                return

            # Success: hand the slot back immediately so the next file starts
            # while this one is checked.
            job.validating = True
            job.progress.stage = "validating"
            temp, media = job.temp, job.media
            self._cond.notify_all()

        # Phase 2 (unlocked): ffprobe on a multi-GB file takes seconds — running it
        # under the queue lock would freeze dispatch and every UI update.
        report = self._validate_fn(temp, self._binaries.ffprobe, media)

        # Phase 3 (locked): apply the verdict.
        with self._cond:
            job = self._jobs.get(job_id)
            if job is None or job.state in TERMINAL_STATES:
                cleanup_temp(temp)          # canceled or removed while validating
                self._registry.remove(temp)
                if job is not None:
                    self._cleanup_sidecars(job)
                self._cond.notify_all()
                return
            job.validating = False
            job.progress.stage = ""
            job.report = report
            self._apply_validation_locked(job, report, result)
            self._dirty.add(job_id)
            self._queue_dirty = True
            self._cond.notify_all()

    def _cleanup_sidecars(self, job: Job):
        for sc in (job.plan.sidecars if job.plan else []):
            cleanup_temp(sc.temp)

    def _apply_validation_locked(self, job: Job, report, result: RunResult):
        if not report.ok:
            self._registry.remove(job.temp)
            cleanup_temp(job.temp)
            self._cleanup_sidecars(job)
            job.state = JobState.ERROR
            job.error = ErrorInfo(
                code=VALIDATION_FAILED,
                message="The converted file failed its web-compatibility check "
                        "and was discarded.",
                detail_tail="\n".join(f"• {p}" for p in report.problems),
            )
            log.error("validation rejected %s: %s", job.name, "; ".join(report.problems))
            if job.plan:
                log.error("rejected command: %s", " ".join(job.plan.argv))
            return

        try:
            final = finalize(job.temp, job.dest)
        except OSError as e:
            self._registry.remove(job.temp)
            cleanup_temp(job.temp)
            self._cleanup_sidecars(job)
            job.state = JobState.ERROR
            job.error = classify(0, "", exc=e)
            log.error("finalize failed for %s: %s", job.name, e)
            return
        self._registry.remove(job.temp)
        job.dest = final
        job.vtt_files = self._publish_sidecars_locked(job, final)
        try:
            job.size_out = os.path.getsize(final)
        except OSError:
            job.size_out = 0
        job.state = JobState.DONE
        speed = result.final_speed_x
        if not speed and job.media and job.media.duration_s and result.wall_time_s > 0:
            speed = job.media.duration_s / result.wall_time_s
        if speed:
            self._completed_speeds.append(speed)
            self._completed_speeds = self._completed_speeds[-10:]
        job.progress = Progress(
            percent=100.0, out_time_s=job.media.duration_s or 0.0,
            speed_x=speed, eta_s=0.0,
            elapsed_s=result.wall_time_s, stage="",
        )
        log.info(
            "done %s in %.1fs (%.2fx) -> %s",
            job.name, result.wall_time_s, speed or 0.0, job.dest,
        )

    def _publish_sidecars_locked(self, job: Job, final_mp4: str) -> list[str]:
        """Move WebVTT sidecars next to the finished MP4, dropping empty ones."""
        published: list[str] = []
        for sc in (job.plan.sidecars if job.plan else []):
            try:
                if not os.path.exists(sc.temp) or os.path.getsize(sc.temp) < 16:
                    cleanup_temp(sc.temp)          # subtitle stream produced nothing
                    continue
                dest = vtt_path_for(final_mp4, sc.occurrence, sc.language)
                base, ext = os.path.splitext(dest)
                n = 1
                while os.path.exists(dest):
                    dest = f"{base} ({n}){ext}"
                    n += 1
                os.rename(sc.temp, dest)
                sc.dest = dest
                published.append(dest)
            except OSError as e:
                log.warning("could not publish subtitle %s: %s", sc.temp, e)
                cleanup_temp(sc.temp)
        if published:
            log.info("wrote %d WebVTT sidecar(s) for %s", len(published), job.name)
        return published

    def _finish_failure_locked(self, job: Job, result: RunResult):
        self._registry.remove(job.temp)
        cleanup_temp(job.temp)
        self._cleanup_sidecars(job)
        video_mode = job.plan.video_mode if job.plan else ""
        err = classify(result.returncode, result.stderr_tail, video_mode=video_mode)
        if err.suggest_sw_retry and job.attempt == 1:
            job.attempt = 2
            job.force_sw = True
            job.state = JobState.READY
            job.progress = Progress()
            msg = "Hardware encoder failed — retrying with the software encoder"
            if msg not in job.warnings:
                job.warnings.append(msg)
            log.warning("VT failed for %s; auto-retrying with libx264. tail: %s",
                        job.name, result.stderr_tail[-500:])
        else:
            job.state = JobState.ERROR
            job.error = err
            log.error("failed %s rc=%d code=%s tail: %s",
                      job.name, result.returncode, err.code, result.stderr_tail[-1000:])
            # always capture the command on failure, even when DEBUG is off
            if job.plan:
                log.error("failing command: %s", " ".join(job.plan.argv))

    # ------------------------------------------------------------ caffeinate

    def _update_caffeinate_locked(self):
        converting = any(
            j.state in (JobState.CONVERTING, JobState.RESUMING) for j in self._jobs.values()
        )
        if converting and self._caffeinate is None:
            try:
                self._caffeinate = subprocess.Popen(
                    ["caffeinate", "-di"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            except OSError:
                self._caffeinate = None
        elif not converting and self._caffeinate is not None:
            try:
                self._caffeinate.terminate()
            except OSError:
                pass
            self._caffeinate = None

    # -------------------------------------------------------------- UI push

    def mark_ui_ready(self):
        with self._lock:
            self._ui_ready = True

    def _push_loop(self):
        while True:
            time.sleep(PUSH_INTERVAL_S)
            with self._lock:
                if self._shutdown:
                    return
                if not self._ui_ready or self._push_fn is None:
                    continue
                payload = self._drain_locked()
            if payload:
                self._push(payload)

    def _push(self, payload: dict):
        try:
            js = "window.__avc && window.__avc.onPush(" + json.dumps(
                payload, ensure_ascii=True
            ) + ")"
            self._push_fn(js)
        except Exception as e:
            log.debug("push failed (window gone?): %s", e)

    def _drain_locked(self) -> Optional[dict]:
        """Build one delta push.

        Bounded to MAX_JOBS_PER_PUSH jobs: evaluate_js runs synchronously on the
        WebKit main thread, and a 5000-file queue produced single payloads of
        334KB, which stalls the UI. Whatever does not fit stays dirty and goes out
        on the next 200ms tick — 150 jobs/tick is 750 job updates a second, far
        more than a person can read. Actively converting jobs are sent first so a
        large backlog can never delay live progress.
        """
        if not (self._dirty or self._removed or self._order_dirty or self._queue_dirty):
            return None

        live = [j for j in self._dirty
                if j in self._jobs and self._jobs[j].state in ACTIVE_STATES]
        rest = [j for j in self._dirty if j not in set(live)]
        selected = (live + rest)[:MAX_JOBS_PER_PUSH]

        self._push_seq += 1
        payload = {
            "type": "delta",
            "seq": self._push_seq,
            "jobs": {
                jid: self._job_payload(self._jobs[jid])
                for jid in selected if jid in self._jobs
            },
            "queue": self._queue_payload_locked(),
        }
        if self._removed:
            payload["removed"] = sorted(self._removed)
        if self._order_dirty:
            payload["order"] = list(self._order)
        self._dirty.difference_update(selected)
        self._removed.clear()
        self._order_dirty = False
        self._queue_dirty = False
        return payload

    def snapshot_payloads(self) -> list[dict]:
        """Full state as one or more payloads (chunked for huge queues)."""
        with self._lock:
            # a snapshot rebuilds the UI from scratch, so resend the heavy blocks
            for j in self._jobs.values():
                j.sent_analysis_key = ""
                j.sent_report_key = ""
                j.sent_error_key = ""
            self._push_seq += 1
            order = list(self._order)
            base = {
                "type": "snapshot",
                "seq": self._push_seq,
                "order": order,
                "jobs": {},
                "queue": self._queue_payload_locked(),
                "caps": {
                    "arch": self._caps.arch,
                    "vt": self._caps.has_vt_h264,
                    "aac_at": self._caps.has_aac_at,
                    "version": __version__,
                },
                "settings": self._settings.as_dict(),
            }
            payloads = [base]
            current = base
            for i, jid in enumerate(order):
                if i and i % SNAPSHOT_CHUNK == 0:
                    self._push_seq += 1
                    current = {"type": "delta", "seq": self._push_seq, "jobs": {}}
                    payloads.append(current)
                current["jobs"][jid] = self._job_payload(self._jobs[jid])
            self._dirty.clear()
            self._removed.clear()
            self._order_dirty = False
            self._queue_dirty = False
            return payloads

    def get_snapshot(self) -> list[dict]:
        self.mark_ui_ready()
        return self.snapshot_payloads()

    def _job_payload(self, j: Job) -> dict:
        m, p = j.media, j.progress
        state = j.state
        if state == JobState.READY:
            state_text = "Waiting" if self._running else "Ready"
        elif state == JobState.CONVERTING:
            state_text = {
                "tonemapping": "Converting (tone-map)",
                "finalizing": "Finalizing…",
                "validating": "Checking output…",
            }.get(p.stage, "Converting")
        else:
            state_text = _STATE_TEXT.get(state, state.value.title())

        d = {
            "id": j.id,
            "name": j.name,
            "path": j.path,
            "dest": j.dest,
            "state": state.value,
            "state_text": state_text,
            "stage": p.stage,
            "percent": p.percent,
            "speed_x": p.speed_x,
            "fps": p.fps,
            "eta_s": p.eta_s,
            "elapsed_s": p.elapsed_s,
            "attempt": j.attempt,
            "warnings": list(j.warnings),
            "plan_summary": j.plan.summary if j.plan else "",
            "can_pause": state == JobState.CONVERTING and not j.validating,
            "can_resume": state == JobState.PAUSED,
            "can_cancel": state not in TERMINAL_STATES,
            "can_retry": state in (JobState.ERROR, JobState.CANCELED),
            "can_remove": state in TERMINAL_STATES,
            "can_open": state == JobState.DONE,
        }
        if m is not None:
            v = m.video_stream
            d["duration_s"] = m.duration_s
            d["size_in"] = m.size_bytes
            d["container"] = m.container
            if v is not None:
                d["resolution"] = f"{v.width}×{v.height}" if v.width else ""
                d["vcodec"] = v.codec
                d["fps_src"] = round(v.avg_fps, 3) if v.avg_fps else None
            n_audio = len(m.audio_streams)
            d["acodec_summary"] = (
                f"{m.audio_streams[0].codec}" + (f" ×{n_audio}" if n_audio > 1 else "")
                if n_audio else "no audio"
            )
        # size is stat-ed once at completion, not on every push: a push can carry
        # 150 finished jobs and stat() on a network volume is not cheap. Sent
        # unconditionally so a retry visibly clears the previous result.
        d["size_out"] = j.size_out
        d["vtt_files"] = [os.path.basename(p) for p in j.vtt_files]
        # Read back from the validated output, not from the plan, so the card
        # states what the file actually contains. Cleared by a retry along with
        # the report itself.
        d["embedded_subs"] = (list(getattr(j.report, "embedded_sub_langs", []))
                              if j.report is not None else [])

        # The fields below are sent only when they change, because progress ticks
        # re-dirty a job several times a second and these are the expensive parts
        # of the payload. A *cleared* field must still be sent, as an explicit
        # null: the UI merges deltas, so simply dropping a key is
        # indistinguishable from "unchanged" and leaves the old value on screen.
        # That is precisely how an error from a previous attempt used to survive
        # a retry.
        err_key = ("" if j.error is None else
                   f"{j.error.code}|{j.error.message}|{j.error.detail_tail[:120]}")
        if err_key != j.sent_error_key:
            j.sent_error_key = err_key
            d["error"] = None if j.error is None else {
                "code": j.error.code,
                "message": j.error.message,
                "detail": j.error.detail_tail,
            }

        analysis = self._analysis_payload(j)
        an_key = ("" if analysis is None else
                  f"{analysis['strategy']}|{analysis['encoder']}|{analysis['video']}")
        if an_key != j.sent_analysis_key:
            j.sent_analysis_key = an_key
            d["analysis"] = analysis

        report = self._report_payload(j)
        rep_key = ("" if report is None else
                   str(len(report)) + "".join("1" if r["ok"] else "0" for r in report))
        if rep_key != j.sent_report_key:
            j.sent_report_key = rep_key
            d["report"] = report
        return d

    @staticmethod
    def _analysis_payload(j: Job) -> Optional[dict]:
        a = j.analysis
        if a is None:
            return None
        video = f"{a.video_codec}"
        if a.video_profile:
            video += f" {a.video_profile}"
        if a.bit_depth and a.bit_depth != 8:
            video += f" {a.bit_depth}-bit"
        return {
            "container": a.container,
            "video": video,
            "resolution": a.resolution,
            "fps": a.fps,
            "bit_depth": a.bit_depth,
            "dynamic_range": a.dynamic_range,
            "audio": a.audio_summary,
            "subtitles": a.subtitle_summary,
            "compatible": a.source_browser_ready,
            "blockers": list(a.blockers),
            "strategy": a.strategy.value,
            "strategy_label": a.strategy_label,
            "encoder": a.encoder,
            "speed_note": a.speed_note,
            "steps": [
                {"kind": d.kind, "action": d.action, "source": d.source,
                 "target": d.target, "reason": d.reason}
                for d in a.decisions
            ],
        }

    @staticmethod
    def _report_payload(j: Job) -> Optional[list]:
        r = j.report
        if r is None or j.state != JobState.DONE:
            return None
        return [{"ok": bool(ok), "text": text} for ok, text in r.report_lines()]

    def _queue_payload_locked(self) -> dict:
        counts: dict[str, int] = {}
        for j in self._jobs.values():
            counts[j.state.value] = counts.get(j.state.value, 0) + 1
        total = len(self._jobs)
        done = counts.get("done", 0)

        # overall percent, duration-weighted
        weight_sum = 0.0
        weighted = 0.0
        remaining_media_s = 0.0
        active_speed_sum = 0.0
        for j in self._jobs.values():
            if j.state == JobState.CANCELED:
                continue
            dur = (j.media.duration_s if j.media and j.media.duration_s else None) or 60.0
            frac = 0.0
            if j.state == JobState.DONE:
                frac = 1.0
            elif j.progress.percent is not None:
                frac = j.progress.percent / 100.0
            weight_sum += dur
            weighted += dur * frac
            if j.state in (JobState.CONVERTING, JobState.PAUSED, JobState.RESUMING,
                           JobState.READY, JobState.QUEUED, JobState.PROBING):
                remaining_media_s += dur * (1.0 - frac)
            if j.state == JobState.CONVERTING and j.progress.speed_x:
                active_speed_sum += j.progress.speed_x

        overall_percent = (weighted / weight_sum * 100.0) if weight_sum else 0.0
        eta = None
        rate = active_speed_sum
        if rate <= 0 and self._completed_speeds:
            avg = sum(self._completed_speeds) / len(self._completed_speeds)
            rate = avg * self._settings.concurrency
        if rate > 0 and remaining_media_s > 0:
            eta = remaining_media_s / rate

        return {
            "running": self._running,
            "concurrency": self._settings.concurrency,
            "embed_subtitles": self._settings.embed_subtitles,
            "counts": counts,
            "total": total,
            "done": done,
            "active": sum(1 for j in self._jobs.values() if j.state in ACTIVE_STATES),
            "overall_percent": round(overall_percent, 1),
            "overall_eta_s": eta,
        }

    # ------------------------------------------------------------- shutdown

    def shutdown(self, wait_s: float = 4.0):
        with self._cond:
            if self._shutdown:
                return
            self._shutdown = True
            self._running = False
            self._cond.notify_all()
        self.cancel_all()
        self._probe_pool.shutdown(wait=False, cancel_futures=True)
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            with self._lock:
                if not self._runners:
                    break
            time.sleep(0.1)
        with self._lock:
            self._update_caffeinate_locked()
            if self._caffeinate is not None:
                try:
                    self._caffeinate.terminate()
                except OSError:
                    pass
                self._caffeinate = None
        log.info("queue manager shut down")
