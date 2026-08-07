"""pywebview JS bridge. Every method delegates and returns fast — pywebview runs
each call on its own thread, and slow bridge calls would serialize the UI."""
from __future__ import annotations

import logging
import os
import subprocess

from .logging_setup import LOG_PATH
from .queue_manager import QueueManager

log = logging.getLogger("avc")

VIDEO_FILTER = (
    "Video files (*.mp4;*.m4v;*.mov;*.mkv;*.webm;*.avi;*.wmv;*.flv;*.ts;*.m2ts;"
    "*.mts;*.3gp;*.mpg;*.mpeg;*.vob;*.ogv;*.divx;*.f4v)",
    "All files (*.*)",
)


class Api:
    def __init__(self, manager: QueueManager):
        self._manager = manager
        self._window = None

    def set_window(self, window):
        self._window = window

    # ---- file intake ----
    def select_files(self):
        if self._window is None:
            return 0
        import webview
        try:
            paths = self._window.create_file_dialog(
                webview.OPEN_DIALOG, allow_multiple=True, file_types=VIDEO_FILTER
            )
        except Exception:
            log.exception("file dialog failed")
            return 0
        return self._manager.add_paths(list(paths or []))

    # ---- queue ----
    def start_queue(self):
        self._manager.start_queue()

    def stop_queue(self):
        self._manager.stop_queue()

    def set_concurrency(self, n):
        return self._manager.set_concurrency(int(n))

    def set_embed_subtitles(self, on):
        """Also write a mov_text track into the MP4 for native players. Browser
        playback is unaffected — it always uses the generated WebVTT files."""
        return self._manager.set_embed_subtitles(bool(on))

    def reorder(self, ids):
        if isinstance(ids, list):
            self._manager.reorder([str(i) for i in ids])

    def clear_finished(self):
        self._manager.clear_finished()

    # ---- per-job ----
    def pause_job(self, job_id):
        self._manager.pause_job(str(job_id))

    def resume_job(self, job_id):
        self._manager.resume_job(str(job_id))

    def cancel_job(self, job_id):
        self._manager.cancel_job(str(job_id))

    def retry_job(self, job_id):
        self._manager.retry_job(str(job_id))

    def remove_job(self, job_id):
        self._manager.remove_job(str(job_id))

    # ---- filesystem actions ----
    def open_output(self, job_id):
        self._file_action(str(job_id), reveal=False)

    def reveal(self, job_id):
        self._file_action(str(job_id), reveal=True)

    def _file_action(self, job_id: str, reveal: bool):
        with self._manager._lock:
            job = self._manager._jobs.get(job_id)
            target = job.dest if job and job.dest and os.path.exists(job.dest) else (
                job.path if job else None
            )
        if target and os.path.exists(target):
            cmd = ["open", "-R", target] if reveal else ["open", target]
            try:
                subprocess.run(cmd, timeout=10)
            except (OSError, subprocess.SubprocessError):
                log.exception("open failed for %s", target)

    def open_log(self):
        if os.path.exists(LOG_PATH):
            try:
                subprocess.run(["open", LOG_PATH], timeout=10)
            except (OSError, subprocess.SubprocessError):
                pass

    # ---- boot ----
    def get_snapshot(self):
        return self._manager.get_snapshot()
