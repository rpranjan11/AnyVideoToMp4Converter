"""End-to-end conversions with the real bundled ffmpeg, asserted via ffprobe."""
import json
import os

import pytest

from app.analysis import WEB_SAFE_H264_PROFILES
from app.command_builder import build_command
from app.validate import validate_output
from app.destinations import temp_for
from app.ffmpeg_locator import Binaries, detect_caps
from app.models import JobState
from app.probe import ProbeError, probe
from app.runner import FfmpegRunner
from tests.fixtures.generate_fixtures import APOSTROPHE_NAME, FFMPEG, FFPROBE

from tests.integration.harness import RunHarness, ffprobe_json

pytestmark = pytest.mark.integration

BINS = Binaries(ffmpeg=FFMPEG, ffprobe=FFPROBE)


@pytest.fixture(scope="module")
def caps():
    return detect_caps(BINS)


def convert(src: str, tmp_path, caps, force_software=False, keep_chapters=False):
    media = probe(src, FFPROBE)
    dest = str(tmp_path / "out.mp4")
    temp = temp_for(dest, "cafebabe12345678")
    plan = build_command(media, caps, FFMPEG, temp, force_software=force_software,
                         keep_chapters=keep_chapters)
    h = RunHarness()
    runner = FfmpegRunner(plan.argv, media.duration_s, h.on_progress, h.on_exit,
                          stage="tonemapping" if plan.needs_tonemap else "converting")
    runner.start()
    result = h.wait()
    assert result.returncode == 0, f"ffmpeg failed:\n{result.stderr_tail}"
    os.rename(temp, dest)
    return media, plan, h, dest


def codecs(info: dict, kind: str) -> list:
    return [s["codec_name"] for s in info["streams"] if s["codec_type"] == kind]


def test_h264aac_remuxes_fast(fixtures, tmp_path, caps):
    media, plan, h, dest = convert(fixtures["h264aac"], tmp_path, caps)
    assert plan.video_mode == "copy"
    info = ffprobe_json(dest)
    assert codecs(info, "video") == ["h264"]
    assert codecs(info, "audio") == ["aac"]
    src_dur = float(ffprobe_json(fixtures["h264aac"])["format"]["duration"])
    assert abs(float(info["format"]["duration"]) - src_dur) < 0.3
    # remux of an 8s file should be near-instant
    assert h.result.wall_time_s < 5


def test_faststart_moov_before_mdat(fixtures, tmp_path, caps):
    _, _, _, dest = convert(fixtures["h264aac"], tmp_path, caps)
    with open(dest, "rb") as f:
        head = f.read(64 * 1024)
    assert b"moov" in head, "moov atom should be at the front (faststart)"


def test_hevc10_becomes_browser_safe(fixtures, tmp_path, caps):
    media, plan, h, dest = convert(fixtures["hevc10_subs"], tmp_path, caps)
    assert plan.video_mode in ("vt", "x264")
    info = ffprobe_json(dest)
    assert codecs(info, "video") == ["h264"]
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    assert v["pix_fmt"] == "yuv420p"
    assert v["profile"].lower() in WEB_SAFE_H264_PROFILES
    # subtitles go to sidecars, never into the MP4
    assert codecs(info, "subtitle") == []


def test_subtitles_written_as_webvtt_sidecars(fixtures, tmp_path, caps):
    media, plan, _, dest = convert(fixtures["hevc10_subs"], tmp_path, caps)
    assert len(plan.sidecars) == 1
    vtt = plan.sidecars[0].temp
    assert os.path.exists(vtt), "sidecar .vtt should be written in the same pass"
    body = open(vtt, encoding="utf-8").read()
    assert body.startswith("WEBVTT"), body[:60]
    assert "Hello from the fixture" in body
    assert "-->" in body


