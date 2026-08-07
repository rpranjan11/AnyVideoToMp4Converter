<h1 align="center">
  <img src="assets/icon-preview.png" width="112" alt=""><br>
  AnyVideoToWebMp4Converter
</h1>

<p align="center">
  A macOS app that converts any video into a <b>web-ready MP4</b> — one that plays in an
  HTML5 <code>&lt;video&gt;</code> element, starts before the file has finished downloading,
  and seeks instantly in every modern browser.
</p>

<p align="center">
  <a href="https://github.com/rpranjan11/AnyVideoToMp4Converter/releases"><img src="https://img.shields.io/github/v/release/rpranjan11/AnyVideoToMp4Converter?style=flat-square" alt="Releases"></a>
  <img src="https://img.shields.io/badge/macOS-11%2B-black?style=flat-square" alt="macOS 11+">
  <img src="https://img.shields.io/badge/Apple%20Silicon-arm64-blue?style=flat-square" alt="Apple Silicon">
</p>

Built for websites, SaaS products, media portals and LMS platforms: drop in whatever your users uploaded — HEVC, 10-bit, HDR, Blu-ray rips, WEB-DL, MKV/AVI/MOV — and get back a file you can serve directly.

## 📥 Supported input

Anything the bundled FFmpeg can read, including:

| | |
| --- | --- |
| **Containers** | MKV, MP4, M4V, MOV, AVI, WMV, WebM, FLV, TS, M2TS, MPEG, VOB, 3GP, OGV |
| **Video** | HEVC/H.265, H.264, VP9, VP8, AV1, MPEG-2/4, ProRes, VC-1 — 8-bit and 10-bit, SDR and HDR (PQ/HLG) |
| **Audio** | AAC (LC/HE), AC-3, E-AC-3 (incl. Atmos), DTS, TrueHD, MP3, Opus, Vorbis, FLAC, ALAC, PCM |
| **Subtitles** | SRT, ASS/SSA, WebVTT, `mov_text` → converted to WebVTT sidecars, and optionally also embedded as `mov_text` for native players. PGS/VobSub are images and are skipped |

Output is always the same: **MP4 · H.264 · AAC-LC · fast-start**.

## 🎯 What "web-ready" means here

Every output is checked against these rules, and any file that fails is **rejected rather than delivered**:

| | Output | Why |
| --- | --- | --- |
| Container | MP4, `moov` at the front | Progressive HTTP streaming — playback starts before the download finishes |
| Video | H.264 (AVC), High profile, 8-bit 4:2:0 | The only combination every target browser decodes, in hardware |
| Audio | AAC-LC, up to 5.1 | Browsers cannot decode AC-3, E-AC-3, DTS or TrueHD — those are always converted |
| Keyframes | every ~2 seconds | Browsers can only seek to a keyframe; this is what makes scrubbing feel instant |
| Subtitles | sidecar `.vtt` files | WebVTT is the only subtitle format `<video>` can display, via `<track>`. An optional `mov_text` track may also be embedded — for native players only; browsers ignore it |
| Chapters | not written | An MP4 chapter track hijacks player skip buttons and can corrupt reported duration |

Verified in Chrome, Edge, Firefox, Safari (macOS), Safari (iOS) and Android Chrome.

## 🧠 It does the least work that is still correct

Every file is probed first and routed down the cheapest valid path — see
**[DECISION_ENGINE.md](DECISION_ENGINE.md)** for the full rationale and measurements.

| Input | Strategy | Cost |
| --- | --- | --- |
| MP4 · H.264 · AAC-LC | Remux only | **10s for a 30-min file** (181× realtime) |
| MKV · H.264 · AAC-LC | Remux only | disk speed |
| MKV · HEVC · AAC-LC | Convert video, **copy audio** | encode-bound |
| MKV · H.264 · E-AC-3 | **Copy video**, convert audio | near disk speed |
| MKV · HEVC · E-AC-3 Atmos | Full conversion | encode-bound |

Nothing that a browser can already decode is ever re-encoded, and nothing a browser
cannot decode is ever copied. The chosen path and its reasoning are shown on the
file's card *before* you press Start.

