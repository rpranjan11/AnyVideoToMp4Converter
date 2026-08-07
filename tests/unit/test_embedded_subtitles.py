"""Optional embedded subtitles (mov_text/tx3g) for native players.

The whole feature rests on one measured fact: browsers do not render subtitles
embedded in a progressive MP4. Chromium exposes zero textTracks for a tx3g track
and zero for TTML/stpp; Safari lists a tx3g track but hands JavaScript zero cues.
A file carrying both an embedded track and a WebVTT sidecar renders exactly one
subtitle line in both engines — the sidecar's.

So the embedded track is native-player support only (AVFoundation does expose it
as a real, playable legible option), and every test here defends the same
invariant: turning the setting on must not change one byte of what the browser
path produces.
"""
import struct

import pytest

from app.analysis import EMBEDDABLE_SUB_CODECS, EMBED_SUB_CODEC, analyze
from app.command_builder import build_command
from app.ffmpeg_locator import Caps
from app.models import MediaInfo, StreamInfo
from app.settings import DEFAULTS, Settings
from app.validate import validate_output

FF = "/fake/ffmpeg"
FFPROBE = "/fake/ffprobe"
TMP = "/out/.video.avc-tmp-12345678.mp4"

CAPS = Caps(arch="arm64", has_vt_h264=True, has_aac_at=True,
            has_libx264=True, vt_constant_quality=True)


def vid(index=0, codec="h264", pix="yuv420p", profile="High"):
    return StreamInfo(index=index, type="video", codec=codec, pix_fmt=pix,
                      color_trc="bt709", color_primaries="bt709",
                      color_space="bt709", width=1920, height=1080,
                      avg_fps=25.0, profile=profile)


def aud(index, codec="aac", channels=2, layout="stereo", profile="LC"):
    return StreamInfo(index=index, type="audio", codec=codec, channels=channels,
                      channel_layout=layout, profile=profile)


def sub(index, codec="subrip", language="eng"):
    return StreamInfo(index=index, type="subtitle", codec=codec, language=language)


def media(*streams, path="/in/video.mkv", duration=120.0):
    return MediaInfo(path=path, duration_s=duration, streams=list(streams))


def pairs(argv):
    return list(zip(argv, argv[1:]))


def plan_for(*streams, embed=False):
    return build_command(media(*streams), CAPS, FF, TMP, embed_subtitles=embed)


def sidecar_argv(argv):
    """Everything from the main output filename onwards — the WebVTT outputs."""
    return argv[argv.index(TMP):]


# --------------------------------------------------------------- 1. default off

class TestDefaultOff:
    def test_setting_defaults_to_off(self, tmp_path):
        assert DEFAULTS["embed_subtitles"] is False
        s = Settings(path=str(tmp_path / "s.json"), legacy_path=None)
        assert s.embed_subtitles is False

    def test_builder_defaults_to_off(self):
        """A caller that never mentions the setting must get today's command."""
        plan = build_command(media(vid(), aud(1), sub(2)), CAPS, FF, TMP)
        assert plan.embedded_subs == []
        assert EMBED_SUB_CODEC not in plan.argv

    def test_off_emits_no_embedded_track(self):
        plan = plan_for(vid(), aud(1), sub(2, language="eng"), embed=False)
        assert plan.embedded_subs == []
        assert EMBED_SUB_CODEC not in plan.argv
        assert not any(a.startswith("-metadata:s:s:") for a in plan.argv)

    def test_off_still_writes_the_sidecar(self):
        plan = plan_for(vid(), aud(1), sub(2), embed=False)
        assert [s.language for s in plan.sidecars] == ["eng"]
        assert plan.subtitle_modes == ["webvtt"]

    def test_off_command_is_unchanged_by_the_feature(self):
        """The default path must be argv-identical to a build that predates the
        setting, i.e. adding the parameter changed nothing when it is False."""
        with_param = build_command(media(vid(), aud(1), sub(2)), CAPS, FF, TMP,
                                   embed_subtitles=False)
        without = build_command(media(vid(), aud(1), sub(2)), CAPS, FF, TMP)
        assert with_param.argv == without.argv
        assert with_param.summary == without.summary


