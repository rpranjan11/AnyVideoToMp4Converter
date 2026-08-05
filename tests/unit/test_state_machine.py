"""Queue state machine tests against a FakeRunner (no ffmpeg involved)."""
import os
import time

import pytest

from app.probe import ProbeError

from app.destinations import TempRegistry
from app.ffmpeg_locator import Binaries, Caps
from app.models import JobState, MediaInfo, StreamInfo
from app.queue_manager import QueueManager
from app.runner import RunResult
from app.settings import Settings
from app.validate import ValidationResult

CAPS = Caps(arch="arm64", has_vt_h264=True, has_aac_at=True,
            has_libx264=True, vt_constant_quality=True)


class FakeRunner:
    def __init__(self, argv, duration_s, on_progress, on_exit, stage="converting"):
        self.argv = argv
        self.on_progress = on_progress
        self.on_exit = on_exit
        self.paused = False
        self.canceled = False
        self.started = False

    def start(self):
        self.started = True
        # ffmpeg would create the temp file; emulate that
        with open(self.argv[-1], "wb") as f:
            f.write(b"fake mp4")

    def pause(self):
        self.paused = True
        return True

    def resume(self):
        self.paused = False
        return True

    def cancel(self):
        self.canceled = True
        self.exit(255)

    def exit(self, rc=0, tail=""):
        self.on_exit(RunResult(
            returncode=rc, stderr_tail=tail, was_canceled=self.canceled,
            wall_time_s=1.0, final_speed_x=2.0,
        ))


def fake_probe_ok(path, ffprobe, timeout=15.0):
    return MediaInfo(
        path=path, size_bytes=1000, container="matroska", duration_s=60.0,
        streams=[
            StreamInfo(index=0, type="video", codec="hevc", pix_fmt="yuv420p",
                       width=1920, height=1080, avg_fps=30.0),
            StreamInfo(index=1, type="audio", codec="aac", channels=2),
        ],
    )


@pytest.fixture
def env(tmp_path):
    """Manager wired with fakes; dispatcher/pusher run manually for determinism."""
    runners = []
    validation = {"problems": []}

    def factory(**kwargs):
        r = FakeRunner(**kwargs)
        runners.append(r)
        return r

    def fake_validate(path, ffprobe, source=None):
        return ValidationResult(problems=list(validation["problems"]), faststart=True)

    settings = Settings(path=str(tmp_path / "settings.json"))
    settings.set_concurrency(2)
    mgr = QueueManager(
        binaries=Binaries(ffmpeg="/fake/ffmpeg", ffprobe="/fake/ffprobe"),
        caps=CAPS,
        settings=settings,
        push_fn=None,
        runner_factory=factory,
        probe_fn=fake_probe_ok,
        validate_fn=fake_validate,
        temp_registry=TempRegistry(str(tmp_path / "registry.json")),
        start_threads=False,  # we call dispatch() ourselves
    )
    mgr._test_validation = validation

    def dispatch():
        with mgr._cond:
            mgr._dispatch_locked()

    def add_files(n, prefix="clip"):
        paths = []
        for i in range(n):
            p = tmp_path / f"{prefix}{i}.mkv"
            p.write_bytes(b"x")
            paths.append(str(p))
        mgr.add_paths(paths)
        wait_until(lambda: all(
            j.state != JobState.QUEUED and j.state != JobState.PROBING
            for j in mgr._jobs.values()
        ))
        return paths

    return mgr, runners, dispatch, add_files, tmp_path


