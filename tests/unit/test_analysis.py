"""Decision engine: the cheapest valid path to a browser-ready MP4."""
import pytest

from app.analysis import (
    Strategy, analyze, audio_is_web_safe, display_codec, dynamic_range_of,
    video_is_web_safe,
)
from app.command_builder import build_command
from app.ffmpeg_locator import Caps
from app.models import MediaInfo, StreamInfo

FF = "/fake/ffmpeg"
TMP = "/out/.v.avc-tmp-1234.mp4"
CAPS = Caps(arch="arm64", has_vt_h264=True, has_aac_at=True, has_libx264=True,
            vt_constant_quality=True)
CAPS_NO_VT = Caps(arch="x86_64", has_vt_h264=False, has_aac_at=False,
                  has_libx264=True, vt_constant_quality=False)


def vid(codec="h264", pix="yuv420p", profile="High", trc="bt709", depth=8,
        w=1920, h=1080, fps=25.0, index=0):
    return StreamInfo(index=index, type="video", codec=codec, pix_fmt=pix,
                      profile=profile, color_trc=trc, bit_depth=depth,
                      width=w, height=h, avg_fps=fps)


def aud(index=1, codec="aac", profile="LC", ch=2, layout="stereo", lang="eng"):
    return StreamInfo(index=index, type="audio", codec=codec, profile=profile,
                      channels=ch, channel_layout=layout, language=lang)


def sub(index=2, codec="subrip", lang="eng"):
    return StreamInfo(index=index, type="subtitle", codec=codec, language=lang)


def media(*streams, container="matroska", chapters=0, duration=120.0):
    return MediaInfo(path="/in/x.mkv", container=container, duration_s=duration,
                     streams=list(streams), chapter_count=chapters)


def actions(a, kind):
    return [d.action for d in a.decisions if d.kind == kind]


def pairs(argv):
    return list(zip(argv, argv[1:]))


class TestCaseA_Mp4H264Aac:
    """MP4 + H.264 + AAC-LC — already browser compatible. Remux only."""

    def test_strategy_is_remux(self):
        a = analyze(media(vid(), aud(), container="mov,mp4,m4a"), CAPS)
        assert a.strategy is Strategy.REMUX
        assert a.source_browser_ready
        assert a.video_action == "copy"
        assert actions(a, "audio") == ["copy"]
        assert not a.touches_pixels
        assert "disk speed" in a.speed_note
        assert a.blockers == []

    def test_command_copies_both(self):
        m = media(vid(), aud(), container="mov,mp4,m4a")
        plan = build_command(m, CAPS, FF, TMP)
        p = pairs(plan.argv)
        assert ("-c:v", "copy") in p
        assert ("-c:a:0", "copy") in p
        assert "-hwaccel" not in plan.argv       # nothing is decoded
        assert "libx264" not in plan.argv and "h264_videotoolbox" not in plan.argv


class TestCaseB_MkvH264Aac:
    """MKV + H.264 + AAC-LC — container change only."""

    def test_strategy_is_remux(self):
        a = analyze(media(vid(), aud()), CAPS)
        assert a.strategy is Strategy.REMUX
        assert a.video_action == "copy"
        assert actions(a, "audio") == ["copy"]

    def test_no_encoder_in_command(self):
        plan = build_command(media(vid(), aud()), CAPS, FF, TMP)
        assert plan.video_mode == "copy"
        assert plan.audio_modes == ["copy"]
        assert ("-f", "mp4") in pairs(plan.argv)
        assert ("-movflags", "+faststart") in pairs(plan.argv)