# ------------------------------------------------------------------- 2./4. on

class TestEmbedOn:
    def test_emits_mov_text_per_text_track(self):
        plan = plan_for(vid(), aud(1), sub(2, language="eng"),
                        sub(3, language="spa"), embed=True)
        p = pairs(plan.argv)
        assert ("-c:s:0", EMBED_SUB_CODEC) in p
        assert ("-c:s:1", EMBED_SUB_CODEC) in p
        assert [(e.index, e.source_index, e.language) for e in plan.embedded_subs] == [
            (0, 2, "eng"), (1, 3, "spa")]
        assert all(e.codec == EMBED_SUB_CODEC for e in plan.embedded_subs)

    def test_embedded_streams_are_mapped_into_the_main_output(self):
        """Every embed flag must precede the main output filename. ffmpeg applies
        output options to the next output file listed, so a flag emitted after
        TMP would silently land on a WebVTT sidecar output instead."""
        plan = plan_for(vid(), aud(1), sub(2), embed=True)
        argv = plan.argv
        dest_at = argv.index(TMP)
        assert argv.index("-c:s:0") < dest_at
        assert argv.index("-metadata:s:s:0") < dest_at
        # the subtitle stream is mapped into the main output too
        map_positions = [i for i, a in enumerate(argv)
                         if a == "-map" and argv[i + 1] == "0:2"]
        assert any(i < dest_at for i in map_positions)

    def test_single_ffmpeg_invocation(self):
        """No extra pass: one input, one process. Embedding must not cost a
        second demux of a multi-GB file."""
        plan = plan_for(vid(), aud(1), sub(2), sub(3, language="fra"), embed=True)
        assert plan.argv.count("-i") == 1
        assert plan.argv[0] == FF

    def test_summary_names_both_outputs(self):
        plan = plan_for(vid(), aud(1), sub(2), embed=True)
        assert "WebVTT" in plan.summary
        assert "embedded subtitle track" in plan.summary

    def test_analysis_describes_both_and_credits_browsers_to_vtt(self):
        a = analyze(media(vid(), aud(1), sub(2)), CAPS, embed_subtitles=True)
        d = next(x for x in a.decisions if x.kind == "subtitle")
        assert d.action == "extract + embed"
        assert "WebVTT sidecar" in d.target
        assert a.embeds_subtitles is True
        # the reason must still say browsers use the sidecar
        assert "browsers cannot render" in d.reason and "WebVTT" in d.reason

    def test_analysis_off_is_unchanged(self):
        a = analyze(media(vid(), aud(1), sub(2)), CAPS)
        d = next(x for x in a.decisions if x.kind == "subtitle")
        assert d.action == "extract"
        assert d.target == "WebVTT sidecar (.vtt)"
        assert a.embeds_subtitles is False

    def test_no_text_tracks_means_nothing_embedded(self):
        a = analyze(media(vid(), aud(1)), CAPS, embed_subtitles=True)
        assert a.embeds_subtitles is False
        plan = plan_for(vid(), aud(1), embed=True)
        assert plan.embedded_subs == []
        assert EMBED_SUB_CODEC not in plan.argv


# ------------------------------------------------------- 3. WebVTT is untouched

