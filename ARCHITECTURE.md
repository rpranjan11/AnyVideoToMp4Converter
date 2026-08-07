# Architecture

AnyVideoToWebMp4Converter is a macOS desktop app that converts arbitrary video into
web-ready MP4. This document describes how it is built. For *why* each conversion
path is chosen, see [DECISION_ENGINE.md](DECISION_ENGINE.md).

---

## 1. Overview

```
        ┌──────────────────────── native window (pywebview / WKWebView) ────────┐
        │  ui/index.html + app.css + app.js                                     │
        │     ▲ JSON delta pushes (5 Hz)          │ api.* calls (one thread ea.)│
        └─────┼───────────────────────────────────┼─────────────────────────────┘
              │                                   ▼
        ┌─────┴───────────────────────────────────────────────────────────────┐
        │ app/api.py — thin bridge, every method delegates and returns fast    │
        └─────┬───────────────────────────────────────────────────────────────┘
              ▼
        ┌─────────────────────────────────────────────────────────────────────┐
        │ app/queue_manager.py — job store, dispatcher, probe pool, pusher     │
        └──┬────────────┬───────────────┬──────────────┬──────────────────────┘
           ▼            ▼               ▼              ▼
      probe.py     analysis.py    command_builder   runner.py      validate.py
     (ffprobe)   (what to do)   (how to say it)   (do it)      (did it work?)
           │            │               │              │              │
           └────────────┴───────── bundled ffmpeg / ffprobe ──────────┘
```

The split is deliberate: **analysis decides, command_builder expresses, runner
executes, validate verifies.** Each stage is independently testable, and the
strategy shown in the UI before conversion is the same object that produces the
command line, so the two can never disagree.

---

## 2. Module responsibilities

| Module | Responsibility |
| --- | --- |
| `main.py` | Entry point: logging, capability detection, window creation, drag-and-drop registration, close guard, the DMG "move to Applications" helper |
| `api.py` | pywebview JS bridge. Every method delegates to the queue manager and returns immediately — pywebview runs each call on its own thread, so slow bridge calls would serialise the UI |
| `queue_manager.py` | Job store, dispatcher thread, slot accounting, probe pool, validation orchestration, UI push loop |
| `analysis.py` | **Pure** decision engine: `MediaInfo + Caps → ConversionAnalysis` (strategy, per-track decisions with reasons, compatibility verdict) |
| `command_builder.py` | **Pure** `ConversionAnalysis → ffmpeg argv`. No I/O, no policy — it only expresses decisions already made |
| `runner.py` | One ffmpeg process lifecycle: spawn, progress parsing, windowed speed/fps, pause, resume, cancel |
| `probe.py` | `ffprobe -show_streams/-show_format/-show_chapters` → `MediaInfo` |
| `validate.py` | Post-conversion compliance gate: structure, codecs, keyframes, timestamps, duration |
| `destinations.py` | Output naming (never overwrites), hidden temp files, atomic publish, crash-recovery temp registry |
| `errors.py` | ffmpeg exit code + stderr → user-facing error taxonomy |
| `ffmpeg_locator.py` | Binary resolution (bundle → repo → PATH) and cached encoder capability detection |
| `settings.py` | `~/Library/Application Support/…/settings.json` |
| `logging_setup.py` | Rotating log in `~/Library/Logs/…` |
| `models.py` | Dataclasses and the `JobState` enum. No logic |

---

## 3. Queue lifecycle

```
QUEUED ──probe slot──▶ PROBING ──ok──▶ READY ──dispatch──▶ CONVERTING ──▶ DONE
   │                      │                                    │  ▲
   │                      └── fail ──▶ ERROR ◀── rc≠0 / rejected┘  │
   │                                     │                         │
   │                                  retry()                   resume()
   │                                     ▼                         │
   └──────────────── cancel() ──▶ CANCELED          CONVERTING ⇄ PAUSED ⇄ RESUMING
```

- **Probing happens at add time** on a 3-worker pool. Adding 1000 files never
  spawns 1000 ffprobe processes, and the card shows the plan before you press Start.
- **Dispatch** grants slots up to the concurrency setting (1/2/4, changeable live).
  `RESUMING` jobs are granted *before* `READY` ones so resuming feels immediate.
- **A paused job holds no slot**, so pausing one file lets the next one start.
- Every transition happens under one `RLock`; runner callbacks re-enter manager
  methods that re-check state, so a cancel racing a completion cannot corrupt it.

---

## 4. FFmpeg pipeline

One invocation per job produces the MP4 *and* every WebVTT sidecar, so a 20 GB
source is demuxed once:

```
ffmpeg -hide_banner -nostdin -loglevel error -nostats -y -progress pipe:1 \
       [-hwaccel videotoolbox]            # only when the video is re-encoded
       -i INPUT \
       -map 0:<v> -map 0:<a…> -map_metadata 0 -map_chapters -1 \
       <video: -c:v copy | h264_videotoolbox … | libx264 …> \
       <audio: -c:a:N copy | aac_at | aac -profile:a:N aac_low -ch_layout:a:N …> \
       [-map 0:<s> -c:s:N mov_text -metadata:s:s:N language=<lang>]  # embed_subtitles only
       -movflags +faststart -f mp4 TEMP.mp4 \
       -map 0:<s> -c:s webvtt -f webvtt TEMP.<lang>.vtt        # repeated per track
```

