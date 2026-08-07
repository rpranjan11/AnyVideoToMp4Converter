# The Decision Engine

How the converter decides what to do with a file, and why each path is chosen.

The rule is absolute:

> **Never re-encode a stream a browser can already decode.
> Never copy one it cannot.**

Everything else follows from that. The engine lives in [`app/analysis.py`](app/analysis.py)
and is pure — no I/O, no side effects — so the strategy shown in the UI before you
press Start is provably the same one the command builder emits.

---

## 1. What "browser-safe" means

A stream is left alone only if every target browser (Chrome, Edge, Firefox,
Safari macOS/iOS, Android Chrome, Brave and other Chromium forks) can decode it.

| Stream | Accepted as-is | Rejected, and why |
| --- | --- | --- |
| **Video** | H.264 (AVC), profile Constrained Baseline / Baseline / Main / High, 8-bit 4:2:0, SDR, **keyframes ≤ 4 s apart** | HEVC, VP9, AV1, MPEG-4, ProRes, VC-1 — no browser decoder. High 10 / High 4:2:2 — no browser decodes 10-bit or 4:2:2 H.264. HDR (PQ/HLG) — must be tone-mapped. Sparse keyframes — see below |
| **Audio** | AAC-LC, ≤ 5.1 channels, with a standard channel layout | AC-3, E-AC-3, DTS, TrueHD — no browser decoder. HE-AAC / HE-AACv2 — AAC but not LC. FLAC, Opus, Vorbis, MP3, PCM — either undecodable in a browser or illegal/unreliable in MP4. Unknown channel layout — AVFoundation hides the track and Safari plays silently |
| **Subtitles** | *(nothing)* | Browsers cannot render any subtitle format embedded in MP4. Text tracks are extracted to WebVTT sidecars; bitmap tracks (PGS/VobSub) are images and cannot become WebVTT. A `mov_text` track may optionally be embedded *as well* — see below |

### Why keyframe spacing decides whether video can be copied

Copying a stream copies its keyframe structure, and a browser can only seek to a
keyframe. Blu-ray and WEB-DL rips routinely carry a ~10 s GOP, which would make
the delivered file seekable only in 10-second steps.

This is not a theoretical concern. A 1080p Blu-ray rip that was already H.264
High / yuv420p was stream-copied by the engine and then **rejected by the
validator** for keyframes 10.0 s apart — the two components disagreed and a
perfectly convertible file was discarded. Keyframe spacing is now measured during
probing (bounded read; 27–87 ms even on a 4 GB file) and feeds the copy decision,
and both the engine and the validator read the same `MAX_KEYFRAME_GAP_S`, so they
cannot diverge again.

The cost is real and deliberate: such a file is re-encoded rather than remuxed,
turning a minute of work into an encode. The alternative — shipping a file that
only seeks in 10-second jumps — fails the application's stated purpose.

### Why subtitles cannot be embedded *instead of* extracted

The MP4 container accepts exactly two subtitle codecs from our ffmpeg build:
`mov_text` (tx3g) and `ttml` (stpp). `webvtt` is rejected outright — "codec not
currently supported in container" — even with `-tag:s wvtt` forced. So the one
in-band format browsers have any notion of cannot be written at all.

What the two writable formats actually do, measured on real engines with the
files served over HTTP:

| Embedded as | Chromium 148 | Safari 26.5 | AVFoundation (QuickTime, iOS, tvOS) |
| --- | --- | --- | --- |
| `mov_text` / tx3g | 0 text tracks | track listed, **0 cues**, nothing rendered | 2 legible options, `playable=true` |
| `ttml` / stpp | 0 text tracks | 0 text tracks | track present, **`playable=false`**, no legible options |
| `.vtt` sidecar + `<track>` | 1 track, cues render | 1 track, cues render | — (external file) |

