"""Output compliance gate — every rule here maps to a real HTML5 failure."""
import json
import struct

import pytest

from app.models import MediaInfo
from app.validate import validate_output

FFPROBE = "/fake/ffprobe"


def build_mp4(tmp_path, moov_first=True, name="out.mp4"):
    """Minimal but structurally walkable MP4: ftyp + moov/mdat in a chosen order."""
    def box(typ, payload=b""):
        return struct.pack(">I4s", 8 + len(payload), typ) + payload

    ftyp = box(b"ftyp", b"isom" + b"\x00" * 8)
    moov = box(b"moov", b"\x00" * 64)
    mdat = box(b"mdat", b"\x00" * 512)
    p = tmp_path / name
    p.write_bytes(ftyp + (moov + mdat if moov_first else mdat + moov))
    return str(p)


def ok_probe(**over):
    info = {
        "format": {"duration": "120.0"},
        "streams": [
            {"codec_type": "video", "codec_name": "h264", "pix_fmt": "yuv420p",
             "profile": "High", "nb_frames": "3000", "start_time": "0.000000"},
            {"codec_type": "audio", "codec_name": "aac", "profile": "LC",
             "channels": 2, "channel_layout": "stereo", "start_time": "0.000000"},
        ],
        "chapters": [],
    }
    info.update(over)
    return info


def test_unknown_channel_layout_rejected(tmp_path, patched):
    """A 5.1(side) source encoded without a pinned layout yields
    channel_layout=unknown; ffprobe still lists the track but AVFoundation hides
    it, so Safari/iOS play the file with no sound."""
    patched["info"] = ok_probe(streams=[
        {"codec_type": "video", "codec_name": "h264", "pix_fmt": "yuv420p",
         "profile": "High", "nb_frames": "10", "start_time": "0"},
        {"codec_type": "audio", "codec_name": "aac", "profile": "LC",
         "channels": 6, "channel_layout": "unknown"}])
    r = validate_output(build_mp4(tmp_path), FFPROBE)
    assert any("channel layout" in p and "silently" in p for p in r.problems)


def test_missing_channel_layout_rejected(tmp_path, patched):
    patched["info"] = ok_probe(streams=[
        {"codec_type": "video", "codec_name": "h264", "pix_fmt": "yuv420p",
         "profile": "High", "nb_frames": "10", "start_time": "0"},
        {"codec_type": "audio", "codec_name": "aac", "profile": "LC",
         "channels": 6}])
    r = validate_output(build_mp4(tmp_path), FFPROBE)
    assert any("channel layout" in p for p in r.problems)


def test_standard_layout_accepted(tmp_path, patched):
    patched["info"] = ok_probe(streams=[
        {"codec_type": "video", "codec_name": "h264", "pix_fmt": "yuv420p",
         "profile": "High", "nb_frames": "10", "start_time": "0"},
        {"codec_type": "audio", "codec_name": "aac", "profile": "LC",
         "channels": 6, "channel_layout": "5.1"}])
    r = validate_output(build_mp4(tmp_path), FFPROBE)
    assert r.ok, r.problems


@pytest.fixture
def patched(monkeypatch):
    """Let each test supply the ffprobe JSON and the keyframe timeline."""
    state = {
        "info": ok_probe(),
        # healthy default: a keyframe every 2s across the scanned window
        "keyframes": [i * 2.0 for i in range(46)],
    }

    def fake_probe(path, ffprobe_path, timeout=120.0):
        if isinstance(state["info"], Exception):
            raise state["info"]
        return state["info"]

    def fake_scan(path, ffprobe_path, seconds=90, timeout=120.0):
        return list(state["keyframes"])

    monkeypatch.setattr("app.validate.probe_output", fake_probe)
    monkeypatch.setattr("app.validate.scan_keyframes", fake_scan)
    return state


