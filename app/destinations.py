"""Destination resolution, collision-safe naming, temp files, atomic finalize."""
from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import Iterable, Optional

from . import APP_NAME

log = logging.getLogger("avc")

TEMP_REGISTRY_PATH = os.path.expanduser(
    f"~/Library/Application Support/{APP_NAME}/temp_registry.json"
)
# Pre-rename location (<= 2.0.0). Swept as well, so temp files left behind by a
# crash under the old name are still cleaned up after upgrading.
LEGACY_TEMP_REGISTRY_PATH = os.path.expanduser(
    "~/Library/Application Support/AnyVideoToMp4Converter/temp_registry.json"
)


def resolve_destination(input_path: str, reserved: Optional[Iterable[str]] = None) -> str:
    """Pick the output path: same folder, .mp4 extension, never clobbering anything.

    - input already .mp4  -> '<stem>_converted.mp4'
    - name taken (on disk or reserved by another queued job) -> '<stem> (1).mp4', ...
    """
    src = Path(input_path)
    reserved_set = {os.path.normcase(str(p)) for p in (reserved or ())}

    stem = src.stem
    if src.suffix.lower() == ".mp4":
        stem = f"{src.stem}_converted"

    def taken(p: Path) -> bool:
        return p.exists() or os.path.normcase(str(p)) in reserved_set

    candidate = src.with_name(f"{stem}.mp4")
    n = 1
    while taken(candidate):
        candidate = src.with_name(f"{stem} ({n}).mp4")
        n += 1
    return str(candidate)


def temp_for(dest: str, job_id: str) -> str:
    """Hidden temp file in the destination directory (same volume -> atomic rename)."""
    d = Path(dest)
    return str(d.parent / f".{d.stem}.avc-tmp-{job_id[:8]}.mp4")


def finalize(temp: str, dest: str) -> str:
    """Atomically move temp into place. If dest appeared meanwhile, re-uniquify."""
    final = Path(dest)
    if final.exists():
        stem, n = final.stem, 1
        # strip an existing " (n)" suffix so we don't stack them
        candidate = final
        while candidate.exists():
            candidate = final.with_name(f"{stem} ({n}){final.suffix}")
            n += 1
        final = candidate
    os.rename(temp, final)
    return str(final)


def cleanup_temp(temp: str):
    try:
        if temp and os.path.exists(temp):
            os.remove(temp)
    except OSError as e:
        log.warning("temp cleanup failed for %s: %s", temp, e)


class TempRegistry:
    """Crash-safe list of live temp files; swept on startup."""

    def __init__(self, path: str = TEMP_REGISTRY_PATH):
        self._path = path
        self._lock = threading.Lock()
        self._temps: set[str] = set()

    def _persist(self):
        try:
            os.makedirs(os.path.dirname(self._path), exist_ok=True)
            with open(self._path, "w", encoding="utf-8") as f:
                json.dump(sorted(self._temps), f)
        except OSError as e:
            log.warning("temp registry save failed: %s", e)

    def add(self, temp: str):
        with self._lock:
            self._temps.add(temp)
            self._persist()

    def remove(self, temp: str):
        with self._lock:
            self._temps.discard(temp)
            self._persist()

    def sweep_orphans(self):
        """Delete temp files left behind by a crash/force-quit. Call once at startup.

        Also sweeps the pre-rename registry, so files orphaned by a crash under
        the old application name are still cleaned up after upgrading.
        """
        stale = []
        sources = [self._path]
        if self._path == TEMP_REGISTRY_PATH:
            sources.append(LEGACY_TEMP_REGISTRY_PATH)
        for src in sources:
            try:
                with open(src, "r", encoding="utf-8") as f:
                    entries = json.load(f)
                if isinstance(entries, list):
                    stale.extend(entries)
            except (OSError, ValueError):
                continue
        removed = 0
        for t in stale:
            try:
                if os.path.exists(t):
                    os.remove(t)
                    removed += 1
            except OSError:
                pass
        with self._lock:
            self._temps.clear()
            self._persist()
        if removed:
            log.info("swept %d orphaned temp file(s)", removed)