That is the whole rationale for the optional `embed_subtitles` setting: a
`mov_text` track is genuinely useful in Apple's media stack and completely inert
in browsers, so it can only ever be **additive**. The sidecars are written
identically with the setting on or off — byte-for-byte, asserted in the test
suite — and an output carrying both renders exactly one subtitle line in
Chromium and Safari, from the sidecar. TTML is never written: it is invisible to
browsers *and* unplayable in AVFoundation, which is strictly worse than nothing.

Because a `sbtl` track is an ordinary media track (unlike the QuickTime chapter
`text` track that once inflated a 300 s clip to a reported 1811 s), adding it
changes nothing measurable: duration, seek accuracy, `moov` placement and
keyframe spacing are identical with and without it.

The validator enforces the same allowlist the builder writes to
(`EMBEDDABLE_SUB_CODECS` in `analysis.py`, shared exactly as
`MAX_KEYFRAME_GAP_S` is): any embedded subtitle codec other than `mov_text` is a
validation failure. That is a tightening — before this rule the validator
ignored subtitle tracks entirely, so a `stpp` track would have shipped clean.

Three of these rules were written from measurements, not specifications:

- **E-AC-3 audio does not fail loudly.** In Chromium, an MP4 whose only audio track
  was E-AC-3 reported `readyState=4` and accepted `currentTime` assignments, but
  decoded **0 audio bytes**, starved the video decoder to 50 frames in 5 seconds,
  and set `paused=true` on its own. It looks exactly like "seeking restarts
  playback".
- **An unspecified channel layout is invisible to ffprobe.** A `5.1(side)` source
  encoded without pinning the output layout produced `channel_layout=unknown`.
  ffprobe listed the track normally; AVFoundation refused to expose it at all, so
  Safari and iOS played the file with no sound.

---

## 2. The four strategies

Every file lands in exactly one of these:

| Strategy | Video | Audio | Typical input | Cost |
| --- | --- | --- | --- | --- |
| **Remux** | copy | copy | MP4/MKV, H.264, AAC-LC, dense keyframes | Disk speed — seconds |
| **Convert audio only** | copy | encode | MKV, H.264, AC-3 / E-AC-3 | Near disk speed |
| **Convert video only** | encode | copy | MKV, HEVC, AAC-LC — or H.264 with a ~10s GOP | Encode-bound |
| **Full conversion** | encode | encode | MKV, HEVC, E-AC-3 Atmos | Encode-bound |

**Measured**: a 30-minute (1811 s) MP4 that was already H.264 + AAC-LC remuxed in
**10 seconds** — 181× realtime at 8% CPU. Encoding the same programme from HEVC
took ~110 seconds. The engine turns a two-minute job into a ten-second one purely
by noticing there is nothing to do.

### Why remux rather than copy the file byte-for-byte?

Even a fully compatible source needs container work: the output must be MP4 with
`moov` at the front (progressive streaming), without a chapter track, and with
WebVTT sidecars extracted. All of that is a stream copy — no pixels are touched,
no generation loss, and it costs seconds.

### Why not re-encode "to be safe"?

Re-encoding H.264 to H.264 is generationally lossy, costs minutes to hours of
machine time, and produces a *larger* file for matching quality. It is strictly
worse on every axis.

---

## 3. Hardware vs software encoding

When video must be encoded, VideoToolbox is tried first and libx264 is the
fallback. Measured on this machine (M-series, 14 cores) with a 1080p 10-bit HEVC
source, 120 s clip:

| Encoder | Wall | Throughput | CPU seconds | ~cores | Output | SSIM |
| --- | --- | --- | --- | --- | --- | --- |
| VideoToolbox | 10.4 s | 11.54× | 9.7 s | 0.9 | 46.5 MB | 0.9461 |
| libx264 | 13.5 s | 8.90× | 132.0 s | 9.8 | 80.7 MB | 0.9543 |

Concurrent conversions (90 s clip each):

| Concurrency | VideoToolbox wall / CPU | libx264 wall / CPU |
| --- | --- | --- |
| 2 | 15.6 s / 14.4 s | 16.0 s / 168.0 s |
| 4 | 31.0 s / 28.9 s | 33.2 s / 340.7 s |