class TestCaseC_MkvHevcAac:
    """MKV + HEVC + AAC-LC — re-encode video only, copy audio."""

    def test_strategy_is_video_only(self):
        a = analyze(media(vid(codec="hevc"), aud()), CAPS)
        assert a.strategy is Strategy.VIDEO_ONLY
        assert a.video_action == "transcode"
        assert actions(a, "audio") == ["copy"]
        assert a.touches_pixels
        assert not a.source_browser_ready
        assert any("HEVC" in b for b in a.blockers)

    def test_command_encodes_video_copies_audio(self):
        plan = build_command(media(vid(codec="hevc"), aud()), CAPS, FF, TMP)
        p = pairs(plan.argv)
        assert ("-c:v", "h264_videotoolbox") in p
        assert ("-c:a:0", "copy") in p
        assert ("-hwaccel", "videotoolbox") in p

    def test_10bit_hevc_still_copies_aac(self):
        a = analyze(media(vid(codec="hevc", pix="yuv420p10le", depth=10), aud()), CAPS)
        assert a.strategy is Strategy.VIDEO_ONLY
        assert a.bit_depth == 10


class TestCaseD_MkvHevcEac3Atmos:
    """MKV + HEVC + E-AC-3 Atmos — both streams must be converted."""

    def test_strategy_is_full(self):
        a = analyze(media(vid(codec="hevc", pix="yuv420p10le", depth=10),
                          aud(codec="eac3", profile="Dolby Digital Plus + Dolby Atmos",
                              ch=6, layout="5.1(side)")), CAPS)
        assert a.strategy is Strategy.FULL
        assert a.video_action == "transcode"
        assert actions(a, "audio") == ["transcode"]
        assert any("E-AC-3" in w for w in a.warnings)

    def test_command_converts_both(self):
        m = media(vid(codec="hevc", pix="yuv420p10le", depth=10),
                  aud(codec="eac3", ch=6, layout="5.1(side)", profile=""))
        plan = build_command(m, CAPS, FF, TMP)
        p = pairs(plan.argv)
        assert ("-c:v", "h264_videotoolbox") in p
        assert ("-c:a:0", "aac") in p
        assert ("-profile:a:0", "aac_low") in p
        assert ("-ch_layout:a:0", "5.1") in p


class TestAudioOnlyStrategy:
    """H.264 video that is fine, audio that is not — never touch the pixels."""

    def test_h264_with_ac3(self):
        a = analyze(media(vid(), aud(codec="ac3", profile="", ch=6, layout="5.1")), CAPS)
        assert a.strategy is Strategy.AUDIO_ONLY
        assert a.video_action == "copy"
        assert not a.touches_pixels

    def test_command_copies_video(self):
        plan = build_command(
            media(vid(), aud(codec="ac3", profile="", ch=6, layout="5.1")),
            CAPS, FF, TMP)
        p = pairs(plan.argv)
        assert ("-c:v", "copy") in p
        assert ("-c:a:0", "aac") in p
        assert "-hwaccel" not in plan.argv

    def test_he_aac_forces_audio_only(self):
        a = analyze(media(vid(), aud(profile="HE-AAC", ch=6, layout="5.1")), CAPS)
        assert a.strategy is Strategy.AUDIO_ONLY

    def test_unknown_layout_forces_audio_only(self):
        """Copying it would survive ffprobe but AVFoundation drops the track."""
        a = analyze(media(vid(), aud(ch=6, layout="unknown")), CAPS)
        assert a.strategy is Strategy.AUDIO_ONLY
        assert any("layout" in d.reason for d in a.decisions if d.kind == "audio")


class TestMixedAudio:
    def test_one_copy_one_transcode_is_audio_only(self):
        a = analyze(media(vid(), aud(1, ch=2), aud(2, codec="dts", profile="", ch=6,
                                                   layout="5.1")), CAPS)
        assert a.strategy is Strategy.AUDIO_ONLY
        assert actions(a, "audio") == ["copy", "transcode"]

    def test_command_matches_per_track_decisions(self):
        m = media(vid(), aud(1, ch=2), aud(2, codec="dts", profile="", ch=6,
                                           layout="5.1"))
        plan = build_command(m, CAPS, FF, TMP)
        assert plan.audio_modes == ["copy", "aac"]


