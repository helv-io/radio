// Opt-in 3-stage sequential WebGPU Browser Worker for helv.io Radio.
// Dynamically imported only when a desktop listener explicitly enables it.
//
// Swaps models one at a time and calls dispose() between stages so peak VRAM stays under 16 GB:
//   Stage 1 (optional): @huggingface/transformers@4.3.2 -> onnx-community/Qwen3-4B-Instruct-2507-ONNX (q4f16, WebGPU)
//   Stage 2:            @huggingface/diffusers@0.0.1-preview.2 -> ACE-Music/acestep-v15-xl-turbo-diffusers (WebGPU)
//   Stage 3 (optional): @huggingface/diffusers@0.0.1-preview.2 -> unsloth/Qwen-Image-2.1-Turbo-GGUF (WebGPU)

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
  let activePipe = null;
  let activeKind = ""; // "text" | "audio" | "art" | ""
  let stageController = null;
  let heartbeatTimer = 0;
  let pollTimer = 0;
  let currentJobId = "";
  let state = { phase: "idle", label: "Off", progress: null, error: "", ready: false };

  function emit(patch) {
    state = { ...state, ...patch };
    if (typeof onStatus === "function") onStatus(state);
  }

  async function disposeActive() {
    const p = activePipe;
    activePipe = null;
    activeKind = "";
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
            capabilities: ["compose", "render_audio", "render_art"],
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

  function makeDiffusersProgress(stagePrefix, phaseName) {
    const compBytes = new Map();
    return (ev) => {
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
          phase: phaseName,
          label: stagePrefix + (allCached ? "Loading cached model (" : "Downloading model (") + pctInt + "%)…",
          progress: pct,
        });
      } else if (ev.phase === "tokenizer" || ev.phase === "support-check") {
        emit({ phase: phaseName, label: stagePrefix + "Preparing model…" });
      }
    };
  }

  async function runStage1Compose(job) {
    await disposeActive();
    emit({ phase: "composing", label: "Stage 1/3: Loading Maestro (Qwen3-4B)…", progress: 0, error: "", ready: true });
    sendHeartbeat();
    const { pipeline } = await import(TRANSFORMERS_CDN);
    if (!running) return null;

    const fileBytes = new Map();
    const modelId = job.text_model || TEXT_MODEL_ID;
    const dtype = job.text_dtype || TEXT_DTYPE;
    activePipe = await pipeline("text-generation", modelId, {
      dtype,
      device: "webgpu",
      progress_callback: (ev) => {
        if (!running || !ev) return;
        const key = ev.file || ev.name || "model";
        if (typeof ev.loaded === "number" && typeof ev.total === "number" && ev.total > 0) {
          fileBytes.set(key, { loaded: ev.loaded, total: ev.total });
          let loaded = 0, total = 0;
          for (const f of fileBytes.values()) { loaded += f.loaded; total += f.total; }
          const pct = total > 0 ? Math.max(0, Math.min(1, loaded / total)) : 0;
          emit({
            phase: "composing",
            label: "Stage 1/3: Loading Maestro (" + Math.round(pct * 100) + "%)…",
            progress: pct,
          });
        }
      },
    });
    activeKind = "text";
    if (!running) { await disposeActive(); return null; }

    emit({ phase: "composing", label: "Stage 1/3: Composing song & lyrics…", progress: null });
    sendHeartbeat();
    let content = "";
    try {
      const out = await activePipe(job.messages || [], {
        max_new_tokens: Number(job.max_new_tokens) || 1024,
        temperature: typeof job.temperature === "number" ? job.temperature : 0.85,
        do_sample: true,
        return_full_text: false,
      });
      content = extractGeneratedText(out);
    } finally {
      // Explicitly free Qwen3-4B GPU memory before Stage 2 loads ACE-Step.
      await disposeActive();
    }
    if (!running) return null;

    try {
      const resp = await postJson("/api/browser-worker/jobs/" + encodeURIComponent(job.id) + "/composed", {
        worker_id: workerId,
        content,
        model: TEXT_ENGINE_LABEL,
        supports_art: true,
      });
      return resp && resp.job ? resp.job : null;
    } catch (parseErr) {
      console.warn("Stage 1 compose validation failed, requesting fallback spec:", parseErr);
      const fb = await postJson("/api/browser-worker/jobs/" + encodeURIComponent(job.id) + "/composed", {
        worker_id: workerId,
        fallback: true,
        supports_art: true,
      });
      return fb && fb.job ? fb.job : null;
    }
  }

  async function runStage2Audio(job) {
    const title = job.title ? "“" + job.title + "”" : "a new song";
    stageController = new AbortController();
    const { AceStepPipeline, Generator } = await import(DIFFUSERS_CDN);
    if (!running) return null;

    if (activeKind !== "audio" || !activePipe) {
      await disposeActive();
      const avail = await AceStepPipeline.checkAvailability(job.model || MODEL_ID);
      if (!avail || !avail.ok) {
        throw new Error((avail && avail.reason) || "This browser cannot run ACE-Step 1.5 XL Turbo.");
      }
      emit({ phase: "downloading", label: "Stage 2/3: Loading ACE-Step audio model…", progress: 0, error: "", ready: true });
      sendHeartbeat();
      activePipe = await AceStepPipeline.from_pretrained(job.model || MODEL_ID, {
        device_map: "cpu",
        signal: stageController.signal,
        progress_callback: makeDiffusersProgress("Stage 2/3: ", "downloading"),
      });
      activeKind = "audio";
      if (!running) { await disposeActive(); return null; }
      if (typeof activePipe.enable_model_cpu_offload === "function") {
        activePipe.enable_model_cpu_offload();
      }
    }

    emit({ phase: "generating", label: "Stage 2/3: Rendering audio for " + title + "…", progress: 0, error: "", ready: true });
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
          emit({
            phase: "generating",
            label: "Stage 2/3: Rendering " + title + " (step " + step + "/" + total + ")…",
            progress: pct,
          });
        } else if (stage) {
          emit({
            phase: "generating",
            label: "Stage 2/3: Rendering " + title + " (" + String(stage).replace(/_/g, " ") + ")…",
          });
        }
      },
    });
    if (!running) return null;
    if (!audios || !audios[0] || typeof audios[0].toBlob !== "function") {
      throw new Error("Audio pipeline returned no audio");
    }
    const wavBlob = audios[0].toBlob();
    const genSeconds = (performance.now() - t0) / 1000;
    // Explicitly free ACE-Step GPU memory before Stage 3 (Qwen-Image) loads.
    if (job.need_art) {
      await disposeActive();
    }
    return { wavBlob, genSeconds };
  }

  async function runStage3Art(job) {
    const title = job.title ? "“" + job.title + "”" : "a new song";
    stageController = new AbortController();
    try {
      await disposeActive();
      const { QwenImage21Pipeline, Generator } = await import(DIFFUSERS_CDN);
      if (!running) return null;

      const artModel = job.art_model || ART_MODEL_ID;
      const avail = await QwenImage21Pipeline.checkAvailability(artModel);
      if (!avail || !avail.ok) {
        console.warn("Stage 3 cover art skipped:", avail && avail.reason);
        return null;
      }

      emit({ phase: "painting", label: "Stage 3/3: Loading Qwen-Image 2.1 Turbo…", progress: 0, error: "", ready: true });
      sendHeartbeat();
      activePipe = await QwenImage21Pipeline.from_pretrained(artModel, {
        device_map: "cpu",
        signal: stageController.signal,
        progress_callback: makeDiffusersProgress("Stage 3/3: ", "painting"),
      });
      activeKind = "art";
      if (!running) { await disposeActive(); return null; }
      if (typeof activePipe.enable_model_cpu_offload === "function") {
        activePipe.enable_model_cpu_offload();
      }

      emit({ phase: "painting", label: "Stage 3/3: Painting cover art for " + title + "…", progress: 0 });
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
            emit({
              phase: "painting",
              label: "Stage 3/3: Painting cover art (step " + step + "/" + total + ")…",
              progress: pct,
            });
          } else if (stage) {
            emit({
              phase: "painting",
              label: "Stage 3/3: Painting cover art (" + String(stage).replace(/_/g, " ") + ")…",
            });
          }
        },
      });
      if (!running) return null;
      if (!images || !images[0] || typeof images[0].toBlob !== "function") {
        return null;
      }
      const coverBlob = await images[0].toBlob();
      const artSeconds = (performance.now() - t0) / 1000;
      return { coverBlob, artSeconds };
    } catch (artErr) {
      // Graceful fallback: never lose the completed Stage 2 WAV if Stage 3 OOMs or errors.
      if (running) {
        console.warn("Stage 3 cover art failed; uploading audio without browser cover:", artErr);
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
        supports_compose: true,
        supports_art: true,
      });
      job = data && data.job ? data.job : null;
    } catch (e) {
      if (!running) return;
      emit({ phase: "ready", label: "Ready · retrying connection…", progress: null, error: String((e && e.message) || e) });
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
      if (renderJob.need_art && renderJob.art_prompt) {
        artOut = await runStage3Art(renderJob);
        if (!running) return;
      }

      const title = renderJob.title ? "“" + renderJob.title + "”" : "a new song";
      emit({
        phase: "uploading",
        label: "Uploading " + title + (artOut && artOut.coverBlob ? " & cover art" : "") + "…",
        progress: null,
      });
      sendHeartbeat();

      const form = new FormData();
      form.append("worker_id", workerId);
      form.append("gen_seconds", audioOut.genSeconds.toFixed(1));
      form.append("model", ENGINE_LABEL);
      form.append("audio", audioOut.wavBlob, "track.wav");
      if (artOut && artOut.coverBlob) {
        form.append("cover", artOut.coverBlob, "cover.png");
        form.append("art_seconds", artOut.artSeconds.toFixed(1));
        form.append("art_model", ART_ENGINE_LABEL);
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
      await disposeActive();
      if (!aborted) {
        emit({ phase: "error", label: "Error: " + errMsg.slice(0, 140), progress: null, error: errMsg, ready: true });
        await new Promise(res => setTimeout(res, ERROR_BACKOFF_MS));
        if (running) emit({ phase: "ready", label: "Ready · waiting for jobs", progress: null, error: "", ready: true });
      }
    } finally {
      stageController = null;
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
    emit({ phase: "loading", label: "Connecting to station…", progress: null, error: "", ready: false });
    try {
      await postJson("/api/browser-worker/register", {
        worker_id: workerId,
        label: "Browser (WebGPU)",
        gpu: gpuName,
        phase: "idle",
        ready: true,
        capabilities: ["compose", "render_audio", "render_art"],
      });
      registered = true;
      bindUnload();
      heartbeatTimer = setInterval(sendHeartbeat, HEARTBEAT_MS);

      emit({ phase: "ready", label: "Ready · waiting for jobs", progress: null, error: "", ready: true });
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
    if (stageController) { try { stageController.abort("stopped"); } catch {} stageController = null; }
    if (registered && workerId && !unloaded) {
      unloaded = true;
      try { await postJson("/api/browser-worker/unregister", { worker_id: workerId }); } catch {}
    }
    registered = false;
    currentJobId = "";
    await disposeActive();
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