class TestSidecarsUnchanged:
    def test_sidecar_arguments_are_identical_either_way(self):
        streams = (vid(), aud(1), sub(2, language="eng"), sub(3, language="fra"))
        off = plan_for(*streams, embed=False)
        on = plan_for(*streams, embed=True)
        assert sidecar_argv(off.argv) == sidecar_argv(on.argv)

    def test_sidecar_records_are_identical_either_way(self):
        streams = (vid(), aud(1), sub(2, language="eng"), sub(3, language="eng"))
        off = plan_for(*streams, embed=False)
        on = plan_for(*streams, embed=True)
        assert [(s.temp, s.language, s.occurrence) for s in off.sidecars] == \
               [(s.temp, s.language, s.occurrence) for s in on.sidecars]
        assert on.subtitle_modes == ["webvtt", "webvtt"]

    def test_on_is_off_plus_exactly_one_embedded_block(self):
        """The strongest form of "nothing else changed": deleting the embedded
        block from the ON command must reproduce the OFF command verbatim —
        including a full-conversion case with tone-mapping-free E-AC-3 5.1."""
        streams = (vid(), aud(1, codec="eac3", channels=6, layout="5.1(side)",
                              profile=""), sub(2))
        off = plan_for(*streams, embed=False)
        on = plan_for(*streams, embed=True)

        start = on.argv.index("-c:s:0") - 2      # the "-map 0:2" introducing it
        assert on.argv[start:start + 2] == ["-map", "0:2"]
        end = on.argv.index("-movflags")
        assert on.argv[:start] + on.argv[end:] == off.argv
        assert off.video_mode == on.video_mode
        assert off.audio_modes == on.audio_modes

    def test_embedding_never_replaces_a_sidecar(self):
        plan = plan_for(vid(), aud(1), sub(2), embed=True)
        assert len(plan.sidecars) == 1 and len(plan.embedded_subs) == 1


# --------------------------------------------------- 5. language metadata kept

class TestLanguageMetadata:
    def test_language_is_pinned_per_output_track(self):
        plan = plan_for(vid(), aud(1), sub(2, language="eng"),
                        sub(3, language="spa"), sub(4, language="hin"), embed=True)
        p = pairs(plan.argv)
        assert ("-metadata:s:s:0", "language=eng") in p
        assert ("-metadata:s:s:1", "language=spa") in p
        assert ("-metadata:s:s:2", "language=hin") in p

    @pytest.mark.parametrize("lang", ["", "   ", None])
    def test_missing_language_falls_back_to_und(self, lang):
        plan = plan_for(vid(), aud(1), sub(2, language=lang or ""), embed=True)
        assert ("-metadata:s:s:0", "language=und") in pairs(plan.argv)
        assert plan.embedded_subs[0].language == "und"

    def test_repeated_language_keeps_both_tracks(self):
        plan = plan_for(vid(), aud(1), sub(2, language="eng"),
                        sub(3, language="eng"), embed=True)
        assert [e.language for e in plan.embedded_subs] == ["eng", "eng"]
        # and the sidecars still disambiguate by occurrence
        assert [s.occurrence for s in plan.sidecars] == [0, 1]


# ------------------------------------------------------- 6./7. what is excluded

class TestNotEmbedded:
    @pytest.mark.parametrize("codec", ["hdmv_pgs_subtitle", "dvd_subtitle",
                                       "dvb_subtitle", "xsub"])
    def test_bitmap_subtitles_are_never_embedded(self, codec):
        """Bitmaps are images: they cannot become mov_text any more than they can
        become WebVTT."""
        plan = plan_for(vid(), aud(1), sub(2, codec=codec), embed=True)
        assert plan.embedded_subs == []
        assert EMBED_SUB_CODEC not in plan.argv
        assert ("-map", "0:2") not in pairs(plan.argv)
        assert any("bitmap" in w for w in plan.warnings)

    def test_bitmap_alongside_text_embeds_only_the_text_track(self):
        plan = plan_for(vid(), aud(1), sub(2, codec="hdmv_pgs_subtitle"),
                        sub(3, codec="subrip", language="eng"), embed=True)
        assert [(e.source_index, e.language) for e in plan.embedded_subs] == [(3, "eng")]
        assert any("bitmap" in w for w in plan.warnings)

    def test_only_mov_text_is_ever_emitted(self):
        """The builder has exactly one embeddable codec. TTML/stpp is invisible to
        browsers *and* playable=false in AVFoundation; WebVTT-in-MP4 is rejected
        by the muxer outright."""
        assert EMBEDDABLE_SUB_CODECS == {"mov_text"}
        plan = plan_for(vid(), aud(1), sub(2, codec="ass"), sub(3, codec="webvtt"),
                        sub(4, codec="mov_text"), embed=True)
        codecs = {plan.argv[i + 1] for i, a in enumerate(plan.argv)
                  if a.startswith("-c:s:")}
        assert codecs == {EMBED_SUB_CODEC}
        for bad in ("ttml", "stpp", "wvtt", "webvtt", "srt", "ass"):
            assert ("-c:s:0", bad) not in pairs(plan.argv)