class TestCompatibilityPredicates:
    @pytest.mark.parametrize("codec,ok", [
        ("h264", True), ("hevc", False), ("vp9", False), ("av1", False),
        ("mpeg4", False), ("prores", False),
    ])
    def test_video_codecs(self, codec, ok):
        assert video_is_web_safe(vid(codec=codec))[0] is ok

    @pytest.mark.parametrize("profile,ok", [
        ("High", True), ("Main", True), ("Baseline", True),
        ("Constrained Baseline", True), ("High 10", False), ("High 4:2:2", False),
    ])
    def test_h264_profiles(self, profile, ok):
        assert video_is_web_safe(vid(profile=profile))[0] is ok

    def test_hdr_is_not_safe(self):
        ok, why = video_is_web_safe(vid(trc="smpte2084"))
        assert not ok and "HDR" in why

    def test_10bit_is_not_safe(self):
        ok, why = video_is_web_safe(vid(pix="yuv420p10le"))
        assert not ok and "8-bit" in why

    @pytest.mark.parametrize("codec,profile,ok", [
        ("aac", "LC", True), ("aac", "HE-AAC", False), ("aac", "HE-AACv2", False),
        ("aac", "", False), ("ac3", "", False), ("eac3", "", False),
        ("dts", "", False), ("truehd", "", False), ("mp3", "", False),
        ("opus", "", False), ("flac", "", False),
    ])
    def test_audio_codecs(self, codec, profile, ok):
        assert audio_is_web_safe(aud(codec=codec, profile=profile, ch=2))[0] is ok

    def test_more_than_51_not_safe(self):
        ok, why = audio_is_web_safe(aud(ch=8, layout="7.1"))
        assert not ok and "5.1" in why

    def test_dynamic_range_labels(self):
        assert dynamic_range_of(vid(trc="smpte2084")) == "HDR10 (PQ)"
        assert dynamic_range_of(vid(trc="arib-std-b67")) == "HLG"
        assert dynamic_range_of(vid()) == "SDR"

    def test_display_names(self):
        assert display_codec("hevc") == "HEVC"
        assert display_codec("eac3") == "E-AC-3"
        assert display_codec("hdmv_pgs_subtitle") == "PGS"

    def test_container_names_are_recognisable(self):
        from app.analysis import container_name
        assert container_name("mov,mp4,m4a,3gp,3g2,mj2") == "MP4"
        assert container_name("matroska,webm") == "MKV"
        assert container_name("avi") == "AVI"

    def test_audio_descriptions(self):
        a = analyze(media(vid(), aud(profile="HE-AAC", ch=6, layout="5.1")), CAPS)
        assert "HE-AAC" in a.audio_summary and "AAC-HE" not in a.audio_summary
        b = analyze(media(vid(), aud(profile="LC", ch=2)), CAPS)
        assert "AAC-LC stereo" in b.audio_summary


class TestSubtitleDecisions:
    def test_text_extracted_bitmap_skipped(self):
        a = analyze(media(vid(), aud(), sub(2, "subrip"), sub(3, "hdmv_pgs_subtitle")),
                    CAPS)
        acts = actions(a, "subtitle")
        assert acts == ["extract", "skip"]
        assert "SRT" in a.subtitle_summary
        assert any("bitmap" in w for w in a.warnings)

    def test_subtitles_do_not_change_strategy(self):
        a = analyze(media(vid(), aud(), sub()), CAPS)
        assert a.strategy is Strategy.REMUX


