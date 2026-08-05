from app.runner import parse_progress_block


def block(**kv):
    base = {
        "frame": "720", "fps": "143.5", "total_size": "5242880",
        "out_time_us": "30000000", "speed": "4.78x", "progress": "continue",
    }
    base.update(kv)
    return base


def test_normal_block():
    p = parse_progress_block(block(), duration_s=120.0, elapsed_s=6.3, stage="converting")
    assert p.percent == 25.0
    assert p.out_time_s == 30.0
    assert p.fps == 143.5
    assert p.speed_x == 4.78
    assert p.total_size == 5242880
    assert abs(p.eta_s - (90.0 / 4.78)) < 0.01
    assert p.elapsed_s == 6.3
    assert p.stage == "converting"


def test_na_speed_early_in_run():
    p = parse_progress_block(block(speed="N/A", fps="0.0"), 120.0, 0.5, "converting")
    assert p.speed_x == 0.0
    assert p.eta_s is None
    assert p.percent == 25.0


def test_negative_out_time_clamped():
    p = parse_progress_block(block(out_time_us="-9223372036854775808"), 120.0, 0.1, "converting")
    assert p.out_time_s == 0.0


def test_unknown_duration_gives_indeterminate():
    p = parse_progress_block(block(), None, 3.0, "converting")
    assert p.percent is None
    assert p.eta_s is None
    assert p.out_time_s == 30.0


def test_out_time_ms_fallback():
    b = block()
    del b["out_time_us"]
    b["out_time_ms"] = "30000000"  # ffmpeg quirk: out_time_ms is microseconds
    p = parse_progress_block(b, 120.0, 1.0, "converting")
    assert p.out_time_s == 30.0


def test_percent_capped_below_100_while_running():
    p = parse_progress_block(block(out_time_us="130000000"), 120.0, 30.0, "converting")
    assert p.percent == 99.9


class TestInstantaneousRates:
    """ffmpeg's speed=/fps= are cumulative over wall-clock since process start, so
    a pause depresses them long after throughput has recovered. Measured: real
    throughput 11.85x before a 15s pause, 11.87x after; ffmpeg reported 11.70x
    then 6.92x. The caller's windowed measurement must win."""

    def test_caller_speed_overrides_ffmpeg(self):
        p = parse_progress_block(block(speed="6.92x"), 1000.0, 30.0, "converting",
                                 speed_x=11.87, fps=280.0)
        assert p.speed_x == 11.87
        assert p.fps == 280.0

    def test_eta_uses_caller_speed(self):
        p = parse_progress_block(block(out_time_us="100000000", speed="2.0x"),
                                 1000.0, 30.0, "converting", speed_x=10.0)
        assert abs(p.eta_s - (900.0 / 10.0)) < 0.01

    def test_falls_back_to_ffmpeg_before_window_fills(self):
        p = parse_progress_block(block(speed="4.78x", fps="143.5"), 120.0, 1.0,
                                 "converting", speed_x=None, fps=None)
        assert p.speed_x == 4.78
        assert p.fps == 143.5


def test_garbage_values_do_not_crash():
    p = parse_progress_block(
        {"fps": "garbage", "speed": "", "out_time_us": "N/A", "progress": "continue"},
        60.0, 0.0, "converting")
    assert p.percent == 0.0
    assert p.fps == 0.0