# ------------------------------------------------- 8./9./10. validator behaviour

def build_mp4(tmp_path, name="out.mp4"):
    def box(typ, payload=b""):
        return struct.pack(">I4s", 8 + len(payload), typ) + payload
    p = tmp_path / name
    p.write_bytes(box(b"ftyp", b"isom" + b"\x00" * 8)
                  + box(b"moov", b"\x00" * 64) + box(b"mdat", b"\x00" * 512))
    return str(p)


def probe_with(*subs):
    return {
        "format": {"duration": "120.0"},
        "streams": [
            {"codec_type": "video", "codec_name": "h264", "pix_fmt": "yuv420p",
             "profile": "High", "nb_frames": "3000", "start_time": "0.000000"},
            {"codec_type": "audio", "codec_name": "aac", "profile": "LC",
             "channels": 2, "channel_layout": "stereo", "start_time": "0.000000"},
            *subs,
        ],
        "chapters": [],
    }


def sub_stream(codec, language="eng"):
    return {"codec_type": "subtitle", "codec_name": codec,
            "tags": {"language": language} if language else {}}


@pytest.fixture
def patched(monkeypatch):
    state = {"info": probe_with(), "keyframes": [i * 2.0 for i in range(46)]}
    monkeypatch.setattr("app.validate.probe_output",
                        lambda path, ffprobe_path, timeout=120.0: state["info"])
    monkeypatch.setattr("app.validate.scan_keyframes",
                        lambda path, ffprobe_path, seconds=90, timeout=120.0:
                        list(state["keyframes"]))
    return state


class TestValidatorAcceptsMovText:
    def test_mov_text_track_is_accepted(self, tmp_path, patched):
        patched["info"] = probe_with(sub_stream("mov_text", "eng"))
        r = validate_output(build_mp4(tmp_path), FFPROBE)
        assert r.ok, r.problems
        assert r.embedded_sub_langs == ["eng"]

    def test_several_mov_text_tracks_are_accepted_in_order(self, tmp_path, patched):
        patched["info"] = probe_with(sub_stream("mov_text", "eng"),
                                     sub_stream("mov_text", "spa"))
        r = validate_output(build_mp4(tmp_path), FFPROBE)
        assert r.ok, r.problems
        assert r.embedded_sub_langs == ["eng", "spa"]

    def test_untagged_mov_text_reports_und(self, tmp_path, patched):
        patched["info"] = probe_with(sub_stream("mov_text", None))
        r = validate_output(build_mp4(tmp_path), FFPROBE)
        assert r.ok, r.problems
        assert r.embedded_sub_langs == ["und"]

    def test_report_distinguishes_native_from_browser_subtitles(self, tmp_path, patched):
        patched["info"] = probe_with(sub_stream("mov_text", "eng"))
        lines = validate_output(build_mp4(tmp_path), FFPROBE).report_lines()
        text = [t for _, t in lines]
        native = [t for t in text if "Embedded subtitles" in t]
        assert native and "native players" in native[0] and "eng" in native[0]
        # and it must never be phrased as browser subtitle support
        assert not any("browser" in t.lower() and "subtitle" in t.lower()
                       for t in text)

    def test_no_embedded_track_adds_no_report_line(self, tmp_path, patched):
        r = validate_output(build_mp4(tmp_path), FFPROBE)
        assert r.embedded_sub_langs == []
        assert not any("Embedded subtitles" in t for _, t in r.report_lines())


