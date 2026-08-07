"""No state from a previous attempt may leak into the next one.

The UI merges delta payloads, so clearing a field server-side is only half the
job: the payload must carry an explicit null, otherwise a dropped key is
indistinguishable from "unchanged" and the stale value stays on screen. That is
how an error from a failed attempt used to remain visible through a retry.
"""

import pytest

from app.destinations import TempRegistry
from app.ffmpeg_locator import Binaries, Caps
from app.models import JobState, MediaInfo, StreamInfo
from app.queue_manager import QueueManager
from app.runner import RunResult
from app.settings import Settings
from app.validate import ValidationResult

CAPS = Caps(arch="arm64", has_vt_h264=True, has_aac_at=True, has_libx264=True,
            vt_constant_quality=True)


class FakeRunner:
    def __init__(self, argv, duration_s, on_progress, on_exit, stage="converting"):
        self.argv, self.on_exit = argv, on_exit
        self.canceled = False

    def start(self):
        with open(self.argv[-1], "wb") as f:
            f.write(b"data")

    def pause(self):
        return True

    def resume(self):
        return True

    def cancel(self):
        self.canceled = True
        self.exit(255)

    def exit(self, rc=0, tail=""):
        self.on_exit(RunResult(returncode=rc, stderr_tail=tail,
                               was_canceled=self.canceled, wall_time_s=1.0,
                               final_speed_x=2.0))


def fake_probe(path, ffprobe, timeout=15.0):
    return MediaInfo(path=path, size_bytes=1000, container="matroska",
                     duration_s=60.0, max_keyframe_gap_s=None, streams=[
                         StreamInfo(index=0, type="video", codec="hevc",
                                    pix_fmt="yuv420p", width=1920, height=1080,
                                    avg_fps=25.0, profile="Main"),
                         StreamInfo(index=1, type="audio", codec="aac",
                                    profile="LC", channels=2,
                                    channel_layout="stereo"),
                     ])


@pytest.fixture
def env(tmp_path):
    runners = []
    verdict = {"problems": []}

    def factory(**kw):
        r = FakeRunner(**kw)
        runners.append(r)
        return r

    def fake_validate(path, ffprobe, source=None):
        return ValidationResult(problems=list(verdict["problems"]), faststart=True,
                                video_codec="h264", audio_codecs=["AAC-LC"],
                                seekable=True, max_keyframe_gap_s=2.0,
                                duration_s=60.0)

    settings = Settings(path=str(tmp_path / "s.json"))
    settings.set_concurrency(2)
    mgr = QueueManager(
        binaries=Binaries(ffmpeg="/fake/ffmpeg", ffprobe="/fake/ffprobe"),
        caps=CAPS, settings=settings, push_fn=None, runner_factory=factory,
        probe_fn=fake_probe, validate_fn=fake_validate,
        temp_registry=TempRegistry(str(tmp_path / "r.json")),
        start_threads=False,
    )

    def dispatch():
        with mgr._cond:
            mgr._dispatch_locked()

    def add(n=1):
        paths = []
        for i in range(n):
            p = tmp_path / f"clip{i}.mkv"
            p.write_bytes(b"x")
            paths.append(str(p))
        mgr.add_paths(paths)
        deadline = 300
        while deadline and any(j.state in (JobState.QUEUED, JobState.PROBING)
                               for j in mgr._jobs.values()):
            import time
            time.sleep(0.01)
            deadline -= 1
        return paths

    def drain():
        """Merge deltas the way the UI does, returning the client-side view."""
        with mgr._lock:
            payload = mgr._drain_locked()
        return payload

    mgr._test_verdict = verdict
    return mgr, runners, dispatch, add, drain


def merged_view(drain, view=None):
    """Apply one delta to a client-side model, exactly like ui/app.js does."""
    view = view if view is not None else {}
    payload = drain()
    if payload:
        for jid, data in (payload.get("jobs") or {}).items():
            view.setdefault(jid, {}).update(data)
    return view


class TestFailureThenRetry:
    def test_error_is_cleared_from_the_client_view(self, env):
        mgr, runners, dispatch, add, drain = env
        add(1)
        mgr.start_queue()
        dispatch()
        jid = mgr._order[0]
        runners[0].exit(1, tail="something went wrong")

        view = merged_view(drain)
        assert view[jid]["error"]["code"], "the failure must be reported"

        mgr.retry_job(jid)
        view = merged_view(drain, view)
        assert view[jid].get("error") is None, \
            "a retry must clear the previous error in the client's view"
        assert mgr._jobs[jid].error is None

    def test_warnings_do_not_survive(self, env):
        mgr, runners, dispatch, add, drain = env
        add(1)
        mgr.start_queue()
        dispatch()
        jid = mgr._order[0]
        mgr._jobs[jid].warnings.append("stale warning from attempt 1")
        runners[0].exit(1, tail="boom")

        mgr.retry_job(jid)
        view = merged_view(drain)
        assert "stale warning from attempt 1" not in view[jid]["warnings"]
        assert mgr._jobs[jid].warnings == []

    def test_retry_then_success_leaves_no_error(self, env):
        mgr, runners, dispatch, add, drain = env
        add(1)
        mgr.start_queue()
        dispatch()
        jid = mgr._order[0]
        runners[0].exit(1, tail="first failure")
        view = merged_view(drain)
        assert view[jid]["error"] is not None

        mgr.retry_job(jid)
        dispatch()
        runners[1].exit(0)
        view = merged_view(drain, view)

        job = mgr._jobs[jid]
        assert job.state == JobState.DONE
        assert view[jid].get("error") is None, "success must not show the old error"
        assert view[jid]["report"], "the new attempt's report should appear"
        assert job.attempt == 2

    def test_second_failure_replaces_the_first_message(self, env):
        mgr, runners, dispatch, add, drain = env
        add(1)
        mgr.start_queue()
        dispatch()
        jid = mgr._order[0]
        runners[0].exit(1, tail="moov atom not found")
        view = merged_view(drain)
        first = view[jid]["error"]["code"]

        mgr.retry_job(jid)
        dispatch()
        runners[1].exit(1, tail="No space left on device")
        view = merged_view(drain, view)
        second = view[jid]["error"]
        assert second["code"] == "DISK_FULL" != first
        assert "moov" not in second["detail"]

    def test_many_consecutive_failures_never_accumulate(self, env):
        mgr, runners, dispatch, add, drain = env
        add(1)
        mgr.start_queue()
        dispatch()
        jid = mgr._order[0]
        view = {}
        for i in range(4):
            runners[i].exit(1, tail=f"failure number {i}")
            view = merged_view(drain, view)
            assert f"failure number {i}" in view[jid]["error"]["detail"]
            for older in range(i):
                assert f"failure number {older}" not in view[jid]["error"]["detail"]
            mgr.retry_job(jid)
            view = merged_view(drain, view)
            assert view[jid].get("error") is None
            dispatch()
        assert mgr._jobs[jid].attempt == 5