class TestSeekVerification:
    """Browsers can only seek to a keyframe, so keyframe spacing is what makes
    the scrubber feel instant."""

    def test_two_second_keyframes_are_seekable(self, tmp_path, patched):
        r = validate_output(build_mp4(tmp_path), FFPROBE)
        assert r.ok, r.problems
        assert r.seekable
        assert r.max_keyframe_gap_s == pytest.approx(2.0)
        assert r.keyframes_seen == 46

    def test_sparse_keyframes_rejected(self, tmp_path, patched):
        patched["keyframes"] = [0.0, 10.5, 21.0, 42.0]
        r = validate_output(build_mp4(tmp_path), FFPROBE)
        assert not r.ok
        assert any("scrubbing" in p for p in r.problems)
        assert not r.seekable

    def test_single_keyframe_in_long_file_rejected(self, tmp_path, patched):
        patched["keyframes"] = [0.0]
        r = validate_output(build_mp4(tmp_path), FFPROBE)
        assert any("cannot be seeked" in p for p in r.problems)

    def test_short_clip_with_one_keyframe_is_fine(self, tmp_path, patched):
        patched["info"] = ok_probe(format={"duration": "3.0"})
        patched["keyframes"] = [0.0]
        r = validate_output(build_mp4(tmp_path), FFPROBE)
        assert r.ok, r.problems
        assert r.seekable

    def test_report_lines_shape(self, tmp_path, patched):
        r = validate_output(build_mp4(tmp_path), FFPROBE)
        lines = r.report_lines()
        assert all(ok for ok, _ in lines), lines
        text = " | ".join(t for _, t in lines)
        assert "Browser compatible" in text
        assert "Fast start" in text
        assert "Seeking verified" in text
        assert "H.264" in text
        assert "AAC-LC" in text
        assert "Progressive download ready" in text

    def test_report_lines_flag_failures(self, tmp_path, patched):
        patched["info"] = ok_probe(streams=[
            {"codec_type": "video", "codec_name": "hevc", "pix_fmt": "yuv420p",
             "profile": "Main", "nb_frames": "10", "start_time": "0"},
            {"codec_type": "audio", "codec_name": "ac3", "channels": 6,
             "channel_layout": "5.1"}])
        r = validate_output(build_mp4(tmp_path), FFPROBE)
        lines = dict((t, ok) for ok, t in r.report_lines())
        assert not lines["Browser compatible"]
        assert not any(ok for t, ok in lines.items() if t.startswith("H.264"))


def test_clean_output_passes(tmp_path, patched):
    r = validate_output(build_mp4(tmp_path), FFPROBE)
    assert r.ok, r.problems
    assert r.faststart
    assert r.duration_s == 120.0


def test_large_moov_is_still_found(tmp_path, patched):
    """Regression: a 6-hour programme's moov is tens of MB. An earlier byte-capped
    scan stopped before reaching mdat and rejected a perfectly good file as
    'MP4 structure unreadable'."""
    def box(typ, payload):
        return struct.pack(">I4s", 8 + len(payload), typ) + payload

    big_moov = box(b"moov", b"\x00" * (12 * 1024 * 1024))
    p = tmp_path / "bigmoov.mp4"
    p.write_bytes(box(b"ftyp", b"isom" + b"\x00" * 8) + big_moov
                  + box(b"mdat", b"\x00" * 4096))
    r = validate_output(str(p), FFPROBE)
    assert r.faststart
    assert not any("unreadable" in x for x in r.problems), r.problems


def test_64bit_box_size_is_handled(tmp_path, patched):
    """Files over 4GiB use the 64-bit largesize form for mdat."""
    def box(typ, payload):
        return struct.pack(">I4s", 8 + len(payload), typ) + payload

    payload = b"\x00" * 2048
    mdat64 = struct.pack(">I4sQ", 1, b"mdat", 16 + len(payload)) + payload
    p = tmp_path / "big64.mp4"
    p.write_bytes(box(b"ftyp", b"isom" + b"\x00" * 8) + box(b"moov", b"\x00" * 64) + mdat64)
    r = validate_output(str(p), FFPROBE)
    assert r.faststart
    assert not any("unreadable" in x for x in r.problems), r.problems


def test_moov_after_mdat_rejected(tmp_path, patched):
    r = validate_output(build_mp4(tmp_path, moov_first=False), FFPROBE)
    assert not r.ok
    assert any("moov" in p and "front" in p for p in r.problems)


def test_non_h264_video_rejected(tmp_path, patched):
    patched["info"] = ok_probe(streams=[
        {"codec_type": "video", "codec_name": "hevc", "pix_fmt": "yuv420p",
         "profile": "Main", "nb_frames": "10", "start_time": "0"}])
    r = validate_output(build_mp4(tmp_path), FFPROBE)
    assert any("H.264" in p for p in r.problems)


