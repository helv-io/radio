// Opt-in 4-stage sequential WebGPU Browser Worker & Model Manager for helv.io Radio.
// Dynamically imported only when enabled or when Settings opens on a WebGPU desktop browser.
//
// Sequential stages (one pipeline in VRAM at a time, dispose() between stages):
//   Stage 1 (optional): @huggingface/transformers@4.3.2 -> onnx-community/Qwen3-4B-Instruct-2507-ONNX (q4f16)
//   Stage 2:            @huggingface/diffusers@0.0.1-preview.2 -> ACE-Music/acestep-v15-xl-turbo-diffusers
//   Stage 3 (optional): @huggingface/diffusers@0.0.1-preview.2 -> unsloth/Qwen-Image-2.1-Turbo-GGUF
//   Stage 4 (optional): @huggingface/transformers@4.3.2 -> onnx-community/whisper-large-v3-turbo_timestamped

export const TRANSFORMERS_VERSION = "4.3.2";
export const TRANSFORMERS_CDN = "https://cdn.jsdelivr.net/npm/@huggingface/transformers@" + TRANSFORMERS_VERSION;
export const TEXT_MODEL_ID = "onnx-community/Qwen3-4B-Instruct-2507-ONNX";
export const TEXT_DTYPE = "q4f16";
const TEXT_ENGINE_LABEL = "Qwen3-4B-Instruct-2507 (WebGPU)";

export const DIFFUSERS_VERSION = "0.0.1-preview.2";
export const DIFFUSERS_CDN = "https://cdn.jsdelivr.net/npm/@huggingface/diffusers@" + DIFFUSERS_VERSION;
export const MODEL_ID = "ACE-Music/acestep-v15-xl-turbo-diffusers";
const ENGINE_LABEL = "ACE-Step 1.5 XL Turbo (WebGPU)";

export const ART_MODEL_ID = "unsloth/Qwen-Image-2.1-Turbo-GGUF";
const ART_ENGINE_LABEL = "Qwen-Image 2.1 Turbo (WebGPU)";

export const ALIGN_MODEL_ID = "onnx-community/whisper-large-v3-turbo_timestamped";
export const ALIGN_DTYPE = { encoder_model: "fp16", decoder_model_merged: "q4" };
const ALIGN_ENGINE_LABEL = "Whisper Large v3 Turbo (WebGPU)";

const HEARTBEAT_MS = 12000;
const POLL_MS = 4000;
const ERROR_BACKOFF_MS = 8000;
const CACHED_THRESHOLD_BYTES = 1024 * 1024; // 1 MB
const GAP_BLANK = 6.0;
const SECTION_RE = /^\s*[\[(].*[\])]\s*$/;

export const MODELS = [
  {
    key: "text",
    title: "Maestro · Text",
    repo: TEXT_MODEL_ID,
    approxBytes: 2.5e9,
    matchRepos: [TEXT_MODEL_ID],
    cacheApi: ["transformers-cache"],
    idb: [],
  },
  {
    key: "audio",
    title: "ACE-Step · Audio",
    repo: MODEL_ID,
    approxBytes: 10.8e9,
    matchRepos: [MODEL_ID],
    cacheApi: ["resource-cache-v1"],
    idb: ["safetensors-cache-v1"],
  },
  {
    key: "art",
    title: "Qwen-Image · Art",
    repo: ART_MODEL_ID,
    approxBytes: 9.3e9,
    matchRepos: [
      ART_MODEL_ID,
      "Qwen/Qwen-Image-2.1-Turbo",
      "unsloth/Qwen3-VL-8B-Instruct-GGUF",
      "Qwen/Qwen3-VL-8B-Instruct-GGUF",
    ],
    cacheApi: ["resource-cache-v1"],
    idb: ["gguf-cache-v1", "safetensors-cache-v1"],
  },
  {
    key: "align",
    title: "Whisper · Sync",
    repo: ALIGN_MODEL_ID,
    approxBytes: 1.61e9,
    matchRepos: [ALIGN_MODEL_ID],
    cacheApi: ["transformers-cache"],
    idb: [],
  },
];

const MODEL_BY_KEY = Object.fromEntries(MODELS.map(m => [m.key, m]));

// ---------- Stage 4: 16 kHz mono resampling & radio_lrc.py Needleman-Wunsch alignment ----------
export function resampleTo16kMono(rawAudio) {
  const data = rawAudio && (rawAudio.audio || rawAudio.data);
  const sr = Number(rawAudio && rawAudio.sampling_rate) || 48000;
  const ch = Math.max(1, Number(rawAudio && rawAudio.channels) || 1);
  if (!data || !data.length) return new Float32Array(0);
  const frames = Math.floor(data.length / ch);
  const targetSr = 16000;
  const outLen = Math.max(1, Math.round(frames * targetSr / sr));
  const out = new Float32Array(outLen);
  const ratio = sr / targetSr;
  for (let i = 0; i < outLen; i++) {
    const pos = i * ratio;
    const i0 = Math.min(frames - 1, Math.floor(pos));
    const i1 = Math.min(frames - 1, i0 + 1);
    const frac = pos - i0;
    let s0 = 0, s1 = 0;
    const o0 = i0 * ch, o1 = i1 * ch;
    for (let c = 0; c < ch; c++) {
      s0 += data[o0 + c];
      s1 += data[o1 + c];
    }
    out[i] = (s0 * (1 - frac) + s1 * frac) / ch;
  }
  return out;
}

export function lyricLines(lyrics) {
  const out = [];
  for (const ln of String(lyrics || "").split(/\r?\n/)) {
    const s = ln.trim();
    if (!s || SECTION_RE.test(s)) continue;
    out.push(s);
  }
  return out;
}