class TestValidatorRejectsUnusableEmbeddedSubtitles:
    @pytest.mark.parametrize("codec", ["ttml", "stpp", "webvtt", "wvtt", "subrip",
                                       "ass", "hdmv_pgs_subtitle", "dvd_subtitle"])
    def test_unsupported_embedded_codec_is_rejected(self, tmp_path, patched, codec):
        """Before this rule the validator ignored subtitle tracks entirely, so a
        TTML track — which AVFoundation reports as playable=false with no legible
        option at all — passed validation and shipped."""
        patched["info"] = probe_with(sub_stream(codec, "eng"))
        r = validate_output(build_mp4(tmp_path), FFPROBE)
        assert not r.ok
        assert any("embedded subtitle track" in p and codec in p
                   for p in r.problems), r.problems

    def test_one_bad_track_among_good_ones_is_caught(self, tmp_path, patched):
        patched["info"] = probe_with(sub_stream("mov_text", "eng"),
                                     sub_stream("ttml", "spa"))
        r = validate_output(build_mp4(tmp_path), FFPROBE)
        assert not r.ok
        assert any("ttml" in p for p in r.problems)

    def test_rejection_message_names_the_allowed_codec(self, tmp_path, patched):
        patched["info"] = probe_with(sub_stream("ttml"))
        r = validate_output(build_mp4(tmp_path), FFPROBE)
        assert any("mov_text" in p for p in r.problems)


class TestExistingValidationUnchanged:
    def test_clean_output_without_subtitles_still_passes(self, tmp_path, patched):
        r = validate_output(build_mp4(tmp_path), FFPROBE)
        assert r.ok, r.problems
        assert r.faststart and r.seekable

    def test_video_rules_still_apply_with_an_embedded_track(self, tmp_path, patched):
        patched["info"] = probe_with(sub_stream("mov_text"))
        patched["info"]["streams"][0]["codec_name"] = "hevc"
        r = validate_output(build_mp4(tmp_path), FFPROBE)
        assert any("browsers need H.264" in p for p in r.problems)

    def test_audio_rules_still_apply_with_an_embedded_track(self, tmp_path, patched):
        patched["info"] = probe_with(sub_stream("mov_text"))
        patched["info"]["streams"][1]["channel_layout"] = "unknown"
        r = validate_output(build_mp4(tmp_path), FFPROBE)
        assert any("channel layout" in p for p in r.problems)

    def test_keyframe_rule_still_applies_with_an_embedded_track(self, tmp_path, patched):
        patched["info"] = probe_with(sub_stream("mov_text"))
        patched["keyframes"] = [0.0, 10.0, 20.0]
        r = validate_output(build_mp4(tmp_path), FFPROBE)
        assert any("apart" in p for p in r.problems)
        assert not r.seekable

    def test_duration_and_faststart_unaffected_by_an_embedded_track(self, tmp_path, patched):
        patched["info"] = probe_with(sub_stream("mov_text", "eng"))
        r = validate_output(build_mp4(tmp_path), FFPROBE)
        assert r.duration_s == 120.0
        assert r.faststart is True
        assert r.max_keyframe_gap_s == 2.0

    def test_a_subtitle_track_is_not_counted_as_a_data_track(self, tmp_path, patched):
        patched["info"] = probe_with(sub_stream("mov_text"))
        r = validate_output(build_mp4(tmp_path), FFPROBE)
        assert not any("non-media track" in p for p in r.problems)


