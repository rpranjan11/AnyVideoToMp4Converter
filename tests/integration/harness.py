import json
import subprocess
import threading

from tests.fixtures.generate_fixtures import FFPROBE


def ffprobe_json(path: str) -> dict:
    r = subprocess.run(
        [FFPROBE, "-v", "error", "-print_format", "json",
         "-show_format", "-show_streams", "-show_chapters", path],
        capture_output=True, text=True, timeout=30,
    )
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


class RunHarness:
    """Drives one FfmpegRunner to completion, collecting progress + result."""

    def __init__(self):
        self.progress = []
        self.result = None
        self.done = threading.Event()

    def on_progress(self, p):
        self.progress.append(p)

    def on_exit(self, r):
        self.result = r
        self.done.set()

    def wait(self, timeout=180):
        assert self.done.wait(timeout), "conversion did not finish in time"
        return self.result
