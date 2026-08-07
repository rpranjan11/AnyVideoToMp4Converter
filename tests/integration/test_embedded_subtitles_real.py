"""Embedded subtitles end-to-end, with the real bundled ffmpeg.

The unit tests prove the argv is right; these prove ffmpeg actually produces what
the argv asks for, and — the part that matters — that the browser-facing half of
the output is bit-for-bit the same whether or not the setting is on.
"""
import hashlib
import os

import pytest

from app.command_builder import build_command
from app.destinations import temp_for
from app.ffmpeg_locator import Binaries, detect_caps
from app.probe import probe
from app.runner import FfmpegRunner
from app.validate import validate_output
from tests.fixtures.generate_fixtures import FFMPEG, FFPROBE, gen_multisub
from tests.integration.harness import RunHarness, ffprobe_json

pytestmark = pytest.mark.integration

BINS = Binaries(ffmpeg=FFMPEG, ffprobe=FFPROBE)


@pytest.fixture(scope="module")
def caps():
    return detect_caps(BINS)


@pytest.fixture(scope="module")
def source(fixtures):
    return gen_multisub()


def convert(src, out_dir, caps, embed):
    """Run a real conversion and return (plan, final mp4 path, sidecar paths)."""
    media = probe(src, FFPROBE)
    dest = str(out_dir / f"out_{'on' if embed else 'off'}.mp4")
    temp = temp_for(dest, "cafebabe12345678")
    plan = build_command(media, caps, FFMPEG, temp, embed_subtitles=embed)
    h = RunHarness()
    runner = FfmpegRunner(plan.argv, media.duration_s, h.on_progress, h.on_exit)
    runner.start()
    result = h.wait()
    assert result.returncode == 0, f"ffmpeg failed:\n{result.stderr_tail}"
    os.rename(temp, dest)
    return media, plan, dest, [s.temp for s in plan.sidecars]


def subtitle_streams(path):
    info = ffprobe_json(path)
    return [s for s in info.get("streams", []) if s.get("codec_type") == "subtitle"]


def digest(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


@pytest.fixture(scope="module")
def both(tmp_path_factory, source, caps):
    """One conversion each way, shared by every assertion below."""
    d = tmp_path_factory.mktemp("embed")
    off = convert(source, d, caps, embed=False)
    on = convert(source, d, caps, embed=True)
    return {"off": off, "on": on}


class TestDefaultOffOutput:
    def test_no_subtitle_track_is_embedded(self, both):
        _, plan, dest, _ = both["off"]
        assert subtitle_streams(dest) == []
        assert plan.embedded_subs == []

    def test_sidecars_are_written(self, both):
        _, plan, _, vtts = both["off"]
        assert len(vtts) == 2
        for v in vtts:
            assert os.path.exists(v) and os.path.getsize(v) > 0

    def test_output_validates(self, both):
        media, _, dest, _ = both["off"]
        r = validate_output(dest, FFPROBE, source=media)
        assert r.ok, r.problems
        assert r.embedded_sub_langs == []


class TestEmbedOnOutput:
    def test_mov_text_tracks_are_present_with_the_tx3g_tag(self, both):
        _, _, dest, _ = both["on"]
        subs = subtitle_streams(dest)
        assert [s.get("codec_name") for s in subs] == ["mov_text", "mov_text"]
        assert [s.get("codec_tag_string") for s in subs] == ["tx3g", "tx3g"]

    def test_language_metadata_survives_into_the_mp4(self, both):
        _, _, dest, _ = both["on"]
        langs = [(s.get("tags") or {}).get("language") for s in subtitle_streams(dest)]
        assert langs == ["eng", "spa"]

    def test_text_and_non_ascii_survive_the_tx3g_round_trip(self, both, tmp_path):
        """tx3g must carry the actual text, not just an empty track."""
        import subprocess
        _, _, dest, _ = both["on"]
        back = str(tmp_path / "back.vtt")
        r = subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
                            "-i", dest, "-map", "0:s:0", "-c:s", "webvtt", back],
                           capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        text = open(back, encoding="utf-8").read()
        assert "Hello in English" in text
        assert "café naïve" in text

    def test_sidecars_are_still_written(self, both):
        _, plan, _, vtts = both["on"]
        assert len(vtts) == 2 and len(plan.embedded_subs) == 2
        for v in vtts:
            assert os.path.exists(v) and os.path.getsize(v) > 0

    def test_output_validates_and_reports_the_languages(self, both):
        media, _, dest, _ = both["on"]
        r = validate_output(dest, FFPROBE, source=media)
        assert r.ok, r.problems
        assert r.embedded_sub_langs == ["eng", "spa"]

    def test_report_names_it_as_native_player_support(self, both):
        media, _, dest, _ = both["on"]
        lines = validate_output(dest, FFPROBE, source=media).report_lines()
        native = [t for ok, t in lines if "Embedded subtitles" in t]
        assert native and "native players" in native[0]