def wait_until(cond, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError("condition not met in time")


def states(mgr):
    return [mgr._jobs[j].state for j in mgr._order]


class TestProbeFailures:
    """A file that cannot be analysed must reach ERROR *with a message*. A blank
    error badge (or a job stuck on 'Analyzing…') is a bug, not a failure mode."""

    @pytest.mark.parametrize("kind,expected", [
        ("corrupt", "CORRUPT_INPUT"), ("missing", "MISSING_INPUT"),
        ("timeout", "PROBE_FAILED"), ("no_ffprobe", "PROBE_FAILED"),
    ])
    def test_probe_error_kinds_are_reported(self, env, kind, expected):
        mgr, _, _, _, tmp_path = env

        def failing_probe(path, ffprobe, timeout=15.0):
            raise ProbeError(kind, "detail here")

        mgr._probe_fn = failing_probe
        p = tmp_path / f"{kind}.mkv"
        p.write_bytes(b"x")
        mgr.add_paths([str(p)])
        wait_until(lambda: all(j.state == JobState.ERROR for j in mgr._jobs.values()))

        job = next(iter(mgr._jobs.values()))
        assert job.error is not None, "error badge with no ErrorInfo"
        assert job.error.code == expected
        assert job.error.message.strip(), "error message must not be blank"
        assert job.error.detail_tail == "detail here"

    def test_unexpected_probe_crash_still_reports(self, env):
        """Any exception at all must not leave the job stuck in PROBING."""
        mgr, _, _, _, tmp_path = env

        def exploding_probe(path, ffprobe, timeout=15.0):
            raise RuntimeError("something nobody predicted")

        mgr._probe_fn = exploding_probe
        p = tmp_path / "boom.mkv"
        p.write_bytes(b"x")
        mgr.add_paths([str(p)])
        wait_until(lambda: all(j.state == JobState.ERROR for j in mgr._jobs.values()))
        job = next(iter(mgr._jobs.values()))
        assert job.state == JobState.ERROR
        assert job.error is not None and job.error.message.strip()

    def test_no_video_track_is_reported(self, env):
        mgr, _, _, _, tmp_path = env

        def audio_only(path, ffprobe, timeout=15.0):
            return MediaInfo(path=path, duration_s=10.0, streams=[
                StreamInfo(index=0, type="audio", codec="aac", channels=2)])

        mgr._probe_fn = audio_only
        p = tmp_path / "audio.m4a"
        p.write_bytes(b"x")
        mgr.add_paths([str(p)])
        wait_until(lambda: all(j.state == JobState.ERROR for j in mgr._jobs.values()))
        job = next(iter(mgr._jobs.values()))
        assert job.error.code == "NO_VIDEO"
        assert job.error.message.strip()


def test_add_and_probe(env):
    mgr, runners, dispatch, add_files, _ = env
    add_files(2)
    assert states(mgr) == [JobState.READY, JobState.READY]
    for j in mgr._jobs.values():
        assert j.media is not None
        assert j.dest.endswith(".mp4")


def test_dedupe_on_add(env):
    mgr, _, _, add_files, tmp_path = env
    paths = add_files(1)
    assert mgr.add_paths(paths) == 0
    assert len(mgr._jobs) == 1


def test_concurrency_respected_and_auto_advance(env):
    mgr, runners, dispatch, add_files, _ = env
    add_files(3)
    mgr.start_queue()
    dispatch()
    assert states(mgr).count(JobState.CONVERTING) == 2
    assert states(mgr).count(JobState.READY) == 1

    runners[0].exit(0)  # slot freed; on_exit auto-dispatches via notify, but we
    dispatch()          # drive it manually in tests
    assert states(mgr).count(JobState.CONVERTING) == 2
    assert states(mgr).count(JobState.DONE) == 1


def test_done_finalizes_temp_to_dest(env):
    mgr, runners, dispatch, add_files, tmp_path = env
    add_files(1)
    mgr.start_queue()
    dispatch()
    job = next(iter(mgr._jobs.values()))
    assert os.path.exists(job.temp)
    runners[0].exit(0)
    assert job.state == JobState.DONE
    assert os.path.exists(job.dest)
    assert job.dest == str(tmp_path / "clip0.mp4")
    assert not os.path.exists(job.temp)
    assert job.progress.percent == 100.0


def test_pause_frees_slot_for_next_job(env):
    mgr, runners, dispatch, add_files, _ = env
    add_files(3)
    mgr.start_queue()
    dispatch()
    first_id = mgr._order[0]
    mgr.pause_job(first_id)
    assert mgr._jobs[first_id].state == JobState.PAUSED
    assert runners[0].paused
    dispatch()  # freed slot -> third job starts
    assert states(mgr).count(JobState.CONVERTING) == 2
    assert states(mgr).count(JobState.PAUSED) == 1


def test_resume_waits_for_slot_then_gets_priority(env):
    mgr, runners, dispatch, add_files, _ = env
    add_files(4)
    mgr.start_queue()
    dispatch()
    first_id = mgr._order[0]
    mgr.pause_job(first_id)
    dispatch()  # job 3 takes the freed slot
    mgr.resume_job(first_id)
    dispatch()  # both slots busy -> stays RESUMING
    assert mgr._jobs[first_id].state == JobState.RESUMING

    runners[1].exit(0)  # a slot frees
    dispatch()
    assert mgr._jobs[first_id].state == JobState.CONVERTING
    assert not runners[0].paused  # resumed before the queued 4th file
    fourth = mgr._jobs[mgr._order[3]]
    assert fourth.state == JobState.READY


def test_resume_works_even_when_queue_stopped(env):
    mgr, runners, dispatch, add_files, _ = env
    add_files(1)
    mgr.start_queue()
    dispatch()
    jid = mgr._order[0]
    mgr.pause_job(jid)
    mgr.stop_queue()
    mgr.resume_job(jid)
    dispatch()
    assert mgr._jobs[jid].state == JobState.CONVERTING


def test_cancel_paused_job_cleans_up(env):
    mgr, runners, dispatch, add_files, _ = env
    add_files(1)
    mgr.start_queue()
    dispatch()
    jid = mgr._order[0]
    temp = mgr._jobs[jid].temp
    mgr.pause_job(jid)
    mgr.cancel_job(jid)
    assert mgr._jobs[jid].state == JobState.CANCELED
    assert runners[0].canceled
    assert not os.path.exists(temp)


def test_cancel_queued_job_without_runner(env):
    mgr, runners, dispatch, add_files, _ = env
    add_files(2)
    mgr.cancel_job(mgr._order[1])
    assert mgr._jobs[mgr._order[1]].state == JobState.CANCELED
    mgr.start_queue()
    dispatch()
    assert mgr._jobs[mgr._order[0]].state == JobState.CONVERTING
    assert len(runners) == 1


def test_vt_failure_auto_retries_with_software(env):
    mgr, runners, dispatch, add_files, _ = env
    add_files(1)
    mgr.start_queue()
    dispatch()
    jid = mgr._order[0]
    assert "-c:v" in runners[0].argv and "h264_videotoolbox" in runners[0].argv

    runners[0].exit(1, tail="Error: cannot create compression session")
    job = mgr._jobs[jid]
    assert job.state == JobState.READY
    assert job.force_sw
    assert job.attempt == 2

    dispatch()
    assert job.state == JobState.CONVERTING
    assert "libx264" in runners[1].argv
    runners[1].exit(0)
    assert job.state == JobState.DONE
    assert any("software encoder" in w for w in job.warnings)


def test_error_then_manual_retry(env):
    mgr, runners, dispatch, add_files, _ = env
    add_files(1)
    mgr.start_queue()
    dispatch()
    jid = mgr._order[0]
    runners[0].exit(1, tail="something exotic")
    assert mgr._jobs[jid].state == JobState.ERROR
    assert mgr._jobs[jid].error is not None

    mgr.retry_job(jid)
    assert mgr._jobs[jid].state == JobState.READY
    assert mgr._jobs[jid].error is None
    dispatch()
    assert mgr._jobs[jid].state == JobState.CONVERTING


def test_destination_collision_between_queued_jobs(env):
    mgr, runners, dispatch, add_files, tmp_path = env
    (tmp_path / "same.mkv").write_bytes(b"x")
    (tmp_path / "same.webm").write_bytes(b"x")
    mgr.add_paths([str(tmp_path / "same.mkv"), str(tmp_path / "same.webm")])
    wait_until(lambda: all(j.state == JobState.READY for j in mgr._jobs.values()))
    mgr.start_queue()
    dispatch()
    dests = sorted(j.dest for j in mgr._jobs.values())
    assert dests == [str(tmp_path / "same (1).mp4"), str(tmp_path / "same.mp4")]


def test_remove_and_clear_finished(env):
    mgr, runners, dispatch, add_files, _ = env
    add_files(2)
    mgr.start_queue()
    dispatch()
    runners[0].exit(0)
    runners[1].exit(0)
    done_ids = list(mgr._order)
    mgr.remove_job(done_ids[0])
    assert done_ids[0] not in mgr._jobs
    mgr.clear_finished()
    assert not mgr._jobs


def test_remove_refused_for_active_job(env):
    mgr, runners, dispatch, add_files, _ = env
    add_files(1)
    mgr.start_queue()
    dispatch()
    jid = mgr._order[0]
    mgr.remove_job(jid)
    assert jid in mgr._jobs


def test_slot_is_released_before_validation_runs(env):
    """Validation ffprobes a multi-GB file; it must not hold the queue lock or the
    slot, or the whole queue (and the UI) stalls for seconds per file."""
    mgr, runners, dispatch, add_files, _ = env
    add_files(3)
    mgr.start_queue()
    dispatch()

    seen = {}

    def slow_validate(path, ffprobe, source=None):
        # while validating, the finished job must already have given up its slot
        with mgr._lock:
            seen["active_slots"] = mgr._active_slots
            seen["validating"] = mgr._jobs[mgr._order[0]].validating
        return ValidationResult(problems=[], faststart=True)

    mgr._validate_fn = slow_validate
    runners[0].exit(0)

    assert seen["validating"] is True
    assert seen["active_slots"] == 1, "slot must be freed before the check runs"
    dispatch()
    assert states(mgr).count(JobState.CONVERTING) == 2
    assert mgr._jobs[mgr._order[0]].state == JobState.DONE
    assert mgr._jobs[mgr._order[0]].validating is False


def test_cancel_during_validation_discards_output(env):
    mgr, runners, dispatch, add_files, _ = env
    add_files(1)
    mgr.start_queue()
    dispatch()
    jid = mgr._order[0]
    temp = mgr._jobs[jid].temp

    def cancel_midway(path, ffprobe, source=None):
        mgr.cancel_job(jid)
        return ValidationResult(problems=[], faststart=True)

    mgr._validate_fn = cancel_midway
    runners[0].exit(0)

    job = mgr._jobs[jid]
    assert job.state == JobState.CANCELED
    assert not os.path.exists(temp)
    assert not os.path.exists(job.dest)


def test_invalid_output_is_rejected_and_discarded(env):
    """A file that fails the web-compatibility gate must never be published."""
    mgr, runners, dispatch, add_files, _ = env
    add_files(1)
    mgr._test_validation["problems"] = ["audio track 1 is ac3, browsers need AAC"]
    mgr.start_queue()
    dispatch()
    jid = mgr._order[0]
    temp = mgr._jobs[jid].temp
    runners[0].exit(0)

    job = mgr._jobs[jid]
    assert job.state == JobState.ERROR
    assert job.error.code == "VALIDATION_FAILED"
    assert "ac3" in job.error.detail_tail
    assert not os.path.exists(temp)
    assert not os.path.exists(job.dest)


def test_warnings_reset_between_attempts(env):
    """Stale messages must not survive a retry (or a pause/resume cycle)."""
    mgr, runners, dispatch, add_files, _ = env
    add_files(1)
    mgr.start_queue()
    dispatch()
    jid = mgr._order[0]
    mgr._jobs[jid].warnings.append("stale message from a previous run")

    runners[0].exit(1, tail="Error encoding frame: -17691")   # -> auto software retry
    dispatch()
    job = mgr._jobs[jid]
    assert job.state == JobState.CONVERTING
    assert "stale message from a previous run" not in job.warnings
    assert any("software encoder" in w for w in job.warnings)
    assert job.error is None


def test_reorder_applies_to_pending_jobs(env):
    mgr, _, dispatch, add_files, _ = env
    add_files(3)
    new_order = [mgr._order[2], mgr._order[0], mgr._order[1]]
    mgr.reorder(new_order)
    assert mgr._order == new_order
    mgr.reorder(["bogus"])  # invalid set ignored
    assert mgr._order == new_order


def test_delta_payload_shape(env):
    mgr, runners, dispatch, add_files, _ = env
    add_files(1)
    with mgr._lock:
        payload = mgr._drain_locked()
    assert payload["type"] == "delta"
    job = next(iter(payload["jobs"].values()))
    assert job["state"] == "ready"
    assert job["can_cancel"] and not job["can_pause"]
    assert job["resolution"] == "1920×1080"
    assert payload["queue"]["total"] == 1
    with mgr._lock:
        assert mgr._drain_locked() is None  # nothing dirty after drain


class TestPushBudget:
    """evaluate_js is synchronous on the WebKit main thread, so a single push must
    stay small. A 5000-file queue produced 334KB payloads before these limits."""

    def test_delta_is_capped(self, env):
        import app.queue_manager as qm
        mgr, _, _, add_files, _ = env
        add_files(20)
        old = qm.MAX_JOBS_PER_PUSH
        qm.MAX_JOBS_PER_PUSH = 5
        try:
            with mgr._lock:
                first = mgr._drain_locked()
            assert len(first["jobs"]) == 5
            with mgr._lock:
                second = mgr._drain_locked()
            assert len(second["jobs"]) == 5, "leftovers must go out next tick"
        finally:
            qm.MAX_JOBS_PER_PUSH = old

    def test_nothing_is_dropped_across_ticks(self, env):
        import app.queue_manager as qm
        mgr, _, _, add_files, _ = env
        add_files(12)
        old = qm.MAX_JOBS_PER_PUSH
        qm.MAX_JOBS_PER_PUSH = 5
        try:
            seen = set()
            for _ in range(5):
                with mgr._lock:
                    p = mgr._drain_locked()
                if p:
                    seen.update(p["jobs"])
            assert seen == set(mgr._order), "every job must eventually be pushed"
        finally:
            qm.MAX_JOBS_PER_PUSH = old

    def test_active_jobs_are_prioritised(self, env):
        import app.queue_manager as qm
        mgr, runners, dispatch, add_files, _ = env
        add_files(30)
        mgr.start_queue()
        dispatch()
        with mgr._lock:
            active = {j.id for j in mgr._jobs.values() if j.state == JobState.CONVERTING}
            mgr._dirty = set(mgr._order)          # everything wants attention
        old = qm.MAX_JOBS_PER_PUSH
        qm.MAX_JOBS_PER_PUSH = 3
        try:
            with mgr._lock:
                p = mgr._drain_locked()
            assert active <= set(p["jobs"]), "live progress must never be starved"
        finally:
            qm.MAX_JOBS_PER_PUSH = old

    def test_analysis_sent_once_then_omitted(self, env):
        mgr, _, _, add_files, _ = env
        add_files(1)
        with mgr._lock:
            first = mgr._drain_locked()
            jid = next(iter(first["jobs"]))
            assert "analysis" in first["jobs"][jid], "analysis must arrive once"
            mgr._dirty.add(jid)          # a progress tick re-dirties the job
            second = mgr._drain_locked()
        assert "analysis" not in second["jobs"][jid], \
            "unchanged analysis must not be re-sent on every tick"

    def test_analysis_resent_when_encoder_changes(self, env):
        mgr, runners, dispatch, add_files, _ = env
        add_files(1)
        with mgr._lock:
            mgr._drain_locked()
        mgr.start_queue()
        dispatch()
        runners[0].exit(1, tail="Error encoding frame: -17691")   # -> software retry
        dispatch()
        with mgr._lock:
            payload = mgr._drain_locked()
            jid = mgr._order[0]
        assert "analysis" in payload["jobs"][jid]
        assert payload["jobs"][jid]["analysis"]["encoder"] == "software"

    def test_snapshot_always_includes_heavy_blocks(self, env):
        mgr, _, _, add_files, _ = env
        add_files(2)
        with mgr._lock:
            mgr._drain_locked()          # analysis now marked as sent
        payloads = mgr.snapshot_payloads()
        jobs = {}
        for p in payloads:
            jobs.update(p.get("jobs", {}))
        assert all("analysis" in j for j in jobs.values()), \
            "a snapshot rebuilds the UI from scratch and must resend everything"


def test_snapshot_chunking(env):
    mgr, _, _, add_files, tmp_path = env
    for i in range(5):
        (tmp_path / f"c{i}.mkv").write_bytes(b"x")
    mgr.add_paths([str(tmp_path / f"c{i}.mkv") for i in range(5)])
    wait_until(lambda: all(j.state == JobState.READY for j in mgr._jobs.values()))
    import app.queue_manager as qm
    old = qm.SNAPSHOT_CHUNK
    qm.SNAPSHOT_CHUNK = 2
    try:
        payloads = mgr.snapshot_payloads()
    finally:
        qm.SNAPSHOT_CHUNK = old
    assert payloads[0]["type"] == "snapshot"
    assert len(payloads) == 3
    total = sum(len(p["jobs"]) for p in payloads)
    assert total == 5