class TestQueueManagerWiring:
    """The setting is worthless unless it reaches the command a job actually runs."""

    @pytest.fixture
    def mgr(self, tmp_path):
        from app.destinations import TempRegistry
        from app.ffmpeg_locator import Binaries
        from app.models import JobState
        from app.queue_manager import QueueManager
        from app.runner import RunResult

        started = []

        class FakeRunner:
            def __init__(self, argv, duration_s, on_progress, on_exit,
                         stage="converting"):
                self.argv, self.on_exit = argv, on_exit
                started.append(argv)

            def start(self):
                with open(self.argv[-1], "wb") as f:
                    f.write(b"data")

            def cancel(self):
                self.on_exit(RunResult(returncode=255, stderr_tail="",
                                       was_canceled=True, wall_time_s=0.1,
                                       final_speed_x=0.0))

        def fake_probe(path, ffprobe, timeout=15.0):
            return media(vid(), aud(1), sub(2, language="eng"), path=path)

        settings = Settings(path=str(tmp_path / "s.json"), legacy_path=None)
        m = QueueManager(
            binaries=Binaries(ffmpeg="/fake/ffmpeg", ffprobe="/fake/ffprobe"),
            caps=CAPS, settings=settings, push_fn=None,
            runner_factory=FakeRunner, probe_fn=fake_probe,
            validate_fn=lambda p, f, source=None: None,
            temp_registry=TempRegistry(str(tmp_path / "r.json")),
            start_threads=False,
        )

        def run_one():
            import time
            src = tmp_path / f"clip{len(started)}.mkv"
            src.write_bytes(b"x")
            m.add_paths([str(src)])
            deadline = 300
            while deadline and any(j.state in (JobState.QUEUED, JobState.PROBING)
                                   for j in m._jobs.values()):
                time.sleep(0.01)
                deadline -= 1
            m.start_queue()
            with m._cond:
                m._dispatch_locked()
            return started[-1]

        return m, run_one

    def test_off_by_default_no_embed_flags_in_the_real_command(self, mgr):
        m, run_one = mgr
        argv = run_one()
        assert EMBED_SUB_CODEC not in argv
        assert ("-c:s", "webvtt") in pairs(argv), "sidecar must still be produced"

    def test_turning_it_on_reaches_the_command(self, mgr):
        m, run_one = mgr
        m.set_embed_subtitles(True)
        argv = run_one()
        assert ("-c:s:0", EMBED_SUB_CODEC) in pairs(argv)
        assert ("-metadata:s:s:0", "language=eng") in pairs(argv)
        assert ("-c:s", "webvtt") in pairs(argv), "sidecar must still be produced"

    def test_turning_it_back_off_reaches_the_command(self, mgr):
        m, run_one = mgr
        m.set_embed_subtitles(True)
        run_one()
        m.set_embed_subtitles(False)
        argv = run_one()
        assert EMBED_SUB_CODEC not in argv

    def test_state_is_echoed_to_the_ui(self, mgr):
        m, _ = mgr
        with m._lock:
            assert m._queue_payload_locked()["embed_subtitles"] is False
        m.set_embed_subtitles(True)
        with m._lock:
            assert m._queue_payload_locked()["embed_subtitles"] is True

    def test_a_running_job_is_not_retroactively_changed(self, mgr):
        """The setting applies to jobs started *after* it changes. A job already
        running keeps the exact command it was launched with — changing a live
        ffmpeg invocation is not possible, and pretending otherwise in the UI
        would misreport what the output contains."""
        m, run_one = mgr
        argv_before = list(run_one())
        assert EMBED_SUB_CODEC not in argv_before

        m.set_embed_subtitles(True)
        job = next(iter(m._jobs.values()))
        assert job.plan.argv == argv_before, "a live job's command must not mutate"
        assert job.plan.embedded_subs == []


