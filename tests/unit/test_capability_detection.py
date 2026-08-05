"""Encoder capability detection must reflect what actually runs here.

An encoder appearing in `ffmpeg -encoders` only means it was compiled in. A
virtualised Mac lists h264_videotoolbox and then fails at session creation
("Error setting bitrate property: -12900"), which cost every file a failed first
attempt and a slow software retry.
"""
import app.ffmpeg_locator as fl
from app.analysis import analyze
from app.command_builder import build_command
from app.ffmpeg_locator import Binaries, detect_caps, reset_caps_cache
from app.models import MediaInfo, StreamInfo

import pytest

ENCODER_LIST = """
 V....D h264_videotoolbox    VideoToolbox H.264 Encoder
 V....D libx264              libx264 H.264 encoder
 A....D aac_at               AudioToolbox AAC
 A....D aac                  AAC (Advanced Audio Coding)
"""
BINS = Binaries(ffmpeg="/fake/ffmpeg", ffprobe="/fake/ffprobe")


@pytest.fixture(autouse=True)
def clean_cache():
    reset_caps_cache()
    yield
    reset_caps_cache()


@pytest.fixture
def fake_ffmpeg(monkeypatch):
    """Stub out the encoder listing and record which probes were attempted."""
    state = {"vt_cq": True, "vt_bitrate": True, "aac_at": True, "probes": []}

    class R:
        def __init__(self, rc):
            self.returncode, self.stdout, self.stderr = rc, ENCODER_LIST, ""

    def fake_run(argv, **kw):
        if "-encoders" in argv:
            return R(0)
        joined = " ".join(argv)
        if "h264_videotoolbox" in joined:
            kind = "vt_cq" if "-q:v" in argv else "vt_bitrate"
        elif "aac_at" in joined:
            kind = "aac_at"
        else:
            kind = "other"
        state["probes"].append(kind)
        return R(0 if state.get(kind, True) else 1)

    monkeypatch.setattr(fl.subprocess, "run", fake_run)
    monkeypatch.setattr(fl.platform, "machine", lambda: "arm64")
    return state


def test_working_hardware_is_detected(fake_ffmpeg):
    caps = detect_caps(BINS)
    assert caps.has_vt_h264 and caps.vt_constant_quality
    assert caps.has_aac_at and caps.has_libx264


def test_listed_but_broken_hardware_is_not_used(fake_ffmpeg):
    """The CI runner case: the encoder exists but cannot open a session."""
    fake_ffmpeg["vt_cq"] = False
    fake_ffmpeg["vt_bitrate"] = False
    caps = detect_caps(BINS)
    assert not caps.has_vt_h264, "a non-functional encoder must not be advertised"
    assert not caps.vt_constant_quality
    assert caps.has_libx264, "the software fallback stays available"


def test_falls_back_to_bitrate_mode_when_constant_quality_fails(fake_ffmpeg):
    fake_ffmpeg["vt_cq"] = False
    caps = detect_caps(BINS)
    assert caps.has_vt_h264
    assert not caps.vt_constant_quality
    assert "vt_bitrate" in fake_ffmpeg["probes"]


def test_broken_aac_at_falls_back_to_native_aac(fake_ffmpeg):
    fake_ffmpeg["aac_at"] = False
    caps = detect_caps(BINS)
    assert not caps.has_aac_at


def test_probe_can_be_skipped(fake_ffmpeg):
    fake_ffmpeg["vt_cq"] = False
    fake_ffmpeg["vt_bitrate"] = False
    caps = detect_caps(BINS, probe=False)
    assert caps.has_vt_h264, "list-only detection keeps the old behaviour"
    assert fake_ffmpeg["probes"] == [], "no probe should have run"


def test_results_are_cached(fake_ffmpeg):
    detect_caps(BINS)
    n = len(fake_ffmpeg["probes"])
    detect_caps(BINS)
    assert len(fake_ffmpeg["probes"]) == n, "probing must happen once per process"


class TestPipelineHonoursDetection:
    """Broken hardware must route the very first conversion to software."""

    @staticmethod
    def _media():
        return MediaInfo(path="/in/x.mkv", duration_s=10.0, streams=[
            StreamInfo(index=0, type="video", codec="hevc", pix_fmt="yuv420p",
                       width=1920, height=1080, avg_fps=25.0, profile="Main"),
            StreamInfo(index=1, type="audio", codec="aac", profile="LC",
                       channels=2, channel_layout="stereo"),
        ])

    def test_software_is_chosen_when_hardware_is_broken(self, fake_ffmpeg):
        fake_ffmpeg["vt_cq"] = False
        fake_ffmpeg["vt_bitrate"] = False
        caps = detect_caps(BINS)
        plan = build_command(self._media(), caps, "/fake/ffmpeg", "/out/t.mp4")
        assert plan.video_mode == "x264"
        assert "h264_videotoolbox" not in plan.argv
        assert analyze(self._media(), caps).encoder == "software"

    def test_hardware_is_chosen_when_it_works(self, fake_ffmpeg):
        caps = detect_caps(BINS)
        plan = build_command(self._media(), caps, "/fake/ffmpeg", "/out/t.mp4")
        assert plan.video_mode == "vt"
        assert analyze(self._media(), caps).encoder == "hardware"
