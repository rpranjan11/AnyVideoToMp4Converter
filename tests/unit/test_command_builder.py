import pytest

from app.analysis import is_aac_lc
from app.command_builder import (
    BuildError, GOP_SECONDS, TONEMAP_VF, build_command, gop_size, vtt_path_for,
)
from app.ffmpeg_locator import Caps
from app.models import MediaInfo, StreamInfo

FF = "/fake/ffmpeg"
TMP = "/out/.video.avc-tmp-12345678.mp4"

CAPS_AS = Caps(arch="arm64", has_vt_h264=True, has_aac_at=True,
               has_libx264=True, vt_constant_quality=True)
CAPS_INTEL_VT = Caps(arch="x86_64", has_vt_h264=True, has_aac_at=True,
                     has_libx264=True, vt_constant_quality=False)
CAPS_NO_VT = Caps(arch="x86_64", has_vt_h264=False, has_aac_at=False,
                  has_libx264=True, vt_constant_quality=False)


def vid(index=0, codec="h264", pix="yuv420p", trc="bt709", width=1920, height=1080,
        fps=30.0, attached=False, primaries="bt709", space="bt709", profile="High"):
    return StreamInfo(index=index, type="video", codec=codec, pix_fmt=pix,
                      color_trc=trc, color_primaries=primaries, color_space=space,
                      width=width, height=height, avg_fps=fps, is_attached_pic=attached,
                      profile=profile, bit_depth=10 if "10" in pix else 8)


def aud(index, codec="aac", channels=2, layout="stereo", profile="LC"):
    return StreamInfo(index=index, type="audio", codec=codec, channels=channels,
                      channel_layout=layout, profile=profile)


def sub(index, codec="subrip", language="eng", default=False):
    return StreamInfo(index=index, type="subtitle", codec=codec, language=language,
                      is_default=default)


def media(*streams, path="/in/video.mkv", duration=120.0, chapters=0):
    return MediaInfo(path=path, duration_s=duration, streams=list(streams),
                     chapter_count=chapters)


def pairs(argv):
    return list(zip(argv, argv[1:]))


class TestRemux:
    def test_h264_aaclc_remuxes(self):
        plan = build_command(media(vid(), aud(1)), CAPS_AS, FF, TMP)
        assert plan.video_mode == "copy"
        p = pairs(plan.argv)
        assert ("-c:v", "copy") in p
        assert "-hwaccel" not in plan.argv
        assert ("-c:a:0", "copy") in p
        assert ("-map", "0:0") in p and ("-map", "0:1") in p
        assert ("-map_metadata", "0") in p
        assert ("-movflags", "+faststart") in p
        assert ("-f", "mp4") in p
        assert "-nostats" in plan.argv and ("-progress", "pipe:1") in p

    def test_web_unsafe_h264_profile_is_reencoded(self):
        """High 10 / 4:2:2 H.264 is not browser-decodable."""
        plan = build_command(media(vid(profile="High 10", pix="yuv420p10le")),
                             CAPS_AS, FF, TMP)
        assert plan.video_mode == "vt"

    def test_hdr_h264_is_not_remuxable(self):
        plan = build_command(media(vid(trc="smpte2084")), CAPS_AS, FF, TMP)
        assert plan.video_mode == "vt" and plan.needs_tonemap