class TestBrowserPathUnchanged:
    """Requirement: browser playback with sidecar VTT remains unchanged."""

    def test_webvtt_files_are_byte_identical(self, both):
        _, _, _, off_vtts = both["off"]
        _, _, _, on_vtts = both["on"]
        assert [os.path.basename(v) for v in off_vtts] == \
               [os.path.basename(v).replace("out_on", "out_off") for v in on_vtts]
        for a, b in zip(sorted(off_vtts), sorted(on_vtts)):
            assert digest(a) == digest(b), f"{a} differs from {b}"

    def test_video_and_audio_streams_are_identical(self, both):
        _, _, off_dest, _ = both["off"]
        _, _, on_dest, _ = both["on"]

        def media_streams(path):
            out = []
            for s in ffprobe_json(path).get("streams", []):
                if s.get("codec_type") not in ("video", "audio"):
                    continue
                out.append({k: s.get(k) for k in
                            ("codec_type", "codec_name", "profile", "pix_fmt",
                             "width", "height", "channels", "channel_layout",
                             "nb_frames", "start_time", "duration")})
            return out

        assert media_streams(off_dest) == media_streams(on_dest)

    def test_duration_faststart_and_keyframes_are_unchanged(self, both):
        media_off, _, off_dest, _ = both["off"]
        media_on, _, on_dest, _ = both["on"]
        a = validate_output(off_dest, FFPROBE, source=media_off)
        b = validate_output(on_dest, FFPROBE, source=media_on)
        assert a.duration_s == b.duration_s
        assert a.faststart is True and b.faststart is True
        assert a.seekable is True and b.seekable is True
        assert a.max_keyframe_gap_s == b.max_keyframe_gap_s
        assert a.video_codec == b.video_codec == "h264"
        assert a.audio_codecs == b.audio_codecs

    def test_embedding_costs_almost_nothing(self, both):
        """Text is tiny. If this ever regressed into re-encoding, it would show."""
        _, _, off_dest, _ = both["off"]
        _, _, on_dest, _ = both["on"]
        grown = os.path.getsize(on_dest) - os.path.getsize(off_dest)
        assert 0 < grown < 64 * 1024, f"embedded tracks added {grown} bytes"


class TestNotAChapterTrack:
    """An MP4 chapter track is a QuickTime `text` track wired to the video track
    via `tref chap`. That is what once made a 300 s conversion report 1811 s and
    turned player skip buttons into chapter jumps. A subtitle track must be an
    ordinary `sbtl` media track and nothing more."""

    def test_no_chapters_are_reported(self, both):
        _, _, dest, _ = both["on"]
        assert ffprobe_json(dest).get("chapters", []) == []

    def test_track_uses_the_subtitle_handler(self, both):
        _, _, dest, _ = both["on"]
        for s in subtitle_streams(dest):
            assert s.get("codec_tag_string") == "tx3g"
            handler = (s.get("tags") or {}).get("handler_name", "")
            assert "Subtitle" in handler, handler

    def test_no_tref_chap_reference_exists(self, both):
        _, _, dest, _ = both["on"]
        with open(dest, "rb") as f:
            data = f.read()
        assert b"tref" not in data, "a track reference box would link it as a chapter"
        assert b"chap" not in data
        assert b"sbtl" in data, "expected a subtitle-handler track"

    def test_chapters_are_still_stripped_when_embedding(self, caps, tmp_path,
                                                        source):
        from app.probe import probe
        media = probe(source, FFPROBE)
        media.chapter_count = 5
        plan = build_command(media, caps, FFMPEG, str(tmp_path / "t.mp4"),
                             embed_subtitles=True)
        assert ("-map_chapters", "-1") in list(zip(plan.argv, plan.argv[1:]))

    def test_validator_still_rejects_a_real_chapter_track(self, both):
        """The embedded-subtitle allowlist must not have loosened the chapter
        rule it sits next to."""
        media, _, dest, _ = both["on"]
        r = validate_output(dest, FFPROBE, source=media)
        assert r.ok and not any("chapter" in p for p in r.problems)


class TestBitmapSubtitlesStillExcluded:
    def test_pgs_source_embeds_nothing(self, tmp_path, caps, source):
        """A bitmap track cannot become mov_text; it must be skipped exactly as
        it is on the WebVTT path, not embedded and not fatal."""
        from app.models import StreamInfo
        media = probe(source, FFPROBE)
        media.streams.append(StreamInfo(index=9, type="subtitle",
                                        codec="hdmv_pgs_subtitle", language="eng"))
        plan = build_command(media, caps, FFMPEG, str(tmp_path / "t.mp4"),
                             embed_subtitles=True)
        assert [e.source_index for e in plan.embedded_subs] == [2, 3]
        assert ("-map", "0:9") not in list(zip(plan.argv, plan.argv[1:]))
        assert any("bitmap" in w for w in plan.warnings)
