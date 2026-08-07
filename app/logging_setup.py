"""Rotating file log in ~/Library/Logs/AnyVideoToWebMp4Converter/app.log."""
from __future__ import annotations

import logging
import logging.handlers
import os
import sys

from . import APP_NAME

LOG_DIR = os.path.expanduser(f"~/Library/Logs/{APP_NAME}")
LOG_PATH = os.path.join(LOG_DIR, "app.log")

_initialized = False


def verbose_enabled() -> bool:
    """AVC_DEBUG=1 turns on per-job DEBUG detail (full ffmpeg command lines)."""
    return bool(os.environ.get("AVC_DEBUG"))


def init_logging() -> logging.Logger:
    """Production logging is INFO: one line per lifecycle event, ~144 bytes each.

    The full ffmpeg command line is ~765 bytes and, at DEBUG for every job, made up
    55% of log bytes — on a few-thousand-file batch that rotates the useful history
    out of a 2MB file. Commands are therefore logged at DEBUG (opt-in via
    AVC_DEBUG=1) *and* unconditionally at ERROR when a job actually fails, so a
    failure report always carries the command that produced it.
    """
    global _initialized
    log = logging.getLogger("avc")
    if _initialized:
        return log
    _initialized = True

    log.setLevel(logging.DEBUG)
    fmt = logging.Formatter(
        "%(asctime)s %(levelname)-7s [%(threadName)s] %(message)s", "%Y-%m-%d %H:%M:%S"
    )
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(
            LOG_PATH, maxBytes=2 * 1024 * 1024, backupCount=5, encoding="utf-8"
        )
        fh.setFormatter(fmt)
        fh.setLevel(logging.DEBUG if verbose_enabled() else logging.INFO)
        log.addHandler(fh)
    except OSError:
        pass  # never let logging break the app

    if not getattr(sys, "frozen", False):
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        sh.setLevel(logging.INFO)
        log.addHandler(sh)
    return log
