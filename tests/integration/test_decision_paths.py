"""The decision engine against real files: pick the cheapest valid path."""
import os
import subprocess
import time

import pytest

from app.analysis import Strategy, analyze
from app.command_builder import build_command
from app.destinations import temp_for
from app.ffmpeg_locator import Binaries, detect_caps
from app.probe import probe
from app.runner import FfmpegRunner
from app.validate import validate_output
from tests.fixtures.generate_fixtures import FFMPEG, FFPROBE
from tests.integration.harness import RunHarness, ffprobe_json

pytestmark = pytest.mark.integration
BINS = Binaries(ffmpeg=FFMPEG, ffprobe=FFPROBE)


@pytest.fixture(scope="module")
def caps():
    return detect_caps(BINS)


def make(tmp_path, name, *args):
    """Build a fixture with an explicit codec combination."""
    out = str(tmp_path / name)
    subprocess.run([FFMPEG, "-hide_banner", "-v", "error", "-y",
                    "-f", "lavfi", "-i", "testsrc2=duration=4:size=320x180:rate=25",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
                    "-map", "0:v", "-map", "1:a", *args, out],
                   check=True, timeout=300)
    return out


def convert(src, tmp_path, caps, name="out.mp4"):
    media = probe(src, FFPROBE)
    dest = str(tmp_path / name)
    temp = temp_for(dest, "abcdef0123456789")
    plan = build_command(media, caps, FFMPEG, temp)
    h = RunHarness()
    t0 = time.monotonic()
    FfmpegRunner(plan.argv, media.duration_s, h.on_progress, h.on_exit).start()
    res = h.wait()
    assert res.returncode == 0, res.stderr_tail
    os.rename(temp, dest)
    return media, plan, dest, time.monotonic() - t0


class TestCaseA_AlreadyCompatible:
    """MP4 + H.264 + AAC-LC — remux only, and it must be fast."""

    def test_strategy_and_command(self, tmp_path, caps):
        src = make(tmp_path, "a.mp4", "-c:v", "libx264", "-preset", "ultrafast",
                   "-pix_fmt", "yuv420p", "-profile:v", "high",
                   "-c:a", "aac", "-profile:a", "aac_low")
        media = probe(src, FFPROBE)
        a = analyze(media, caps)
        assert a.strategy is Strategy.REMUX
        assert a.source_browser_ready
        assert not a.touches_pixels

        _, plan, dest, elapsed = convert(src, tmp_path, caps)
        assert plan.video_mode == "copy"
        assert plan.audio_modes == ["copy"]
        info = ffprobe_json(dest)
        assert [s["codec_name"] for s in info["streams"]] == ["h264", "aac"]
        assert validate_output(dest, FFPROBE, media).ok

    def test_remux_does_not_re_encode_video(self, tmp_path, caps):
        """Byte-identical video payload proves no pixels were touched."""
        src = make(tmp_path, "a2.mp4", "-c:v", "libx264", "-preset", "ultrafast",
                   "-pix_fmt", "yuv420p", "-c:a", "aac", "-profile:a", "aac_low")
        _, _, dest, _ = convert(src, tmp_path, caps)

        def video_md5(path):
            r = subprocess.run([FFMPEG, "-v", "error", "-i", path, "-map", "0:v:0",
                                "-f", "md5", "-c", "copy", "-"],
                               capture_output=True, text=True, timeout=120)
            return r.stdout.strip()

        assert video_md5(src) == video_md5(dest) != ""


class TestCaseB_MkvRemux:
    """MKV + H.264 + AAC-LC — container change only."""

    def test_video_and_audio_both_copied(self, tmp_path, caps):
        src = make(tmp_path, "b.mkv", "-c:v", "libx264", "-preset", "ultrafast",
                   "-pix_fmt", "yuv420p", "-c:a", "aac", "-profile:a", "aac_low")
        media = probe(src, FFPROBE)
        assert analyze(media, caps).strategy is Strategy.REMUX
        _, plan, dest, _ = convert(src, tmp_path, caps)
        assert plan.video_mode == "copy" and plan.audio_modes == ["copy"]
        assert validate_output(dest, FFPROBE, media).ok


class TestCaseC_VideoOnly:
    """MKV + HEVC + AAC-LC — re-encode video, copy audio untouched."""

    def test_audio_bytes_survive_unchanged(self, tmp_path, caps):
        src = make(tmp_path, "c.mkv", "-c:v", "libx265", "-preset", "ultrafast",
                   "-x265-params", "log-level=none", "-pix_fmt", "yuv420p",
                   "-c:a", "aac", "-profile:a", "aac_low")
        media = probe(src, FFPROBE)
        a = analyze(media, caps)
        assert a.strategy is Strategy.VIDEO_ONLY

        _, plan, dest, _ = convert(src, tmp_path, caps)
        assert plan.video_mode in ("vt", "x264")
        assert plan.audio_modes == ["copy"]
        info = ffprobe_json(dest)
        assert [s["codec_name"] for s in info["streams"]] == ["h264", "aac"]

        def audio_md5(path):
            r = subprocess.run([FFMPEG, "-v", "error", "-i", path, "-map", "0:a:0",
                                "-f", "md5", "-c", "copy", "-"],
                               capture_output=True, text=True, timeout=120)
            return r.stdout.strip()

        assert audio_md5(src) == audio_md5(dest) != ""


