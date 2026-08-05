from app import errors
from app.errors import classify


def test_disk_full():
    e = classify(1, "av_interleaved_write_frame(): No space left on device")
    assert e.code == errors.DISK_FULL
    assert "disk space" in e.message


def test_corrupt_moov():
    e = classify(1, "[mov,mp4,m4a] moov atom not found\n/in/x.mp4: Invalid data found")
    assert e.code == errors.CORRUPT_INPUT


def test_permission():
    e = classify(1, "/protected/out.mp4: Permission denied")
    assert e.code == errors.PERMISSION


def test_missing_input():
    e = classify(1, "/gone/file.mkv: No such file or directory")
    assert e.code == errors.MISSING_INPUT


def test_vt_failure_suggests_software_retry_only_in_vt_mode():
    tail = "[h264_videotoolbox] Error: cannot create compression session: -12903"
    e = classify(1, tail, video_mode="vt")
    assert e.code == errors.VT_FAILURE
    assert e.suggest_sw_retry
    e2 = classify(1, "Error while opening encoder for output stream", video_mode="x264")
    assert e2.code == errors.UNKNOWN
    assert not e2.suggest_sw_retry


def test_vt_encoder_malfunction_17691_triggers_fallback():
    """Seen in the wild with concurrent hardware encodes; used to classify as
    UNKNOWN, which dead-ended the job instead of retrying in software."""
    tail = ("[h264_videotoolbox @ 0x13de09050] Error encoding frame: -17691\n"
            "[vost#0:0/h264_videotoolbox] Error submitting video frame to the encoder\n"
            "Task finished with error code: -542398533 (Generic error in an external library)")
    e = classify(187, tail, video_mode="vt")
    assert e.code == errors.VT_FAILURE
    assert e.suggest_sw_retry


def test_generic_external_library_error_not_vt_when_software():
    e = classify(187, "Generic error in an external library", video_mode="x264")
    assert e.code == errors.UNKNOWN
    assert not e.suggest_sw_retry


def test_oserror_classification():
    e = classify(-1, "", exc=FileNotFoundError(2, "nope"))
    assert e.code == errors.MISSING_INPUT
    e = classify(-1, "", exc=PermissionError(13, "denied"))
    assert e.code == errors.PERMISSION


def test_unknown_includes_exit_code_and_tail():
    e = classify(187, "something exotic went wrong")
    assert e.code == errors.UNKNOWN
    assert "187" in e.message
    assert e.detail_tail == "something exotic went wrong"


def test_tail_is_bounded():
    e = classify(1, "x" * 10_000)
    assert len(e.detail_tail) <= 4000