The optional embed block sits **before** `TEMP.mp4` because ffmpeg binds output
options to the next output file named; emitted after it, the flags would land on
a WebVTT sidecar output instead. It rides the same invocation, so embedding
costs no extra demux — and the sidecar arguments after `TEMP.mp4` are unchanged
either way, which is what keeps browser output identical.

Output is written to a hidden temp file **in the destination directory** so the
final publish is an atomic same-volume `rename`.

---

## 5. Threading model

| Thread | Count | Job |
| --- | --- | --- |
| Cocoa main | 1 | WKWebView; runs every `evaluate_js` |
| pywebview bridge | 1 per call | Each `api.*` call, created and destroyed by pywebview |
| `dispatch` | 1 | Grants slots, starts jobs, manages `caffeinate` |
| `push` | 1 | Serialises dirty state to the UI at 5 Hz |
| `probe` pool | 3 | ffprobe at add time |
| per running job | 3 | ffmpeg stdout reader, stderr reader, waiter |

**Rules that keep the UI responsive**, each learned from a measured stall:

1. *Never hold the lock across a subprocess.* Validation ffprobes a multi-GB file
   and originally ran inside the lock, freezing dispatch and every UI update for
   seconds. `_on_exit` is now three phases: release the slot under the lock, probe
   unlocked, re-acquire to apply the verdict.
2. *Never leave a pipe unread.* ffmpeg blocks forever once a 64 KB pipe buffer
   fills; both stdout and stderr have dedicated reader threads.
3. *Bound every push.* `evaluate_js` is synchronous on the main thread. Deltas
   carry at most 150 jobs (active jobs first), and the heavy analysis/report blocks
   are sent only when they change.

---

## 6. Pause / resume

Pause is `SIGSTOP`, resume is `SIGCONT`. The process freezes at its exact frame
with zero CPU and resumes with encoder state intact — measured throughput across a
15-second pause was 11.85× before and 11.87× after.

Two details matter:

- **Cancel while paused must `SIGCONT` first.** `SIGTERM` stays pended on a stopped
  process, so the sequence is CONT → TERM → 2 s grace → KILL.
- **Reported speed must be computed, not read.** ffmpeg's `speed=`/`fps=` are
  cumulative over wall-clock since start, so a pause depresses them long after
  throughput recovers (11.70× → 6.92× in testing). The runner keeps a rolling
  window over a clock that excludes paused time.

Paused jobs do not survive quitting — ffmpeg cannot checkpoint an encode, so the
close guard asks for confirmation and cancels cleanly instead of pretending.

---

## 7. Validation pipeline

Every output is re-probed **before** it is published; a file that fails is
discarded, never delivered. Checks: readable MP4; duration present, non-zero and
within 1% of the source; H.264 in a browser-decodable profile; 8-bit 4:2:0; every
audio track AAC-LC ≤ 5.1 with a known channel layout; frame index present; sane
start timestamps; no chapter or data tracks; `moov` before `mdat`; and a bounded
keyframe scan proving keyframes land ≤ 4 s apart.

The channel-layout check exists because ffprobe alone cannot catch that class of
bug: a `5.1(side)` source encoded without a pinned output layout yields
`channel_layout=unknown`, which ffprobe reports as a normal track but AVFoundation
refuses to expose — Safari and iOS play the file silently.

---

## 8. Error recovery

| Situation | Behaviour |
| --- | --- |
| Corrupt / unreadable input | Fails at probe with a specific message; never blocks the queue |
| Hardware encoder failure (incl. VideoToolbox `-17691`) | Automatic single retry with libx264, flagged on the card |
| Disk full | `DISK_FULL` message; partial temp deleted so space is reclaimed |
| Permission denied | `PERMISSION` message pointing at Privacy & Security |
| Output fails validation | Rejected and discarded, with the specific reasons listed |
| Destination already exists | Auto-uniquified `name (1).mp4` — never overwrites |
| App force-quit mid-conversion | Temps are recorded in a registry and swept on next launch |

---

## 9. Logging

Rotating log at `~/Library/Logs/AnyVideoToWebMp4Converter/app.log` (2 MB × 5).

Production level is **INFO** — roughly 145 bytes per line, a handful of lines per
job. Full ffmpeg command lines are ~765 bytes each and, when logged for every job,
made up 55% of log bytes and rotated the useful history away on large batches. They
are therefore logged at DEBUG (`AVC_DEBUG=1`) **and unconditionally at ERROR when a
job fails**, so a failure report always carries the command that produced it.

---

## 10. Testing

```bash
.venv/bin/python -m pytest                      # 241 tests
.venv/bin/python -m pytest -m "not integration" # unit only, no ffmpeg needed
```

Unit tests cover the decision engine (cases A–D), command generation, the progress
parser and windowed rates, the error taxonomy, destination naming, the validator
and the queue state machine (against a fake runner). Integration tests run the real
bundled ffmpeg over generated fixtures — HEVC 10-bit, HDR, VP9, ProRes, multi-audio,
`5.1(side)`, cover art, truncated files and unicode filenames — and assert the
result with ffprobe.