class TestReporting:
    def test_summary_fields_present(self):
        a = analyze(media(vid(codec="hevc", pix="yuv420p10le", depth=10),
                          aud(codec="eac3", ch=6, layout="5.1(side)", profile=""),
                          sub(), container="matroska", chapters=6), CAPS)
        assert a.container == "MKV"
        assert a.video_codec == "HEVC"
        assert a.bit_depth == 10
        assert a.dynamic_range == "SDR"
        assert a.resolution == "1920×1080"
        assert "E-AC-3" in a.audio_summary
        assert a.strategy_label.startswith("Full conversion")
        assert any("chapter" in w for w in a.warnings)

    def test_encoder_named_for_transcode(self):
        assert analyze(media(vid(codec="hevc")), CAPS).encoder == "hardware"
        assert analyze(media(vid(codec="hevc")), CAPS_NO_VT).encoder == "software"
        assert analyze(media(vid(codec="hevc")), CAPS,
                       force_software=True).encoder == "software"

    def test_copy_path_names_no_encoder(self):
        assert analyze(media(vid(), aud()), CAPS).encoder == ""

    def test_every_decision_has_a_reason(self):
        a = analyze(media(vid(codec="hevc"), aud(codec="ac3", profile="", ch=6,
                                                 layout="5.1"), sub()), CAPS)
        assert a.decisions
        for d in a.decisions:
            assert d.reason, f"{d.kind} decision missing a reason"

    def test_no_video_is_reported_not_crashed(self):
        a = analyze(media(aud()), CAPS)
        assert "no video" in a.blockers[0]


class TestBuilderUsesEngine:
    def test_builder_attaches_analysis(self):
        plan = build_command(media(vid(), aud()), CAPS, FF, TMP)
        assert plan.analysis is not None
        assert plan.analysis.strategy is Strategy.REMUX

    def test_precomputed_analysis_is_honoured(self):
        m = media(vid(), aud())
        a = analyze(m, CAPS)
        plan = build_command(m, CAPS, FF, TMP, analysis=a)
        assert plan.analysis is a


class TestKeyframeDensityGatesCopying:
    """A stream can be perfectly decodable H.264 and still be unusable as a copy:
    copying preserves the source's keyframe spacing, and a browser can only seek
    to a keyframe. Blu-ray and WEB-DL rips routinely carry a 10s GOP.

    Regression: such a file was copied by the engine and then discarded by the
    validator, because only the validator knew about the limit.
    """

    def test_sparse_keyframes_force_a_re_encode(self):
        m = media(vid(), aud())
        m.max_keyframe_gap_s = 10.0
        a = analyze(m, CAPS)
        assert a.strategy is Strategy.FULL or a.video_action == "transcode"
        assert not a.video_compatible
        assert any("keyframes" in b for b in a.blockers)

    def test_dense_keyframes_still_copy(self):
        m = media(vid(), aud())
        m.max_keyframe_gap_s = 2.0
        a = analyze(m, CAPS)
        assert a.video_action == "copy"
        assert a.strategy is Strategy.REMUX

    def test_unmeasured_keyframes_do_not_block_copying(self):
        m = media(vid(), aud())
        m.max_keyframe_gap_s = None
        assert analyze(m, CAPS).video_action == "copy"

    def test_threshold_is_shared_with_the_validator(self):
        from app.analysis import MAX_KEYFRAME_GAP_S
        import app.validate as v
        assert v.MAX_KEYFRAME_GAP_S is MAX_KEYFRAME_GAP_S, \
            "engine and validator must judge by the same limit"

    def test_exactly_at_the_limit_is_acceptable(self):
        from app.analysis import MAX_KEYFRAME_GAP_S
        m = media(vid(), aud())
        m.max_keyframe_gap_s = MAX_KEYFRAME_GAP_S
        assert analyze(m, CAPS).video_action == "copy"

    def test_reason_is_explained_to_the_user(self):
        m = media(vid(), aud())
        m.max_keyframe_gap_s = 10.0
        a = analyze(m, CAPS)
        reason = next(d.reason for d in a.decisions if d.kind == "video")
        assert "10.0s" in reason and "seeking" in reason

    def test_keyframes_do_not_affect_already_incompatible_video(self):
        m = media(vid(codec="hevc"), aud())
        m.max_keyframe_gap_s = 10.0
        a = analyze(m, CAPS)
        assert a.video_action == "transcode"
        assert any("HEVC" in b for b in a.blockers)