## 🚀 Features

- **Hardware pipeline** — VideoToolbox decode *and* encode on Apple Silicon, with automatic software fallback (~12× less CPU and 42% smaller output than libx264 — measurements in [DECISION_ENGINE.md](DECISION_ENGINE.md)).
- **Smart remuxing** — a source that is already browser-safe H.264 is stream-copied in seconds, with no quality loss.
- **Real progress** — per-file bar, %, FPS, encoding speed, elapsed and ETA read live from FFmpeg.
- **True pause/resume** — SIGSTOP/SIGCONT freezes a conversion at its exact frame with zero CPU and resumes at full speed; pausing one file never stalls the queue.
- **Parallel queue** — 1, 2 or 4 at a time; drag & drop, drag to reorder, per-file cancel/retry/remove.
- **Automatic validation** — every finished file is re-probed for structure, codecs, indexes, timestamps, keyframe spacing and duration before it is published, and shows a compatibility report (`✓ Browser compatible · ✓ Fast start · ✓ Seeking verified · ✓ H.264 · ✓ AAC-LC · ✓ Progressive download ready`). Files that fail are rejected, not delivered.
- **Clear failures** — corrupted input, unsupported codecs, permission problems and full disks get real messages, with the FFmpeg log one click away.
- **Never overwrites** — output lands beside the source as `name.mp4` (or `name (1).mp4`), and interrupted work is cleaned up.
- **Native UI** — minimal macOS design, full Light and Dark Mode.

## 🌐 Using the output on a page

```html
<video controls preload="metadata" width="960" src="Show.mp4">
  <track kind="subtitles" srclang="en" label="English" src="Show.eng.vtt" default>
</video>
```

Serve the MP4 from any static host that supports HTTP range requests (S3, CloudFront, nginx, Cloudflare R2 — all do by default). Range support is what lets the browser seek without downloading the whole file.

## 💾 Installation