def test_no_vtt_when_disabled(fixtures, tmp_path, caps):
    media = probe(fixtures["hevc10_subs"], FFPROBE)
    plan = build_command(media, caps, FFMPEG, str(tmp_path / "t.mp4"), write_vtt=False)
    assert plan.sidecars == []
    assert "webvtt" not in plan.argv


def test_no_chapter_track_by_default(fixtures, tmp_path, caps):
    """Regression for the seek bug: the source has 2 chapters; the MP4 must contain
    neither chapters nor the `text`/bin_data chapter track they create."""
    src_info = ffprobe_json(fixtures["hevc10_subs"])
    assert len(src_info.get("chapters", [])) == 2, "fixture should have chapters"

    media, plan, _, dest = convert(fixtures["hevc10_subs"], tmp_path, caps)
    info = ffprobe_json(dest)
    assert info.get("chapters", []) == []
    assert not [s for s in info["streams"] if s["codec_type"] == "data"]
    assert all(s["codec_type"] in ("video", "audio", "subtitle") for s in info["streams"])
    assert any("chapter marker" in w for w in plan.warnings)


def test_keep_chapters_opt_in_restores_them(fixtures, tmp_path, caps):
    _, _, _, dest = convert(fixtures["hevc10_subs"], tmp_path, caps, keep_chapters=True)
    info = ffprobe_json(dest)
    assert len(info.get("chapters", [])) == 2


def test_chapter_track_does_not_inflate_duration(fixtures, tmp_path, caps):
    """A chapter track's tkhd duration comes from the source chapter range, so a
    partial conversion can claim a far longer movie than it contains. ffprobe hides
    this (it reports the format duration); the movie header does not."""
    import subprocess

    # 3s cut of an 8s source that has chapters running to the very end
    short_src = str(tmp_path / "short.mkv")
    subprocess.run([FFMPEG, "-hide_banner", "-v", "error", "-y", "-t", "3",
                    "-i", fixtures["hevc10_subs"], "-map", "0", "-c", "copy", short_src],
                   check=True, timeout=120)

    _, _, _, dest = convert(short_src, tmp_path, caps)
    info = ffprobe_json(dest)
    real = float(info["format"]["duration"])
    assert real < 5.0

    # every track must stay within the media actually written
    for s in info["streams"]:
        d = float(s.get("duration") or 0)
        assert d < real + 2.0, f"{s['codec_type']} track claims {d}s of a {real}s movie"


def test_keyframe_interval_is_bounded(fixtures, tmp_path, caps):
    """Scrubbing granularity: keyframes must land ~2s apart, not 10s (x264 default)
    and not 0.5s (libavcodec default, which just wastes bitrate)."""
    _, _, _, dest = convert(fixtures["hevc10_subs"], tmp_path, caps)
    import subprocess
    r = subprocess.run(
        [FFPROBE, "-v", "error", "-select_streams", "v:0",
         "-show_entries", "packet=pts_time,flags", "-of", "csv=p=0", dest],
        capture_output=True, text=True, timeout=120,
    )
    kf = []
    for line in r.stdout.splitlines():
        parts = line.split(",")
        if len(parts) >= 2 and "K" in parts[1]:
            try:
                kf.append(float(parts[0]))
            except ValueError:
                pass
    assert len(kf) >= 2, "expected multiple keyframes"
    gaps = [kf[i + 1] - kf[i] for i in range(len(kf) - 1)]
    assert max(gaps) <= 4.0, f"keyframe gap too large for smooth scrubbing: {max(gaps)}s"


def test_vp9_webm(fixtures, tmp_path, caps):
    _, plan, _, dest = convert(fixtures["vp9"], tmp_path, caps)
    info = ffprobe_json(dest)
    assert codecs(info, "video") == ["h264"]
    assert codecs(info, "audio") == ["aac"]


