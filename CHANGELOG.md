# Changelog

All notable changes to this project are documented here.
This project follows [Semantic Versioning](https://semver.org/).

## [2.0.0] — 2026-08-05

A ground-up rework of the application. The purpose is now specific: produce MP4
files that play **and seek correctly in web browsers**.

This is a major version because the architecture, the output contract and the
conversion behaviour all changed. A single 279-line script became a modular,
tested package built around a decision engine; output is now defined by what
browsers can decode rather than by what the source happened to contain; and
audio codecs that previously survived untouched (AC-3, E-AC-3, DTS, TrueHD) are
now always converted. Files produced by 1.x are not affected, but the same input
will convert differently.

### Architecture

- Restructured into an `app/` package with clear seams: **analysis decides,
  command_builder expresses, runner executes, validate verifies.** Each stage is
  pure or independently testable, and the strategy shown in the interface is the
  same object that produces the FFmpeg command, so the two cannot disagree.
- New pure decision engine, a queue engine with a documented state machine, a
  process runner owning one FFmpeg lifecycle, and a compliance validator.
- 241 automated tests, static checks, and a CI workflow that builds the app and
  refuses to let sample media or archives enter the repository.

### Highlights

- **Web-ready output by definition.** Every file is MP4 / H.264 (browser-safe
  profile, 8-bit 4:2:0) / AAC-LC with `moov` at the front for progressive
  streaming, and keyframes ~2 s apart so scrubbing is instant.
- **Intelligent conversion decisions.** Each input is probed and routed down the
  cheapest valid path — nothing a browser can already decode is re-encoded, and
  nothing it cannot is copied. An already-web-ready 30-minute MP4 now completes in
  **10 seconds** instead of being re-encoded.
- **Automatic compatibility validation.** Every output is re-probed before it is
  published and rejected if it would not play correctly.
- **True pause and resume**, per-file, with the queue continuing around a paused job.
- **Production packaging**: application icon, standard drag-to-Applications DMG
  with a custom volume icon and installation instructions, and `onedir` bundling
  that removes the 51 MB unpack on every launch.

### Added

- Conversion decision engine with four strategies (remux / audio-only /
  video-only / full), each per-track decision carrying its justification.
- Pre-conversion analysis on every card: container, video codec, profile, bit
  depth, HDR/SDR, resolution, frame rate, audio layout, subtitle format, and a
  browser-compatibility verdict.
- Post-conversion compatibility report: browser compatible, fast start, seeking
  verified, H.264, AAC-LC, progressive download ready.
- WebVTT subtitle sidecars (`.vtt`) extracted in the same ffmpeg pass, for use with
  `<track>`.
- Concurrent conversions (1 / 2 / 4, adjustable while running) with drag-and-drop,
  drag-to-reorder, and per-file cancel / retry / remove.
- Real-time progress from ffmpeg: progress bar, percentage, FPS, encoding speed,
  elapsed and ETA, plus overall queue progress.
- HDR (PQ / HLG) sources are tone-mapped to SDR BT.709 rather than washed out.
- Automatic software-encoder fallback when VideoToolbox fails, with no user action.
- Rotating log at `~/Library/Logs/AnyVideoToMp4Converter/app.log`.
- Application icon, polished DMG installer with drag-to-Applications layout, and
  installation instructions in the disk image.
- `ARCHITECTURE.md`, `DECISION_ENGINE.md`, and a test suite of 241 tests.
- GitHub Actions workflow running tests and static checks on every push.

### Fixed

- **Seeking failed in browsers.** An MP4 whose audio a browser cannot decode
  (AC-3, E-AC-3, DTS, TrueHD) does not fail loudly — in Chromium it reported
  `readyState=4`, decoded 0 audio bytes, starved the video decoder and paused
  itself, which reads exactly like "the timeline restarts playback". Those codecs
  are now always converted to AAC-LC.
- **Skip buttons jumped to 00:00.** ffmpeg writes MP4 chapters as a QuickTime
  chapter *track*, which makes QuickTime and VLC repurpose their skip buttons into
  chapter jumps. Its track duration is also taken from the source's chapter range
  rather than the media written — a 300 s conversion produced a chapter track
  claiming 1811 s, and AVFoundation then reported the whole movie as 1811 s.
  Chapters are no longer written (opt back in with `keep_chapters`).
- **Silent audio in Safari and iOS.** A `5.1(side)` source encoded without a pinned
  output layout produced `channel_layout=unknown`. ffprobe showed a normal track,
  but AVFoundation dropped it entirely. Output layouts are now always pinned to a
  standard AAC configuration.
- **Long conversions hung.** ffmpeg's stderr was piped but never read, so the pipe
  buffer filled after a few minutes and the process blocked forever.
- **Encoding appeared to collapse after resuming.** Throughput was in fact
  unchanged (11.85× → 11.87× across a pause); ffmpeg's own `speed`/`fps` counters
  are cumulative over wall-clock and charge the paused seconds forever. Speed, FPS
  and ETA are now measured over a rolling window that excludes paused time.
- **Stale messages persisted after resume.** Warnings and errors are reset per
  attempt, and the UI no longer rebuilds message elements on every progress tick.
- Corrupt, empty or missing files failed with a blank error badge and no log entry.
- Outputs could silently overwrite an existing unrelated `.mp4`.
- Filenames containing apostrophes or unicode broke every subsequent UI update.
- Cover-art streams in MKV/MP4 forced an unnecessary full re-encode.
- Cancelling a paused conversion left the process alive (`SIGTERM` stays pended on
  a stopped process; the sequence is now CONT → TERM → KILL).

### Performance

- Explicit ~2 s GOP replaced two poor encoder defaults: libavcodec's 12-frame
  default (a keyframe every 0.48 s) wasted ~12% bitrate for no seeking benefit,
  and libx264's 250-frame default left gaps up to 10.4 s that made scrubbing feel
  stuck. Measured **11.9% smaller output at identical encode time**.
- Hardware encoding (VideoToolbox) is the default: **~12× less CPU** and **42%
  smaller output** than libx264 at comparable quality.
- Queue verified at 5000 files: ~7 KB memory per job, no thread or descriptor
  leaks, worst API latency 1 ms under a storm of pause/resume/cancel operations.
- UI push payloads bounded — peak reduced from 334 KB to 179 KB, total traffic
  down 32%.
- `--onefile` replaced with `onedir` packaging, removing the 51 MB unpack on every
  launch.
- Output validation moved off the queue lock, so a multi-GB ffprobe no longer
  stalls dispatch or the UI.

### Changed

- Restructured from a single 279-line script into a modular, tested `app/` package.
- Subtitles are delivered as WebVTT sidecars rather than embedded `mov_text`,
  which browsers cannot display.
- Audio above 5.1 channels is downmixed to 5.1 for reliable browser support.
- Minimum macOS version declared as 11.0; Apple Silicon only.

### Known limitations

- Dolby Atmos metadata cannot survive the conversion — it rides inside E-AC-3,
  which no browser decodes.
- Bitmap subtitles (PGS / VobSub) are images and cannot become WebVTT; they are
  skipped with a warning.
- Paused conversions do not survive quitting the app; ffmpeg cannot checkpoint an
  encode.
- The app is not notarised, so macOS requires a one-time "Open Anyway" on first
  launch.

---

## [1.0.5] — 2026-01-14

- GPU acceleration via VideoToolbox; Apple Silicon only.

## [1.0.4]

- Faster conversion through more robust stream detection.

## [1.0.3]

- Fixed a startup crash and added ZIP release artifacts.