1. Download **AnyVideoToWebMp4Converter.dmg** from [Releases](https://github.com/rpranjan11/AnyVideoToMp4Converter/releases).
2. Open the DMG and **drag the app onto the Applications folder** shown beside it.
3. Launch it from Applications.
4. Installation is complete — you can eject the disk image and delete the downloaded `.dmg`.

A `.zip` is also published; extract it and move the app to Applications yourself.

Requires **macOS 11 or later on Apple Silicon**. Everything needed (FFmpeg and FFprobe) is bundled — there is nothing else to install.

### 🛡️ Bypassing the security warning
The app is not signed with an Apple Developer ID, so macOS blocks it on first launch:

1. **Attempt to launch** the app once. When the warning appears, click **Done**.
2. Open **System Settings** → **Privacy & Security**, scroll to **Security**.
3. Find *"AnyVideoToWebMp4Converter was blocked…"*, click **Open Anyway**, enter your password, confirm **Open**.
4. **Terminal alternative**: `xattr -cr /Applications/AnyVideoToWebMp4Converter.app`

## ⚡ Performance notes

Measured on an M-series Mac with a 1080p 10-bit HEVC source:

| | Result |
| --- | --- |
| Already web-ready 30-min MP4 | **10 s** (181× realtime, 8% CPU) — remuxed, not re-encoded |
| Hardware vs software encode | 11.5× vs 8.9× realtime, and **~12× less CPU** |
| Output size, hardware vs software | 46.5 MB vs 80.7 MB at comparable quality (SSIM 0.946 / 0.954) |
| 2 s GOP vs encoder default | **11.9% smaller** output at identical encode time |
| Queue at 5000 files | ~7 KB memory per job, no thread or descriptor leaks |

Reproduce with `tools/benchmark_encoders.py` and `tools/benchmark_concurrency.py`.

## 🛠 Usage

- **Add files**: click **Add Files** or drop videos anywhere on the window.
- **Start**: run the queue; pick 1 / 2 / 4 parallel conversions in the toolbar.
- **Per file**: Pause / Resume / Cancel while converting, Retry after an error, Open or Reveal the finished MP4, drag the handle to reorder.
- Any `.vtt` subtitle files produced are listed on the file's card and written next to the MP4.
- **Also embed subtitles for Apple/native players** (toolbar, off by default) additionally writes a subtitle track *inside* the MP4 so QuickTime, iPhone, iPad and Apple TV show it in their own subtitle menu. Browser playback is unaffected — it always uses the generated WebVTT files. See [Embedded subtitles](#-embedded-subtitles-optional).

## 💬 Embedded subtitles (optional)

Browsers do **not** render subtitles embedded in an MP4. Measured on real engines:

| Where the subtitles live | Chromium | Safari | QuickTime / iPhone / Apple TV |
| --- | --- | --- | --- |
| `mov_text` track inside the MP4 | 0 text tracks | track listed, **0 cues** | ✅ selectable subtitle track |
| TTML (`stpp`) track inside the MP4 | 0 text tracks | 0 text tracks | ❌ `playable=false` |
| WebVTT `<track>` sidecar (**default**) | ✅ renders | ✅ renders | — (external file) |

So the browser guarantee never changes: **MP4 + external WebVTT `<track>`**. Turning the setting on *adds* a `mov_text` track for native players and keeps every `.vtt` file exactly as it was — an output carrying both renders one subtitle line in Chromium and Safari, from the sidecar. Bitmap subtitles (PGS/VobSub) are still skipped; they are images. TTML is never written.

## ⚙️ Advanced settings

`~/Library/Application Support/AnyVideoToWebMp4Converter/settings.json`:

| Key | Default | Meaning |
| --- | --- | --- |
| `concurrency` | `2` | Files converted in parallel (1, 2 or 4). Also in the toolbar. |
| `embed_subtitles` | `false` | Also write text subtitles into the MP4 as `mov_text` for native players. Also in the toolbar. **Off by default:** it changes nothing for browsers, which always use the WebVTT sidecars, so it is opt-in for people who want one self-contained file for QuickTime/iOS. |
| `keep_chapters` | `false` | Write source chapter markers into the MP4. **Off by default:** ffmpeg stores them as a QuickTime chapter *track*, which makes QuickTime/VLC skip buttons jump between chapters instead of seeking, and whose track duration is taken from the source's chapter range — a 300s conversion produced a chapter track claiming 1811s, and AVFoundation then reported the whole movie as 1811s. |

## 🧪 Development

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest          # unit + real-ffmpeg integration tests
.venv/bin/python converter.py       # run from source
./build_app.sh                      # build .app + DMG + ZIP
```

## 📚 Documentation

- **[ARCHITECTURE.md](ARCHITECTURE.md)** — modules, queue lifecycle, threading model, pause/resume design, validation pipeline, error recovery
- **[DECISION_ENGINE.md](DECISION_ENGINE.md)** — every conversion path and why it is selected, with measurements
- **[CHANGELOG.md](CHANGELOG.md)** — release notes

## 📜 Technical details

- **Backend**: Python 3.11+, modular `app/` package (decision engine, queue engine, FFmpeg runner, pure command builder, output validator)
- **Frontend**: HTML/CSS/JS via `pywebview` (native WKWebView)
- **Engine**: FFmpeg 8.0 + FFprobe (arm64 static builds, checksum-pinned)
- **Bundler**: PyInstaller (onedir)
- **Pause/Resume**: SIGSTOP/SIGCONT process control
- **Logs**: `~/Library/Logs/AnyVideoToWebMp4Converter/app.log`

## ⚠️ Known limitations

- **Dolby Atmos is not preserved.** It rides inside E-AC-3, which no browser can decode, so the audio is converted to AAC-LC.
- **Bitmap subtitles (PGS/VobSub) are skipped** — they are images and cannot become WebVTT.
- **Paused conversions do not survive quitting.** FFmpeg cannot checkpoint an encode; the app asks before discarding them.
- **Not notarised**, so macOS requires a one-time "Open Anyway" on first launch.
- **Apple Silicon only.** The code is architecture-aware, but no Intel build is published.

---
Developed by **Ranjan Ram Pratap**
Explore more projects at [theranjana.com](https://theranjana.com)