class TestFailureLeavesNoStaleState:
    """A subtitle stream ffmpeg cannot convert fails the whole invocation — the
    sidecars already shared it, so this is not a new failure mode, but the
    cleanup must cover the embedded case too."""

    @pytest.fixture
    def env(self, tmp_path):
        from app.destinations import TempRegistry
        from app.ffmpeg_locator import Binaries
        from app.models import JobState
        from app.queue_manager import QueueManager
        from app.runner import RunResult

        runners = []

        class FakeRunner:
            def __init__(self, argv, duration_s, on_progress, on_exit,
                         stage="converting"):
                self.argv, self.on_exit = argv, on_exit
                runners.append(self)

            def start(self):
                # ffmpeg creates the temp MP4 and every sidecar temp before it
                # discovers the broken subtitle packet and dies.
                open(self.argv[self.argv.index("-f") + 2], "wb").write(b"partial")
                for a in self.argv:
                    if a.endswith(".vtt"):
                        open(a, "wb").write(b"WEBVTT\n")

            def cancel(self):
                pass

            def fail(self, tail):
                self.on_exit(RunResult(returncode=1, stderr_tail=tail,
                                       was_canceled=False, wall_time_s=1.0,
                                       final_speed_x=0.0))

        def fake_probe(path, ffprobe, timeout=15.0):
            return media(vid(), aud(1), sub(2, language="eng"),
                         sub(3, language="spa"), path=path)

        settings = Settings(path=str(tmp_path / "s.json"), legacy_path=None)
        settings.set_embed_subtitles(True)
        m = QueueManager(
            binaries=Binaries(ffmpeg="/fake/ffmpeg", ffprobe="/fake/ffprobe"),
            caps=CAPS, settings=settings, push_fn=None,
            runner_factory=FakeRunner, probe_fn=fake_probe,
            validate_fn=lambda p, f, source=None: None,
            temp_registry=TempRegistry(str(tmp_path / "r.json")),
            start_threads=False,
        )
        src = tmp_path / "clip.mkv"
        src.write_bytes(b"x")
        m.add_paths([str(src)])
        import time
        deadline = 300
        while deadline and any(j.state in (JobState.QUEUED, JobState.PROBING)
                               for j in m._jobs.values()):
            time.sleep(0.01)
            deadline -= 1
        m.start_queue()
        with m._cond:
            m._dispatch_locked()
        return m, runners, tmp_path

    def test_failed_conversion_reports_and_cleans_up(self, env):
        from app.models import JobState
        m, runners, tmp_path = env
        job = next(iter(m._jobs.values()))
        assert len(job.plan.embedded_subs) == 2, "embedding was active for this job"

        runners[0].fail("Error while decoding stream #0:2: Invalid data found")

        assert job.state == JobState.ERROR
        assert job.error is not None and job.error.message, "must carry a message"
        assert job.error.code
        leftovers = [p.name for p in tmp_path.iterdir()
                     if p.name.startswith(".") or p.suffix == ".vtt"]
        assert leftovers == [], f"stale temp files remain: {leftovers}"

    def test_retry_after_that_failure_starts_clean(self, env):
        from app.models import JobState
        m, runners, tmp_path = env
        job = next(iter(m._jobs.values()))
        runners[0].fail("Invalid data found when processing input")
        assert job.error is not None

        m.retry_job(job.id)
        assert job.error is None
        assert job.warnings == []
        assert job.vtt_files == []
        with m._cond:
            m._dispatch_locked()
        assert job.state == JobState.CONVERTING
        assert len(job.plan.embedded_subs) == 2, "retry rebuilds with the setting"


class TestSettingPersistence:
    def test_round_trips_through_disk(self, tmp_path):
        path = str(tmp_path / "s.json")
        s = Settings(path=path, legacy_path=None)
        assert s.set_embed_subtitles(True) is True
        assert Settings(path=path, legacy_path=None).embed_subtitles is True

    def test_can_be_turned_back_off(self, tmp_path):
        path = str(tmp_path / "s.json")
        s = Settings(path=path, legacy_path=None)
        s.set_embed_subtitles(True)
        s.set_embed_subtitles(False)
        assert Settings(path=path, legacy_path=None).embed_subtitles is False

    def test_exposed_in_as_dict_for_the_ui(self, tmp_path):
        s = Settings(path=str(tmp_path / "s.json"), legacy_path=None)
        assert s.as_dict()["embed_subtitles"] is False
        s.set_embed_subtitles(True)
        assert s.as_dict()["embed_subtitles"] is True

    def test_truthy_values_are_coerced_to_bool(self, tmp_path):
        s = Settings(path=str(tmp_path / "s.json"), legacy_path=None)
        s.set_embed_subtitles(1)
        assert s.embed_subtitles is True
