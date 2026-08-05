"""Persisted user settings in ~/Library/Application Support/AnyVideoToMp4Converter/."""
from __future__ import annotations

import json
import logging
import os
import threading

from . import APP_NAME

log = logging.getLogger("avc")

SUPPORT_DIR = os.path.expanduser(f"~/Library/Application Support/{APP_NAME}")
SETTINGS_PATH = os.path.join(SUPPORT_DIR, "settings.json")

DEFAULTS = {
    "concurrency": 2,
    # Off by default: an MP4 chapter track makes QuickTime/VLC skip buttons jump
    # between chapters instead of seeking. See command_builder docstring.
    "keep_chapters": False,
}
ALLOWED_CONCURRENCY = (1, 2, 4)


class Settings:
    def __init__(self, path: str = SETTINGS_PATH):
        self._path = path
        self._lock = threading.Lock()
        self._data = dict(DEFAULTS)
        self._load()

    def _load(self):
        try:
            with open(self._path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                self._data.update({k: data[k] for k in DEFAULTS if k in data})
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            log.warning("settings load failed: %s", e)
        if self._data.get("concurrency") not in ALLOWED_CONCURRENCY:
            self._data["concurrency"] = DEFAULTS["concurrency"]

    def _save(self):
        try:
            os.makedirs(os.path.dirname(self._path), exist_ok=True)
            with open(self._path, "w", encoding="utf-8") as f:
                json.dump(self._data, f, indent=2)
        except OSError as e:
            log.warning("settings save failed: %s", e)

    @property
    def concurrency(self) -> int:
        with self._lock:
            return int(self._data["concurrency"])

    @property
    def keep_chapters(self) -> bool:
        with self._lock:
            return bool(self._data.get("keep_chapters", False))

    def set_concurrency(self, n: int) -> int:
        n = int(n)
        if n not in ALLOWED_CONCURRENCY:
            n = DEFAULTS["concurrency"]
        with self._lock:
            self._data["concurrency"] = n
            self._save()
        return n

    def as_dict(self) -> dict:
        with self._lock:
            return dict(self._data)