class TestCaseD_FullConversion:
    """MKV + HEVC + E-AC-3 — both streams converted."""

    def test_both_converted(self, tmp_path, caps):
        src = make(tmp_path, "d.mkv", "-c:v", "libx265", "-preset", "ultrafast",
                   "-x265-params", "log-level=none", "-pix_fmt", "yuv420p10le",
                   "-c:a", "eac3")
        media = probe(src, FFPROBE)
        a = analyze(media, caps)
        assert a.strategy is Strategy.FULL
        assert a.bit_depth == 10

        _, plan, dest, _ = convert(src, tmp_path, caps)
        assert plan.video_mode in ("vt", "x264")
        assert plan.audio_modes != ["copy"]
        info = ffprobe_json(dest)
        v = next(s for s in info["streams"] if s["codec_type"] == "video")
        au = next(s for s in info["streams"] if s["codec_type"] == "audio")
        assert v["codec_name"] == "h264" and v["pix_fmt"] == "yuv420p"
        assert au["codec_name"] == "aac" and au["profile"] == "LC"
        assert validate_output(dest, FFPROBE, media).ok


class TestAudioOnlyPath:
    """H.264 video with hostile audio must never re-encode the video."""

    def test_video_copied_audio_converted(self, tmp_path, caps):
        src = make(tmp_path, "e.mkv", "-c:v", "libx264", "-preset", "ultrafast",
                   "-pix_fmt", "yuv420p", "-c:a", "ac3")
        media = probe(src, FFPROBE)
        assert analyze(media, caps).strategy is Strategy.AUDIO_ONLY
        _, plan, dest, _ = convert(src, tmp_path, caps)
        assert plan.video_mode == "copy"
        assert plan.audio_modes == ["aac_at"] or plan.audio_modes == ["aac"]
        info = ffprobe_json(dest)
        assert [s["codec_name"] for s in info["streams"]] == ["h264", "aac"]


class TestRemuxIsDramaticallyFaster:
    def test_remux_beats_encode_on_identical_content(self, tmp_path, caps):
        h264 = make(tmp_path, "f_h264.mkv", "-c:v", "libx264", "-preset", "ultrafast",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-profile:a", "aac_low")
        hevc = make(tmp_path, "f_hevc.mkv", "-c:v", "libx265", "-preset", "ultrafast",
                    "-x265-params", "log-level=none", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-profile:a", "aac_low")
        _, _, _, remux_s = convert(h264, tmp_path, caps, "f1.mp4")
        _, _, _, encode_s = convert(hevc, tmp_path, caps, "f2.mp4")
        assert remux_s < encode_s, (remux_s, encode_s)


class TestSeekVerificationOnRealOutput:
    def test_report_lines_all_pass(self, tmp_path, caps):
        src = make(tmp_path, "g.mkv", "-c:v", "libx265", "-preset", "ultrafast",
                   "-x265-params", "log-level=none", "-pix_fmt", "yuv420p",
                   "-c:a", "eac3")
        media, _, dest, _ = convert(src, tmp_path, caps)
        rep = validate_output(dest, FFPROBE, media)
        assert rep.ok, rep.problems
        assert rep.seekable
        assert rep.video_codec == "h264"
        assert rep.audio_codecs == ["AAC-LC"]
        assert all(ok for ok, _ in rep.report_lines()), rep.report_lines()


class TestSparseKeyframeSource:
    """Regression for the Oppenheimer failure.

    A Blu-ray rip that is already browser-safe H.264 but carries a ~10s GOP used
    to be stream-copied and then discarded by the validator, because only the
    validator knew keyframe spacing mattered. The engine must now re-encode it.
    """

    def test_sparse_keyframes_are_re_encoded_and_pass_validation(self, fixtures,
                                                                 tmp_path, caps):
        src = fixtures["sparse_kf"]
        info = ffprobe_json(src)
        v = next(s for s in info["streams"] if s["codec_type"] == "video")
        assert v["codec_name"] == "h264", "fixture must already be H.264"
        assert v["profile"].lower() in ("high", "main", "baseline",
                                        "constrained baseline")

        media = probe(src, FFPROBE)
        assert media.max_keyframe_gap_s and media.max_keyframe_gap_s > 4.0, \
            f"fixture should have sparse keyframes, got {media.max_keyframe_gap_s}"

        a = analyze(media, caps)
        assert a.video_action == "transcode", \
            "copying would preserve the unusable keyframe spacing"
        assert any("keyframes" in b for b in a.blockers)

        _, plan, dest, _ = convert(src, tmp_path, caps)
        assert plan.video_mode in ("vt", "x264")

        report = validate_output(dest, FFPROBE, media)
        assert report.ok, report.problems
        assert report.seekable
        assert report.faststart
        assert report.max_keyframe_gap_s <= 4.0
        assert report.video_codec == "h264"
        assert report.audio_codecs == ["AAC-LC"]

    def test_audio_is_still_copied_when_it_is_already_fine(self, fixtures,
                                                          tmp_path, caps):
        """Re-encoding the video must not drag the audio along with it."""
        media = probe(fixtures["sparse_kf"], FFPROBE)
        a = analyze(media, caps)
        assert a.strategy is Strategy.VIDEO_ONLY
        _, plan, dest, _ = convert(fixtures["sparse_kf"], tmp_path, caps)
        assert plan.audio_modes == ["copy"]

    def test_dense_keyframe_source_still_remuxes(self, fixtures, tmp_path, caps):
        """The fast path must survive: a compatible file with normal keyframes
        is still copied, not needlessly re-encoded."""
        media = probe(fixtures["h264aac"], FFPROBE)
        a = analyze(media, caps)
        assert a.video_action == "copy"
        _, plan, dest, _ = convert(fixtures["h264aac"], tmp_path, caps)
        assert plan.video_mode == "copy"
        assert validate_output(dest, FFPROBE, media).ok
