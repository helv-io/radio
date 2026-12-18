// Opt-in Diffusers.js WebGPU Browser Worker for helv.io Radio.
// Dynamically imported only when a desktop listener explicitly enables it.

export const DIFFUSERS_VERSION = "0.0.1-preview.2";
export const DIFFUSERS_CDN = "https://cdn.jsdelivr.net/npm/@huggingface/diffusers@" + DIFFUSERS_VERSION;
export const MODEL_ID = "ACE-Music/acestep-v15-xl-turbo-diffusers";
const ENGINE_LABEL = "ACE-Step 1.5 XL Turbo (WebGPU)";
const HEARTBEAT_MS = 12000;
const POLL_MS = 4000;
const ERROR_BACKOFF_MS = 8000;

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

export async function probeWebGpu() {
  if (typeof navigator === "undefined" || !navigator.gpu) {
    return { ok: false, reason: "Requires a WebGPU-capable desktop browser.", gpu: "" };
  }
  try {
    const adapter = await navigator.gpu.requestAdapter();
    if (!adapter) {
      return { ok: false, reason: "No WebGPU graphics adapter was found on this device.", gpu: "" };
    }
    const info = adapter.info || {};
    const gpu = [info.description, info.device, info.vendor].filter(Boolean).join(" ").trim() || "WebGPU";
    return { ok: true, reason: "", gpu };
  } catch (e) {
    return { ok: false, reason: (e && e.message) || "WebGPU is unavailable in this browser.", gpu: "" };
  }
}

