"""Windowed speed/fps measurement inside FfmpegRunner (no ffmpeg involved)."""
from app.runner import SPEED_WINDOW_S, FfmpegRunner


def make_runner():
    return FfmpegRunner(["/fake/ffmpeg"], 1000.0, lambda p: None, lambda r: None)


def feed(runner, samples):
    """samples: list of (elapsed_running_s, out_time_s, frame)."""
    out = []
    for elapsed, out_time, frame in samples:
        runner.elapsed_s = lambda e=elapsed: e     # pretend the clock advanced
        out.append(runner._windowed_rates(out_time, frame))
    return out


def test_steady_state_speed_and_fps():
    r = make_runner()
    # 12x throughput at 300 fps
    samples = [(t, t * 12.0, t * 300.0) for t in (0.0, 1.0, 2.0, 3.0, 4.0)]
    rates = feed(r, samples)
    speed, fps = rates[-1]
    assert abs(speed - 12.0) < 0.01
    assert abs(fps - 300.0) < 0.5


def test_needs_a_minimum_window():
    r = make_runner()
    assert feed(r, [(0.0, 0.0, 0.0)])[-1] == (None, None)
    assert feed(r, [(0.2, 2.4, 60.0)])[-1] == (None, None)   # < 0.75s of data


def test_pause_gap_does_not_depress_speed():
    """elapsed_s() excludes paused time, so the samples either side of a pause are
    adjacent in running-time and the measured rate stays truthful."""
    r = make_runner()
    before = [(t, t * 12.0, t * 300.0) for t in (0.0, 1.0, 2.0, 3.0)]
    feed(r, before)
    # 15s wall-clock pause happens here; running clock only advances 0.5s
    after = [(3.5 + t, (3.5 + t) * 12.0, (3.5 + t) * 300.0) for t in (0.0, 1.0, 2.0)]
    rates = feed(r, after)
    speed, fps = rates[-1]
    assert abs(speed - 12.0) < 0.01, "pause must not appear as a slowdown"
    assert abs(fps - 300.0) < 0.5


def test_window_is_bounded():
    r = make_runner()
    slow = [(t, t * 2.0, t * 50.0) for t in range(0, 10)]
    feed(r, slow)
    # throughput jumps to 20x; after a full window the old slow samples are gone
    fast = [(10.0 + t, 18.0 + (10.0 + t) * 20.0, 0.0)
            for t in range(0, int(SPEED_WINDOW_S) + 2)]
    speed, _ = feed(r, fast)[-1]
    assert speed > 15.0


def test_frame_counter_reset_does_not_produce_negative_fps():
    r = make_runner()
    feed(r, [(0.0, 0.0, 500.0), (1.0, 12.0, 400.0), (2.0, 24.0, 300.0)])
    _, fps = feed(r, [(3.0, 36.0, 200.0)])[-1]
    assert fps is None or fps >= 0.0