class TestEncode:
    def test_hevc_uses_videotoolbox_with_hw_decode(self):
        plan = build_command(media(vid(codec="hevc"), aud(1)), CAPS_AS, FF, TMP)
        assert plan.video_mode == "vt"
        p = pairs(plan.argv)
        assert ("-hwaccel", "videotoolbox") in p
        assert ("-c:v", "h264_videotoolbox") in p
        assert ("-q:v", "65") in p
        assert ("-profile:v", "high") in p
        assert plan.argv.index("-hwaccel") < plan.argv.index("-i")

    def test_x264_fallback_is_web_safe(self):
        plan = build_command(media(vid(codec="hevc")), CAPS_NO_VT, FF, TMP)
        p = pairs(plan.argv)
        assert plan.video_mode == "x264"
        assert ("-c:v", "libx264") in p
        assert ("-profile:v", "high") in p
        assert ("-pix_fmt", "yuv420p") in p

    def test_hdr_tonemapped_for_browsers(self):
        plan = build_command(
            media(vid(codec="hevc", pix="yuv420p10le", trc="smpte2084",
                      primaries="bt2020", space="bt2020nc")), CAPS_AS, FF, TMP)
        p = pairs(plan.argv)
        assert ("-vf", TONEMAP_VF) in p
        assert ("-color_primaries", "bt709") in p
        assert plan.needs_tonemap
        assert any("HDR" in w for w in plan.warnings)

    def test_10bit_sdr_gets_yuv420p(self):
        plan = build_command(media(vid(codec="hevc", pix="yuv420p10le")), CAPS_AS, FF, TMP)
        assert ("-vf", "format=yuv420p") in pairs(plan.argv)

    def test_intel_vt_bitrate_ladder(self):
        plan = build_command(media(vid(codec="hevc", width=1920)), CAPS_INTEL_VT, FF, TMP)
        assert ("-b:v", "7000000") in pairs(plan.argv)
        assert "-q:v" not in plan.argv


class TestAudioAlwaysAacLc:
    """Browsers cannot decode AC-3/E-AC-3/DTS/TrueHD; measured in Chromium, an
    E-AC-3-only MP4 decodes 0 audio bytes and the element pauses itself."""

    @pytest.mark.parametrize("codec", ["ac3", "eac3", "dts", "truehd", "flac",
                                       "opus", "vorbis", "pcm_s16le", "mp3", "alac"])
    def test_hostile_codecs_are_never_copied(self, codec):
        plan = build_command(media(vid(), aud(1, codec, 6, profile="")),
                             CAPS_AS, FF, TMP)
        assert plan.audio_modes == ["aac"]
        p = pairs(plan.argv)
        assert ("-c:a:0", "aac") in p
        assert ("-profile:a:0", "aac_low") in p
        assert ("-c:a:0", "copy") not in p

    def test_ac3_warning_names_the_codec(self):
        plan = build_command(media(vid(), aud(1, "eac3", 6, profile="")),
                             CAPS_AS, FF, TMP)
        assert any("EAC3" in w and "AAC-LC" in w for w in plan.warnings)

    def test_aac_lc_is_copied(self):
        plan = build_command(media(vid(), aud(1, "aac", 2, profile="LC")),
                             CAPS_AS, FF, TMP)
        assert plan.audio_modes == ["copy"]

    def test_he_aac_is_reencoded_to_lc(self):
        plan = build_command(media(vid(), aud(1, "aac", 6, profile="HE-AAC")),
                             CAPS_AS, FF, TMP)
        assert plan.audio_modes == ["aac"]
        assert ("-profile:a:0", "aac_low") in pairs(plan.argv)

    def test_unknown_aac_profile_is_reencoded(self):
        plan = build_command(media(vid(), aud(1, "aac", 2, profile="")),
                             CAPS_AS, FF, TMP)
        assert plan.audio_modes == ["aac_at"]   # stereo -> Apple encoder, still LC

    def test_stereo_uses_hardware_aac(self):
        plan = build_command(media(vid(), aud(1, "eac3", 2, profile="")),
                             CAPS_AS, FF, TMP)
        assert plan.audio_modes == ["aac_at"]
        assert ("-b:a:0", "160k") in pairs(plan.argv)

    def test_above_51_is_downmixed(self):
        plan = build_command(media(vid(), aud(1, "truehd", 8, profile="")),
                             CAPS_AS, FF, TMP)
        assert ("-ch_layout:a:0", "5.1") in pairs(plan.argv)
        assert ("-b:a:0", "320k") in pairs(plan.argv)
        assert any("downmix" in w for w in plan.warnings)


