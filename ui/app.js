/* UI client for the Python wire protocol.
 * - One persistent DOM node per job (keyed by id), patched via textContent/style.
 * - No innerHTML with data, no inline handlers: one delegated click listener.
 * - window.__avc.onPush(payload) receives snapshots/deltas from Python.
 */
"use strict";

const jobs = new Map();      // id -> job data (merged)
const nodes = new Map();     // id -> cached element refs
let order = [];
let queue = { running: false, concurrency: 2, embed_subtitles: false, total: 0, done: 0 };
let demoMode = false;

const $ = (sel, el) => (el || document).querySelector(sel);
const listEl = $("#list");
const emptyEl = $("#empty");
const overallEl = $("#overall");
const overallFill = $("#overall-fill");
const overallText = $("#overall-text");
const startBtn = $("#start-btn");
const embedSubsBox = $("#embed-subs");
const dropOverlay = $("#drop-overlay");
const cardTpl = $("#card-tpl");

/* ---------------- formatting ---------------- */

function fmtDuration(s) {
  if (s == null || !isFinite(s)) return "";
  s = Math.round(s);
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
  return h ? `${h}:${String(m).padStart(2, "0")}:${String(sec).padStart(2, "0")}`
           : `${m}:${String(sec).padStart(2, "0")}`;
}

function fmtEta(s) {
  if (s == null || !isFinite(s)) return "";
  if (s < 5) return "a moment";
  if (s < 90) return `${Math.round(s)} s`;
  if (s < 5400) return `${Math.round(s / 60)} min`;
  return `${(s / 3600).toFixed(1)} h`;
}

function fmtSize(b) {
  if (!b) return "";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (b >= 1000 && i < units.length - 1) { b /= 1000; i++; }
  return `${b >= 100 ? Math.round(b) : b.toFixed(1)} ${units[i]}`;
}

/* ---------------- push protocol ---------------- */

window.__avc = {
  onPush(payload) {
    if (!payload) return;
    if (payload.type === "snapshot") {
      jobs.clear();
      if (payload.caps) window.__avcCaps = payload.caps;
      if (payload.settings && payload.settings.concurrency)
        queue.concurrency = payload.settings.concurrency;
      if (payload.settings && payload.settings.embed_subtitles !== undefined)
        queue.embed_subtitles = !!payload.settings.embed_subtitles;
    }
    if (payload.removed) {
      for (const id of payload.removed) {
        jobs.delete(id);
        const n = nodes.get(id);
        if (n) { n.root.remove(); nodes.delete(id); }
      }
    }
    if (payload.jobs) {
      for (const [id, data] of Object.entries(payload.jobs)) {
        jobs.set(id, Object.assign(jobs.get(id) || {}, data));
      }
    }
    if (payload.order) order = payload.order;
    if (payload.queue) queue = Object.assign(queue, payload.queue);
    render(payload.jobs ? Object.keys(payload.jobs) : []);
  },
};

/* ---------------- rendering ---------------- */

function render(changedIds) {
  // reconcile membership + order
  const known = new Set(order);
  for (const [id, n] of nodes) {
    if (!known.has(id) || !jobs.has(id)) { n.root.remove(); nodes.delete(id); }
  }
  let prev = null;
  for (const id of order) {
    const job = jobs.get(id);
    if (!job) continue;
    let n = nodes.get(id);
    if (!n) { n = createCard(id); patchCard(n, job); }
    const el = n.root;
    if (prev ? prev.nextElementSibling !== el : listEl.firstElementChild !== el) {
      listEl.insertBefore(el, prev ? prev.nextElementSibling : listEl.firstElementChild);
    }
    prev = el;
  }
  for (const id of changedIds || []) {
    const n = nodes.get(id), job = jobs.get(id);
    if (n && job) patchCard(n, job);
  }
  emptyEl.hidden = order.length > 0;
  renderToolbar();
  renderOverall();
}

