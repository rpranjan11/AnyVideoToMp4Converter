"""Dataclasses and enums shared across the app. No logic beyond derived properties."""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional


class JobState(str, Enum):
    QUEUED = "queued"        # added, not probed yet (or waiting for probe slot)
    PROBING = "probing"      # ffprobe running
    READY = "ready"          # probed OK, waiting for its turn / a slot
    CONVERTING = "converting"
    PAUSED = "paused"        # process SIGSTOPped, slot released
    RESUMING = "resuming"    # user resumed, waiting for a slot (granted with priority)
    DONE = "done"
    ERROR = "error"
    CANCELED = "canceled"


ACTIVE_STATES = {JobState.CONVERTING, JobState.PAUSED, JobState.RESUMING}
TERMINAL_STATES = {JobState.DONE, JobState.ERROR, JobState.CANCELED}


@dataclass
class StreamInfo:
    index: int
    type: str                       # video | audio | subtitle | data | attachment
    codec: str = ""
    profile: str = ""
    width: int = 0
    height: int = 0
    pix_fmt: str = ""
    bit_depth: int = 8
    color_primaries: str = ""
    color_trc: str = ""
    color_space: str = ""
    avg_fps: float = 0.0
    channels: int = 0
    channel_layout: str = ""
    language: str = ""
    is_attached_pic: bool = False
    is_default: bool = False


@dataclass
class MediaInfo:
    path: str
    size_bytes: int = 0
    container: str = ""
    duration_s: Optional[float] = None
    rotation: int = 0
    chapter_count: int = 0
    # Longest gap between keyframes near the start, or None when not measured.
    # Decides whether the video can be copied: copying preserves this spacing.
    max_keyframe_gap_s: Optional[float] = None
    streams: list[StreamInfo] = field(default_factory=list)

    @property
    def video_stream(self) -> Optional[StreamInfo]:
        for s in self.streams:
            if s.type == "video" and not s.is_attached_pic:
                return s
        return None

    @property
    def extra_video_streams(self) -> list[StreamInfo]:
        real = [s for s in self.streams if s.type == "video" and not s.is_attached_pic]
        return real[1:]

    @property
    def audio_streams(self) -> list[StreamInfo]:
        return [s for s in self.streams if s.type == "audio"]

    @property
    def subtitle_streams(self) -> list[StreamInfo]:
        return [s for s in self.streams if s.type == "subtitle"]


@dataclass
class Progress:
    percent: Optional[float] = None   # None -> indeterminate
    out_time_s: float = 0.0
    fps: float = 0.0
    speed_x: float = 0.0
    total_size: int = 0
    eta_s: Optional[float] = None
    elapsed_s: float = 0.0
    stage: str = ""                   # converting | tonemapping | finalizing


@dataclass
class ErrorInfo:
    code: str                         # see errors.py taxonomy
    message: str
    detail_tail: str = ""
    suggest_sw_retry: bool = False


@dataclass
class SubtitleSidecar:
    """A WebVTT file written next to the MP4 for use with <track>."""
    temp: str
    dest: str
    language: str = "und"
    index: int = 0          # position among mapped subtitle tracks
    occurrence: int = 0     # how many earlier tracks share this language
    is_default: bool = False


@dataclass
class EmbeddedSubtitle:
    """A mov_text (tx3g) track written *inside* the MP4 for native players.

    Never a substitute for a SubtitleSidecar: browsers do not render subtitles
    embedded in a progressive MP4 (measured — Chromium reports zero text tracks,
    Safari lists the track but exposes zero cues). Written only when the
    embed_subtitles setting is on, and always in addition to the WebVTT sidecar.
    """
    index: int              # position among the output's subtitle streams
    source_index: int       # stream index in the source file
    language: str = "und"
    codec: str = "mov_text"


@dataclass
class ConversionPlan:
    argv: list[str]
    video_mode: str                   # copy | vt | x264
    audio_modes: list[str] = field(default_factory=list)      # copy | aac | aac_at per mapped stream
    subtitle_modes: list[str] = field(default_factory=list)   # webvtt per sidecar
    sidecars: list[SubtitleSidecar] = field(default_factory=list)
    embedded_subs: list[EmbeddedSubtitle] = field(default_factory=list)
    needs_tonemap: bool = False
    warnings: list[str] = field(default_factory=list)
    summary: str = ""
    analysis: object = None       # ConversionAnalysis that produced this plan


@dataclass
class Job:
    path: str
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    name: str = ""
    state: JobState = JobState.QUEUED
    media: Optional[MediaInfo] = None
    analysis: object = None           # ConversionAnalysis, available once probed
    plan: Optional[ConversionPlan] = None
    report: object = None             # ValidationResult once converted
    dest: str = ""                    # predicted until start; final once converting
    temp: str = ""
    vtt_files: list[str] = field(default_factory=list)   # final sidecar paths
    size_out: int = 0                 # stat-ed once when the job completes
    attempt: int = 1
    force_sw: bool = False
    holds_slot: bool = False
    validating: bool = False    # encode finished, compliance check in flight
    # Markers for the heavy, rarely-changing payload blocks, so progress ticks do
    # not re-send them. Live on the Job so they vanish with it (no leak).
    sent_analysis_key: str = ""
    sent_report_key: str = ""
    sent_error_key: str = ""

    def reset_attempt_state(self) -> None:
        """Wipe everything produced by a previous attempt.

        The UI merges deltas, so a field that is merely dropped from a payload
        keeps its old value on screen. Clearing here is only half the job — the
        payload must also carry an explicit null (see _job_payload).

        The sent_* markers are deliberately NOT touched: they record what the
        client currently shows, so leaving them intact is what makes the next
        payload notice the change and emit the null. Zeroing them here would make
        "cleared" indistinguishable from "never sent" and nothing would be
        pushed — the original bug, one level down.
        """
        self.error = None
        self.warnings = []
        self.report = None
        self.plan = None
        self.vtt_files = []
        self.size_out = 0
        self.progress = Progress()
        self.temp = ""
        self.validating = False
        self.finished_at = None
        self.started_at = None
    progress: Progress = field(default_factory=Progress)
    error: Optional[ErrorInfo] = None
    warnings: list[str] = field(default_factory=list)
    added_at: float = field(default_factory=time.time)
    started_at: Optional[float] = None
    finished_at: Optional[float] = None

    def __post_init__(self):
        if not self.name:
            import os
            self.name = os.path.basename(self.path)