class TestChannelLayout:
    """A non-standard input layout (e.g. E-AC-3's 5.1(side)) encoded without a
    pinned output layout yields channel_layout=unknown. ffprobe still lists the
    track, but AVFoundation does not expose it — Safari and iOS play silently."""

    @pytest.mark.parametrize("channels,layout", [
        (1, "mono"), (2, "stereo"), (3, "3.0"), (4, "4.0"), (5, "5.0"),
        (6, "5.1"), (8, "5.1"),
    ])
    def test_standard_layout_is_pinned(self, channels, layout):
        plan = build_command(media(vid(), aud(1, "eac3", channels, profile="")),
                             CAPS_NO_VT, FF, TMP)
        assert (f"-ch_layout:a:0", layout) in pairs(plan.argv)

    def test_side_layout_is_normalised(self):
        plan = build_command(
            media(vid(), aud(1, "eac3", 6, layout="5.1(side)", profile="")),
            CAPS_AS, FF, TMP)
        assert ("-ch_layout:a:0", "5.1") in pairs(plan.argv)

    def test_hardware_stereo_path_also_pinned(self):
        plan = build_command(media(vid(), aud(1, "ac3", 2, profile="")),
                             CAPS_AS, FF, TMP)
        assert plan.audio_modes == ["aac_at"]
        assert ("-ch_layout:a:0", "stereo") in pairs(plan.argv)

    def test_copied_track_gets_no_layout_flag(self):
        plan = build_command(media(vid(), aud(1, "aac", 2, profile="LC")),
                             CAPS_AS, FF, TMP)
        assert "-ch_layout:a:0" not in plan.argv

    def test_each_track_gets_its_own_layout(self):
        plan = build_command(
            media(vid(), aud(1, "ac3", 2, profile=""), aud(2, "dts", 6, profile="")),
            CAPS_AS, FF, TMP)
        p = pairs(plan.argv)
        assert ("-ch_layout:a:0", "stereo") in p
        assert ("-ch_layout:a:1", "5.1") in p

    def test_multiple_tracks_each_land_on_aac(self):
        plan = build_command(
            media(vid(), aud(1, "aac", 2, profile="LC"), aud(2, "ac3", 6, profile=""),
                  aud(3, "dts", 6, profile="")), CAPS_AS, FF, TMP)
        assert plan.audio_modes == ["copy", "aac", "aac"]
        p = pairs(plan.argv)
        assert ("-c:a:1", "aac") in p and ("-c:a:2", "aac") in p

    def test_no_audio_warns(self):
        plan = build_command(media(vid()), CAPS_AS, FF, TMP)
        assert plan.audio_modes == []
        assert any("no audio" in w for w in plan.warnings)

    def test_is_aac_lc_helper(self):
        assert is_aac_lc(aud(0, "aac", 2, profile="LC"))
        assert not is_aac_lc(aud(0, "aac", 2, profile="HE-AAC"))
        assert not is_aac_lc(aud(0, "aac", 2, profile="HE-AACv2"))
        assert not is_aac_lc(aud(0, "aac", 2, profile=""))
        assert not is_aac_lc(aud(0, "ac3", 6, profile="LC"))


class TestWebVttSubtitles:
    def test_text_subs_become_vtt_sidecars_not_embedded(self):
        plan = build_command(media(vid(), aud(1), sub(2, "subrip", "eng"),
                                   sub(3, "ass", "fra")), CAPS_AS, FF, TMP)
        assert "mov_text" not in plan.argv
        assert plan.subtitle_modes == ["webvtt", "webvtt"]
        assert len(plan.sidecars) == 2
        p = pairs(plan.argv)
        assert ("-c:s", "webvtt") in p
        assert ("-f", "webvtt") in p
        assert plan.sidecars[0].temp.endswith(".eng.vtt")
        assert plan.sidecars[1].temp.endswith(".fra.vtt")
        # each sidecar is its own output, mapped from its own stream
        assert ("-map", "0:2") in p and ("-map", "0:3") in p

    def test_same_language_twice_is_numbered(self):
        plan = build_command(media(vid(), sub(1, "subrip", "eng"),
                                   sub(2, "subrip", "eng")), CAPS_AS, FF, TMP)
        assert plan.sidecars[0].temp.endswith(".eng.vtt")
        assert plan.sidecars[1].temp.endswith(".eng.2.vtt")

    def test_bitmap_subs_skipped_with_warning(self):
        plan = build_command(media(vid(), sub(1, "hdmv_pgs_subtitle")), CAPS_AS, FF, TMP)
        assert plan.sidecars == []
        assert any("bitmap" in w for w in plan.warnings)

    def test_write_vtt_disabled(self):
        plan = build_command(media(vid(), sub(1, "subrip")), CAPS_AS, FF, TMP,
                             write_vtt=False)
        assert plan.sidecars == []
        assert "webvtt" not in plan.argv

    def test_vtt_path_naming(self):
        assert vtt_path_for("/m/Show.mp4", 0, "eng") == "/m/Show.eng.vtt"
        assert vtt_path_for("/m/Show.mp4", 1, "eng") == "/m/Show.eng.2.vtt"
        assert vtt_path_for("/m/Show.mp4", 0, "") == "/m/Show.und.vtt"

    def test_mp4_output_precedes_sidecar_outputs(self):
        plan = build_command(media(vid(), sub(1, "subrip")), CAPS_AS, FF, TMP)
        assert plan.argv.index(TMP) < plan.argv.index(plan.sidecars[0].temp)