function createCard(id) {
  const frag = cardTpl.content.cloneNode(true);
  const root = frag.querySelector(".card");
  root.dataset.id = id;
  const n = {
    root,
    name: $(".j-name", root),
    badge: $(".j-badge", root),
    meta: $(".j-meta", root),
    dest: $(".j-dest", root),
    track: $(".j-track", root),
    fill: $(".j-fill", root),
    stats: $(".j-stats", root),
    analysis: $(".j-analysis", root),
    compat: $(".j-compat", root),
    strategy: $(".j-strategy", root),
    report: $(".j-report", root),
    subs: $(".j-subs", root),
    warnings: $(".j-warnings", root),
    errbox: $(".j-errbox", root),
    errmsg: $(".j-errmsg", root),
    errdetail: $(".j-errdetail", root),
    btns: {
      pause: $(".j-pause", root), resume: $(".j-resume", root),
      open: $(".j-open", root), reveal: $(".j-reveal", root),
      retry: $(".j-retry", root), cancel: $(".j-cancel", root),
      remove: $(".j-remove", root),
    },
  };
  nodes.set(id, n);
  listEl.appendChild(root);
  return n;
}

/* What the source actually is — container, codecs, bit depth, HDR, subtitles. */
function metaLine(j) {
  const a = j.analysis;
  const parts = [];
  if (j.duration_s != null) parts.push(fmtDuration(j.duration_s));
  if (a) {
    if (a.container) parts.push(a.container);
    if (a.video) parts.push(a.video);
    if (a.resolution) parts.push(a.resolution + (a.fps ? ` @${a.fps}` : ""));
    if (a.dynamic_range) parts.push(a.dynamic_range);
    if (a.audio) parts.push(a.audio);
    if (a.subtitles && a.subtitles !== "none") parts.push(`subs: ${a.subtitles}`);
  } else {
    if (j.resolution) parts.push(j.resolution);
    if (j.vcodec) parts.push(j.vcodec + (j.acodec_summary ? ` + ${j.acodec_summary}` : ""));
  }
  if (j.size_in) parts.push(fmtSize(j.size_in));
  return parts.join(" · ");
}

/* The chosen path, shown before the user presses Start. */
function patchAnalysis(n, j) {
  const a = j.analysis;
  const key = a ? `${a.strategy}|${a.compatible}|${a.encoder}|${a.blockers.join(",")}` : "";
  if (key === n._anKey) return;
  n._anKey = key;
  n.analysis.hidden = !a;
  if (!a) return;

  n.compat.textContent = a.compatible ? "Browser ready" : "Needs conversion";
  n.compat.className = "j-compat compat-tag " + (a.compatible ? "compat-ok" : "compat-no");
  n.compat.title = a.compatible
    ? "Every stream is already browser-decodable; only the container is rewritten."
    : "Not playable in browsers as-is: " + (a.blockers || []).join("; ");

  let text = a.strategy_label;
  if (a.encoder) text += ` (${a.encoder} encoder)`;
  if (a.speed_note && !a.speed_note.startsWith("encode")) text += ` · ${a.speed_note}`;
  n.strategy.textContent = text;
  n.strategy.title = (a.steps || [])
    .map((s) => `${s.kind}: ${s.action}${s.target ? " → " + s.target : ""} — ${s.reason}`)
    .join("\n");
}

/* The post-conversion compatibility checklist. */
function patchReport(n, j) {
  const rep = j.report;
  const key = rep ? rep.map((r) => (r.ok ? "1" : "0") + r.text).join("|") : "";
  if (key === n._repKey) return;
  n._repKey = key;
  n.report.hidden = !rep;
  n.report.textContent = "";
  if (!rep) return;
  for (const item of rep) {
    const span = document.createElement("span");
    span.className = "report-item " + (item.ok ? "rep-ok" : "rep-bad");
    span.textContent = (item.ok ? "✓ " : "✗ ") + item.text;
    n.report.appendChild(span);
  }
}

function statsLine(j) {
  const pct = j.percent != null ? `${j.percent.toFixed(1)}%` : "";
  switch (j.state) {
    case "converting": {
      const bits = [pct];
      if (j.speed_x) bits.push(`${j.speed_x.toFixed(2)}×`);
      if (j.fps) bits.push(`${Math.round(j.fps)} fps`);
      if (j.elapsed_s) bits.push(`${fmtDuration(j.elapsed_s)} elapsed`);
      if (j.eta_s != null) bits.push(`${fmtEta(j.eta_s)} left`);
      return bits.filter(Boolean).join(" · ");
    }
    case "paused":
      return pct ? `Paused at ${pct}` : "Paused";
    case "resuming":
      return "Waiting for a free slot…";
    case "done": {
      const bits = [];
      if (j.size_out) bits.push(fmtSize(j.size_out));
      if (j.speed_x) bits.push(`${j.speed_x.toFixed(2)}× average`);
      if (j.elapsed_s) bits.push(`in ${fmtDuration(j.elapsed_s)}`);
      return bits.join(" · ");
    }
    case "error":
      return j.attempt > 1 ? `Failed (attempt ${j.attempt})` : "";
    default:
      return "";
  }
}