class TestValidationFailureThenRetry:
    def test_rejected_output_then_successful_retry(self, env):
        mgr, runners, dispatch, add, drain = env
        add(1)
        mgr.start_queue()
        dispatch()
        jid = mgr._order[0]
        mgr._test_verdict["problems"] = ["keyframes up to 10.0s apart"]
        runners[0].exit(0)

        view = merged_view(drain)
        assert view[jid]["error"]["code"] == "VALIDATION_FAILED"
        assert mgr._jobs[jid].state == JobState.ERROR

        mgr._test_verdict["problems"] = []
        mgr.retry_job(jid)
        view = merged_view(drain, view)
        assert view[jid].get("error") is None
        dispatch()
        runners[1].exit(0)
        view = merged_view(drain, view)
        assert mgr._jobs[jid].state == JobState.DONE
        assert view[jid].get("error") is None
        assert all(line["ok"] for line in view[jid]["report"])


class TestCancelThenRetry:
    def test_cancelled_job_can_be_retried(self, env):
        mgr, runners, dispatch, add, drain = env
        add(1)
        mgr.start_queue()
        dispatch()
        jid = mgr._order[0]
        mgr.cancel_job(jid)
        assert mgr._jobs[jid].state == JobState.CANCELED

        mgr.retry_job(jid)
        assert mgr._jobs[jid].state == JobState.READY
        dispatch()
        runners[1].exit(0)
        assert mgr._jobs[jid].state == JobState.DONE

    def test_cancel_after_failure_then_retry_clears_everything(self, env):
        mgr, runners, dispatch, add, drain = env
        add(1)
        mgr.start_queue()
        dispatch()
        jid = mgr._order[0]
        runners[0].exit(1, tail="first problem")
        view = merged_view(drain)
        assert view[jid]["error"]

        mgr.cancel_job(jid)          # user cancels the errored job
        mgr.retry_job(jid)
        view = merged_view(drain, view)
        assert view[jid].get("error") is None
        assert mgr._jobs[jid].warnings == []


class TestResidualState:
    def test_progress_speed_and_eta_reset(self, env):
        mgr, runners, dispatch, add, drain = env
        add(1)
        mgr.start_queue()
        dispatch()
        jid = mgr._order[0]
        job = mgr._jobs[jid]
        job.progress.percent = 87.5
        job.progress.speed_x = 4.2
        job.progress.eta_s = 300.0
        runners[0].exit(1, tail="died late")

        mgr.retry_job(jid)
        view = merged_view(drain)
        assert view[jid]["percent"] is None
        assert view[jid]["speed_x"] == 0
        assert view[jid]["eta_s"] is None
        assert job.progress.elapsed_s == 0

    def test_previous_output_details_are_cleared(self, env):
        mgr, runners, dispatch, add, drain = env
        add(1)
        mgr.start_queue()
        dispatch()
        jid = mgr._order[0]
        runners[0].exit(0)
        view = merged_view(drain)
        assert view[jid]["size_out"] > 0
        assert view[jid]["report"]

        # a finished job that is started over must drop its old results
        mgr._jobs[jid].state = JobState.ERROR
        mgr.retry_job(jid)
        view = merged_view(drain, view)
        assert view[jid]["size_out"] == 0
        assert view[jid]["vtt_files"] == []
        assert view[jid].get("report") is None

    def test_attempt_counter_advances(self, env):
        mgr, runners, dispatch, add, drain = env
        add(1)
        mgr.start_queue()
        dispatch()
        jid = mgr._order[0]
        assert mgr._jobs[jid].attempt == 1
        runners[0].exit(1, tail="x")
        mgr.retry_job(jid)
        assert mgr._jobs[jid].attempt == 2

    def test_starting_a_job_resets_leftovers_even_without_retry(self, env):
        """The auto software-retry path goes through _start_job_locked, not
        retry_job, and must clear just as thoroughly."""
        mgr, runners, dispatch, add, drain = env
        add(1)
        mgr.start_queue()
        dispatch()
        jid = mgr._order[0]
        runners[0].exit(1, tail="Error encoding frame: -17691")   # -> auto retry
        job = mgr._jobs[jid]
        assert job.state == JobState.READY and job.force_sw
        dispatch()
        assert job.error is None
        assert not any("17691" in w for w in job.warnings)