export function normWords(s) {
  const clean = String(s || "")
    .normalize("NFKD")
    .replace(/[\u0300-\u036f]/g, "")
    .toLowerCase()
    .replace(/['’]/g, "");
  return clean.match(/[a-z0-9]+/g) || [];
}

function wordSim(a, b) {
  if (a === b) return 1.0;
  if (a.length < 3 || b.length < 3) return 0.0;
  const n = a.length, m = b.length;
  let prev = new Uint16Array(m + 1);
  let cur = new Uint16Array(m + 1);
  for (let i = 1; i <= n; i++) {
    const ca = a.charCodeAt(i - 1);
    for (let j = 1; j <= m; j++) {
      if (ca === b.charCodeAt(j - 1)) cur[j] = prev[j - 1] + 1;
      else cur[j] = prev[j] >= cur[j - 1] ? prev[j] : cur[j - 1];
    }
    const tmp = prev; prev = cur; cur = tmp;
    cur.fill(0);
  }
  return (2 * prev[m]) / (n + m);
}

function nwAlign(lw, tw) {
  const n = lw.length, m = tw.length;
  const GAP_L = -1.0, GAP_T = -0.4;
  const cols = m + 1;
  const score = new Float32Array((n + 1) * cols);
  const back = new Uint8Array((n + 1) * cols);
  for (let i = 1; i <= n; i++) {
    score[i * cols] = i * GAP_L;
    back[i * cols] = 1;
  }
  for (let j = 1; j <= m; j++) {
    score[j] = 0.0;
    back[j] = 2;
  }
  for (let i = 1; i <= n; i++) {
    const a = lw[i - 1];
    const row = i * cols;
    const prev = (i - 1) * cols;
    const gapT = i === n ? 0.0 : GAP_T;
    for (let j = 1; j <= m; j++) {
      const s = wordSim(a, tw[j - 1]);
      const d = score[prev + j - 1] + (s >= 0.999 ? 2.0 : (s >= 0.75 ? 1.2 : -0.8));
      const u = score[prev + j] + GAP_L;
      const l = score[row + j - 1] + gapT;
      if (d >= u && d >= l) {
        score[row + j] = d; back[row + j] = 0;
      } else if (u >= l) {
        score[row + j] = u; back[row + j] = 1;
      } else {
        score[row + j] = l; back[row + j] = 2;
      }
    }
  }
  const res = new Array(n).fill(null);
  let i = n, j = m;
  while (i > 0 && j >= 0) {
    if (j === 0) { i -= 1; continue; }
    const b = back[i * cols + j];
    if (b === 0) {
      if (wordSim(lw[i - 1], tw[j - 1]) >= 0.75) res[i - 1] = j - 1;
      i -= 1; j -= 1;
    } else if (b === 1) {
      i -= 1;
    } else {
      j -= 1;
    }
  }
  return res;
}

function fmtLrcTs(t) {
  const cs = Math.max(0, Math.round(t * 100));
  const mm = String(Math.floor(cs / 6000)).padStart(2, "0");
  const ss = String(Math.floor(cs / 100) % 60).padStart(2, "0");
  const cc = String(cs % 100).padStart(2, "0");
  return mm + ":" + ss + "." + cc;
}

export function extractWhisperWords(result, duration) {
  const words = [];
  const chunks = (result && Array.isArray(result.chunks)) ? result.chunks : [];
  for (const ch of chunks) {
    if (!ch || !ch.text || !Array.isArray(ch.timestamp)) continue;
    const s = typeof ch.timestamp[0] === "number" ? ch.timestamp[0] : 0;
    const e = typeof ch.timestamp[1] === "number" ? ch.timestamp[1] : Math.min(duration || s + 0.4, s + 0.4);
    const toks = normWords(ch.text);
    if (!toks.length) continue;
    const step = toks.length > 1 ? Math.max(0.05, (e - s) / toks.length) : (e - s);
    for (let k = 0; k < toks.length; k++) {
      words.push([toks[k], s + k * step, Math.max(s + (k + 1) * step, s + k * step + 0.05)]);
    }
  }
  return words;
}

export function alignLyricsToWords(lyrics, words, duration, meta = {}) {
  const lines = lyricLines(lyrics);
  if (!lines.length || !words || !words.length) return "";
  const lw = [], owner = [];
  for (let k = 0; k < lines.length; k++) {
    for (const w of normWords(lines[k])) { lw.push(w); owner.push(k); }
  }
  if (!lw.length) return "";
  const idx = nwAlign(lw, words.map(w => w[0]));
  const starts = new Array(lines.length).fill(null);
  const ends = new Array(lines.length).fill(null);
  for (let k = 0; k < lines.length; k++) {
    const pos = [];
    for (let p = 0; p < owner.length; p++) if (owner[p] === k) pos.push(p);
    const hit = pos.filter(p => idx[p] !== null).map(p => [p, idx[p]]);
    if (!hit.length || hit.length < Math.max(1, Math.round(pos.length * 0.25))) continue;
    const [p0, j0] = hit[0];
    starts[k] = Math.max(0.0, words[j0][1] - 0.30 * (p0 - pos[0]));
    const [pl, jl] = hit[hit.length - 1];
    ends[k] = words[jl][2] + 0.30 * (pos[pos.length - 1] - pl);
  }
  let last = -1.0;
  for (let k = 0; k < lines.length; k++) {
    if (starts[k] !== null) {
      if (starts[k] <= last) { starts[k] = null; ends[k] = null; }
      else last = starts[k];
    }
  }
  const known = [];
  for (let k = 0; k < lines.length; k++) if (starts[k] !== null) known.push(k);
  if (!known.length) return "";
  const wc = lines.map(l => Math.max(1, normWords(l).length));
  const sumWc = (a, b) => { let s = 0; for (let i = a; i < b; i++) s += wc[i]; return s; };
  for (let k = 0; k < lines.length; k++) {
    if (starts[k] !== null) continue;
    let prev = null, nxt = null;
    for (const q of known) { if (q < k) prev = q; else if (q > k && nxt === null) nxt = q; }
    if (prev !== null && nxt !== null) {
      const a = (ends[prev] !== null && ends[prev] < starts[nxt]) ? ends[prev] : starts[prev];
      const tot = sumWc(prev + 1, nxt);
      const before = sumWc(prev + 1, k);
      starts[k] = a + (starts[nxt] - a) * before / Math.max(1, tot);
    } else if (prev !== null) {
      starts[k] = (ends[prev] !== null ? ends[prev] : starts[prev]) + 0.35 * sumWc(prev + 1, k) + 0.3;
    } else {
      starts[k] = Math.max(0.0, starts[nxt] - 0.35 * sumWc(k, nxt) - 0.3);
    }
    ends[k] = null;
  }
  const dur = Math.max(1, Number(duration) || 60);
  const out = [];
  for (let k = 0; k < lines.length; k++) {
    let t = Math.min(starts[k], Math.max(0.0, dur - 0.5));
    if (out.length && t <= out[out.length - 1][0]) t = out[out.length - 1][0] + 0.05;
    out.push([t, lines[k]]);
    const nxtT = k + 1 < lines.length ? starts[k + 1] : dur;
    if (ends[k] !== null && nxtT - ends[k] > GAP_BLANK) {
      out.push([ends[k] + 0.4, ""]);
    }
  }
  const head = [];
  if (meta.title) head.push("[ti:" + meta.title + "]");
  if (meta.artist) head.push("[ar:" + meta.artist + "]");
  if (dur) {
    const lm = String(Math.floor(dur / 60)).padStart(2, "0");
    const ls = String(Math.floor(dur) % 60).padStart(2, "0");
    head.push("[length:" + lm + ":" + ls + "]");
  }
  head.push("[by:radio.helv.io browser-worker]");
  const body = out.map(([t, txt]) => txt ? ("[" + fmtLrcTs(t) + "] " + txt) : ("[" + fmtLrcTs(t) + "]"));
  return head.concat(body).join("\n") + "\n";
}

// ---------- Real Cache API + IndexedDB inspection & deletion ----------
function matchesModel(urlOrKey, model) {
  const s = String(urlOrKey || "").toLowerCase();
  return model.matchRepos.some(r => s.includes(r.toLowerCase()));
}

function idbReq(req) {
  return new Promise((resolve, reject) => {
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

async function existingIdbNames() {
  if (typeof indexedDB === "undefined") return new Set();
  if (typeof indexedDB.databases === "function") {
    try {
      const list = await indexedDB.databases();
      return new Set(list.map(d => d && d.name).filter(Boolean));
    } catch {}
  }
  return new Set(["safetensors-cache-v1", "gguf-cache-v1"]);
}

function openExistingIdb(name) {
  return new Promise((resolve) => {
    if (typeof indexedDB === "undefined") return resolve(null);
    let created = false;
    const req = indexedDB.open(name);
    req.onupgradeneeded = () => {
      created = true;
      try { req.transaction.abort(); } catch {}
    };
    req.onsuccess = () => {
      const db = req.result;
      if (created) { try { db.close(); } catch {} return resolve(null); }
      resolve(db);
    };
    req.onerror = () => resolve(null);
    req.onblocked = () => resolve(null);
  });
}

async function inspectIdbDb(dbName, modelsToMeasure) {
  const out = Object.fromEntries(modelsToMeasure.map(m => [m.key, { bytes: 0, files: 0 }]));
  const db = await openExistingIdb(dbName);
  if (!db) return out;
  try {
    if (!db.objectStoreNames.contains("meta") || !db.objectStoreNames.contains("chunks")) return out;
    const tx = db.transaction(["meta", "chunks"], "readonly");
    const metaStore = tx.objectStore("meta");
    const chunkStore = tx.objectStore("chunks");
    const keys = (await idbReq(metaStore.getAllKeys())).filter(k => typeof k === "string");
    for (const k of keys) {
      const hit = modelsToMeasure.find(m => m.idb.includes(dbName) && matchesModel(k, m));
      if (!hit) continue;
      let bytes = 0;
      try {
        const range = IDBKeyRange.bound([k], [k, [], []]);
        const chunkKeys = await idbReq(chunkStore.getAllKeys(range));
        for (const ck of chunkKeys) {
          if (Array.isArray(ck) && typeof ck[1] === "number" && typeof ck[2] === "number" && ck[2] > ck[1]) {
            bytes += ck[2] - ck[1];
          }
        }
      } catch {}
      out[hit.key].bytes += bytes;
      out[hit.key].files += 1;
    }
  } catch {}
  finally {
    try { db.close(); } catch {}
  }
  return out;
}

async function deleteFromIdbDb(dbName, model) {
  const db = await openExistingIdb(dbName);
  if (!db) return 0;
  let removed = 0;
  try {
    if (!db.objectStoreNames.contains("meta") || !db.objectStoreNames.contains("chunks")) return 0;
    const rtx = db.transaction(["meta"], "readonly");
    const keys = (await idbReq(rtx.objectStore("meta").getAllKeys())).filter(k => typeof k === "string" && matchesModel(k, model));
    if (!keys.length) return 0;
    const wtx = db.transaction(["chunks", "meta"], "readwrite");
    const chunkStore = wtx.objectStore("chunks");
    const metaStore = wtx.objectStore("meta");
    for (const k of keys) {
      chunkStore.delete(IDBKeyRange.bound([k], [k, [], []]));
      metaStore.delete(k);
      removed += 1;
    }
    await new Promise((resolve, reject) => {
      wtx.oncomplete = () => resolve();
      wtx.onabort = () => reject(wtx.error);
      wtx.onerror = () => reject(wtx.error);
    });
  } catch {}
  finally {
    try { db.close(); } catch {}
  }
  return removed;
}

async function inspectCacheApi(cacheName, modelsToMeasure) {
  const out = Object.fromEntries(modelsToMeasure.map(m => [m.key, { bytes: 0, files: 0 }]));
  if (typeof caches === "undefined") return out;
  try {
    const names = await caches.keys();
    if (!names.includes(cacheName)) return out;
    const cache = await caches.open(cacheName);
    const reqs = await cache.keys();
    for (const req of reqs) {
      const hit = modelsToMeasure.find(m => m.cacheApi.includes(cacheName) && matchesModel(req.url, m));
      if (!hit) continue;
      let bytes = 0;
      try {
        const res = await cache.match(req);
        if (res) {
          const cl = res.headers.get("content-length");
          if (cl && /^\d+$/.test(cl)) {
            bytes = Number(cl);
          } else {
            const blob = await res.blob();
            bytes = blob.size || 0;
          }
        }
      } catch {}
      out[hit.key].bytes += bytes;
      out[hit.key].files += 1;
    }
  } catch {}
  return out;
}

async function deleteFromCacheApi(cacheName, model) {
  if (typeof caches === "undefined") return 0;
  let removed = 0;
  try {
    const names = await caches.keys();
    if (!names.includes(cacheName)) return 0;
    const cache = await caches.open(cacheName);
    const reqs = await cache.keys();
    for (const req of reqs) {
      if (matchesModel(req.url, model)) {
        if (await cache.delete(req)) removed += 1;
      }
    }
  } catch {}
  return removed;
}

export async function inspectStorage() {
  const perModel = Object.fromEntries(MODELS.map(m => [m.key, { bytes: 0, files: 0, cached: false }]));
  const idbSet = await existingIdbNames();
  const idbNames = ["safetensors-cache-v1", "gguf-cache-v1"].filter(n => idbSet.has(n));
  const cacheNames = ["transformers-cache", "resource-cache-v1"];

  const [idbResults, cacheResults, est, persisted] = await Promise.all([
    Promise.all(idbNames.map(n => inspectIdbDb(n, MODELS))),
    Promise.all(cacheNames.map(n => inspectCacheApi(n, MODELS))),
    (navigator.storage && typeof navigator.storage.estimate === "function")
      ? navigator.storage.estimate().catch(() => ({}))
      : Promise.resolve({}),
    (navigator.storage && typeof navigator.storage.persisted === "function")
      ? navigator.storage.persisted().catch(() => false)
      : Promise.resolve(false),
  ]);

  for (const res of [...idbResults, ...cacheResults]) {
    for (const m of MODELS) {
      perModel[m.key].bytes += res[m.key].bytes;
      perModel[m.key].files += res[m.key].files;
    }
  }
  let totalModelBytes = 0;
  for (const m of MODELS) {
    perModel[m.key].cached = perModel[m.key].bytes >= CACHED_THRESHOLD_BYTES;
    totalModelBytes += perModel[m.key].bytes;
  }

  return {
    models: perModel,
    totalModelBytes,
    originUsage: typeof est.usage === "number" ? est.usage : 0,
    originQuota: typeof est.quota === "number" ? est.quota : 0,
    persisted: !!persisted,
  };
}

export async function requestPersistentStorage() {
  if (!navigator.storage || typeof navigator.storage.persist !== "function") return false;
  try { return !!(await navigator.storage.persist()); } catch { return false; }
}

export async function deleteModelCache(key) {
  const model = MODEL_BY_KEY[key];
  if (!model) return 0;
  let removed = 0;
  for (const dbName of model.idb) removed += await deleteFromIdbDb(dbName, model);
  for (const cacheName of model.cacheApi) removed += await deleteFromCacheApi(cacheName, model);
  return removed;
}

export async function deleteAllModelsCache() {
  let removed = 0;
  for (const m of MODELS) removed += await deleteModelCache(m.key);
  return removed;
}

function makeWorkerId() {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID().replace(/-/g, "").slice(0, 24);
  }
  return "bw_" + Math.random().toString(36).slice(2, 14) + Date.now().toString(36);
}

async function postJson(url, body) {
  const r = await fetch(url, {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  let data = null;
  try { data = await r.json(); } catch {}
  if (!r.ok) {
    const msg = (data && (data.detail || data.error)) || ("HTTP " + r.status);
    throw new Error(typeof msg === "string" ? msg : "HTTP " + r.status);
  }
  return data;
}

function extractGeneratedText(out) {
  if (!out) return "";
  const first = Array.isArray(out) ? out[0] : out;
  const gen = first && first.generated_text;
  if (typeof gen === "string") return gen;
  if (Array.isArray(gen) && gen.length) {
    const last = gen[gen.length - 1];
    if (last && typeof last.content === "string") return last.content;
  }
  return "";
}

export async function probeWebGpu() {
  if (typeof navigator === "undefined" || !navigator.gpu) {
    return { ok: false, reason: "Requires WebGPU", gpu: "" };
  }
  try {
    const adapter = await navigator.gpu.requestAdapter();
    if (!adapter) {
      return { ok: false, reason: "No WebGPU adapter", gpu: "" };
    }
    const info = adapter.info || {};
    const gpu = [info.description, info.device, info.vendor].filter(Boolean).join(" ").trim() || "WebGPU";
    return { ok: true, reason: "", gpu };
  } catch (e) {
    return { ok: false, reason: (e && e.message) || "WebGPU unavailable", gpu: "" };
  }
}

function isWebGpuOomError(err) {
  const s = String((err && err.message) || err || "");
  return /CheckVkOOMThenSuccessImpl|Out of memory|Invalid Buffer|OrtRun|max buffer size|VK_ERROR_OUT_OF_DEVICE_MEMORY/i.test(s);
}

function blankModelRuntime() {
  return {
    phase: "idle", // "idle" | "checking" | "downloading" | "loaded" | "running" | "error"
    progress: null,
    loadedBytes: 0,
    totalBytes: 0,
    speedBps: 0,
    fileName: "",
    filesDone: 0,
    filesTotal: 0,
    error: "",
  };
}

function makeSpeedMeter() {
  const samples = [];
  return (loadedBytes) => {
    const now = performance.now();
    samples.push([now, loadedBytes]);
    while (samples.length > 2 && now - samples[0][0] > 2500) samples.shift();
    if (samples.length < 2) return 0;
    const dt = (now - samples[0][0]) / 1000;
    const db = loadedBytes - samples[0][1];
    return dt > 0.15 && db > 0 ? db / dt : 0;
  };
}

export function createBrowserWorker({ onStatus, onModels, onStorage, onTrackReady, getStages, getLocalOnly } = {}) {
  let running = false;
  let registered = false;
  let unloaded = false;
  let workerId = "";
  let gpuName = "WebGPU";
  let activePipe = null;
  let activeKind = ""; // "text" | "audio" | "art" | "align" | ""
  let stageController = null;
  let downloadControllers = new Map();
  let heartbeatTimer = 0;
  let pollTimer = 0;
  let currentJobId = "";
  let textOomDisabled = false;
  let alignOomDisabled = false;
  let stages = typeof getStages === "function"
    ? { ...getStages() }
    : { text: true, audio: true, art: true, align: true };
  let localOnly = typeof getLocalOnly === "function" ? !!getLocalOnly() : false;
  let state = { phase: "idle", label: "Off", progress: null, error: "", ready: false };
  const modelState = {
    text: blankModelRuntime(),
    audio: blankModelRuntime(),
    art: blankModelRuntime(),
    align: blankModelRuntime(),
  };

  function emit(patch) {
    state = { ...state, ...patch };
    if (typeof onStatus === "function") onStatus(state);
  }

  function emitModel(key, patch) {
    modelState[key] = { ...modelState[key], ...patch };
    if (typeof onModels === "function") onModels({ ...modelState });
  }

  async function refreshStorage() {
    const info = await inspectStorage();
    if (typeof onStorage === "function") onStorage(info);
    return info;
  }

  function activeCaps() {
    const caps = ["render_audio"];
    if (stages.text && (localOnly || !textOomDisabled)) caps.push("compose");
    if (stages.art) caps.push("render_art");
    if (stages.align && (localOnly || !alignOomDisabled)) caps.push("align_lyrics");
    return caps;
  }

  function syncRegistration() {
    if (!running || !registered || !workerId) return;
    postJson("/api/browser-worker/register", {
      worker_id: workerId,
      label: "Browser (WebGPU)",
      gpu: gpuName,
      phase: state.phase === "ready" ? "idle" : state.phase,
      ready: state.ready,
      progress: state.progress,
      capabilities: activeCaps(),
      local_only: localOnly,
    }).catch(() => {});
  }

  async function disposeActive() {
    const p = activePipe;
    const prevKind = activeKind;
    activePipe = null;
    activeKind = "";
    if (prevKind && modelState[prevKind] && (modelState[prevKind].phase === "loaded" || modelState[prevKind].phase === "running")) {
      emitModel(prevKind, { phase: "idle", progress: null, speedBps: 0, fileName: "" });
    }
    if (p && typeof p.dispose === "function") {
      try { await p.dispose(); } catch {}
    }
  }

  function sendBeaconUnregister() {
    if (!registered || unloaded || !workerId) return;
    unloaded = true;
    try {
      const payload = new Blob([JSON.stringify({ worker_id: workerId })], { type: "application/json" });
      navigator.sendBeacon("/api/browser-worker/unregister", payload);
    } catch {}
  }

  function bindUnload() {
    window.addEventListener("pagehide", sendBeaconUnregister);
    window.addEventListener("beforeunload", sendBeaconUnregister);
  }

  function unbindUnload() {
    window.removeEventListener("pagehide", sendBeaconUnregister);
    window.removeEventListener("beforeunload", sendBeaconUnregister);
  }

  async function sendHeartbeat() {
    if (!running || !registered || !workerId) return;
    try {
      await postJson("/api/browser-worker/heartbeat", {
        worker_id: workerId,
        phase: state.phase === "ready" ? "idle" : state.phase,
        ready: state.ready,
        progress: state.progress,
        gpu: gpuName,
        local_only: localOnly,
      });
    } catch (e) {
      if (running && String((e && e.message) || "").includes("404")) {
        try {
          await postJson("/api/browser-worker/register", {
            worker_id: workerId,
            label: "Browser (WebGPU)",
            gpu: gpuName,
            phase: state.phase === "ready" ? "idle" : state.phase,
            ready: state.ready,
            progress: state.progress,
            capabilities: activeCaps(),
            local_only: localOnly,
          });
        } catch {}
      }
    }
  }

  function schedulePoll(delayMs) {
    clearTimeout(pollTimer);
    if (!running) return;
    pollTimer = setTimeout(() => { pollOnce(); }, delayMs);
  }

  function makeDiffusersTracker(key, stagePrefix, phaseName, isVerify = false) {
    const compBytes = new Map();
    const speedOf = makeSpeedMeter();
    let sawNetwork = !isVerify;
    return (ev) => {
      if (!ev) return;
      const comp = ev.component || ev.name || "weights";
      if (ev.phase === "loaded" && compBytes.has(comp)) {
        const cur = compBytes.get(comp);
        compBytes.set(comp, { ...cur, loaded: cur.total, done: true });
      } else if (typeof ev.loaded === "number" && typeof ev.total === "number" && ev.total > 0) {
        if (!ev.fromCache && ev.loaded > 0) sawNetwork = true;
        compBytes.set(comp, {
          loaded: ev.loaded,
          total: ev.total,
          done: ev.loaded >= ev.total,
          fromCache: !!ev.fromCache,
        });
      } else {
        return;
      }
      let loaded = 0, total = 0, doneCount = 0;
      for (const c of compBytes.values()) {
        loaded += c.loaded;
        total += c.total;
        if (c.done) doneCount += 1;
      }
      const pct = total > 0 ? Math.max(0, Math.min(1, loaded / total)) : 0;
      const speedBps = ev.fromCache ? 0 : speedOf(loaded);
      emitModel(key, {
        phase: sawNetwork ? "downloading" : "checking",
        progress: pct,
        loadedBytes: loaded,
        totalBytes: total,
        speedBps,
        fileName: ev.name || comp,
        filesDone: doneCount,
        filesTotal: compBytes.size,
        error: "",
      });
      if (stagePrefix && running) {
        emit({ phase: phaseName, label: stagePrefix + Math.round(pct * 100) + "%", progress: pct });
      }
    };
  }

  function makeTransformersTracker(key, stagePrefix, phaseName, isVerify = false) {
    const files = new Map();
    const speedOf = makeSpeedMeter();
    let sawNetwork = !isVerify;
    return (ev) => {
      if (!ev) return;
      const fname = ev.file || ev.name || "model";
      if (ev.status === "download" || ev.status === "progress") {
        sawNetwork = true;
      }
      if (ev.status === "done" && files.has(fname)) {
        const cur = files.get(fname);
        files.set(fname, { ...cur, loaded: cur.total, done: true });
      } else if (typeof ev.loaded === "number" && typeof ev.total === "number" && ev.total > 0) {
        files.set(fname, { loaded: ev.loaded, total: ev.total, done: ev.loaded >= ev.total });
      } else {
        return;
      }
      let loaded = 0, total = 0, doneCount = 0;
      for (const f of files.values()) {
        loaded += f.loaded;
        total += f.total;
        if (f.done) doneCount += 1;
      }
      const pct = total > 0 ? Math.max(0, Math.min(1, loaded / total)) : 0;
      const speedBps = sawNetwork ? speedOf(loaded) : 0;
      emitModel(key, {
        phase: sawNetwork ? "downloading" : "checking",
        progress: pct,
        loadedBytes: loaded,
        totalBytes: total,
        speedBps,
        fileName: fname.split("/").pop() || fname,
        filesDone: doneCount,
        filesTotal: files.size,
        error: "",
      });
      if (stagePrefix && running) {
        emit({ phase: phaseName, label: stagePrefix + Math.round(pct * 100) + "%", progress: pct });
      }
    };
  }

  async function loadTextPipe(modelId, dtype, stagePrefix, isVerify = false) {
    await requestPersistentStorage();
    const { pipeline } = await import(TRANSFORMERS_CDN);
    return await pipeline("text-generation", modelId || TEXT_MODEL_ID, {
      dtype: dtype || TEXT_DTYPE,
      device: "webgpu",
      progress_callback: makeTransformersTracker("text", stagePrefix, "composing", isVerify),
    });
  }

  async function loadAudioPipe(modelId, signal, stagePrefix, isVerify = false) {
    await requestPersistentStorage();
    const { AceStepPipeline } = await import(DIFFUSERS_CDN);
    const id = modelId || MODEL_ID;
    const avail = await AceStepPipeline.checkAvailability(id);
    if (!avail || !avail.ok) throw new Error((avail && avail.reason) || "ACE-Step unavailable");
    const pipe = await AceStepPipeline.from_pretrained(id, {
      device_map: "cpu",
      signal,
      progress_callback: makeDiffusersTracker("audio", stagePrefix, "downloading", isVerify),
    });
    if (typeof pipe.enable_model_cpu_offload === "function") pipe.enable_model_cpu_offload();
    return pipe;
  }

  async function loadArtPipe(modelId, signal, stagePrefix, isVerify = false) {
    await requestPersistentStorage();
    const { QwenImage21Pipeline } = await import(DIFFUSERS_CDN);
    const id = modelId || ART_MODEL_ID;
    const avail = await QwenImage21Pipeline.checkAvailability(id);
    if (!avail || !avail.ok) throw new Error((avail && avail.reason) || "Qwen-Image unavailable");
    const pipe = await QwenImage21Pipeline.from_pretrained(id, {
      device_map: "cpu",
      signal,
      progress_callback: makeDiffusersTracker("art", stagePrefix, "painting", isVerify),
    });
    if (typeof pipe.enable_model_cpu_offload === "function") pipe.enable_model_cpu_offload();
    return pipe;
  }

  async function loadAlignPipe(modelId, stagePrefix, isVerify = false) {
    await requestPersistentStorage();
    const { pipeline } = await import(TRANSFORMERS_CDN);
    return await pipeline("automatic-speech-recognition", modelId || ALIGN_MODEL_ID, {
      dtype: ALIGN_DTYPE,
      device: "webgpu",
      progress_callback: makeTransformersTracker("align", stagePrefix, "aligning", isVerify),
    });
  }

  async function downloadModel(key, { verify = false } = {}) {
    if (!MODEL_BY_KEY[key] || downloadControllers.has(key)) return;
    const probe = await probeWebGpu();
    if (!probe.ok) {
      emitModel(key, { phase: "error", error: probe.reason, progress: null, speedBps: 0 });
      return;
    }
    const ctrl = new AbortController();
    downloadControllers.set(key, ctrl);
    emitModel(key, { ...blankModelRuntime(), phase: verify ? "checking" : "downloading", progress: verify ? null : 0 });
    let tempPipe = null;
    try {
      if (key === "text") {
        tempPipe = await loadTextPipe(TEXT_MODEL_ID, TEXT_DTYPE, "", verify);
      } else if (key === "audio") {
        tempPipe = await loadAudioPipe(MODEL_ID, ctrl.signal, "", verify);
      } else if (key === "art") {
        tempPipe = await loadArtPipe(ART_MODEL_ID, ctrl.signal, "", verify);
      } else if (key === "align") {
        tempPipe = await loadAlignPipe(ALIGN_MODEL_ID, "", verify);
      }
      if (tempPipe && typeof tempPipe.dispose === "function") {
        try { await tempPipe.dispose(); } catch {}
      }
      emitModel(key, blankModelRuntime());
    } catch (e) {
      const aborted = ctrl.signal.aborted || (e && (e.name === "AbortError" || e === "cancelled"));
      emitModel(key, aborted
        ? blankModelRuntime()
        : { phase: "error", progress: null, speedBps: 0, error: String((e && e.message) || e).slice(0, 140) });
    } finally {
      downloadControllers.delete(key);
      await refreshStorage();
    }
  }

  function cancelDownload(key) {
    const ctrl = downloadControllers.get(key);
    if (ctrl) {
      try { ctrl.abort("cancelled"); } catch {}
      downloadControllers.delete(key);
    }
    if (activeKind === key && stageController) {
      try { stageController.abort("cancelled"); } catch {}
    }
    emitModel(key, blankModelRuntime());
  }

  async function downloadAll() {
    const info = await inspectStorage();
    for (const m of MODELS) {
      if (!info.models[m.key].cached) {
        await downloadModel(m.key, { verify: false });
      }
    }
  }

  async function deleteModel(key) {
    cancelDownload(key);
    if (activeKind === key) await disposeActive();
    await deleteModelCache(key);
    emitModel(key, blankModelRuntime());
    await refreshStorage();
  }

  async function deleteAll() {
    for (const m of MODELS) cancelDownload(m.key);
    await disposeActive();
    await deleteAllModelsCache();
    for (const m of MODELS) emitModel(m.key, blankModelRuntime());
    await refreshStorage();
  }

  function setStages(next) {
    const prevText = stages.text;
    const prevAlign = stages.align;
    stages = {
      text: next.text !== false,
      audio: true,
      art: next.art !== false,
      align: next.align !== false,
    };
    if (stages.text && !prevText) textOomDisabled = false;
    if (stages.align && !prevAlign) alignOomDisabled = false;
    syncRegistration();
  }

  function setLocalOnly(on) {
    localOnly = !!on;
    syncRegistration();
  }

  async function runStage1Compose(job) {
    await disposeActive();
    emit({ phase: "composing", label: "Stage 1/4 · Maestro", progress: 0, error: "", ready: true });
    sendHeartbeat();
    let content = "";
    let stageErr = null;
    try {
      activePipe = await loadTextPipe(job.text_model || TEXT_MODEL_ID, job.text_dtype || TEXT_DTYPE, "Stage 1/4 · ");
      activeKind = "text";
      if (!running) { await disposeActive(); return null; }

      emitModel("text", { phase: "running", progress: null, speedBps: 0, fileName: "" });
      emit({ phase: "composing", label: "Stage 1/4 · Composing", progress: null });
      sendHeartbeat();
      const out = await activePipe(job.messages || [], {
        max_new_tokens: Number(job.max_new_tokens) || 700,
        temperature: typeof job.temperature === "number" ? job.temperature : 0.85,
        do_sample: true,
        return_full_text: false,
      });
      content = extractGeneratedText(out);
    } catch (e) {
      stageErr = e;
    } finally {
      await disposeActive();
      refreshStorage();
    }
    if (!running) return null;

    if (stageErr) {
      const oom = isWebGpuOomError(stageErr);
      if (oom) textOomDisabled = true;
      emitModel("text", {
        phase: "error",
        progress: null,
        speedBps: 0,
        error: oom ? "WebGPU OOM — skipped" : String((stageErr && stageErr.message) || stageErr).slice(0, 120),
      });
      if (localOnly) throw stageErr;
      const fb = await postJson("/api/browser-worker/jobs/" + encodeURIComponent(job.id) + "/composed", {
        worker_id: workerId,
        fallback: true,
        supports_art: !!stages.art,
        supports_align: !!(stages.align && (localOnly || !alignOomDisabled)),
      });
      return fb && fb.job ? fb.job : null;
    }

    try {
      const resp = await postJson("/api/browser-worker/jobs/" + encodeURIComponent(job.id) + "/composed", {
        worker_id: workerId,
        content,
        model: TEXT_ENGINE_LABEL,
        supports_art: !!stages.art,
        supports_align: !!(stages.align && (localOnly || !alignOomDisabled)),
      });
      return resp && resp.job ? resp.job : null;
    } catch (composedErr) {
      if (!running || localOnly) throw composedErr;
      const fb = await postJson("/api/browser-worker/jobs/" + encodeURIComponent(job.id) + "/composed", {
        worker_id: workerId,
        fallback: true,
        supports_art: !!stages.art,
        supports_align: !!(stages.align && (localOnly || !alignOomDisabled)),
      });
      return fb && fb.job ? fb.job : null;
    }
  }

  async function runStage2Audio(job) {
    const title = job.title ? "“" + job.title + "”" : "song";
    stageController = new AbortController();
    const { Generator } = await import(DIFFUSERS_CDN);
    if (!running) return null;

    if (activeKind !== "audio" || !activePipe) {
      await disposeActive();
      activePipe = await loadAudioPipe(job.model || MODEL_ID, stageController.signal, "Stage 2/4 · ");
      activeKind = "audio";
      if (!running) { await disposeActive(); return null; }
      refreshStorage();
    }

    emitModel("audio", { phase: "running", progress: 0, speedBps: 0, fileName: title });
    emit({ phase: "generating", label: "Stage 2/4 · " + title, progress: 0, error: "", ready: true });
    sendHeartbeat();
    const t0 = performance.now();
    const gen = new Generator().manual_seed(Number(job.seed) || 0);
    const { audios } = await activePipe({
      prompt: job.prompt || "",
      lyrics: job.instrumental ? "" : (job.lyrics || ""),
      audio_duration: Number(job.audio_duration) || 60,
      num_inference_steps: Number(job.num_inference_steps) || 8,
      vocal_language: job.vocal_language || "en",
      generator: gen,
      signal: stageController.signal,
      progress_callback: (stage, step, total) => {
        if (!running) return;
        if (stage === "denoise" && total) {
          const pct = Math.max(0, Math.min(1, Number(step || 0) / Number(total)));
          emitModel("audio", { phase: "running", progress: pct, fileName: "step " + step + "/" + total });
          emit({ phase: "generating", label: "Stage 2/4 · " + title + " · " + step + "/" + total, progress: pct });
        }
      },
    });
    if (!running) return null;
    if (!audios || !audios[0] || typeof audios[0].toBlob !== "function") {
      throw new Error("No audio returned");
    }
    const rawAudio = audios[0];
    const wavBlob = rawAudio.toBlob();
    const genSeconds = (performance.now() - t0) / 1000;
    const willSwap = (job.need_art && stages.art) || (job.need_align && stages.align && !job.instrumental && (job.lyrics || "").trim());
    if (willSwap) {
      await disposeActive();
    } else {
      emitModel("audio", { phase: "loaded", progress: null, speedBps: 0, fileName: "" });
    }
    return { wavBlob, rawAudio, genSeconds };
  }

  async function runStage3Art(job) {
    const title = job.title ? "“" + job.title + "”" : "cover";
    stageController = new AbortController();
    try {
      await disposeActive();
      const { Generator } = await import(DIFFUSERS_CDN);
      if (!running) return null;

      activePipe = await loadArtPipe(job.art_model || ART_MODEL_ID, stageController.signal, "Stage 3/4 · ");
      activeKind = "art";
      if (!running) { await disposeActive(); return null; }
      refreshStorage();

      emitModel("art", { phase: "running", progress: 0, speedBps: 0, fileName: title });
      emit({ phase: "painting", label: "Stage 3/4 · " + title, progress: 0 });
      sendHeartbeat();
      const t0 = performance.now();
      const { images } = await activePipe({
        prompt: job.art_prompt || "",
        height: 1024,
        width: 1024,
        num_inference_steps: 8,
        generator: new Generator().manual_seed(Number(job.art_seed) || 0),
        signal: stageController.signal,
        progress_callback: (stage, step, total) => {
          if (!running) return;
          if (stage === "denoise" && total) {
            const pct = Math.max(0, Math.min(1, Number(step || 0) / Number(total)));
            emitModel("art", { phase: "running", progress: pct, fileName: "step " + step + "/" + total });
            emit({ phase: "painting", label: "Stage 3/4 · " + step + "/" + total, progress: pct });
          }
        },
      });
      if (!running || !images || !images[0] || typeof images[0].toBlob !== "function") return null;
      const coverBlob = await images[0].toBlob();
      const artSeconds = (performance.now() - t0) / 1000;
      return { coverBlob, artSeconds };
    } catch (artErr) {
      if (running) {
        emitModel("art", { phase: "error", progress: null, speedBps: 0, error: String((artErr && artErr.message) || artErr).slice(0, 120) });
      }
      return null;
    } finally {
      await disposeActive();
    }
  }

  async function runStage4Align(job, rawAudio) {
    if (job.instrumental || !(job.lyrics || "").trim() || !rawAudio) return null;
    const title = job.title ? "“" + job.title + "”" : "lyrics";
    try {
      await disposeActive();
      emit({ phase: "aligning", label: "Stage 4/4 · Whisper", progress: 0, error: "", ready: true });
      sendHeartbeat();
      activePipe = await loadAlignPipe(job.align_model || ALIGN_MODEL_ID, "Stage 4/4 · ");
      activeKind = "align";
      if (!running) { await disposeActive(); return null; }
      refreshStorage();

      emitModel("align", { phase: "running", progress: null, speedBps: 0, fileName: title });
      emit({ phase: "aligning", label: "Stage 4/4 · Syncing " + title, progress: null });
      sendHeartbeat();
      const t0 = performance.now();
      const pcm16k = resampleTo16kMono(rawAudio);
      if (!pcm16k.length) return null;
      const duration = pcm16k.length / 16000;
      const result = await activePipe(pcm16k, {
        return_timestamps: "word",
        chunk_length_s: 30,
        stride_length_s: 5,
        language: job.vocal_language || "en",
        task: "transcribe",
      });
      if (!running) return null;
      const words = extractWhisperWords(result, duration);
      const lrc = alignLyricsToWords(job.lyrics, words, duration, { title: job.title || "" });
      const alignSeconds = (performance.now() - t0) / 1000;
      return lrc ? { lrc, alignSeconds } : null;
    } catch (alignErr) {
      if (running) {
        const oom = isWebGpuOomError(alignErr);
        if (oom) alignOomDisabled = true;
        emitModel("align", {
          phase: "error",
          progress: null,
          speedBps: 0,
          error: oom ? "WebGPU OOM — skipped" : String((alignErr && alignErr.message) || alignErr).slice(0, 120),
        });
      }
      return null;
    } finally {
      await disposeActive();
    }
  }

  async function pollOnce() {
    if (!running) return;
    let job = null;
    try {
      const data = await postJson("/api/browser-worker/claim", {
        worker_id: workerId,
        supports_compose: !!(stages.text && (localOnly || !textOomDisabled)),
        supports_art: !!stages.art,
        supports_align: !!(stages.align && (localOnly || !alignOomDisabled)),
        local_only: localOnly,
      });
      job = data && data.job ? data.job : null;
    } catch (e) {
      if (!running) return;
      emit({ phase: "ready", label: "Reconnecting…", progress: null, error: String((e && e.message) || e) });
      schedulePoll(ERROR_BACKOFF_MS);
      return;
    }
    if (!running) return;
    if (!job) {
      if (state.phase !== "ready") emit({ phase: "ready", label: "Ready", progress: null, error: "", ready: true });
      schedulePoll(POLL_MS);
      return;
    }
    await runJob(job);
    if (running) schedulePoll(1000);
  }

  async function runJob(initialJob) {
    currentJobId = initialJob.id;
    let renderJob = initialJob;
    try {
      if (initialJob.kind === "compose") {
        renderJob = await runStage1Compose(initialJob);
        if (!running || !renderJob) return;
      }

      const audioOut = await runStage2Audio(renderJob);
      if (!running || !audioOut) return;

      let artOut = null;
      if (renderJob.need_art && stages.art && renderJob.art_prompt) {
        artOut = await runStage3Art(renderJob);
        if (!running) return;
      }

      let alignOut = null;
      if (renderJob.need_align && stages.align && (localOnly || !alignOomDisabled) && !renderJob.instrumental && (renderJob.lyrics || "").trim()) {
        alignOut = await runStage4Align(renderJob, audioOut.rawAudio);
        if (!running) return;
      }

      const title = renderJob.title ? "“" + renderJob.title + "”" : "song";
      emit({ phase: "uploading", label: "Uploading " + title, progress: null });
      sendHeartbeat();

      const form = new FormData();
      form.append("worker_id", workerId);
      form.append("gen_seconds", audioOut.genSeconds.toFixed(1));
      form.append("model", ENGINE_LABEL);
      form.append("local_only", localOnly ? "1" : "0");
      form.append("audio", audioOut.wavBlob, "track.wav");
      if (artOut && artOut.coverBlob) {
        form.append("cover", artOut.coverBlob, "cover.png");
        form.append("art_seconds", artOut.artSeconds.toFixed(1));
        form.append("art_model", ART_ENGINE_LABEL);
      }
      if (alignOut && alignOut.lrc) {
        form.append("lrc", alignOut.lrc);
        form.append("align_seconds", alignOut.alignSeconds.toFixed(1));
        form.append("align_model", ALIGN_ENGINE_LABEL);
      }

      const r = await fetch("/api/browser-worker/jobs/" + encodeURIComponent(renderJob.id) + "/upload", {
        method: "POST",
        credentials: "same-origin",
        body: form,
      });
      if (!r.ok) {
        let detail = "HTTP " + r.status;
        try { const d = await r.json(); if (d && d.detail) detail = d.detail; } catch {}
        throw new Error("Upload failed: " + detail);
      }
      currentJobId = "";
      emit({ phase: "ready", label: "Ready", progress: null, error: "", ready: true });
      sendHeartbeat();
      if (typeof onTrackReady === "function") onTrackReady();
    } catch (e) {
      const aborted = !running || (e && (e.name === "AbortError" || e === "stopped"));
      const errMsg = (e && e.message) ? String(e.message) : String(e || "Failed");
      if (currentJobId) {
        try {
          await postJson("/api/browser-worker/jobs/" + encodeURIComponent(currentJobId) + "/fail", {
            worker_id: workerId,
            error: aborted ? "Stopped" : errMsg.slice(0, 200),
          });
        } catch {}
        currentJobId = "";
      }
      await disposeActive();
      if (!aborted) {
        emit({ phase: "error", label: errMsg.slice(0, 120), progress: null, error: errMsg, ready: true });
        await new Promise(res => setTimeout(res, ERROR_BACKOFF_MS));
        if (running) emit({ phase: "ready", label: "Ready", progress: null, error: "", ready: true });
      }
    } finally {
      stageController = null;
    }
  }

  async function start() {
    if (running) return;
    running = true;
    unloaded = false;
    textOomDisabled = false;
    alignOomDisabled = false;
    const probe = await probeWebGpu();
    if (!probe.ok) {
      running = false;
      emit({ phase: "error", label: probe.reason, progress: null, error: probe.reason, ready: false });
      return;
    }
    gpuName = probe.gpu || "WebGPU";
    workerId = makeWorkerId();
    emit({ phase: "loading", label: "Connecting…", progress: null, error: "", ready: false });
    try {
      await postJson("/api/browser-worker/register", {
        worker_id: workerId,
        label: "Browser (WebGPU)",
        gpu: gpuName,
        phase: "idle",
        ready: true,
        capabilities: activeCaps(),
        local_only: localOnly,
      });
      registered = true;
      bindUnload();
      heartbeatTimer = setInterval(sendHeartbeat, HEARTBEAT_MS);
      emit({ phase: "ready", label: "Ready", progress: null, error: "", ready: true });
      if (typeof onTrackReady === "function") onTrackReady();
      schedulePoll(500);
    } catch (e) {
      const aborted = !running || (e && (e.name === "AbortError" || e === "stopped"));
      const msg = (e && e.message) ? String(e.message) : String(e || "Failed");
      await stop(aborted ? null : msg);
    }
  }

  async function stop(errorMsg = null) {
    running = false;
    clearInterval(heartbeatTimer); heartbeatTimer = 0;
    clearTimeout(pollTimer); pollTimer = 0;
    unbindUnload();
    if (stageController) { try { stageController.abort("stopped"); } catch {} stageController = null; }
    for (const key of [...downloadControllers.keys()]) cancelDownload(key);
    if (registered && workerId && !unloaded) {
      unloaded = true;
      try { await postJson("/api/browser-worker/unregister", { worker_id: workerId }); } catch {}
    }
    registered = false;
    currentJobId = "";
    await disposeActive();
    if (errorMsg) {
      emit({ phase: "error", label: errorMsg.slice(0, 140), progress: null, error: errorMsg, ready: false });
    } else {
      emit({ phase: "idle", label: "Off", progress: null, error: "", ready: false });
    }
    if (typeof onTrackReady === "function") onTrackReady();
  }

  return {
    start,
    stop: () => stop(null),
    isRunning: () => running,
    getState: () => state,
    getModels: () => ({ ...modelState }),
    setStages,
    setLocalOnly,
    downloadModel,
    cancelDownload,
    downloadAll,
    deleteModel,
    deleteAll,
    refreshStorage,
  };
}