function patchCard(n, j) {
  n.name.textContent = j.name || "";
  n.name.title = j.path || "";
  n.badge.textContent = j.state_text || "";
  n.badge.className = `j-badge st-${j.state}`;
  n.meta.textContent = metaLine(j);
  patchAnalysis(n, j);
  patchReport(n, j);
  n.dest.textContent = j.dest || "";
  n.dest.title = j.dest || "";

  const converting = j.state === "converting" || j.state === "paused" || j.state === "resuming";
  n.track.hidden = !(converting || j.state === "done");
  const pct = j.state === "done" ? 100 : j.percent;
  n.fill.classList.toggle("indeterminate", converting && pct == null);
  n.fill.classList.toggle("paused", j.state === "paused");
  n.fill.style.width = pct != null ? `${pct}%` : "30%";

  n.stats.textContent = statsLine(j);

  n.btns.pause.hidden = !j.can_pause;
  n.btns.resume.hidden = !j.can_resume;
  n.btns.cancel.hidden = !j.can_cancel;
  n.btns.retry.hidden = !j.can_retry;
  n.btns.remove.hidden = !j.can_remove;
  n.btns.open.hidden = !j.can_open;
  n.btns.reveal.hidden = !(j.can_open || j.dest);

  // Rebuild message DOM only when the text actually changes. Progress ticks at
  // 5Hz, and re-creating these nodes every tick made old warnings visibly
  // re-appear over and over (and flicker) during and after a pause.
  const warns = j.warnings || [];
  const warnKey = warns.join(" ");
  if (warnKey !== n._warnKey) {
    n._warnKey = warnKey;
    n.warnings.hidden = warns.length === 0;
    n.warnings.textContent = "";
    for (const w of warns) {
      const div = document.createElement("div");
      div.textContent = `⚠ ${w}`;
      n.warnings.appendChild(div);
    }
  }

  const errKey = j.error ? `${j.error.message} ${j.error.detail || ""}` : "";
  if (errKey !== n._errKey) {
    n._errKey = errKey;
    n.errbox.hidden = !j.error;
    if (j.error) {
      n.errmsg.textContent = j.error.message || "Conversion failed.";
      n.errdetail.textContent = j.error.detail || "(no details captured)";
    }
  }

  // Two different things, never conflated: the .vtt files are what browsers
  // render via <track>; an embedded track is only ever seen by native players.
  const vtts = j.vtt_files || [];
  const embedded = j.embedded_subs || [];
  const subsKey = vtts.join(" ") + "|" + embedded.join(" ");
  if (subsKey !== n._subsKey) {
    n._subsKey = subsKey;
    n.subs.hidden = vtts.length === 0 && embedded.length === 0;
    n.subs.textContent = "";
    if (vtts.length) {
      const row = document.createElement("div");
      row.textContent =
        `⤷ ${vtts.length} WebVTT subtitle file${vtts.length > 1 ? "s" : ""}` +
        ` for browser playback: ${vtts.join(", ")}`;
      n.subs.appendChild(row);
    }
    if (embedded.length) {
      const row = document.createElement("div");
      row.className = "subs-native";
      row.textContent =
        `⤷ ${embedded.length} subtitle track${embedded.length > 1 ? "s" : ""}` +
        ` embedded for Apple/native players (${embedded.join(", ")})` +
        ` — browsers use the WebVTT files above`;
      n.subs.appendChild(row);
    }
  }
}

function renderToolbar() {
  startBtn.textContent = queue.running ? "Stop" : "Start";
  startBtn.classList.toggle("primary", !queue.running && order.length > 0);
  for (const b of document.querySelectorAll("#concurrency-seg button")) {
    b.classList.toggle("active", Number(b.dataset.concurrency) === queue.concurrency);
  }
  // Only write when it differs, so a 5Hz push never fights the user mid-click.
  if (embedSubsBox && embedSubsBox.checked !== !!queue.embed_subtitles) {
    embedSubsBox.checked = !!queue.embed_subtitles;
  }
}

function renderOverall() {
  const show = queue.total > 0;
  overallEl.hidden = !show;
  if (!show) return;
  overallFill.style.width = `${queue.overall_percent || 0}%`;
  const bits = [`${queue.done || 0} of ${queue.total} done`];
  if (queue.active) bits.push(`${queue.active} active`);
  if (queue.overall_eta_s != null && queue.running) bits.push(`~${fmtEta(queue.overall_eta_s)} left`);
  overallText.textContent = bits.join(" · ");
}

