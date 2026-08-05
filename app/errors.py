"""Map ffmpeg exit codes + stderr into a small, user-friendly error taxonomy."""
from __future__ import annotations

import errno
from typing import Optional

from .models import ErrorInfo

CORRUPT_INPUT = "CORRUPT_INPUT"
DISK_FULL = "DISK_FULL"
PERMISSION = "PERMISSION"
MISSING_INPUT = "MISSING_INPUT"
VT_FAILURE = "VT_FAILURE"
UNSUPPORTED = "UNSUPPORTED"
NO_VIDEO = "NO_VIDEO"
PROBE_FAILED = "PROBE_FAILED"
VALIDATION_FAILED = "VALIDATION_FAILED"
UNKNOWN = "UNKNOWN"

# (needle, code) — checked in order against lowercased stderr tail
_PATTERNS = [
    ("no space left on device", DISK_FULL),
    ("operation not permitted", PERMISSION),
    ("permission denied", PERMISSION),
    ("no such file or directory", MISSING_INPUT),
    ("moov atom not found", CORRUPT_INPUT),
    ("invalid data found when processing input", CORRUPT_INPUT),
    ("could not find codec parameters", CORRUPT_INPUT),
    ("end of file", CORRUPT_INPUT),
    ("cannot create compression session", VT_FAILURE),
    ("videotoolbox encoder", VT_FAILURE),
    ("-12903", VT_FAILURE),
    ("-12908", VT_FAILURE),
    ("-12912", VT_FAILURE),
    ("-12915", VT_FAILURE),
    # -17691 = VideoToolbox encoder malfunction; observed when several hardware
    # encode sessions run at once. Must trigger the software fallback, otherwise
    # the job dead-ends and the user has to retry by hand.
    ("-17691", VT_FAILURE),
    ("error encoding frame", VT_FAILURE),
    ("error submitting video frame to the encoder", VT_FAILURE),
    ("generic error in an external library", VT_FAILURE),
    ("error while opening encoder", VT_FAILURE),
    ("decoder not found", UNSUPPORTED),
    ("no decoder for", UNSUPPORTED),
    ("unsupported codec", UNSUPPORTED),
]

_MESSAGES = {
    CORRUPT_INPUT: "The file appears to be corrupted or is not a valid video.",
    DISK_FULL: "Not enough free disk space to write the converted file.",
    PERMISSION: "Permission denied. Check access to the file or its folder "
                "(System Settings → Privacy & Security → Files and Folders).",
    MISSING_INPUT: "The source file could not be found. Was it moved or deleted?",
    VT_FAILURE: "The hardware encoder failed on this file.",
    UNSUPPORTED: "This file uses a codec the converter cannot decode.",
    NO_VIDEO: "No video track was found in this file.",
    PROBE_FAILED: "The file could not be analyzed.",
    VALIDATION_FAILED: "The converted file failed its web-compatibility check "
                       "and was discarded.",
}


def message_for(code: str, fallback: str = "") -> str:
    """Human-readable message for a taxonomy code (used by the probe path too)."""
    return _MESSAGES.get(code) or fallback or "The file could not be processed."


def classify(
    returncode: int,
    stderr_tail: str,
    exc: Optional[BaseException] = None,
    video_mode: str = "",
) -> ErrorInfo:
    tail = (stderr_tail or "").strip()
    low = tail.lower()

    code = UNKNOWN
    if exc is not None:
        if isinstance(exc, FileNotFoundError):
            code = MISSING_INPUT
        elif isinstance(exc, PermissionError):
            code = PERMISSION
        elif isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
            code = DISK_FULL
    if code == UNKNOWN:
        for needle, c in _PATTERNS:
            if needle in low:
                code = c
                break

    # "error while opening encoder" is only a VT failure if we were using VT
    if code == VT_FAILURE and video_mode and video_mode != "vt":
        code = UNKNOWN

    message = _MESSAGES.get(code, f"Conversion failed (ffmpeg exit code {returncode}).")
    suggest_sw = code == VT_FAILURE and video_mode == "vt"
    if suggest_sw:
        message += " Retrying with the software encoder."
    return ErrorInfo(
        code=code, message=message,
        detail_tail=tail[-4000:], suggest_sw_retry=suggest_sw,
    )