export function createBrowserWorker({ onStatus, onTrackReady } = {}) {
  let running = false;
  let registered = false;
  let unloaded = false;
  let workerId = "";
  let gpuName = "WebGPU";
  let pipe = null;
  let loadController = null;
  let jobController = null;
  let heartbeatTimer = 0;
  let pollTimer = 0;
  let currentJobId = "";
  let state = { phase: "idle", label: "Off", progress: null, error: "", ready: false };

  function emit(patch) {
    state = { ...state, ...patch };
    if (typeof onStatus === "function") onStatus(state);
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
      });
    } catch (e) {
      // If the server restarted or TTL lapsed briefly, re-register seamlessly.
      if (running && String(e && e.message || "").includes("404")) {
        try {
          await postJson("/api/browser-worker/register", {
            worker_id: workerId,
            label: "Browser (WebGPU)",
            gpu: gpuName,
            phase: state.phase === "ready" ? "idle" : state.phase,
            ready: state.ready,
            progress: state.progress,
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

  async function pollOnce() {
    if (!running || !pipe) return;
    let job = null;
    try {
      const data = await postJson("/api/browser-worker/claim", { worker_id: workerId });
      job = data && data.job ? data.job : null;
    } catch (e) {
      if (!running) return;
      emit({ phase: "ready", label: "Ready · retrying connection…", progress: null, error: String(e && e.message || e) });
      schedulePoll(ERROR_BACKOFF_MS);
      return;
    }
    if (!running) return;
    if (!job) {
      if (state.phase !== "ready") {
        emit({ phase: "ready", label: "Ready · waiting for jobs", progress: null, error: "", ready: true });
      }
      schedulePoll(POLL_MS);
      return;
    }
    await runJob(job);
    if (running) schedulePoll(1000);
  }

  async function runJob(job) {
    currentJobId = job.id;
    jobController = new AbortController();
    const title = job.title ? "“" + job.title + "”" : "a new song";
    emit({ phase: "generating", label: "Generating " + title + "…", progress: 0, error: "", ready: true });
    sendHeartbeat();
    const t0 = performance.now();
    try {
      const { Generator } = await import(DIFFUSERS_CDN);
      const gen = new Generator().manual_seed(Number(job.seed) || 0);
      const { audios } = await pipe({
        prompt: job.prompt || "",
        lyrics: job.instrumental ? "" : (job.lyrics || ""),
        audio_duration: Number(job.audio_duration) || 60,
        num_inference_steps: Number(job.num_inference_steps) || 8,
        vocal_language: job.vocal_language || "en",
        generator: gen,
        signal: jobController.signal,
        progress_callback: (stage, step, total) => {
          if (!running) return;
          if (stage === "denoise" && total) {
            const pct = Math.max(0, Math.min(1, Number(step || 0) / Number(total)));
            emit({
              phase: "generating",
              label: "Generating " + title + " (step " + step + "/" + total + ")…",
              progress: pct,
            });
          } else if (stage) {
            emit({
              phase: "generating",
              label: "Generating " + title + " (" + String(stage).replace(/_/g, " ") + ")…",
            });
          }
        },
      });
      if (!running) return;
      if (!audios || !audios[0] || typeof audios[0].toBlob !== "function") {
        throw new Error("Pipeline returned no audio");
      }
      const wavBlob = audios[0].toBlob();
      const genSeconds = (performance.now() - t0) / 1000;
      emit({ phase: "uploading", label: "Uploading " + title + "…", progress: null });
      sendHeartbeat();
      const qs = new URLSearchParams({
        worker_id: workerId,
        gen_seconds: genSeconds.toFixed(1),
        model: ENGINE_LABEL,
      });
      const r = await fetch("/api/browser-worker/jobs/" + encodeURIComponent(job.id) + "/upload?" + qs.toString(), {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "audio/wav" },
        body: wavBlob,
      });
      if (!r.ok) {
        let detail = "HTTP " + r.status;
        try { const d = await r.json(); if (d && d.detail) detail = d.detail; } catch {}
        throw new Error("Upload failed: " + detail);
      }
      currentJobId = "";
      emit({ phase: "ready", label: "Ready · waiting for jobs", progress: null, error: "", ready: true });
      sendHeartbeat();
      if (typeof onTrackReady === "function") onTrackReady();
    } catch (e) {
      const aborted = !running || (e && (e.name === "AbortError" || e === "stopped"));
      const errMsg = (e && e.message) ? String(e.message) : String(e || "Generation failed");
      if (currentJobId) {
        try {
          await postJson("/api/browser-worker/jobs/" + encodeURIComponent(currentJobId) + "/fail", {
            worker_id: workerId,
            error: aborted ? "Browser worker stopped" : errMsg.slice(0, 200),
          });
        } catch {}
        currentJobId = "";
      }
      if (!aborted) {
        emit({ phase: "error", label: "Error: " + errMsg.slice(0, 140), progress: null, error: errMsg, ready: true });
        await new Promise(res => setTimeout(res, ERROR_BACKOFF_MS));
        if (running) emit({ phase: "ready", label: "Ready · waiting for jobs", progress: null, error: "", ready: true });
      }
    } finally {
      jobController = null;
    }
  }

  async function start() {
    if (running) return;
    running = true;
    unloaded = false;
    const probe = await probeWebGpu();
    if (!probe.ok) {
      running = false;
      emit({ phase: "error", label: probe.reason, progress: null, error: probe.reason, ready: false });
      return;
    }
    gpuName = probe.gpu || "WebGPU";
    workerId = makeWorkerId();
    loadController = new AbortController();
    emit({ phase: "loading", label: "Connecting to station…", progress: null, error: "", ready: false });
    try {
      await postJson("/api/browser-worker/register", {
        worker_id: workerId,
        label: "Browser (WebGPU)",
        gpu: gpuName,
        phase: "loading",
        ready: false,
      });
      registered = true;
      bindUnload();
      heartbeatTimer = setInterval(sendHeartbeat, HEARTBEAT_MS);

      emit({ phase: "loading", label: "Loading Diffusers.js…", progress: null });
      const { AceStepPipeline } = await import(DIFFUSERS_CDN);
      if (!running) return;

      const avail = await AceStepPipeline.checkAvailability(MODEL_ID);
      if (!avail || !avail.ok) {
        throw new Error((avail && avail.reason) || "This browser cannot run ACE-Step 1.5 XL Turbo.");
      }

      const compBytes = new Map();
      emit({ phase: "downloading", label: "Downloading model (0%)…", progress: 0 });
      pipe = await AceStepPipeline.from_pretrained(MODEL_ID, {
        device_map: "cpu",
        signal: loadController.signal,
        progress_callback: (ev) => {
          if (!running || !ev) return;
          const comp = ev.component || "weights";
          if (typeof ev.loaded === "number" && typeof ev.total === "number" && ev.total > 0) {
            compBytes.set(comp, { loaded: ev.loaded, total: ev.total, fromCache: !!ev.fromCache });
            let loaded = 0, total = 0, allCached = true;
            for (const c of compBytes.values()) {
              loaded += c.loaded;
              total += c.total;
              if (!c.fromCache) allCached = false;
            }
            const pct = total > 0 ? Math.max(0, Math.min(1, loaded / total)) : 0;
            const pctInt = Math.round(pct * 100);
            emit({
              phase: allCached ? "loading" : "downloading",
              label: (allCached ? "Loading cached model (" : "Downloading model (") + pctInt + "%)…",
              progress: pct,
            });
          } else if (ev.phase === "tokenizer" || ev.phase === "support-check") {
            emit({ phase: "loading", label: "Preparing model…" });
          }
        },
      });
      if (!running) {
        await pipe.dispose().catch(() => {});
        pipe = null;
        return;
      }
      if (typeof pipe.enable_model_cpu_offload === "function") {
        pipe.enable_model_cpu_offload();
      }
      emit({ phase: "ready", label: "Ready · waiting for jobs", progress: null, error: "", ready: true });
      await sendHeartbeat();
      if (typeof onTrackReady === "function") onTrackReady();
      schedulePoll(500);
    } catch (e) {
      const aborted = !running || (e && (e.name === "AbortError" || e === "stopped"));
      const msg = (e && e.message) ? String(e.message) : String(e || "Failed to start browser worker");
      await stop(aborted ? null : msg);
    }
  }

  async function stop(errorMsg = null) {
    running = false;
    clearInterval(heartbeatTimer); heartbeatTimer = 0;
    clearTimeout(pollTimer); pollTimer = 0;
    unbindUnload();
    if (loadController) { try { loadController.abort("stopped"); } catch {} loadController = null; }
    if (jobController) { try { jobController.abort("stopped"); } catch {} jobController = null; }
    if (registered && workerId && !unloaded) {
      unloaded = true;
      try { await postJson("/api/browser-worker/unregister", { worker_id: workerId }); } catch {}
    }
    registered = false;
    currentJobId = "";
    if (pipe) {
      const p = pipe;
      pipe = null;
      try { await p.dispose(); } catch {}
    }
    if (errorMsg) {
      emit({ phase: "error", label: errorMsg.slice(0, 160), progress: null, error: errorMsg, ready: false });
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
  };
}