def test_prores_mov(fixtures, tmp_path, caps):
    media, plan, _, dest = convert(fixtures["prores"], tmp_path, caps)
    info = ffprobe_json(dest)
    assert codecs(info, "video") == ["h264"]
    assert codecs(info, "audio") == ["aac"]
    if caps.has_aac_at:
        assert plan.audio_modes == ["aac_at"]  # stereo pcm -> hardware AAC


def test_every_audio_track_becomes_aac_lc(fixtures, tmp_path, caps):
    """AC-3/MP3 must be converted, not copied: browsers cannot decode them, and a
    Chromium test showed an E-AC-3-only MP4 decodes 0 audio bytes and self-pauses."""
    media, plan, _, dest = convert(fixtures["multiaudio"], tmp_path, caps)
    info = ffprobe_json(dest)
    auds = [s for s in info["streams"] if s["codec_type"] == "audio"]
    assert len(auds) == 3, "all three tracks must survive"
    assert [a["codec_name"] for a in auds] == ["aac", "aac", "aac"]
    for a in auds:
        assert a.get("profile") == "LC", f"expected AAC-LC, got {a.get('profile')}"
    assert all(m != "copy" for m in plan.audio_modes[1:])
    five_one = auds[1]
    assert five_one["channels"] == 6, "5.1 layout preserved through the transcode"
    assert any("AC3" in w for w in plan.warnings)


def test_side_51_keeps_a_usable_channel_layout(fixtures, tmp_path, caps):
    """Regression: 5.1(side) input produced channel_layout=unknown, which ffprobe
    happily lists but AVFoundation drops — Safari/iOS then play silently."""
    src_layout = ffprobe_json(fixtures["side51"])["streams"][1].get("channel_layout")
    assert "side" in (src_layout or ""), f"fixture should be 5.1(side), got {src_layout}"

    media, plan, _, dest = convert(fixtures["side51"], tmp_path, caps)
    a = next(s for s in ffprobe_json(dest)["streams"] if s["codec_type"] == "audio")
    assert a["codec_name"] == "aac" and a.get("profile") == "LC"
    assert a.get("channel_layout") == "5.1", a.get("channel_layout")
    assert a.get("channels") == 6
    report = validate_output(dest, FFPROBE, media)
    assert report.ok, report.problems


def test_output_passes_web_validation(fixtures, tmp_path, caps):
    for key in ("hevc10_subs", "multiaudio", "vp9", "h264aac"):
        sub_dir = tmp_path / key
        sub_dir.mkdir(parents=True, exist_ok=True)
        media, _, _, dest = convert(fixtures[key], sub_dir, caps)
        report = validate_output(dest, FFPROBE, media)
        assert report.ok, f"{key}: {report.problems}"
        assert report.faststart


def test_validation_rejects_a_non_web_file(fixtures, tmp_path, caps):
    """Sanity-check the gate itself against a deliberately hostile MP4:
    HEVC video + AC-3 audio + moov at the end."""
    import subprocess
    bad = str(tmp_path / "bad.mp4")
    subprocess.run(
        [FFMPEG, "-hide_banner", "-v", "error", "-y", "-i", fixtures["h264aac"],
         "-c:v", "libx265", "-preset", "ultrafast", "-crf", "35",
         "-tag:v", "hvc1", "-c:a", "ac3", bad],
        check=True, timeout=300)
    report = validate_output(bad, FFPROBE)
    assert not report.ok
    joined = " ".join(report.problems)
    assert "H.264" in joined and "AAC" in joined
    assert "moov" in joined, "non-faststart output should be flagged"


def test_cover_art_dropped(fixtures, tmp_path, caps):
    media, plan, _, dest = convert(fixtures["cover"], tmp_path, caps)
    assert plan.video_mode == "copy"  # cover art must not force an encode
    info = ffprobe_json(dest)
    assert codecs(info, "video") == ["h264"]  # exactly one video stream