def test_10bit_pixel_format_rejected(tmp_path, patched):
    patched["info"] = ok_probe(streams=[
        {"codec_type": "video", "codec_name": "h264", "pix_fmt": "yuv420p10le",
         "profile": "High 10", "nb_frames": "10", "start_time": "0"}])
    r = validate_output(build_mp4(tmp_path), FFPROBE)
    assert any("4:2:0" in p for p in r.problems)
    assert any("profile" in p for p in r.problems)


@pytest.mark.parametrize("codec", ["ac3", "eac3", "dts", "truehd", "opus"])
def test_non_aac_audio_rejected(tmp_path, patched, codec):
    patched["info"] = ok_probe(streams=[
        {"codec_type": "video", "codec_name": "h264", "pix_fmt": "yuv420p",
         "profile": "High", "nb_frames": "10", "start_time": "0"},
        {"codec_type": "audio", "codec_name": codec, "channels": 6}])
    r = validate_output(build_mp4(tmp_path), FFPROBE)
    assert any("browsers need AAC" in p for p in r.problems)


def test_he_aac_rejected(tmp_path, patched):
    patched["info"] = ok_probe(streams=[
        {"codec_type": "video", "codec_name": "h264", "pix_fmt": "yuv420p",
         "profile": "High", "nb_frames": "10", "start_time": "0"},
        {"codec_type": "audio", "codec_name": "aac", "profile": "HE-AAC",
         "channels": 6}])
    r = validate_output(build_mp4(tmp_path), FFPROBE)
    assert any("not AAC-LC" in p for p in r.problems)


def test_chapter_track_rejected(tmp_path, patched):
    patched["info"] = ok_probe(chapters=[{"id": 0}])
    r = validate_output(build_mp4(tmp_path), FFPROBE)
    assert any("chapter" in p for p in r.problems)


def test_data_track_rejected(tmp_path, patched):
    info = ok_probe()
    info["streams"].append({"codec_type": "data", "codec_name": "bin_data"})
    patched["info"] = info
    r = validate_output(build_mp4(tmp_path), FFPROBE)
    assert any("non-media track" in p for p in r.problems)


def test_missing_frame_index_rejected(tmp_path, patched):
    patched["info"] = ok_probe(streams=[
        {"codec_type": "video", "codec_name": "h264", "pix_fmt": "yuv420p",
         "profile": "High", "nb_frames": "0", "start_time": "0"}])
    r = validate_output(build_mp4(tmp_path), FFPROBE)
    assert any("frame index" in p for p in r.problems)


def test_duration_mismatch_rejected(tmp_path, patched):
    src = MediaInfo(path="/in.mkv", duration_s=600.0)
    r = validate_output(build_mp4(tmp_path), FFPROBE, src)
    assert any("duration mismatch" in p for p in r.problems)


def test_duration_within_tolerance_passes(tmp_path, patched):
    src = MediaInfo(path="/in.mkv", duration_s=120.5)
    r = validate_output(build_mp4(tmp_path), FFPROBE, src)
    assert r.ok, r.problems


def test_zero_duration_rejected(tmp_path, patched):
    patched["info"] = ok_probe(format={"duration": "0"})
    r = validate_output(build_mp4(tmp_path), FFPROBE)
    assert any("zero" in p for p in r.problems)


def test_absurd_start_time_rejected(tmp_path, patched):
    patched["info"] = ok_probe(streams=[
        {"codec_type": "video", "codec_name": "h264", "pix_fmt": "yuv420p",
         "profile": "High", "nb_frames": "10", "start_time": "45.0"}])
    r = validate_output(build_mp4(tmp_path), FFPROBE)
    assert any("start_time" in p for p in r.problems)


def test_unreadable_output_rejected(tmp_path, patched):
    patched["info"] = ValueError("moov atom not found")
    r = validate_output(build_mp4(tmp_path), FFPROBE)
    assert any("not a readable MP4" in p for p in r.problems)


def test_missing_file_rejected(tmp_path, patched):
    r = validate_output(str(tmp_path / "nope.mp4"), FFPROBE)
    assert any("missing or empty" in p for p in r.problems)


def test_no_ffprobe_does_not_block(tmp_path, patched):
    r = validate_output(build_mp4(tmp_path), None)
    assert r.ok