**Why hardware is the default**, stated honestly:

1. **CPU cost is ~12–14× lower** (0.08 vs 1.10 CPU-seconds per second of video).
   This is the dominant difference: the machine stays usable, fans stay quiet and
   a laptop stays on battery.
2. **Output is 42% smaller** (46.5 MB vs 80.7 MB) at near-identical quality
   (SSIM 0.9461 vs 0.9543 — libx264 is marginally more faithful but at 1.7× the
   size, so hardware is clearly better per bit).
3. **Wall time is only modestly better** (1.0–1.3×). libx264 spreads across ~10
   cores, so on a many-core Mac it nearly keeps up. On a smaller machine, or when
   the CPU is busy, the gap widens sharply.

**On GPU measurement**: macOS exposes GPU and media-engine utilisation only via
`powermetrics`, which requires root. Rather than demand a password, the benchmark
uses CPU-seconds-per-second-of-video as the proxy — VideoToolbox's collapse from
1.10 to 0.08 is the offload, since the same work still gets done.

Reproduce with:

```bash
.venv/bin/python tools/benchmark_encoders.py <source.mkv> 120
.venv/bin/python tools/benchmark_concurrency.py <source.mkv> 90 4
```

### Automatic fallback

Hardware encoding can fail at runtime — VideoToolbox returns `-17691`
(encoder malfunction) when several sessions run at once. That error is classified
as a hardware failure and the job is **automatically retried once with libx264**;
the card shows "Hardware encoder was unavailable — using the software encoder".
No user action is required. `-allow_sw 1` additionally lets VideoToolbox fall back
to its own software path mid-session rather than aborting.

---

## 4. Per-file analysis, shown before you press Start

As soon as a file is probed, its card shows what it is and what will happen:

```
1:30:05 · MATROSKA · HEVC Main 10 10-bit · 1920×1080 @25 · SDR ·
E-AC-3 5.1(side) [hin] · subs: SRT [eng] · 1.4 GB
[Needs conversion]  Full conversion — convert video and audio (hardware encoder)
```

A file needing no encoding is labelled **Browser ready** and reads
`Remux only — copy video and audio · stream copy — completes at disk speed`.
Hovering the strategy shows every per-track decision with its justification.

---

## 5. Verification after conversion

Every finished file is re-probed before it is published. A file that fails is
**rejected and discarded**, never handed over. The card then shows:

```
✓ Browser compatible   ✓ Fast start (moov at front)
✓ Seeking verified — keyframe every 2.0s   ✓ H.264 High
✓ Audio: AAC-LC   ✓ Progressive download ready
```

Checks performed ([`app/validate.py`](app/validate.py)): readable MP4; duration
present, non-zero and within 1% of the source; H.264 in a web-safe profile;
8-bit 4:2:0; every audio track AAC-LC with ≤ 5.1 channels and a known layout;
frame index present; sane start timestamps; no chapter or data tracks; `moov`
before `mdat`; and a bounded keyframe scan proving keyframes land ≤ 4 s apart
(browsers can only seek to a keyframe, so this is what makes the scrubber feel
instant).

Validation runs **outside** the queue lock — an ffprobe pass over a multi-GB file
takes seconds, and holding the lock would stall dispatch and every UI update.

---

## 6. Keyframe interval

Encoded output gets an explicit GOP of ~2 seconds. Both encoder defaults were
wrong for the web: libavcodec's 12-frame default put a keyframe every 0.48 s
(≈12% wasted bitrate for no seeking benefit), while libx264's 250-frame default
left gaps up to 10.4 s, which makes browser scrubbing feel stuck. Measured on a
300 s clip, moving to a 2 s GOP produced an **11.9% smaller file at identical
encode time**.

Remuxed files keep their source keyframes — nothing is re-encoded, so the
existing structure is preserved as-is.