def test_hdr_is_tonemapped_to_bt709(fixtures, tmp_path, caps):
    media, plan, _, dest = convert(fixtures["hdr"], tmp_path, caps)
    assert media.video_stream.color_trc == "smpte2084"
    assert plan.needs_tonemap
    assert any("HDR" in w for w in plan.warnings)
    info = ffprobe_json(dest)
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    assert v["codec_name"] == "h264"
    assert v["pix_fmt"] == "yuv420p"
    assert v.get("color_transfer") == "bt709"
    assert v.get("color_primaries") == "bt709"


def test_corrupt_file_fails_at_probe(fixtures):
    with pytest.raises(ProbeError) as exc:
        probe(fixtures["corrupt"], FFPROBE)
    assert exc.value.kind == "corrupt"


def test_rotation_preserved_on_remux(fixtures, tmp_path, caps):
    if not fixtures["rotated"]:
        pytest.skip("this ffmpeg lacks -display_rotation")
    media = probe(fixtures["rotated"], FFPROBE)
    assert media.rotation in (90, -90, 270)
    _, plan, _, dest = convert(fixtures["rotated"], tmp_path, caps)
    assert plan.video_mode == "copy"
    out = probe(dest, FFPROBE)
    assert out.rotation in (90, -90, 270)


def test_apostrophe_unicode_filename_end_to_end(fixtures, tmp_path, caps):
    """Full QueueManager pass with the real runner + a hostile filename,
    verifying every UI push stays valid JSON."""
    import shutil
    from app.destinations import TempRegistry
    from app.queue_manager import QueueManager
    from app.settings import Settings

    src = str(tmp_path / APOSTROPHE_NAME)
    shutil.copyfile(fixtures["apostrophe"], src)

    pushes = []
    mgr = QueueManager(
        binaries=BINS, caps=caps,
        settings=Settings(path=str(tmp_path / "s.json")),
        push_fn=pushes.append,
        temp_registry=TempRegistry(str(tmp_path / "r.json")),
    )
    try:
        mgr.mark_ui_ready()
        assert mgr.add_paths([src]) == 1
        mgr.start_queue()
        import time
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            with mgr._lock:
                states = [j.state for j in mgr._jobs.values()]
            if states and all(s == JobState.DONE for s in states):
                break
            time.sleep(0.2)
        with mgr._lock:
            job = next(iter(mgr._jobs.values()))
            assert job.state == JobState.DONE, (job.state, job.error)
            assert os.path.exists(job.dest)
            assert job.dest.endswith(".mp4")
            assert "it's a tëst 🎬 [50%]" in os.path.basename(job.dest)
        # every push must be extractable, parseable JSON
        assert pushes, "expected UI pushes"
        for js in pushes:
            payload = js[js.index("onPush(") + len("onPush("):-1]
            json.loads(payload)
    finally:
        mgr.shutdown(wait_s=2.0)


def test_queue_concurrency_with_real_ffmpeg(fixtures, tmp_path, caps):
    import shutil
    import time
    from app.destinations import TempRegistry
    from app.queue_manager import QueueManager
    from app.settings import Settings

    srcs = []
    for i in range(3):
        p = str(tmp_path / f"in{i}.mp4")
        shutil.copyfile(fixtures["h264aac"], p)
        srcs.append(p)

    settings = Settings(path=str(tmp_path / "s.json"))
    settings.set_concurrency(2)
    mgr = QueueManager(
        binaries=BINS, caps=caps, settings=settings,
        temp_registry=TempRegistry(str(tmp_path / "r.json")),
    )
    try:
        mgr.add_paths(srcs)
        mgr.start_queue()
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            with mgr._lock:
                if len(mgr._jobs) == 3 and all(
                    j.state == JobState.DONE for j in mgr._jobs.values()
                ):
                    break
            time.sleep(0.2)
        with mgr._lock:
            for j in mgr._jobs.values():
                assert j.state == JobState.DONE, (j.name, j.state, j.error)
                assert os.path.exists(j.dest)
    finally:
        mgr.shutdown(wait_s=2.0)
