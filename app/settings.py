"""Persisted user settings in ~/Library/Application Support/AnyVideoToWebMp4Converter/."""
from __future__ import annotations

import json
import logging
import os
import threading

from . import APP_NAME

log = logging.getLogger("avc")

SUPPORT_DIR = os.path.expanduser(f"~/Library/Application Support/{APP_NAME}")
SETTINGS_PATH = os.path.join(SUPPORT_DIR, "settings.json")

# The app was called AnyVideoToMp4Converter up to and including 2.0.0. Read the
# old location once so an upgrade does not silently reset the user's choices.
LEGACY_SUPPORT_DIR = os.path.expanduser(
    "~/Library/Application Support/AnyVideoToMp4Converter")
LEGACY_SETTINGS_PATH = os.path.join(LEGACY_SUPPORT_DIR, "settings.json")

_UNSET = object()   # distinguishes "no legacy path given" from "explicitly none"

DEFAULTS = {
    "concurrency": 2,
    # Off by default: an MP4 chapter track makes QuickTime/VLC skip buttons jump
    # between chapters instead of seeking. See command_builder docstring.
    "keep_chapters": False,
    # Off by default. An embedded mov_text track is invisible to browsers
    # (measured: 0 textTracks in Chromium, 0 cues in Safari), so it can never
    # replace the WebVTT sidecars — it only adds native-player support in
    # QuickTime/iOS/Apple TV. Leaving it off keeps the default output identical.
    "embed_subtitles": False,
}
ALLOWED_CONCURRENCY = (1, 2, 4)


class Settings:
    def __init__(self, path: str = SETTINGS_PATH, legacy_path: str = _UNSET):
        self._path = path
        if legacy_path is _UNSET:
            # Consult the pre-rename location only for the real settings file, so
            # a throwaway Settings() in a test or tool never reads the user's.
            self._legacy_path = (LEGACY_SETTINGS_PATH if path == SETTINGS_PATH
                                 else None)
        else:
            self._legacy_path = legacy_path
        self._lock = threading.Lock()
        self._data = dict(DEFAULTS)
        self._load()

    def _load(self):
        for path in (self._path, self._legacy_path):
            if not path:
                continue
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except FileNotFoundError:
                continue                 # try the pre-rename location next
            except (OSError, ValueError) as e:
                log.warning("settings load failed (%s): %s", path, e)
                continue
            if isinstance(data, dict):
                self._data.update({k: data[k] for k in DEFAULTS if k in data})
            if path is not self._path:
                log.info("carried settings over from %s", path)
                self._save()             # adopt them at the current location
            break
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

    @property
    def embed_subtitles(self) -> bool:
        with self._lock:
            return bool(self._data.get("embed_subtitles", False))

    def set_concurrency(self, n: int) -> int:
        n = int(n)
        if n not in ALLOWED_CONCURRENCY:
            n = DEFAULTS["concurrency"]
        with self._lock:
            self._data["concurrency"] = n
            self._save()
        return n

    def set_embed_subtitles(self, on: bool) -> bool:
        on = bool(on)
        with self._lock:
            self._data["embed_subtitles"] = on
            self._save()
        return on

    def as_dict(self) -> dict:
        with self._lock:
            return dict(self._data)
