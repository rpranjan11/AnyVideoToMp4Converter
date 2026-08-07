"""Renaming the app must not silently reset a user's settings.

The app was AnyVideoToMp4Converter up to 2.0.0, so its support directory moved.
Settings are read from the old location once and adopted at the new one.
"""
import json
import os

from app.settings import Settings


def test_settings_are_carried_over_from_the_old_location(tmp_path):
    legacy = tmp_path / "old" / "settings.json"
    legacy.parent.mkdir()
    legacy.write_text(json.dumps({"concurrency": 4, "keep_chapters": True}))
    new = tmp_path / "new" / "settings.json"

    s = Settings(path=str(new), legacy_path=str(legacy))
    assert s.concurrency == 4
    assert s.keep_chapters is True


def test_current_location_wins_over_the_old_one(tmp_path):
    legacy = tmp_path / "old" / "settings.json"
    legacy.parent.mkdir()
    legacy.write_text(json.dumps({"concurrency": 1}))
    new = tmp_path / "new" / "settings.json"
    new.parent.mkdir()
    new.write_text(json.dumps({"concurrency": 4}))

    assert Settings(path=str(new), legacy_path=str(legacy)).concurrency == 4


def test_defaults_when_neither_exists(tmp_path):
    s = Settings(path=str(tmp_path / "a" / "settings.json"),
                 legacy_path=str(tmp_path / "b" / "settings.json"))
    assert s.concurrency == 2
    assert s.keep_chapters is False


def test_carried_settings_are_written_to_the_new_location(tmp_path):
    legacy = tmp_path / "old" / "settings.json"
    legacy.parent.mkdir()
    legacy.write_text(json.dumps({"concurrency": 4}))
    new = tmp_path / "new" / "settings.json"

    Settings(path=str(new), legacy_path=str(legacy))
    assert os.path.exists(new), "the old settings should be adopted, not re-read forever"
    assert json.loads(new.read_text())["concurrency"] == 4


def test_corrupt_legacy_file_falls_back_to_defaults(tmp_path):
    legacy = tmp_path / "old" / "settings.json"
    legacy.parent.mkdir()
    legacy.write_text("{ not json")
    s = Settings(path=str(tmp_path / "new" / "settings.json"), legacy_path=str(legacy))
    assert s.concurrency == 2