/* ---------------- actions ---------------- */

function api() {
  return window.pywebview && window.pywebview.api;
}

document.addEventListener("click", (e) => {
  const btn = e.target.closest("[data-action]");
  if (!btn) return;
  const action = btn.dataset.action;
  const card = btn.closest(".card");
  const id = card ? card.dataset.id : null;
  const a = api();
  if (!a) return;
  switch (action) {
    case "add": a.select_files(); break;
    case "toggle-queue": queue.running ? a.stop_queue() : a.start_queue(); break;
    case "clear-finished": a.clear_finished(); break;
    case "open-log": a.open_log(); break;
    case "pause": if (id) a.pause_job(id); break;
    case "resume": if (id) a.resume_job(id); break;
    case "cancel": if (id) a.cancel_job(id); break;
    case "retry": if (id) a.retry_job(id); break;
    case "remove": if (id) a.remove_job(id); break;
    case "open": if (id) a.open_output(id); break;
    case "reveal": if (id) a.reveal(id); break;
  }
});

document.addEventListener("click", (e) => {
  const seg = e.target.closest("[data-concurrency]");
  if (seg && api()) api().set_concurrency(Number(seg.dataset.concurrency));
});

if (embedSubsBox) {
  embedSubsBox.addEventListener("change", () => {
    queue.embed_subtitles = embedSubsBox.checked;   // optimistic; Python echoes back
    if (api()) api().set_embed_subtitles(embedSubsBox.checked);
  });
}

/* ---------------- file drag & drop ----------------
 * The real drop handling lives in Python (that's how pywebview exposes full
 * paths). JS only: allow the drop, show the overlay, avoid file:// navigation. */

let dragDepth = 0;

function hasFiles(e) {
  return e.dataTransfer && Array.from(e.dataTransfer.types || []).includes("Files");
}

document.addEventListener("dragenter", (e) => {
  if (!hasFiles(e)) return;
  e.preventDefault();
  dragDepth++;
  dropOverlay.hidden = false;
});

document.addEventListener("dragover", (e) => {
  e.preventDefault();
  if (hasFiles(e)) e.dataTransfer.dropEffect = "copy";
});

document.addEventListener("dragleave", (e) => {
  if (!hasFiles(e)) return;
  dragDepth = Math.max(0, dragDepth - 1);
  if (dragDepth === 0) dropOverlay.hidden = true;
});

document.addEventListener("drop", (e) => {
  e.preventDefault(); // stop WebKit from navigating to the file
  dragDepth = 0;
  dropOverlay.hidden = true;
});

/* ---------------- reorder (internal drag) ---------------- */

let draggingId = null;

listEl.addEventListener("mousedown", (e) => {
  const handle = e.target.closest(".drag-handle");
  const card = e.target.closest(".card");
  if (handle && card) card.draggable = true;
});

listEl.addEventListener("dragstart", (e) => {
  const card = e.target.closest(".card");
  if (!card || !card.draggable) { e.preventDefault(); return; }
  draggingId = card.dataset.id;
  card.classList.add("dragging");
  e.dataTransfer.setData("application/x-avc-job", draggingId);
  e.dataTransfer.effectAllowed = "move";
});

listEl.addEventListener("dragover", (e) => {
  if (!draggingId) return;
  e.preventDefault();
  e.dataTransfer.dropEffect = "move";
  const card = e.target.closest(".card");
  clearDragMarkers();
  if (card && card.dataset.id !== draggingId) {
    const rect = card.getBoundingClientRect();
    const before = e.clientY < rect.top + rect.height / 2;
    card.classList.add(before ? "drag-over-top" : "drag-over-bottom");
  }
});

listEl.addEventListener("drop", (e) => {
  if (!draggingId) return;
  e.preventDefault();
  e.stopPropagation();
  const target = e.target.closest(".card");
  if (target && target.dataset.id !== draggingId) {
    const rect = target.getBoundingClientRect();
    const before = e.clientY < rect.top + rect.height / 2;
    const next = order.filter((x) => x !== draggingId);
    let idx = next.indexOf(target.dataset.id);
    if (!before) idx += 1;
    next.splice(idx, 0, draggingId);
    order = next;
    if (api()) api().reorder(next);
    render([]);
  }
  endDrag();
});

listEl.addEventListener("dragend", endDrag);