class TestStreamSelection:
    def test_attached_pic_not_mapped(self):
        plan = build_command(media(vid(0), aud(1), vid(index=2, codec="mjpeg",
                                                       attached=True)),
                             CAPS_AS, FF, TMP)
        assert ("-map", "0:2") not in pairs(plan.argv)
        assert plan.video_mode == "copy"

    def test_extra_video_dropped(self):
        plan = build_command(media(vid(0), vid(1)), CAPS_AS, FF, TMP)
        assert ("-map", "0:1") not in pairs(plan.argv)
        assert any("extra video" in w for w in plan.warnings)

    def test_no_video_raises(self):
        with pytest.raises(BuildError):
            build_command(media(aud(0)), CAPS_AS, FF, TMP)


class TestChapters:
    def test_chapters_dropped_by_default(self):
        plan = build_command(media(vid(codec="hevc"), chapters=6), CAPS_AS, FF, TMP)
        assert ("-map_chapters", "-1") in pairs(plan.argv)
        assert any("chapter marker" in w for w in plan.warnings)

    def test_keep_chapters_opt_in(self):
        plan = build_command(media(vid(), chapters=6), CAPS_AS, FF, TMP,
                             keep_chapters=True)
        assert ("-map_chapters", "0") in pairs(plan.argv)

    def test_no_warning_without_chapters(self):
        plan = build_command(media(vid(), chapters=0), CAPS_AS, FF, TMP)
        assert not any("chapter" in w for w in plan.warnings)


class TestGop:
    def test_gop_two_seconds(self):
        assert gop_size(vid(fps=25.0)) == 50
        assert gop_size(vid(fps=24000 / 1001)) == 48
        assert gop_size(vid(fps=60.0)) == 120

    def test_gop_fallback_on_absurd_fps(self):
        assert gop_size(vid(fps=0.0)) == round(30 * GOP_SECONDS)
        assert gop_size(vid(fps=100000.0)) == round(30 * GOP_SECONDS)

    def test_encode_paths_set_gop(self):
        for caps in (CAPS_AS, CAPS_INTEL_VT, CAPS_NO_VT):
            plan = build_command(media(vid(codec="hevc", fps=25.0)), caps, FF, TMP)
            assert ("-g", "50") in pairs(plan.argv)

    def test_x264_sets_keyint_min(self):
        plan = build_command(media(vid(codec="hevc", fps=25.0)), CAPS_AS, FF, TMP,
                             force_software=True)
        assert ("-keyint_min", "25") in pairs(plan.argv)

    def test_remux_has_no_gop(self):
        plan = build_command(media(vid(), aud(1)), CAPS_AS, FF, TMP)
        assert "-g" not in plan.argv


class TestSummary:
    def test_remux_summary(self):
        plan = build_command(media(vid(), aud(1), aud(2, "dts", 6, profile="")),
                             CAPS_AS, FF, TMP)
        assert plan.summary == "Remux video · copy 1, 1 → AAC-LC"

    def test_encode_summary_with_vtt(self):
        plan = build_command(media(vid(codec="hevc"), aud(1), sub(2)), CAPS_AS, FF, TMP)
        assert plan.summary == "Encode video (hardware) · copy audio · 1 WebVTT subtitle"