function clearDragMarkers() {
  for (const el of listEl.querySelectorAll(".drag-over-top, .drag-over-bottom")) {
    el.classList.remove("drag-over-top", "drag-over-bottom");
  }
}

function endDrag() {
  clearDragMarkers();
  for (const el of listEl.querySelectorAll(".card")) {
    el.classList.remove("dragging");
    el.draggable = false;
  }
  draggingId = null;
}

/* ---------------- boot ---------------- */

function boot() {
  const a = api();
  if (!a) return;
  a.get_snapshot().then((payloads) => {
    for (const p of payloads || []) window.__avc.onPush(p);
  }).catch(() => {});
}

window.addEventListener("pywebviewready", boot);

/* Dev preview (opening ui/index.html in a plain browser): render sample data
 * so layout/theme can be checked without the Python backend. */
setTimeout(() => {
  if (window.pywebview || window.__avcBooted) return;
  if (location.protocol !== "http:" && location.protocol !== "https:" && location.protocol !== "file:") return;
  demoMode = true;
  const fullAnalysis = {
    container: "MATROSKA", video: "HEVC Main 10 10-bit", resolution: "1920×1080",
    fps: 25, bit_depth: 10, dynamic_range: "SDR",
    audio: "E-AC-3 5.1(side) [hin]", subtitles: "SRT [eng]",
    compatible: false, blockers: ["HEVC has no browser decoder"],
    strategy: "full", strategy_label: "Full conversion — convert video and audio",
    encoder: "hardware", speed_note: "encode-bound",
    steps: [{ kind: "video", action: "transcode", source: "HEVC",
              target: "H.264 High", reason: "HEVC has no browser decoder" }],
  };
  const demo = (id, extra) => [id, Object.assign({
    id, name: `Sample ${id}.mkv`, path: `/Users/demo/Movies/sample ${id}.mkv`,
    dest: `/Users/demo/Movies/sample ${id}.mp4`, state: "ready", state_text: "Ready",
    percent: null, speed_x: 0, fps: 0, eta_s: null, elapsed_s: 0,
    duration_s: 5405, size_in: 1.4e9, analysis: fullAnalysis,
    warnings: [], can_cancel: true,
  }, extra)];
  const payload = {
    type: "snapshot",
    order: ["a", "b", "c", "d", "e"],
    jobs: Object.fromEntries([
      demo("a", { state: "converting", state_text: "Converting", percent: 42.7, speed_x: 4.78,
                  fps: 143, eta_s: 645, elapsed_s: 512, can_pause: true }),
      demo("b", { state: "paused", state_text: "Paused", percent: 71.2, can_resume: true }),
      demo("c", { state: "done", state_text: "Finished", percent: 100, speed_x: 6.1,
                  elapsed_s: 883, size_out: 0.9e9, can_open: true, can_remove: true,
                  can_cancel: false, state: "done",
                  analysis: Object.assign({}, fullAnalysis, {
                    container: "MP4", video: "H.264 High", audio: "AAC-LC stereo [eng]",
                    compatible: true, blockers: [], strategy: "remux",
                    strategy_label: "Remux only — copy video and audio",
                    encoder: "", speed_note: "stream copy — completes at disk speed" }),
                  vtt_files: ["sample c.eng.vtt", "sample c.fra.vtt"],
                  embedded_subs: ["eng", "fra"],
                  report: [
                    { ok: true, text: "Browser compatible" },
                    { ok: true, text: "Fast start (moov at front)" },
                    { ok: true, text: "Seeking verified — keyframe every 2.0s" },
                    { ok: true, text: "H.264 High" },
                    { ok: true, text: "Audio: AAC-LC" },
                    { ok: true, text: "Progressive download ready" },
                    { ok: true, text: "Embedded subtitles for native players: 2 MP4 text tracks (eng, fra)" },
                  ],
                  warnings: [] }),
      demo("d", { state: "error", state_text: "Error", can_retry: true, can_remove: true,
                  can_cancel: false,
                  error: { code: "CORRUPT_INPUT",
                           message: "The file appears to be corrupted or is not a valid video.",
                           detail: "[matroska,webm] Format detected only with low score.\nInvalid data found when processing input" } }),
      demo("e", {}),
    ]),
    queue: { running: true, concurrency: 2, embed_subtitles: true,
             total: 5, done: 1, active: 2,
             overall_percent: 43, overall_eta_s: 1180 },
  };
  window.__avc.onPush(payload);
}, 800);
