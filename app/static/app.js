// radio.helv.io player
// iOS Safari ignores user-scalable=no for pinch gestures, so block multi-touch zoom here too.
(() => {
  const stop = e => { e.preventDefault(); };
  ["gesturestart", "gesturechange", "gestureend"].forEach(ev => document.addEventListener(ev, stop, { passive: false }));
  document.addEventListener("touchmove", e => { if (e.touches.length > 1) e.preventDefault(); }, { passive: false });
})();
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const audio = new Audio();
audio.preload = "auto";
const S = { state: null, track: null, back: [], settings: { format: "mp3", vocals: true, genre: "", genres: [] }, waiting: false, waitFresh: false, started: false, tab: "lyrics", activeStation: null, singleVocals: true, stationVocals: true, stationEditVocals: true, stationStyle: "", styles: [], stations: [], singles: [], singlesMaking: [],
  libFilters: { genres: [], moods: [], bpm: null, dur: null, voice: "all", rating: "all" }, libSort: "newest",
  libMore: { genres: null, moods: null } };

async function api(path, body, method) {
  const opt = { method: method || (body === undefined ? "GET" : "POST") };
  if (body !== undefined) { opt.headers = { "Content-Type": "application/json" }; opt.body = JSON.stringify(body); }
  const r = await fetch(path, { credentials: "same-origin", ...opt });
  if (r.status === 401) { location.reload(); throw new Error("signed out"); }
  if (!r.ok && r.status !== 202) throw new Error((await r.text()) || r.statusText);
  return { status: r.status, data: await r.json() };
}

const fmt = s => { s = Math.max(0, Math.floor(s || 0)); return Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0"); };
const first = n => (n || "").split(/[\s@._-]/)[0].replace(/^./, c => c.toUpperCase());

// Toasts must always be on top. As a manual popover the toast sits in the top layer; re-showing it moves it above any
// modal dialog (Settings, delete confirm, record confirm) that was opened after it.
function raiseToast(t) {
  if (!t || !t.showPopover) return;
  try { if (t.matches(":popover-open")) t.hidePopover(); t.showPopover(); } catch (e) { /* not connected yet */ }
}

function toast(msg) {
  const t = $("#toast"); t.textContent = msg; raiseToast(t); t.classList.add("show");
  clearTimeout(toast.t); toast.t = setTimeout(() => t.classList.remove("show"), 2600);
}

function setHue(h) {
  document.documentElement.style.setProperty("--hue", h ?? 24);
}

// ---------- playback ----------
function onActiveStation(t) {
  // The server is the source of truth until the UI knows which station is tuned.
  if (!S.activeStation) return true;
  return !!(t && t.station_id === S.activeStation.id);
}

async function stayOnStation() {
  if (!S.activeStation) return false;
  const sid = S.activeStation.id;
  try {
    const { status, data } = await api("/api/stations/" + encodeURIComponent(sid) + "/play", {});
    S.activeStation = data.station || S.activeStation;
    if (status === 202 || data.waiting) {
      S.waiting = true;
      S.waitFresh = true;
      render();
      clearTimeout(next.t);
      next.t = setTimeout(() => S.waiting && S.started && next(), 4000);
      return true;
    }
    if (data.track && onActiveStation(data.track)) {
      S.waiting = false;
      S.waitFresh = false;
      load(data.track);
      return true;
    }
  } catch (e) { /* keep waiting on this station rather than jumping to Vibe */ }
  S.waiting = true;
  render();
  clearTimeout(next.t);
  next.t = setTimeout(() => S.waiting && S.started && next(), 4000);
  return true;
}

async function next(reason) {
  if (S.track && reason === "skip") api("/api/skip", { track_id: S.track.id, position: audio.currentTime }).catch(() => {});
  const { status, data } = await api("/api/next", {});
  if (status === 202) {
    S.waiting = true;
    if (data && data.wait_fresh) S.waitFresh = true;
    render();
    clearTimeout(next.t);
    next.t = setTimeout(() => S.waiting && S.started && next(), 4000);
    return;
  }
  if (!onActiveStation(data)) {
    await stayOnStation();
    return;
  }
  S.waiting = false;
  S.waitFresh = false;
  load(data);
}

async function previous() {
  if (!S.track || S.goingBack) return;
  if ((audio.currentTime || 0) > 2 || !S.back.length) {
    audio.currentTime = 0;
    return;
  }
  const prev = S.back.pop();
  S.goingBack = true;
  try {
    const { data } = await api("/api/replay", { track_id: prev.id });
    S.started = true;
    load(data, { ondemand: true, fromPrev: true });
  } catch (e) {
    S.back.push(prev);
    toast("Couldn't go back to that song.");
  } finally {
    S.goingBack = false;
  }
}

function load(t, opt) {
  opt = opt || {};
  if (!opt.fromPrev && S.track && S.track.id !== t.id) S.back.push(S.track);
  S.track = t;
  clearTrackError();
  const wasBlob = PL.playing;
  audio.src = sourceFor(t);
  if (wasBlob && wasBlob !== PL.playing) URL.revokeObjectURL(wasBlob);   // the element has let go of the old song
  audio.play().catch(() => {});
  setHue(t.hue);
  render();
  if (S.tab === "library" && S.lib) paintLibrary();
  if (S.tab === "history" && S.plays) paintHistory();
  mediaSession(t);
  cacheTrack(t);
  loadSongDetails(t);
  loadWave(t);
  if (S.tab === "lyrics") loadLyrics();
}

function mediaSession(t) {
  if (!("mediaSession" in navigator)) return;
  navigator.mediaSession.metadata = new MediaMetadata({
    title: t.title, artist: t.artist, album: "helv.io Radio",
    artwork: [{ src: t.cover, sizes: "1000x1000", type: "image/png" }],
  });
}

function setupMediaSession() {
  if (!("mediaSession" in navigator)) return;
  const ms = navigator.mediaSession;
  ms.setActionHandler("play", () => togglePlay(true));
  ms.setActionHandler("pause", () => togglePlay(false));
  ms.setActionHandler("nexttrack", () => next("skip"));
  try { ms.setActionHandler("previoustrack", () => previous()); } catch {}
  try { ms.setActionHandler("seekto", e => { audio.currentTime = e.seekTime; }); } catch {}
}

function togglePlay(want) {
  if (!S.started) { S.started = true; if (S.track && audio.src) { audio.play().catch(() => {}); } else next(); render(); return; }
  if (S.waiting && !S.track) { S.waiting = false; S.started = false; render(); beat(); return; }
  const play = want ?? audio.paused;
  if (play) { if (audio.src) audio.play(); else next(); } else audio.pause();
  beat();
}

function cacheTrack(t) {
  navigator.serviceWorker?.controller?.postMessage({ type: "cache-track", url: t[S.settings.format] || t.mp3, cover: t.cover });
}

audio.addEventListener("ended", () => next("ended"));
audio.addEventListener("play", () => { render(); beat(); tickLyrics(); waveClock(); });
audio.addEventListener("pause", () => { render(); beat(); tickLyrics(); });
audio.addEventListener("timeupdate", () => { progress(); tickLyrics(); });
function waveClock() {
  if (audio.paused) return;
  progress();
  requestAnimationFrame(waveClock);
}
audio.addEventListener("seeked", () => tickLyrics());
audio.addEventListener("loadedmetadata", progress);
// Elapsed and remaining only show once a track with a known length is loaded.
function markDuration() { document.body.classList.toggle("has-dur", isFinite(audio.duration) && audio.duration > 0); }
["loadedmetadata", "durationchange", "emptied"].forEach(ev => audio.addEventListener(ev, markDuration));
// A load error only counts for the track that is current now. Setting a new src aborts the old load, and a late error
// from that old load (or from a cast URL swap) must not skip the song that is playing. A real failure is retried once,
// from the network and from the start, before the station moves on; the pending skip is dropped if another song loads.
let errorTimer = 0, errorRetried = "";
function trackUrl(t) { return t[S.settings.format] || t.mp3; }
function clearTrackError() { clearTimeout(errorTimer); errorTimer = 0; }
audio.addEventListener("error", () => {
  const t = S.track;
  if (!t || !audio.error || audio.error.code === MediaError.MEDIA_ERR_ABORTED) return;
  // An error whose source is no longer the element's source belongs to a load that was replaced.
  const assigned = audio.getAttribute("src") || "";
  if (audio.error.src && assigned && new URL(audio.error.src, location.href).pathname !== new URL(assigned, location.href).pathname) return;
  if (errorRetried !== t.id) {
    errorRetried = t.id;
    const at = audio.currentTime || 0;
    navigator.serviceWorker?.controller?.postMessage({ type: "drop-track", url: trackUrl(t) });
    audio.src = trackUrl(t);
    audio.load();
    if (at > 1) audio.addEventListener("loadedmetadata", () => { try { audio.currentTime = at; } catch (e) {} }, { once: true });
    audio.play().catch(() => {});
    return;
  }
  toast("That track wouldn't load, moving on");
  clearTrackError();
  errorTimer = setTimeout(() => { errorTimer = 0; if (S.track === t) next("error"); }, 1200);
});

// Next-song preload. Near the end of the current song (75% played, or 30 s left, whichever comes first) the player asks
// /api/peek what plays next and downloads that song, its cover and its synced lyrics ahead of time. The audio is kept as
// a Blob and handed to the same <audio> element as an object URL, so the change of song starts instantly even on a slow
// connection. The element itself never changes, so lock-screen, car and background controls keep working. If the
// download isn't finished, failed, or the song that actually comes next is a different one, the normal stream is used.
const PL = { forId: null, next: null, format: null, blobUrl: null, lrc: null, lrcId: null, ctrl: null, gen: 0,
  tries: 0, lastTry: 0, again: 0, playing: null, playingId: null };
const PL_MAX_BYTES = 80 * 1024 * 1024;

function preloadDue() {
  if (!S.track || !S.started || audio.paused || audio.readyState < 3) return false;
  if (navigator.connection && navigator.connection.saveData) return false;
  const d = audio.duration;
  if (!isFinite(d) || d <= 0) return false;
  const c = audio.currentTime || 0;
  return c / d >= 0.75 || d - c <= 30;
}

function dropHeld() {
  if (PL.ctrl) { PL.ctrl.abort(); PL.ctrl = null; }
  if (PL.blobUrl) URL.revokeObjectURL(PL.blobUrl);
  PL.blobUrl = null; PL.next = null; PL.format = null; PL.lrc = null; PL.lrcId = null;
}

// Forget the held song (skipped, station or Vibe changed, format changed...). A song already handed to the element stays.
function resetPreload() {
  PL.gen++;
  dropHeld();
  PL.forId = null; PL.tries = 0; PL.lastTry = 0;
  clearTimeout(PL.again);
}

function maybePreload() {
  if (!preloadDue()) return;
  const cur = S.track.id;
  if (PL.forId !== cur) { resetPreload(); PL.forId = cur; }
  if (PL.ctrl) return;                                   // downloading
  const now = Date.now();
  if (now - PL.lastTry < 5000) return;
  if (PL.next && PL.blobUrl && PL.format === S.settings.format) {
    // Held already: now and then make sure it is still the song that comes next (one may have finished recording,
    // or the held one was deleted).
    if (now - PL.lastTry < 15000) return;
    PL.lastTry = now;
    recheckPreload(PL.gen, cur);
    return;
  }
  if (PL.tries >= 6) return;
  PL.lastTry = now;
  fetchPreload(PL.gen, cur);
}

async function peekNext() {
  const { data } = await api("/api/peek");
  if (!(data && data.id && (!S.track || data.id !== S.track.id))) return null;
  return onActiveStation(data) ? data : null;
}

async function recheckPreload(gen, cur) {
  let n;
  try { n = await peekNext(); } catch (e) { return; }
  if (gen !== PL.gen || !S.track || S.track.id !== cur || !n || !PL.next || n.id === PL.next.id) return;
  dropHeld();
  PL.tries = 1;
  fetchPreload(gen, cur);
}

async function fetchPreload(gen, cur) {
  const stale = () => gen !== PL.gen || !S.track || S.track.id !== cur;
  let n;
  try { n = await peekNext(); } catch (e) { return; }
  if (stale()) return;
  if (!n) {
    // Nothing known yet (the next song is still being recorded): look again while this song plays.
    clearTimeout(PL.again);
    PL.again = setTimeout(() => { if (!stale() && !audio.paused) { PL.lastTry = 0; maybePreload(); } }, 6000);
    return;
  }
  const format = S.settings.format;
  const url = n[format] || n.mp3;
  if (PL.next && PL.next.id === n.id && PL.blobUrl && PL.format === format) return;   // never twice
  dropHeld();
  PL.next = n; PL.format = format;
  if (n.cover) { const img = new Image(); img.src = n.cover; }
  cacheTrack(n);                                          // the service worker keeps a copy too
  fetchLrc(n.id).then(txt => { if (!stale() && PL.next && PL.next.id === n.id) { PL.lrc = txt; PL.lrcId = n.id; } }).catch(() => {});
  const ctrl = new AbortController();
  PL.ctrl = ctrl;
  try {
    const r = await fetch(url, { credentials: "same-origin", signal: ctrl.signal });
    const type = (r.headers.get("content-type") || "").toLowerCase();
    if (!r.ok || r.redirected || !(type.startsWith("audio/") || type.startsWith("application/ogg"))) throw new Error("not audio");
    const blob = await r.blob();
    if (stale() || PL.next !== n) return;
    if (!blob.size || blob.size > PL_MAX_BYTES) throw new Error("bad size");
    PL.blobUrl = URL.createObjectURL(blob);
  } catch (e) {
    if (ctrl.signal.aborted) return;
    if (!stale() && PL.next === n) { PL.next = null; PL.format = null; PL.tries++; }
  } finally {
    if (PL.ctrl === ctrl) PL.ctrl = null;
  }
}

function castingActive() {
  try {
    if (audio.remote && ["connecting", "connected"].includes(audio.remote.state)) return true;
    if (audio.webkitCurrentPlaybackTargetIsWireless) return true;
  } catch (e) { /* ignore */ }
  return false;
}

// The source for a song that is starting: its preloaded object URL when we have it, else its normal stream.
function sourceFor(t) {
  const held = PL.next && PL.blobUrl && PL.next.id === t.id && PL.format === S.settings.format && !castingActive();
  PL.gen++;
  if (PL.ctrl) { PL.ctrl.abort(); PL.ctrl = null; }
  clearTimeout(PL.again);
  let src;
  if (held) {
    src = PL.playing = PL.blobUrl;
    PL.playingId = t.id;
    PL.blobUrl = null; PL.next = null;
  } else {
    if (PL.blobUrl) URL.revokeObjectURL(PL.blobUrl);
    PL.blobUrl = null; PL.next = null;
    src = trackUrl(t);
  }
  PL.format = null; PL.forId = null; PL.tries = 0; PL.lastTry = 0;
  return src;
}

// Synced lyrics fetched ahead for this song, if any.
function preloadedLrc(id) { return PL.lrcId === id && PL.lrc !== null ? Promise.resolve(PL.lrc) : fetchLrc(id); }

function progress() {
  const d = audio.duration || S.track?.seconds || 0, c = audio.currentTime || 0;
  maybePreload();
  const pct = d ? (c / d) * 100 : 0;
  const bar = $("#bar");
  bar.style.setProperty("--p", pct + "%");
  bar.setAttribute("aria-valuenow", String(Math.round(pct)));
  bar.setAttribute("aria-valuetext", fmt(c) + " of " + fmt(d));
  $("#t-cur").textContent = fmt(c);
  $("#t-dur").textContent = fmt(d);
  drawWave();
  if ("mediaSession" in navigator && d && isFinite(d)) {
    try { navigator.mediaSession.setPositionState({ duration: d, position: Math.min(c, d), playbackRate: 1 }); } catch {}
  }
}

// Waveform seek bar: peaks come from the server (a small JSON sidecar). Drawing is a canvas paint, never an
// AudioContext decode, so playback is untouched. Played fill is coral; the rest is the muted track colour.
const WAVE = { id: null, peaks: null };
function fallbackPeaks(n) {
  const out = [];
  for (let i = 0; i < n; i++) {
    const t = n === 1 ? 0 : i / (n - 1);
    out.push(0.18 + 0.10 * Math.sin(t * Math.PI * 5) ** 2 + 0.05 * Math.sin(t * Math.PI * 11) ** 2);
  }
  return out;
}
async function loadWave(t) {
  WAVE.id = t && t.id; WAVE.peaks = null; drawWave();
  if (!t) return;
  try {
    const { data } = await api("/api/tracks/" + t.id + "/peaks");
    if (WAVE.id === t.id) { WAVE.peaks = data.peaks || []; drawWave(); }
  } catch { /* fallback wave stays; seeking still works */ }
}
function samplePeak(peaks, x, w) {
  const n = peaks.length;
  if (!n) return 0.2;
  const t = w <= 1 ? 0 : (x / (w - 1)) * (n - 1);
  const i = Math.floor(t), f = t - i;
  const a = peaks[Math.max(0, Math.min(n - 1, i))] || 0;
  const b = peaks[Math.max(0, Math.min(n - 1, i + 1))] || 0;
  const u = (1 - Math.cos(f * Math.PI)) / 2;
  return a + (b - a) * u;
}
function cssColor(name, fallback) {
  const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  return v || fallback;
}
function drawWave() {
  const bar = $("#bar"), c = $("#wave");
  if (!bar || !c) return;
  const w = Math.max(1, bar.clientWidth), h = Math.max(1, bar.clientHeight);
  const dpr = Math.min(2, window.devicePixelRatio || 1);
  const bw = Math.round(w * dpr), bh = Math.round(h * dpr);
  if (c.width !== bw || c.height !== bh) {
    c.width = bw; c.height = bh;
    c.style.width = w + "px"; c.style.height = h + "px";
  }
  const ctx = c.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);
  const peaks = (WAVE.peaks && WAVE.peaks.length) ? WAVE.peaks : fallbackPeaks(64);
  const mid = h / 2, amp = Math.max(3, mid - 2);
  const dur = audio.duration || S.track?.seconds || 0;
  const pos = dur ? Math.min(1, Math.max(0, (audio.currentTime || 0) / dur)) : 0;
  const px = pos * w;
  const coral = cssColor("--coral", "#e8735a");
  const muted = cssColor("--line", "#ecdccb");
  const ink = cssColor("--ink", "#2d221c");
  const trace = () => {
    ctx.beginPath();
    ctx.moveTo(0, mid);
    for (let x = 0; x <= w; x++) ctx.lineTo(x, mid - Math.max(0.08, samplePeak(peaks, x, w)) * amp);
    for (let x = w; x >= 0; x--) ctx.lineTo(x, mid + Math.max(0.08, samplePeak(peaks, x, w)) * amp);
    ctx.closePath();
  };
  ctx.save();
  ctx.beginPath(); ctx.rect(px, 0, Math.max(0, w - px), h); ctx.clip();
  trace(); ctx.fillStyle = muted; ctx.fill();
  ctx.restore();
  ctx.save();
  ctx.beginPath(); ctx.rect(0, 0, px, h); ctx.clip();
  trace(); ctx.fillStyle = coral; ctx.fill();
  ctx.restore();
  const hx = Math.max(1, Math.min(w - 2, Math.round(px)));
  ctx.fillStyle = ink;
  ctx.fillRect(hx - 1, 1, 2.5, h - 2);
}
(() => {
  const bar = document.getElementById("bar");
  if (!bar) return;
  if (window.ResizeObserver) new ResizeObserver(() => drawWave()).observe(bar);
  window.addEventListener("resize", () => drawWave());
  const themeWatch = new MutationObserver(() => drawWave());
  themeWatch.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme", "data-ui"] });
})();
function seekRatio(clientX) {
  const bar = $("#bar");
  const r = bar.getBoundingClientRect();
  const d = audio.duration; if (!d || !r.width) return;
  audio.currentTime = Math.min(d, Math.max(0, ((clientX - r.left) / r.width) * d));
  progress();
}
function seek(e) { seekRatio(e.clientX); }
function bindSeek() {
  const bar = $("#bar");
  if (!bar) return;
  bar.addEventListener("pointerdown", e => {
    if (e.button != null && e.button !== 0) return;
    seekRatio(e.clientX);
    try { bar.setPointerCapture(e.pointerId); } catch {}
    const move = ev => seekRatio(ev.clientX);
    const up = () => {
      bar.removeEventListener("pointermove", move);
      bar.removeEventListener("pointerup", up);
      bar.removeEventListener("pointercancel", up);
    };
    bar.addEventListener("pointermove", move);
    bar.addEventListener("pointerup", up);
    bar.addEventListener("pointercancel", up);
  });
  bar.addEventListener("keydown", e => {
    const d = audio.duration; if (!d) return;
    let next = null;
    if (e.key === "ArrowRight" || e.key === "ArrowUp") next = Math.min(d, (audio.currentTime || 0) + 5);
    else if (e.key === "ArrowLeft" || e.key === "ArrowDown") next = Math.max(0, (audio.currentTime || 0) - 5);
    else if (e.key === "Home") next = 0;
    else if (e.key === "End") next = Math.max(0, d - 0.05);
    if (next == null) return;
    e.preventDefault();
    audio.currentTime = next;
    progress();
  });
}

async function beat() {
  try { await api("/api/heartbeat", { playing: S.started && !audio.paused || S.waiting, track_id: S.track?.id }); } catch {}
}
setInterval(beat, 15000);
document.addEventListener("visibilitychange", beat);

// ---------- taste ----------
async function rate(v) {
  if (!S.track) return;
  const nv = S.track.rating === v ? 0 : v;
  await api("/api/rate", { track_id: S.track.id, value: nv });
  S.track.rating = nv;
  render();
  if (S.lib) {
    const row = S.lib.items.find(x => x.id === S.track.id);
    if (row) row.rating = nv;
    if (S.tab === "library") {
      if (S.libFilters.rating !== "all") restartLibrary();
      else paintLibrary();
    }
  }
  if (nv === 1) toast("Noted. More like this.");
  if (nv === -1) { toast("Got it. Less like this."); next("skip"); }
}

async function setPref(p, opt) {
  opt = opt || {};
  const { data } = await api("/api/settings", p);
  const fmtChanged = p.format && p.format !== S.settings.format;
  S.settings = data.settings;
  if (fmtChanged && S.track) { const t = audio.currentTime, playing = !audio.paused; resetPreload(); audio.src = S.track[S.settings.format]; audio.currentTime = t; if (playing) audio.play(); }
  if (!opt.quiet) {
    if (p.genres !== undefined) { const gs = S.settings.genres || []; toast(gs.length ? "Tuning to " + listWords(gs) + ". The next new song will follow." : "Back to surprise me"); }
    if (p.mood !== undefined) toast(p.mood ? "Mood set to " + p.mood.toLowerCase() + ". Maestro is on it." : "Maestro will read your mood from what you play");
    if (p.vocals !== undefined) toast(p.vocals ? "Songs with vocals from the next track" : "Instrumentals from the next track");
    if (p.energy !== undefined) toast(S.settings.energy ? S.settings.energy + ". The next songs will follow." : "Energy is yours again. The next songs will feel it out.");
    if (p.scene !== undefined) toast(S.settings.scene ? S.settings.scene + ". That's where the next songs live." : "Anywhere you like.");
    if (p.era !== undefined) toast(S.settings.era ? S.settings.era + " it is." : "Any era. Maestro will wander.");
    if (p.instruments !== undefined) { const xs = S.settings.instruments || []; toast(xs.length ? "We'll let " + listWords(xs) + " carry the next songs." : "Maestro will choose the instruments."); }
  }
  if (p.hidden_ideas) renderSteers();
  render();
}

async function steer(text) {
  text = text.trim(); if (!text) return;
  await api("/api/steer", { text });
  $("#steer").value = "";
  toast("On it. Writing the next song around that.");
  loadSteers(); refresh();
}

async function loadSteers() {
  try { const { data } = await api("/api/steers"); S.steers = data; renderSteers(); } catch {}
}

// ---------- panels ----------
const PAGE = 40;
let libToken = 0;
let playToken = 0;
let libTimer = 0;

function rateMark(rating) {
  const liked = rating > 0;
  const s = document.createElement("span");
  s.className = "h-rate" + (liked ? "" : " broke");
  const label = liked ? "Liked" : "Disliked";
  s.title = label;
  s.setAttribute("role", "img");
  s.setAttribute("aria-label", label);
  const svg = (liked ? $("#like svg") : $("#dislike svg")).cloneNode(true);
  svg.setAttribute("aria-hidden", "true");
  s.append(svg);
  return s;
}

function blankFilters() {
  return { genres: [], moods: [], bpm: null, dur: null, voice: "all", rating: "all" };
}

function filterCount() {
  const f = S.libFilters || blankFilters();
  const q = ($("#library-q") && $("#library-q").value || "").trim();
  let n = q ? 1 : 0;
  n += f.genres.length + f.moods.length;
  if (f.bpm) n++;
  if (f.dur) n++;
  if (f.voice !== "all") n++;
  if (f.rating !== "all") n++;
  return n;
}

function syncFilterChrome() {
  const n = filterCount();
  const badge = $("#filter-count");
  const clear = $("#filters-clear");
  if (badge) { badge.hidden = !n; badge.textContent = n ? String(n) : ""; }
  if (clear) clear.hidden = !n;
  const f = S.libFilters;
  $$("#lib-genres [data-genre]").forEach(b => b.setAttribute("aria-pressed", String(f.genres.some(g => g.toLowerCase() === b.dataset.genre.toLowerCase()))));
  $$("#lib-moods [data-mood]").forEach(b => b.setAttribute("aria-pressed", String(f.moods.some(m => m.toLowerCase() === b.dataset.mood.toLowerCase()))));
  $$("#p-library [data-voice]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.voice === f.voice)));
  $$("#p-library [data-rate]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.rate === f.rating)));
}

function setFiltersOpen(open) {
  const panel = $("#library-filters");
  const btn = $("#filters-toggle");
  if (!panel || !btn) return;
  panel.hidden = !open;
  btn.setAttribute("aria-expanded", open ? "true" : "false");
  if (!open && panel.contains(document.activeElement)) btn.focus();
}

function toggleMulti(key, v) {
  const cur = S.libFilters[key];
  const has = cur.some(x => x.toLowerCase() === v.toLowerCase());
  S.libFilters[key] = has ? cur.filter(x => x.toLowerCase() !== v.toLowerCase()) : [...cur, v];
  syncFilterChrome();
  syncLibraryUrl(false);
  restartLibrary();
}

function facetKey(s) {
  return String(s || "").trim().toLowerCase().replace(/[^a-z0-9&]+/g, "");
}

function emojiFor(name, table) {
  const raw = String(name || "").trim().toLowerCase();
  if (table[raw]) return table[raw];
  const key = facetKey(name);
  if (!key) return "";
  for (const [k, v] of Object.entries(table)) if (facetKey(k) === key) return v;
  return "";
}

function commonRank(name, ordered) {
  const key = facetKey(name);
  if (!key) return -1;
  for (let i = 0; i < ordered.length; i++) if (facetKey(ordered[i]) === key) return i;
  return -1;
}

// Exact names only. "90s Electro-Pop Fusion" shares letters with Pop and 90s, but it is not either of them.
function splitCurated(values, ordered, table) {
  const common = [];
  const rest = [];
  for (const v of values || []) {
    const rank = commonRank(v, ordered);
    const emo = rank < 0 ? "" : emojiFor(ordered[rank], table);
    if (emo) common.push({ v, rank, emo });
    else rest.push(v);
  }
  common.sort((a, b) => a.rank - b.rank || a.v.localeCompare(b.v, undefined, { sensitivity: "base" }));
  return { common, rest };
}

function choiceChip(v, attr, emo, on) {
  const b = document.createElement("button");
  b.type = "button";
  b.className = "chip";
  b.dataset[attr] = v;
  b.setAttribute("aria-pressed", String(!!on));
  if (emo) {
    b.innerHTML = '<span class="emo" aria-hidden="true"></span><span></span>';
    b.firstChild.textContent = emo;
    b.lastChild.textContent = v;
  } else {
    b.textContent = v;
  }
  b.onclick = () => toggleMulti(attr === "genre" ? "genres" : "moods", v);
  return b;
}

function fillChoiceChips(box, values, attr, selected) {
  if (!box) return;
  const group = box.closest(".group");
  box.replaceChildren();
  if (group) group.hidden = !values.length;
  if (!values.length) return;
  const kind = attr === "genre" ? "genres" : "moods";
  const ordered = attr === "genre" ? COMMON_GENRES : Object.keys(MOOD_ICONS);
  const table = attr === "genre" ? GENRE_EMOJI : MOOD_ICONS;
  const { common, rest } = splitCurated(values, ordered, table);
  const pressed = v => selected.some(x => x.toLowerCase() === v.toLowerCase());
  let expanded = S.libMore[kind];
  if (expanded == null) expanded = common.length === 0 && rest.length > 0;
  const pinned = expanded ? [] : rest.filter(pressed);
  const hidden = expanded ? rest : rest.filter(v => !pressed(v));
  for (const { v, emo } of common) box.append(choiceChip(v, attr, emo, pressed(v)));
  for (const v of pinned) box.append(choiceChip(v, attr, "", pressed(v)));
  if (!rest.length || (!expanded && !hidden.length)) return;
  const noun = attr === "genre" ? "genre" : "mood";
  const more = document.createElement("button");
  more.type = "button";
  more.className = "chip chip-more";
  more.setAttribute("aria-expanded", expanded ? "true" : "false");
  more.setAttribute("aria-controls", box.id + "-more");
  more.innerHTML = '<span></span><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6.8 8.8a1.2 1.2 0 0 1 1.7 0L12 12.3l3.5-3.5a1.2 1.2 0 1 1 1.7 1.7l-4.35 4.35a1.2 1.2 0 0 1-1.7 0L6.8 10.5a1.2 1.2 0 0 1 0-1.7z"/></svg>';
  const n = expanded ? rest.length : hidden.length;
  more.firstChild.textContent = expanded ? "Fewer" : n + " more";
  more.setAttribute("aria-label", expanded
    ? "Show fewer " + noun + "s"
    : "Show " + n + " more " + (n === 1 ? noun : noun + "s"));
  more.onclick = () => {
    S.libMore[kind] = !expanded;
    // toggleMulti replaces the filter array, so read the live one rather than the list from this render.
    fillChoiceChips(box, values, attr, S.libFilters[kind]);
    const again = $(".chip-more", box);
    if (again) again.focus({ preventScroll: true, focusVisible: true });
  };
  box.append(more);
  const tail = document.createElement("div");
  tail.id = box.id + "-more";
  tail.className = "chips chip-rest";
  tail.hidden = !expanded;
  for (const v of (expanded ? rest : hidden)) tail.append(choiceChip(v, attr, "", pressed(v)));
  box.append(tail);
}

function bindRange(root, spec) {
  if (!root) return;
  const group = root.closest(".group");
  root.replaceChildren();
  if (spec.min == null || spec.max == null) {
    if (group) group.hidden = true;
    return;
  }
  if (group) group.hidden = false;
  if (spec.max <= spec.min) {
    const p = document.createElement("p");
    p.className = "range-note";
    p.textContent = spec.same(spec.min);
    root.append(p);
    return;
  }
  const track = document.createElement("div");
  track.className = "range-track";
  track.innerHTML = '<div class="range-rail"></div><div class="range-fill"></div>';
  const mk = end => {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "range-thumb";
    b.dataset.end = end;
    return b;
  };
  const loBtn = mk("lo"), hiBtn = mk("hi");
  track.append(loBtn, hiBtn);
  const read = document.createElement("p");
  read.className = "range-read";
  root.append(track, read);
  root.setAttribute("role", "group");
  root.setAttribute("aria-label", spec.aria);

  const snap = v => {
    if (v <= spec.min) return spec.min;
    if (v >= spec.max) return spec.max;
    const n = spec.min + Math.round((v - spec.min) / spec.step) * spec.step;
    return Math.min(spec.max, Math.max(spec.min, n));
  };
  let lo = spec.value ? snap(spec.value.lo) : spec.min;
  let hi = spec.value ? snap(spec.value.hi) : spec.max;
  if (lo > hi) { const t = lo; lo = hi; hi = t; }
  let drag = null;
  let keyTimer = 0;

  const fromEvent = e => {
    const rect = track.getBoundingClientRect();
    const x = Math.min(Math.max(e.clientX - rect.left, 0), rect.width || 1);
    return snap(spec.min + (x / (rect.width || 1)) * (spec.max - spec.min));
  };
  function paint() {
    const span = spec.max - spec.min || 1;
    track.style.setProperty("--a", String((lo - spec.min) / span));
    track.style.setProperty("--b", String((hi - spec.min) / span));
    const full = lo === spec.min && hi === spec.max;
    read.textContent = full ? spec.any : spec.pair(lo, hi);
    for (const [btn, val, name] of [[loBtn, lo, "Lowest"], [hiBtn, hi, "Highest"]]) {
      btn.setAttribute("role", "slider");
      btn.setAttribute("aria-label", name + " " + spec.aria);
      btn.setAttribute("aria-valuemin", String(spec.min));
      btn.setAttribute("aria-valuemax", String(spec.max));
      btn.setAttribute("aria-valuenow", String(val));
      btn.setAttribute("aria-valuetext", spec.voice(val));
    }
    loBtn.style.zIndex = drag === "lo" ? "3" : "1";
    hiBtn.style.zIndex = drag === "hi" || lo === hi ? "2" : "1";
  }
  function commit() {
    const full = lo === spec.min && hi === spec.max;
    const next = full ? null : { lo, hi };
    const prev = spec.get();
    const same = (!prev && !next) || (prev && next && prev.lo === next.lo && prev.hi === next.hi);
    if (same) return;
    spec.set(next);
    syncFilterChrome();
    syncLibraryUrl(false);
    restartLibrary();
  }
  function setEnd(end, v) {
    if (end === "lo") lo = Math.min(snap(v), hi);
    else hi = Math.max(snap(v), lo);
    paint();
  }
  function onDown(end, e) {
    drag = end;
    e.preventDefault();
    e.stopPropagation();
    e.currentTarget.focus();
    e.currentTarget.setPointerCapture(e.pointerId);
    setEnd(end, fromEvent(e));
  }
  function onMove(e) { if (drag && e.currentTarget.dataset.end === drag) setEnd(drag, fromEvent(e)); }
  function onUp(e) {
    if (!drag || e.currentTarget.dataset.end !== drag) return;
    drag = null;
    paint();
    commit();
  }
  loBtn.addEventListener("pointerdown", e => onDown("lo", e));
  hiBtn.addEventListener("pointerdown", e => onDown("hi", e));
  loBtn.addEventListener("pointermove", onMove);
  hiBtn.addEventListener("pointermove", onMove);
  loBtn.addEventListener("pointerup", onUp);
  hiBtn.addEventListener("pointerup", onUp);
  loBtn.addEventListener("pointercancel", onUp);
  hiBtn.addEventListener("pointercancel", onUp);
  track.addEventListener("pointerdown", e => {
    if (e.target.closest(".range-thumb")) return;
    const v = fromEvent(e);
    setEnd(Math.abs(v - lo) <= Math.abs(v - hi) ? "lo" : "hi", v);
    commit();
  });
  function onKey(end, e) {
    const bump = (e.shiftKey ? 5 : 1) * spec.step;
    const cur = end === "lo" ? lo : hi;
    if (e.key === "ArrowLeft" || e.key === "ArrowDown") { e.preventDefault(); setEnd(end, cur - bump); }
    else if (e.key === "ArrowRight" || e.key === "ArrowUp") { e.preventDefault(); setEnd(end, cur + bump); }
    else if (e.key === "Home") { e.preventDefault(); setEnd(end, spec.min); }
    else if (e.key === "End") { e.preventDefault(); setEnd(end, spec.max); }
    else if (e.key === " " || e.key === "Spacebar") { e.preventDefault(); return; }
    else return;
    clearTimeout(keyTimer);
    keyTimer = setTimeout(commit, 200);
  }
  loBtn.addEventListener("keydown", e => onKey("lo", e));
  hiBtn.addEventListener("keydown", e => onKey("hi", e));
  paint();
}

function mountRanges() {
  const facets = S.facets || {};
  const bpm = facets.bpm, sec = facets.seconds;
  bindRange($("#lib-bpm"), {
    min: bpm && bpm.min, max: bpm && bpm.max, step: 1, value: S.libFilters.bpm, aria: "BPM",
    any: "Any tempo in your library",
    pair: (lo, hi) => lo === hi ? lo + " BPM" : lo + " to " + hi + " BPM",
    same: v => "Everything sits around " + v + " BPM",
    voice: v => v + " BPM",
    get: () => S.libFilters.bpm, set: v => { S.libFilters.bpm = v; },
  });
  bindRange($("#lib-dur"), {
    min: sec && sec.min, max: sec && sec.max, step: 5, value: S.libFilters.dur, aria: "duration",
    any: "Any length",
    pair: (lo, hi) => lo === hi ? fmt(lo) : fmt(lo) + " to " + fmt(hi),
    same: v => "Everything is about " + fmt(v),
    voice: v => fmt(v),
    get: () => S.libFilters.dur, set: v => { S.libFilters.dur = v; },
  });
}

function pruneFilters() {
  const facets = S.facets || {};
  const genres = new Set((facets.genres || []).map(g => g.toLowerCase()));
  const moods = new Set((facets.moods || []).map(m => m.toLowerCase()));
  const before = JSON.stringify(S.libFilters);
  S.libFilters.genres = S.libFilters.genres.filter(g => genres.has(g.toLowerCase()));
  S.libFilters.moods = S.libFilters.moods.filter(m => moods.has(m.toLowerCase()));
  const clampSpan = (cur, span) => {
    if (!cur) return null;
    if (!span) return null;
    const lo = Math.max(span.min, Math.min(span.max, cur.lo));
    const hi = Math.max(span.min, Math.min(span.max, cur.hi));
    return lo === span.min && hi === span.max ? null : { lo, hi };
  };
  S.libFilters.bpm = clampSpan(S.libFilters.bpm, facets.bpm);
  S.libFilters.dur = clampSpan(S.libFilters.dur, facets.seconds);
  return JSON.stringify(S.libFilters) !== before;
}

async function loadFacets() {
  try {
    const { data } = await api("/api/library/facets");
    S.facets = data;
    const changed = pruneFilters();
    fillChoiceChips($("#lib-genres"), data.genres || [], "genre", S.libFilters.genres);
    fillChoiceChips($("#lib-moods"), data.moods || [], "mood", S.libFilters.moods);
    mountRanges();
    syncFilterChrome();
    if (changed && S.lib) restartLibrary();
  } catch (e) {}
}

function libraryQuery(offset) {
  const p = new URLSearchParams();
  p.set("limit", String(PAGE));
  p.set("offset", String(offset));
  p.set("sort", S.libSort || "newest");
  const q = ($("#library-q") && $("#library-q").value || "").trim();
  if (q) p.set("q", q);
  const f = S.libFilters;
  f.genres.forEach(g => p.append("genres", g));
  f.moods.forEach(m => p.append("moods", m));
  if (f.bpm) { p.set("bpm_min", String(f.bpm.lo)); p.set("bpm_max", String(f.bpm.hi)); }
  if (f.dur) { p.set("dur_min", String(f.dur.lo)); p.set("dur_max", String(f.dur.hi)); }
  if (f.voice !== "all") p.set("voice", f.voice);
  if (f.rating !== "all") p.set("rating", f.rating);
  return "/api/library?" + p;
}

function queueLibrary() {
  clearTimeout(libTimer);
  libTimer = setTimeout(restartLibrary, 180);
}

function restartLibrary() {
  const token = ++libToken;
  S.lib = { items: [], total: 0, token, loading: false, done: false, offset: 0 };
  paintLibrary();
  fetchLibrary();
}

async function fetchLibrary() {
  const lib = S.lib;
  if (!lib || lib.loading || lib.done) return;
  lib.loading = true;
  const token = lib.token;
  const offset = lib.offset || 0;
  try {
    const { data } = await api(libraryQuery(offset));
    if (!S.lib || S.lib.token !== token) return;
    const items = data.items || [];
    S.lib.items.push(...items);
    S.lib.total = data.total || 0;
    S.lib.offset = offset + items.length;
    S.lib.loading = false;
    if (!items.length || S.lib.offset >= S.lib.total) S.lib.done = true;
    paintLibrary();
  } catch (e) {
    if (!S.lib || S.lib.token !== token) return;
    S.lib.loading = false;
    S.lib.done = true;
    toast("Couldn't load your songs.");
    paintLibrary();
  }
}

function moreLibrary() {
  if (!S.lib || S.tab !== "library" || S.lib.loading || S.lib.done) return;
  const el = $("#library-sentinel");
  if (!el || el.hidden) return;
  if (el.getBoundingClientRect().top <= innerHeight + 320) fetchLibrary();
}

function libDate(ts) {
  const d = new Date((Number(ts) || 0) * 1000);
  if (!Number(ts) || Number.isNaN(d.getTime())) return "";
  const o = { month: "short", day: "numeric" };
  if (d.getFullYear() !== new Date().getFullYear()) o.year = "numeric";
  return d.toLocaleDateString([], o);
}

// ---------- Share and Delete icon buttons, and the duration under the mini album art ----------
// Every Share button shows the same share-nodes icon and every Delete/Remove button the same trash icon, with a
// title and aria-label. Lists put the track length, centred, directly under the row's mini cover.
function artBox(img, seconds) {
  const box = document.createElement("span"); box.className = "h-art";
  box.append(img);
  if (seconds) {
    const d = document.createElement("span"); d.className = "h-dur"; d.textContent = fmt(seconds);
    box.append(d);
  }
  return box;
}
function placeArt(li, t) {
  const img = $("img", li);
  if (!img || img.parentElement.classList.contains("h-art")) return;
  const box = artBox(img.cloneNode(true), t.seconds);   // the wrapper takes a copy, then replaces the original
  img.replaceWith(box);
}

function libraryRow(t) {
  const li = document.createElement("li");
  li.innerHTML = '<img alt="" loading="lazy"><div class="h-main"><div class="h-title"><b></b></div><div class="h-tags"></div><div class="h-meta"></div></div><div class="h-dl"><a class="pill" data-f="mp3">MP3</a><a class="pill" data-f="flac">FLAC</a><button type="button" class="share-btn"><svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="18" cy="5.5" r="3"/><circle cx="6" cy="12" r="3"/><circle cx="18" cy="18.5" r="3"/><path d="M6.43 12.79 18.43 6.29 17.57 4.71 5.57 11.21zM5.57 12.79l12 6.5.86-1.58-12-6.5z"/></svg></button><button type="button" class="remove"><svg viewBox="0 0 24 24" aria-hidden="true"><path fill-rule="evenodd" d="M9 3.25h6c.4 0 .75.3.75.7V5.5h3.5c.55 0 1 .45 1 1s-.45 1-1 1h-.45l-.7 11.05A2.25 2.25 0 0 1 15.86 20.75H8.14a2.25 2.25 0 0 1-2.24-2.2L5.2 7.5H4.75c-.55 0-1-.45-1-1s.45-1 1-1H8.25V3.95c0-.4.34-.7.75-.7zM10.1 10.2h1.5v6.1h-1.5zM13.4 10.2h1.5v6.1h-1.5z"/></svg></button></div>';
  $("img", li).src = t.cover;
  $("b", li).textContent = t.title;
  // Tags: one chip per genre (blends are stored as "a + b") and one for the mood, each with its emoji. Plain spans, not buttons.
  const tags = $(".h-tags", li);
  fillSongTags(tags, t);
  tags.hidden = !tags.childNodes.length;
  // Meta line, fixed order: rating, date added, BPM, plays.
  const meta = $(".h-meta", li);
  if (t.rating > 0 || t.rating < 0) meta.append(rateMark(t.rating));
  const n = Number(t.plays) || 0;
  const parts = [libDate(t.created), t.bpm ? t.bpm + " BPM" : "", n === 1 ? "1 play" : n > 1 ? n + " plays" : ""].filter(Boolean);
  if (parts.length) meta.append(document.createTextNode((meta.childNodes.length ? " · " : "") + parts.join(" · ")));
  meta.hidden = !meta.childNodes.length;
  $$(".h-dl a", li).forEach(a => { a.href = "/api/tracks/" + t.id + "/download?format=" + a.dataset.f; a.setAttribute("download", ""); a.onclick = e => e.stopPropagation(); });
  const sh = $(".share-btn", li);
  sh.setAttribute("aria-label", "Share " + t.title);
  sh.onclick = e => { e.stopPropagation(); shareTrack(t); };
  const rm = $(".remove", li);
  rm.setAttribute("aria-label", "Remove " + t.title);
  sh.title = "Share";
  rm.title = "Remove";
  placeArt(li, t);
  rm.onclick = e => { e.stopPropagation(); askDelete(t); };
  li.tabIndex = 0;
  li.setAttribute("role", "button");
  li.setAttribute("aria-label", "Play " + t.title + " again" + (t.rating > 0 ? ", liked" : t.rating < 0 ? ", disliked" : ""));
  const again = () => playAgain(t);
  li.onclick = e => { if (e.target.closest("a, button")) return; again(); };
  li.onkeydown = e => { if ((e.key === "Enter" || e.key === " ") && e.target === li) { e.preventDefault(); e.stopPropagation(); again(); } };
  if (S.track && S.track.id === t.id) li.classList.add("current");
  return li;
}

function paintLibrary() {
  const list = $("#library");
  if (!list || !S.lib) return;
  const items = S.lib.items;
  list.replaceChildren();
  const note = $("#library-note");
  const narrowed = filterCount() > 0;
  if (!items.length) {
    if (note) {
      note.hidden = false;
      note.className = S.lib.done ? "empty" : "history-note";
      note.textContent = !S.lib.done ? "Gathering your songs…" : narrowed ? "Nothing matches that." : "Songs you hear will show up here.";
    }
  } else if (note) note.hidden = true;
  const count = $("#library-count");
  if (count) {
    const n = (S.lib.done || items.length) ? (S.lib.total || 0) : 0;
    count.textContent = n ? (n === 1 ? "1 song" : n + " songs") : "";
  }
  for (const t of items) list.append(libraryRow(t));
  const sent = $("#library-sentinel");
  if (sent) sent.hidden = !items.length || S.lib.done;
  requestAnimationFrame(moreLibrary);
}

function startLibrary() {
  loadFacets();
  restartLibrary();
}

function clearLibraryFilters() {
  S.libFilters = blankFilters();
  const q = $("#library-q");
  if (q) q.value = "";
  const facets = S.facets || {};
  fillChoiceChips($("#lib-genres"), facets.genres || [], "genre", []);
  fillChoiceChips($("#lib-moods"), facets.moods || [], "mood", []);
  mountRanges();
  syncFilterChrome();
  restartLibrary();
}

async function playAgain(t) {
  try {
    const { data } = await api("/api/replay", { track_id: t.id });
    S.started = true;
    load(data, { ondemand: true });
    toast("Playing “" + t.title + "” again");
    if (S.lib) {
      const row = S.lib.items.find(x => x.id === t.id);
      if (row) { row.plays = data.plays; row.rating = data.rating; row.source = "replay"; row.played_at = Date.now() / 1000; }
      if (S.tab === "library") paintLibrary();
    }
    if (S.tab === "history") startHistory();
    else S.plays = null;
  } catch (e) { toast("Couldn't play that one."); }
}

function dayKey(ts) {
  const d = new Date((Number(ts) || 0) * 1000);
  return d.getFullYear() + "-" + d.getMonth() + "-" + d.getDate();
}

function dayLabel(ts) {
  const d = new Date((Number(ts) || 0) * 1000);
  if (Number.isNaN(d.getTime())) return "";
  const now = new Date();
  if (d.toDateString() === now.toDateString()) return "Today";
  const yest = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1);
  if (d.toDateString() === yest.toDateString()) return "Yesterday";
  const opts = { weekday: "long", month: "short", day: "numeric" };
  if (d.getFullYear() !== now.getFullYear()) opts.year = "numeric";
  return d.toLocaleDateString([], opts);
}

function clockTime(ts) {
  const d = new Date((Number(ts) || 0) * 1000);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
}

function paintStats(today, week) {
  const el = $("#hist-stats");
  if (!el) return;
  const songs = n => n === 1 ? "1 song" : n + " songs";
  if (!week) { el.textContent = ""; return; }
  if (!today) el.textContent = songs(week) + " this week";
  else if (today === week) el.textContent = songs(today) + " today";
  else el.textContent = songs(today) + " today · " + songs(week) + " this week";
}

function historyRow(t) {
  const li = document.createElement("li");
  li.innerHTML = '<img alt="" loading="lazy"><div class="h-main"><b></b><span></span></div><span class="badge"></span>';
  $("img", li).src = t.cover || "/static/icons/placeholder.png";
  $("b", li).textContent = t.title;
  const whenPlayed = clockTime(t.played_at);
  $(".h-main span", li).textContent = [t.genre, whenPlayed].filter(Boolean).join(" · ");
  placeArt(li, t);
  const badge = $(".badge", li);
  const replay = t.source === "replay";
  badge.textContent = replay ? "Replay" : "Fresh";
  badge.classList.toggle("fresh", !replay);
  li.tabIndex = 0;
  li.setAttribute("role", "button");
  li.setAttribute("aria-label", "Play " + t.title + " again, " + (whenPlayed || "earlier") + ", " + badge.textContent);
  const again = () => playAgain(t);
  li.onclick = () => again();
  li.onkeydown = e => { if ((e.key === "Enter" || e.key === " ") && e.target === li) { e.preventDefault(); e.stopPropagation(); again(); } };
  if (S.track && S.track.id === t.id) li.classList.add("current");
  return li;
}

function paintHistory() {
  const box = $("#plays");
  if (!box || !S.plays) return;
  box.replaceChildren();
  const items = S.plays.items;
  const note = $("#plays-note");
  if (!items.length) {
    if (note) {
      note.hidden = false;
      note.className = S.plays.done ? "empty" : "history-note";
      note.textContent = S.plays.done ? "When a song plays, it lands here." : "Gathering what you've heard…";
    }
  } else if (note) note.hidden = true;
  paintStats(S.plays.today, S.plays.week);
  let last = "", ul = null;
  for (const t of items) {
    const key = dayKey(t.played_at);
    if (key !== last) {
      last = key;
      const sec = document.createElement("section");
      sec.className = "day";
      const h = document.createElement("h2");
      h.textContent = dayLabel(t.played_at);
      ul = document.createElement("ul");
      ul.className = "history plays";
      sec.append(h, ul);
      box.append(sec);
    }
    ul.append(historyRow(t));
  }
  const sent = $("#plays-sentinel");
  if (sent) sent.hidden = !items.length || S.plays.done;
  requestAnimationFrame(moreHistory);
}

function startHistory() {
  const token = ++playToken;
  S.plays = { items: [], total: 0, today: 0, week: 0, token, loading: false, done: false, offset: 0 };
  paintHistory();
  fetchHistory();
}

async function fetchHistory() {
  const log = S.plays;
  if (!log || log.loading || log.done) return;
  log.loading = true;
  const token = log.token;
  const offset = log.offset || 0;
  const tz = -new Date().getTimezoneOffset();
  try {
    const { data } = await api("/api/history?limit=" + PAGE + "&offset=" + offset + "&tz=" + tz);
    if (!S.plays || S.plays.token !== token) return;
    const items = data.items || [];
    S.plays.items.push(...items);
    S.plays.total = data.total || 0;
    S.plays.today = data.today || 0;
    S.plays.week = data.week || 0;
    S.plays.offset = offset + items.length;
    S.plays.loading = false;
    if (!items.length || S.plays.offset >= S.plays.total) S.plays.done = true;
    paintHistory();
  } catch (e) {
    if (!S.plays || S.plays.token !== token) return;
    S.plays.loading = false;
    S.plays.done = true;
    toast("Couldn't load your history.");
    paintHistory();
  }
}

function moreHistory() {
  if (!S.plays || S.tab !== "history" || S.plays.loading || S.plays.done) return;
  const el = $("#plays-sentinel");
  if (!el || el.hidden) return;
  if (el.getBoundingClientRect().top <= innerHeight + 320) fetchHistory();
}

async function doDelete(t) {
  try { await api("/api/tracks/" + encodeURIComponent(t.id), undefined, "DELETE"); }
  catch (e) { toast("Couldn't remove that song."); return; }
  S.back = S.back.filter(x => x.id !== t.id);
  if (PL.next && PL.next.id === t.id) resetPreload();   // the held song was removed
  if (S.track && S.track.id === t.id) {
    resetPreload();
    S.track = null;
    audio.pause();
    audio.removeAttribute("src");
    try { audio.load(); } catch (e) {}
  }
  toast("Removed. That song has left your station.");
  render();
  if (S.tab === "lyrics" && !S.track) loadLyrics();
  if (S.tab === "history") startHistory();
  else S.plays = null;
  if (S.tab === "library") { loadFacets(); restartLibrary(); }
  else if (S.lib) {
    S.lib.items = S.lib.items.filter(x => x.id !== t.id);
    S.lib.total = Math.max(0, (S.lib.total || 1) - 1);
    loadFacets();
  }
}

let lyricToken = 0;

function parseLrc(text) {
  let offset = 0;
  const lines = [];
  for (const raw of String(text || "").split(/\r?\n/)) {
    const off = raw.match(/^\[offset:([+-]?\d+)\]\s*$/i);
    if (off) { offset = parseInt(off[1], 10) / 1000; continue; }
    const tags = [...raw.matchAll(/\[(\d{1,3}):(\d{1,2}(?:\.\d{1,3})?)\]/g)];
    if (!tags.length) continue;
    const words = raw.replace(/\[\d{1,3}:\d{1,2}(?:\.\d{1,3})?\]/g, " ").replace(/<\d+:\d+(?:\.\d+)?>/g, " ").replace(/\s+/g, " ").trim();
    if (!words) continue;
    for (const tag of tags) {
      lines.push({ t: (+tag[1]) * 60 + parseFloat(tag[2]) + offset, text: words });
    }
  }
  lines.sort((a, b) => a.t - b.t || 0);
  return lines;
}

function trackOffset() {
  return audio.currentTime || 0;
}

function stopLyricClock() {
  if (S.lyricTimer) clearInterval(S.lyricTimer);
  S.lyricTimer = 0;
  S.lyricLine = -1;
}

function activeLyric(lines, pos) {
  let i = -1;
  for (let n = 0; n < lines.length; n++) {
    if (lines[n].t <= pos + 0.08) i = n;
    else break;
  }
  return i;
}

function tickLyrics() {
  const lines = S.lyricLines;
  const box = $(".lyrics-sync");
  if (!lines || !lines.length || !box || S.tab !== "lyrics") return;
  const i = activeLyric(lines, trackOffset());
  if (i === S.lyricLine) { followLyric(box, false); return; }
  S.lyricLine = i;
  $$(".lyrics-sync p").forEach((p, n) => {
    const on = n === i;
    p.classList.toggle("on", on);
    if (on) p.setAttribute("aria-current", "true");
    else p.removeAttribute("aria-current");
  });
  followLyric(box, true);
}

// ---------- lyrics drum ----------
// The synced lyrics turn like a drum: the active line is centred, frontmost and full size; lines above and below tilt
// back (rotateX with perspective), shrink and fade with their distance from the centre. Scrolling stays native, so wheel,
// touch and keys work; after a short idle the drum turns back to the active line. Reduced motion: a plain centred fade.
const LYRIC_IDLE = 2500;
const reduceMotion = () => matchMedia("(prefers-reduced-motion: reduce)").matches;
// Where the active line sits, as a fraction of the drum height: the centre, except on TV, where --lyric-focus lifts it.
function lyricFocus(box) {
  const f = parseFloat(getComputedStyle(box).getPropertyValue("--lyric-focus"));
  return f > 0 && f < 1 ? f : 0.5;
}
function lyricCenter(box, el) { return el.offsetTop + el.offsetHeight / 2 - box.clientHeight * lyricFocus(box); }
function followLyric(box, changed) {
  const i = Math.max(0, S.lyricLine);
  const el = box.querySelectorAll("p")[i];
  if (!el || Date.now() - (S.lyricUserAt || 0) < LYRIC_IDLE) return;
  const target = Math.max(0, lyricCenter(box, el));
  if (!changed && Math.abs(box.scrollTop - target) < 3) return;
  if (!changed && Date.now() - (S.lyricAutoAt || 0) < 700) return;   // a smooth turn is still under way
  S.lyricAutoAt = Date.now();
  box.scrollTo({ top: target, behavior: reduceMotion() ? "auto" : "smooth" });
  // A remote or keyboard resting on a line follows the active line, so the focus never ends up off the drum.
  const a = document.activeElement;
  if (a && a !== el && a.parentElement === box) { try { el.focus({ preventScroll: true }); } catch (e) { el.focus(); } }
}
function paintDrum(box) {
  box._drumFrame = 0;
  const lines = box.querySelectorAll("p");
  // Distance is measured from the focal point; each side fades over its own distance to the edge.
  const focus = lyricFocus(box), mid = box.scrollTop + box.clientHeight * focus, reduce = reduceMotion();
  const up = Math.max(1, box.clientHeight * focus), down = Math.max(1, box.clientHeight * (1 - focus));
  for (const p of lines) {
    const off = p.offsetTop + p.offsetHeight / 2 - mid;
    const d = Math.max(-1, Math.min(1, off / (off < 0 ? up : down)));
    const a = Math.abs(d);
    const op = Math.max(0, 1 - Math.pow(a, 1.6) * 1.05);
    p.style.opacity = op.toFixed(3);
    p.style.visibility = op < 0.02 ? "hidden" : "";
    p.style.transform = reduce ? "" : "rotateX(" + (-d * 62).toFixed(2) + "deg) scale(" + (1 - a * 0.22).toFixed(3) + ")";
  }
}
function drumFrame(box) { if (!box._drumFrame) box._drumFrame = requestAnimationFrame(() => paintDrum(box)); }
function mountDrum(box) {
  const user = () => { S.lyricUserAt = Date.now(); };
  box.addEventListener("scroll", () => drumFrame(box), { passive: true });
  ["wheel", "touchstart", "touchmove", "pointerdown", "keydown"].forEach(ev => box.addEventListener(ev, user, { passive: true }));
  box.addEventListener("focusin", () => { if (Date.now() - (S.lyricAutoAt || 0) > 300) user(); });
  window.addEventListener("resize", () => drumFrame(box));
  requestAnimationFrame(() => { followLyric(box, true); paintDrum(box); });
}

function startLyricClock() {
  stopLyricClock();
  S.lyricTimer = setInterval(tickLyrics, 200);
  tickLyrics();
}

async function fetchLrc(id) {
  const r = await fetch("/api/tracks/" + encodeURIComponent(id) + "/lyrics.lrc", { credentials: "same-origin" });
  if (r.status === 401) { location.reload(); throw new Error("signed out"); }
  if (!r.ok) return "";
  return r.text();
}

function renderPlainLyrics(box, h, lyrics, subtitles) {
  if (!lyrics) { h("p", "empty", "Instrumental, no lyrics."); return; }
  const ly = h("div", "lyrics-text");
  const map = subtitleMap(lyrics, subtitles);
  if (map) ly.classList.add("has-subs");
  let idx = 0;
  const rawLines = String(lyrics).split("\n");
  for (const block of lyrics.split(/\n\s*\n/)) {
    const p = document.createElement("p");
    for (const line of block.split("\n")) {
      while (idx < rawLines.length && rawLines[idx] !== line && rawLines[idx].trim() === "") idx++;
      const m = line.match(/^\[(.+?)\]$/);
      const s = document.createElement(m ? "small" : "span");
      s.textContent = m ? m[1].split(" - ")[0] : line;
      p.append(s);
      if (map && !m) appendLyricSub(p, map[idx] && !/^\[.+\]$/.test(map[idx]) ? map[idx] : "");
      idx++;
    }
    ly.append(p);
    while (idx < rawLines.length && rawLines[idx].trim() === "") idx++;
  }
}

async function loadLyrics() {
  const box = $("#lyrics");
  stopLyricClock();
  S.lyricLines = null;
  if (!S.track) { box.innerHTML = '<p class="empty">Lyrics appear once a song is playing.</p>'; return; }
  const id = S.track.id;
  const token = ++lyricToken;
  const [{ data }, lrcText] = await Promise.all([
    api("/api/tracks/" + id + "/tags?format=" + S.settings.format),
    preloadedLrc(id),
  ]);
  if (token !== lyricToken || !S.track || S.track.id !== id) return;
  let prompt = {}; try { prompt = JSON.parse(data.prompt); } catch {}
  box.innerHTML = "";
  const h = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; box.append(e); return e; };
  const lines = parseLrc(lrcText);
  const lyricsText = data.lyrics || "";
  const subtitles = data.subtitles || "";
  if (lines.length) {
    S.lyricLines = lines;
    const ly = h("div", "lyrics-sync");
    if (subtitles) ly.classList.add("has-subs");
    ly.setAttribute("aria-live", "off");
    lines.forEach((line, n) => {
      const p = document.createElement("p");
      p.dataset.i = String(n);
      const sub = subtitleForLine(lyricsText, subtitles, line.text);
      if (sub) {
        p.classList.add("has-sub");
        const main = document.createElement("span"); main.className = "lyric-line"; main.textContent = line.text;
        p.append(main);
        appendLyricSub(p, sub);
      } else p.textContent = line.text;
      if (document.documentElement.dataset.ui !== "tv") { p.tabIndex = 0; p.setAttribute("role", "button"); }
      const jump = () => { audio.currentTime = Math.max(0, line.t - 1); };
      p.onclick = () => { if (document.documentElement.dataset.ui !== "tv") jump(); };
      p.onkeydown = e => {
        if (e.key !== "Enter" && e.code !== "Space") return;
        e.preventDefault();
        e.stopPropagation();
        jump();
      };
      ly.append(p);
    });
    S.lyricUserAt = 0;
    mountDrum(ly);
    startLyricClock();
  } else renderPlainLyrics(box, h, data.lyrics, data.subtitles);
}

let detailsToken = 0;
async function loadSongDetails(t) {
  const det = $("#song-details"), body = $("#song-details-body");
  if (!det || !body) return;
  det.open = false;
  if (!t || document.documentElement.dataset.ui === "tv") { det.hidden = true; if (!t) body.innerHTML = ""; return; }
  det.hidden = false;
  const id = t.id;
  const token = ++detailsToken;
  try {
    const { data } = await api("/api/tracks/" + encodeURIComponent(id) + "/tags?format=" + S.settings.format);
    if (token !== detailsToken || !S.track || S.track.id !== id) return;
    let prompt = {}; try { prompt = JSON.parse(data.prompt); } catch {}
    body.innerHTML = "";
    const dl = document.createElement("dl"); body.append(dl);
    const row = (k, v) => { if (!v) return; const dt = document.createElement("dt"); dt.textContent = k; const dd = document.createElement("dd"); dd.textContent = v; dl.append(dt, dd); };
    row("Caption", prompt.caption);
    row("Written by", prompt.composer);
    row("Rendered on", prompt.ace?.node && (prompt.ace.node + (prompt.ace.gen_seconds ? " in " + Math.round(prompt.ace.gen_seconds) + "s" : "")));
    row("Plan", prompt.ace?.plan && [prompt.ace.plan.bpm && prompt.ace.plan.bpm + " BPM", prompt.ace.plan.keyscale, prompt.ace.plan.timesignature && prompt.ace.plan.timesignature + "/4"].filter(Boolean).join(" · "));
    row("Brief", prompt.listener_brief);
    if (data.prompt) {
      const raw = document.createElement("pre"); raw.textContent = data.prompt;
      const rawd = document.createElement("details");
      const rs = document.createElement("summary"); rs.textContent = "Raw, as stored in the " + data.source;
      rawd.append(rs, raw);
      body.append(rawd);
    }
  } catch {
    body.innerHTML = '<p class="empty">Details unavailable.</p>';
  }
}

function tabNames() {
  return new Set($$(".tabs [data-tab]").map(b => b.dataset.tab).filter(Boolean));
}

// ---------- router: clean slash paths, History API ----------
// Paths: / and /lyrics, /vibe, /stations, /stations/<id>, /singles, /library, /history.
// Library search, filters and sort live in the query string: /library?q=alexa&sort=newest&genre=Jazz&mood=Warm
//   &voice=vocals&rating=liked&bpm_min=80&bpm_max=120&dur_min=60&dur_max=240
const ROUTES = ["lyrics", "vibe", "stations", "singles", "library", "history"];
const LIB_PARAMS = ["q", "sort", "genre", "mood", "voice", "rating", "liked", "bpm_min", "bpm_max", "dur_min", "dur_max"];
const LIB_SORTS = ["newest", "oldest", "plays", "longest", "shortest", "az", "bpm"];
let routeStation = null;      // station id from /stations/<id>, opened once its card exists
let applyingRoute = false;    // true while the URL is driving the UI, so UI updates don't rewrite it

function parseRoute() {
  const parts = location.pathname.replace(/\/+$/, "").split("/").filter(Boolean).map(x => { try { return decodeURIComponent(x); } catch { return x; } });
  let tab = "lyrics", station = null, known = true;
  if (parts.length === 0) tab = "lyrics";
  else if (parts[0] === "tune" && parts.length === 1) tab = "vibe";
  else if (ROUTES.includes(parts[0]) && parts.length === 1) tab = parts[0];
  else if (parts[0] === "stations" && parts.length === 2) { tab = "stations"; station = parts[1]; }
  else known = false;
  return { tab, station, known };
}

function tabPath(tab) {
  return tab === "lyrics" ? "/" : "/" + tab;
}

function libraryParams() {
  const p = new URLSearchParams();
  const q = ($("#library-q") && $("#library-q").value || "").trim();
  if (q) p.set("q", q);
  if (S.libSort && S.libSort !== "newest") p.set("sort", S.libSort);
  const f = S.libFilters || blankFilters();
  f.genres.forEach(g => p.append("genre", g));
  f.moods.forEach(m => p.append("mood", m));
  if (f.voice !== "all") p.set("voice", f.voice);
  if (f.rating !== "all") p.set("rating", f.rating);
  if (f.bpm) { p.set("bpm_min", String(f.bpm.lo)); p.set("bpm_max", String(f.bpm.hi)); }
  if (f.dur) { p.set("dur_min", String(f.dur.lo)); p.set("dur_max", String(f.dur.hi)); }
  return p;
}

function urlFor(tab, station) {
  let path = tabPath(tab);
  if (tab === "stations" && station) path = "/stations/" + encodeURIComponent(station);
  let search = "";
  if (tab === "library") { const qs = libraryParams().toString(); if (qs) search = "?" + qs; }
  // Keep unrelated params (for example ?source=pwa).
  const keep = new URLSearchParams(location.search);
  LIB_PARAMS.forEach(k => keep.delete(k));
  const extra = keep.toString();
  if (extra) search = search ? search + "&" + extra : "?" + extra;
  return path + search;
}

function writeUrl(url, replace) {
  const now = location.pathname + location.search;
  if (url === now && !location.hash) return;
  history[replace ? "replaceState" : "pushState"](null, "", url);
}

// Called by Library controls after they change. Typing in search replaces, so Back isn't one entry per keystroke.
function syncLibraryUrl(replace) {
  if (applyingRoute || S.tab !== "library") return;
  writeUrl(urlFor("library"), !!replace);
}

function readLibraryParams(params) {
  const q = $("#library-q");
  if (q) q.value = params.get("q") || "";
  const sort = params.get("sort") || "newest";
  S.libSort = LIB_SORTS.includes(sort) ? sort : "newest";
  const sel = $("#library-sort");
  if (sel) sel.value = S.libSort;
  const f = blankFilters();
  f.genres = params.getAll("genre").map(x => x.trim()).filter(Boolean);
  f.moods = params.getAll("mood").map(x => x.trim()).filter(Boolean);
  const voice = params.get("voice");
  if (voice === "vocals" || voice === "instrumental") f.voice = voice;
  const rating = params.get("rating") || (params.get("liked") === "1" ? "liked" : "");
  if (["liked", "disliked", "unrated"].includes(rating)) f.rating = rating;
  const span = (a, b) => {
    const lo = params.has(a) && params.get(a) !== "" ? Number(params.get(a)) : null;
    const hi = params.has(b) && params.get(b) !== "" ? Number(params.get(b)) : null;
    if ((lo === null || Number.isNaN(lo)) && (hi === null || Number.isNaN(hi))) return null;
    return { lo: lo === null || Number.isNaN(lo) ? -Infinity : lo, hi: hi === null || Number.isNaN(hi) ? Infinity : hi };
  };
  f.bpm = span("bpm_min", "bpm_max");
  f.dur = span("dur_min", "dur_max");
  S.libFilters = f;
  if (filterCount() > (q && q.value.trim() ? 1 : 0)) setFiltersOpen(true);
  mountRanges();
  syncFilterChrome();
}

function applyRoute() {
  const r = parseRoute();
  // The TV menu has no History; an old /history link opens On Air instead.
  if (r.tab === "history" && document.documentElement.dataset.ui === "tv") {
    r.tab = "lyrics";
    history.replaceState(null, "", "/" + location.search);
  }
  applyingRoute = true;
  try {
    routeStation = r.station;
    if (r.tab === "library") readLibraryParams(new URLSearchParams(location.search));
    showTab(r.tab);
    if (r.tab === "library" && S.lib) restartLibrary();
    if (r.tab === "stations") openRouteStation();
  } finally {
    applyingRoute = false;
  }
}

// Old #tab links (/#library, /#tune) become /library, /vibe.
function upgradeLegacyHash() {
  if (!location.hash) return;
  let name = "";
  try { name = decodeURIComponent(location.hash.slice(1)); } catch { name = location.hash.slice(1); }
  if (name === "tune") name = "vibe";
  if (ROUTES.includes(name)) history.replaceState(null, "", tabPath(name) + location.search);
  else history.replaceState(null, "", location.pathname + location.search);
}

function navigate(tab, opts) {
  opts = opts || {};
  if (tab === "tune") tab = "vibe";
  if (!ROUTES.includes(tab)) tab = "lyrics";
  const station = tab === "stations" ? (opts.station || null) : null;
  writeUrl(urlFor(tab, station), !!opts.replace);
  routeStation = station;
  showTab(tab);
  if (tab === "stations" && station) openRouteStation();
}

function showTab(tab) {
  if (tab === "tune") tab = "vibe";
  if (!ROUTES.includes(tab)) tab = "lyrics";
  if (S.tab === tab && $$(".tabs [data-tab]").some(b => b.dataset.tab === tab && b.getAttribute("aria-selected") === "true")) {
    if (tab === "stations") openRouteStation();
    return;
  }
  S.tab = tab;
  $$(".tabs [data-tab]").forEach(b => {
    b.setAttribute("aria-selected", b.dataset.tab === tab);
    if (b.dataset.tab === tab) b.setAttribute("aria-current", "page"); else b.removeAttribute("aria-current");
  });
  $$(".panel").forEach(p => p.hidden = p.id !== "p-" + tab);
  if (tab !== "lyrics") stopLyricClock();
  if (tab === "library") { startLibrary(); loadGuest(); }
  if (tab === "history") startHistory();
  if (tab === "lyrics") loadLyrics();
  if (tab === "stations") loadStations();
  if (tab === "singles") loadSingles();
}

// ---------- render ----------
const IDEAS = ["rainy-day bossa nova", "more upbeat", "a song about the beach", "slow and acoustic", "something to dance to in the kitchen"];
function renderSteers() {
  const box = $("#steer-recent"); box.innerHTML = "";
  const hidden = new Set(S.settings.hidden_ideas || []);
  const recent = (S.steers || []).slice(0, 4);
  const ideas = IDEAS.filter(s => !hidden.has(s));
  const list = recent.length ? recent : ideas.slice(0, 4);
  if (!list.length) return;
  const label = document.createElement("span"); label.className = "chips-label"; label.textContent = recent.length ? "Again:" : "Ideas:"; box.append(label);
  for (const s of list) {
    const wrap = document.createElement("span"); wrap.className = "suggest";
    const b = document.createElement("button"); b.className = "chip ghost"; b.type = "button"; b.textContent = s;
    b.onclick = () => steer(s);
    const x = document.createElement("button"); x.type = "button"; x.className = "suggest-x";
    x.setAttribute("aria-label", "Dismiss " + s); x.textContent = "×";
    x.onclick = e => { e.stopPropagation(); dismissSuggestion(s); };
    wrap.append(b, x); box.append(wrap);
  }
}

async function dismissSuggestion(text) {
  if ((S.steers || []).includes(text)) {
    try { await api("/api/steers/dismiss", { text }); await loadSteers(); }
    catch (e) { toast("Couldn't dismiss that one."); }
    return;
  }
  const cur = S.settings.hidden_ideas || [];
  if (cur.includes(text)) return;
  await setPref({ hidden_ideas: [...cur, text] }, { quiet: true });
}

const pickedGenres = () => Array.isArray(S.settings.genres) ? S.settings.genres : (S.settings.genre ? [S.settings.genre] : []);
const sameGenre = (a, b) => a.toLowerCase() === b.toLowerCase();
function listWords(xs) { return xs.length < 2 ? (xs[0] || "") : xs.slice(0, -1).join(", ") + " and " + xs[xs.length - 1]; }

function toggleGenre(g) {
  const cur = pickedGenres();
  if (!g) return cur.length ? setPref({ genres: [] }) : null;   // "Surprise me" clears the set
  const next = cur.some(x => sameGenre(x, g)) ? cur.filter(x => !sameGenre(x, g)) : [...cur, g];
  return setPref({ genres: next });
}

const GENRE_EMOJI = {
  "pop": "🎤", "indie": "🌼", "lo-fi": "🎧", "lofi": "🎧", "jazz": "🎷", "soul": "🎙️", "soul & r&b": "🎙️",
  "r&b": "🎙️", "rnb": "🎙️", "hip-hop": "🧢", "hip hop": "🧢", "rap": "🧢", "electronic": "🎛️", "edm": "🎛️",
  "house": "🪩", "synthwave": "🌆", "synth": "🌆", "rock": "🎸", "folk": "🪕", "folk & acoustic": "🪕",
  "acoustic": "🪕", "country": "🤠", "bossa nova": "🌴", "bossa": "🌴", "latin": "💃",
  "reggae": "🌴", "funk": "🕺", "blues": "🎺", "classical": "🎻", "ambient": "🌫️", "cinematic": "🎬",
  "metal": "🤘", "80s": "📼", "90s": "💿", "kids": "🧸", "piano": "🎹", "drums": "🥁",
};
// Library filter chips. Well-known names only; emoji is looked up in GENRE_EMOJI, not copied.
// Spelling variants ("Hip Hop", "lofi") match. Freeform blends stay plain, under More.
const COMMON_GENRES = [
  "Pop", "Rock", "Hip-hop", "Rap", "Electronic", "EDM", "House", "Synthwave",
  "Jazz", "Classical", "Country", "R&B", "RnB", "Soul", "Soul & R&B", "Metal",
  "Folk", "Folk & Acoustic", "Acoustic", "Indie", "Lo-fi", "Blues", "Funk",
  "Latin", "Reggae", "Bossa nova", "Bossa", "Ambient", "Cinematic", "80s", "90s", "Kids",
];
function genreEmoji(g) {
  const k = g.trim().toLowerCase();
  if (GENRE_EMOJI[k]) return GENRE_EMOJI[k];
  for (const key of Object.keys(GENRE_EMOJI)) if (key.length > 2 && k.includes(key)) return GENRE_EMOJI[key];
  return "🎵";
}

function renderGenres() {
  const box = $("#genres"); box.innerHTML = "";
  const presets = S.state?.genres || [];
  const cur = pickedGenres();
  const custom = cur.filter(c => !presets.some(p => sameGenre(p, c)));   // typed styles show as their own chips
  const all = ["", ...custom, ...presets];
  for (const g of all) {
    const b = document.createElement("button"); b.type = "button"; b.className = "chip";
    b.setAttribute("aria-pressed", g ? cur.some(x => sameGenre(x, g)) : !cur.length);
    b.innerHTML = '<span class="emo" aria-hidden="true"></span><span></span>';
    b.firstChild.textContent = g ? genreEmoji(g) : "🎲";
    b.lastChild.textContent = g || "Surprise me";
    b.onclick = () => toggleGenre(g); box.append(b);
  }
}

const MOOD_ICONS = {
  Happy: "☀️", Sad: "😢", Chill: "🌿", Energetic: "⚡", Romantic: "💗", Dark: "🌑", Dreamy: "🌙",
  Cozy: "☕", Hype: "🔥", Focus: "🎯", Melancholy: "🌧️", Melancholic: "🌧️", Calm: "🌊", Upbeat: "🔆",
  Mellow: "🍵", Warm: "🕯️", Tender: "🌸", Peaceful: "🕊️", Hopeful: "🌤️", Nostalgic: "📼", Groovy: "🕺",
  Bright: "🌞", Soft: "🪶", Playful: "🎈", Lonely: "🥀", Relaxed: "😌", Angry: "😠", Mysterious: "🔮",
  Epic: "🏔️", Bittersweet: "🍂", Uplifting: "🌈",
};
function moodIcon(m) { return emojiFor(m, MOOD_ICONS); }
function renderMoods() {
  const box = $("#moods"); box.innerHTML = "";
  const all = ["", ...(S.state?.moods || [])];
  const cur = S.settings.mood || "";
  if (cur && !all.includes(cur)) all.splice(1, 0, cur);
  for (const m of all) {
    const b = document.createElement("button"); b.type = "button"; b.className = "chip";
    const icon = m ? (moodIcon(m) || "✨") : "🪄";
    b.innerHTML = '<span class="emo" aria-hidden="true"></span><span></span>';
    b.firstChild.textContent = icon; b.lastChild.textContent = m || "Read my mood";
    b.setAttribute("aria-pressed", m === cur);
    b.onclick = () => setPref({ mood: m }); box.append(b);
  }
  const r = $("#mood-read");
  const read = S.state?.settings?.mood_read;
  r.textContent = read ? "Maestro hears: " + read + (S.state.settings.mood_reason ? ". " + S.state.settings.mood_reason : "") : "";
}

function render() {
  const t = S.track, st = S.state;
  const playing = S.started && (!audio.paused || (S.waiting && !t));
  document.body.classList.toggle("playing", playing);
  document.body.classList.toggle("has-track", !!t);
  document.body.classList.toggle("waiting", S.waiting && !t);
  $("#play").setAttribute("aria-label", playing ? "Pause" : "Play");
  $("#play").classList.toggle("is-playing", playing);
  if (st) $("#station").textContent = first(st.display || st.user) + "'s station";
  if (t) {
    $("#art").src = t.cover; $("#art").alt = "Cover art for " + t.title;
    setTitle(t.title);
    $("#artist").textContent = t.artist;
    setMobileNow(t.title, t.artist);
    paintSongMeta($("#meta"), t, { player: true });
    $("#like").setAttribute("aria-pressed", t.rating === 1);
    $("#dislike").setAttribute("aria-pressed", t.rating === -1);
    $("#dl-mp3").href = "/api/tracks/" + t.id + "/download?format=mp3";
    $("#dl-flac").href = "/api/tracks/" + t.id + "/download?format=flac";
    if ($("#dl-mp3-m")) $("#dl-mp3-m").href = $("#dl-mp3").href;
    if ($("#dl-flac-m")) $("#dl-flac-m").href = $("#dl-flac").href;
    const likeItem = document.querySelector('[data-more="like"]');
    const dislikeItem = document.querySelector('[data-more="dislike"]');
    if (likeItem) { likeItem.textContent = t.rating === 1 ? "Liked" : "Like"; likeItem.setAttribute("aria-pressed", String(t.rating === 1)); }
    if (dislikeItem) { dislikeItem.textContent = t.rating === -1 ? "Disliked" : "Dislike"; dislikeItem.setAttribute("aria-pressed", String(t.rating === -1)); }
  } else {
    const det = $("#song-details"); if (det) { det.hidden = true; det.open = false; }
    WAVE.id = null; WAVE.peaks = null; drawWave();
    setTitle(S.started ? (S.waitFresh ? "Crafting your song" : "Warming up the studio") : "Your own radio station");
    $("#art").src = "/static/icons/placeholder.png";
    $("#artist").textContent = "";
    setMobileNow("", "");
    const meta = $("#meta"); meta.classList.remove("song-meta");
    const waitCopy = S.waitFresh
      ? "Hang tight. Takes about a minute, then plays automatically."
      : "Writing and recording your first song. Takes about a minute.";
    meta.replaceChildren(document.createTextNode(S.started ? waitCopy : "Original songs written and recorded for you, shaped by what you like."));
  }
  const top = document.querySelector(".top");
  const backBtn = $("#station-exit"), shareBtn = $("#station-share");
  if (top && backBtn && shareBtn) {
    const sub = S.activeStation || (st && st.active_station);
    // Tuned into a named station: Back, station name, and Share. Otherwise "helv.io Radio".
    const name = sub ? String(sub.title || sub.description || "").trim() : "";
    const tuned = !!name;
    backBtn.hidden = !tuned;
    shareBtn.hidden = !tuned || !!(sub && sub.private);
    top.classList.toggle("is-tuned", tuned);
    const brand = $("#brand-name");
    if (brand) { brand.textContent = name || "helv.io Radio"; brand.title = name || ""; }
    brand?.parentElement.classList.toggle("tuned", tuned);
    const tvName = document.querySelector(".tv-brand b");
    if (tvName) tvName.textContent = name || "Radio";
  }
  if (st) {
    const sh = $("#singles-heading");
    if (sh) sh.textContent = first(st.display || st.user) + "'s Singles";
  }
  $$('[data-vocals]').forEach(b => b.setAttribute("aria-pressed", String(b.dataset.vocals === "1") === String(!!S.settings.vocals)));
  $$('[data-format]').forEach(b => b.setAttribute("aria-pressed", b.dataset.format === S.settings.format));
  renderGenres();
  renderMoods();
  renderVibe();
  renderFormat();
  renderStatus();
}

// Concurrent jobs as one sentence: one job "Recording “A” on box", two "Recording “A” and “B” on box",
// three or more "Recording “A”, “B” and 1 more on box". Jobs on different computers are grouped per computer in the
// same phrase; writing and recording are named separately. The same job reported twice counts once.
function joinWords(xs) { return xs.length <= 1 ? xs.join("") : xs.slice(0, -1).join(", ") + " and " + xs[xs.length - 1]; }
function makingPhrase(jobs) {
  const seen = new Set(), list = [];
  for (const m of jobs) {
    const k = (m.stage === "composing" ? "w" : "r") + "|" + (m.node || "") + "|" + (m.title || "");
    if (seen.has(k)) continue;
    seen.add(k); list.push(m);
  }
  if (!list.length) return "";
  const shown = list.length >= 3 ? list.slice(0, 2) : list;
  const more = list.length - shown.length;
  const verb = m => m.stage === "composing" ? "Writing" : "Recording";
  const title = m => m.title ? "“" + m.title + "”" : "a new song";
  // group the shown jobs by computer, keeping order
  const groups = [];
  for (const m of shown) {
    const g = groups.find(x => x.node === (m.node || ""));
    if (g) g.items.push(m); else groups.push({ node: m.node || "", items: [m] });
  }
  const sameVerb = shown.every(m => verb(m) === verb(shown[0]));
  const pieces = groups.map((g, gi) => {
    const byVerb = [];
    for (const m of g.items) { const b = byVerb.find(x => x.v === verb(m)); if (b) b.t.push(title(m)); else byVerb.push({ v: verb(m), t: [title(m)] }); }
    const txt = byVerb.map((b, bi) => ((gi === 0 && bi === 0) || !sameVerb ? b.v + " " : "") + joinWords(b.t)).join(" and ");
    return txt + (g.node ? " on " + g.node : "");
  });
  let out = pieces.join(", ");
  if (more > 0) out += " and " + more + " more";
  return out;
}

function renderStatus() {
  const st = S.state; if (!st) return;
  const box = $("#status");
  const parts = [];
  const making = makingPhrase(st.making || []);
  if (making) parts.push(making);
  if (S.waiting && !S.track && !parts.length) parts.push("Maestro is writing your first song");
  if (!parts.length) parts.push(st.upcoming ? "Next song is ready" : (st.active ? "Lining up the next song" : "Paused. New songs are made while you listen."));
  const openable = (st.making || []).length > 0;
  box.textContent = parts.join(" · ");
  box.className = "status " + ((st.making || []).length ? "busy" : st.upcoming ? "ready" : "idle") + (openable ? " is-openable" : "");
  box.tabIndex = openable ? 0 : -1;
  box.setAttribute("aria-disabled", openable ? "false" : "true");
  box.setAttribute("aria-label", openable ? parts.join(". ") + ". Show what's being made." : parts.join(". "));
  if ($("#sheet") && $("#sheet").open && modalMode === "job") fillJob();
  $("#nodes").innerHTML = "";
  for (const n of st.nodes || []) {
    const s = document.createElement("span"); s.className = "node " + (n.online ? n.phase : "offline");
    s.textContent = n.name; s.title = (n.gpu || "") + (n.online ? " · " + n.phase : " · offline");
    $("#nodes").append(s);
  }
}

async function refresh() {
  try {
    const { data } = await api("/api/state");
    S.state = data;
    S.activeStation = data.active_station || null;
    if (S.loadedSettings) { S.settings.mood_read = data.settings.mood_read; S.settings.mood_reason = data.settings.mood_reason; }
    if (!S.loadedSettings) {
      S.settings = data.settings; S.loadedSettings = true;
      if (!S.track && data.current) { S.track = data.current; audio.src = data.current[S.settings.format] || data.current.mp3; setHue(data.current.hue); mediaSession(data.current); loadSongDetails(data.current); loadWave(data.current); if (S.tab === "lyrics") loadLyrics(); }
    }
    render();
  } catch (e) { console.warn(e); }
}

// ---------- personal answers, stored as plain wishes ----------
const VIBE = {
  energy: [["Soft and easy", "🌿"], ["A gentle lift", "🌤️"], ["Bright and moving", "☀️"], ["Let's dance", "💃"]],
  scene: [["Sunday kitchen", "☕"], ["Late at night", "🌙"], ["Out on a drive", "🚗"], ["Rain on the windows", "🌧️"], ["Getting ready", "🪞"]],
  era: [["Right now", "🌟"], ["The 60s", "🌼"], ["The 70s", "🌻"], ["The 80s", "📼"], ["The 90s", "💿"], ["Timeless", "⏳"]],
};
const INSTRUMENT_CHIPS = [["Piano", "🎹"], ["Acoustic guitar", "🎸"], ["Warm bass", "🎵"], ["Soft drums", "🥁"], ["Strings", "🎻"], ["Synths", "🎛️"], ["Horns", "🎺"]];

function bitrateLabel(raw) {
  const m = String(raw || "320k").match(/^(\d+)\s*k$/i);
  return m ? m[1] + " kbps" : String(raw || "320k");
}

function renderFormat() {
  const el = $("#format-now");
  if (!el) return;
  el.textContent = S.settings.format === "flac"
    ? "Right now your station plays FLAC, the full recording."
    : "Right now your station plays MP3 at " + bitrateLabel(S.state && S.state.mp3_bitrate) + ".";
}

function choiceChips(box, options, current, onPick) {
  if (!box) return;
  box.innerHTML = "";
  const extra = current && !options.some(o => o[0] === current) ? [[current, "✨"]] : [];
  for (const [label, emo] of [...extra, ...options]) {
    const b = document.createElement("button"); b.type = "button"; b.className = "chip";
    b.setAttribute("aria-pressed", String(label === current));
    b.innerHTML = '<span class="emo" aria-hidden="true"></span><span></span>';
    b.firstChild.textContent = emo; b.lastChild.textContent = label;
    b.onclick = () => onPick(label === current ? "" : label);
    box.append(b);
  }
}

function syncCustom(id, key, presets) {
  const el = $(id);
  if (!el || document.activeElement === el) return;
  const v = S.settings[key] || "";
  const next = presets.includes(v) ? "" : v;
  if (el.value !== next) el.value = next;
}

function renderVibe() {
  choiceChips($("#vibe-energy"), VIBE.energy, S.settings.energy || "", v => setPref({ energy: v }));
  choiceChips($("#vibe-scene"), VIBE.scene, S.settings.scene || "", v => setPref({ scene: v }));
  choiceChips($("#vibe-era"), VIBE.era, S.settings.era || "", v => setPref({ era: v }));
  syncCustom("#energy-custom", "energy", VIBE.energy.map(x => x[0]));
  syncCustom("#scene-custom", "scene", VIBE.scene.map(x => x[0]));
  syncCustom("#era-custom", "era", VIBE.era.map(x => x[0]));
  const box = $("#vibe-instruments");
  if (!box) return;
  const cur = S.settings.instruments || [];
  const custom = cur.filter(c => !INSTRUMENT_CHIPS.some(p => p[0].toLowerCase() === c.toLowerCase())).map(c => [c, "✨"]);
  box.innerHTML = "";
  for (const [label, emo] of [...custom, ...INSTRUMENT_CHIPS]) {
    const on = cur.some(x => x.toLowerCase() === label.toLowerCase());
    const b = document.createElement("button"); b.type = "button"; b.className = "chip";
    b.setAttribute("aria-pressed", String(on));
    b.innerHTML = '<span class="emo" aria-hidden="true"></span><span></span>';
    b.firstChild.textContent = emo; b.lastChild.textContent = label;
    b.onclick = () => setPref({ instruments: on ? cur.filter(x => x.toLowerCase() !== label.toLowerCase()) : [...cur, label] });
    box.append(b);
  }
}

function bindPhrase(formId, inputId, key, presets) {
  const form = $(formId), el = $(inputId);
  if (!form || !el) return;
  let t;
  const save = () => {
    const v = el.value.trim();
    const cur = S.settings[key] || "";
    if (!v && presets.includes(cur)) return;
    if (v === cur) return;
    setPref({ [key]: v }, { quiet: true });
  };
  el.addEventListener("input", () => { clearTimeout(t); t = setTimeout(save, 400); });
  form.onsubmit = e => { e.preventDefault(); clearTimeout(t); save(); el.blur(); };
}

let modalMode = "", modalOnYes = null, modalConfirmed = false, modalReturn = null;

function fillJob() {
  const box = $("#sheet-job");
  if (!box) return;
  const jobs = (S.state && S.state.making) || [];
  const lyricsOpen = !!$("details[open]", box);
  box.innerHTML = "";
  if (!jobs.length) {
    const p = document.createElement("p"); p.className = "empty";
    p.textContent = "Nothing is being made right now.";
    box.append(p);
    return;
  }
  jobs.forEach((j, i) => {
    if (i) { const gap = document.createElement("div"); gap.className = "job-gap"; box.append(gap); }
    const dl = document.createElement("dl");
    const row = (k, v) => {
      if (v == null || v === "") return;
      const dt = document.createElement("dt"); dt.textContent = k;
      const dd = document.createElement("dd"); dd.textContent = String(v);
      dl.append(dt, dd);
    };
    row("Stage", j.stage === "composing" ? "Writing" : j.stage === "generating" ? "Recording" : (j.stage || ""));
    row("Node", j.node);
    row("Title", j.title);
    row("Style", j.genre);
    row("Mood", j.mood);
    const voice = typeof j.vocals === "boolean" ? (j.vocals ? "With vocals" : "Instrumental")
      : (j.wishes && typeof j.wishes.vocals === "boolean" ? (j.wishes.vocals ? "With vocals" : "Instrumental") : "");
    row("Vocals", voice);
    row("BPM", j.bpm ? String(j.bpm) : "");
    row("Key", j.key || "");
    row("Seed", j.seed == null ? "" : String(j.seed));
    if (j.elapsed != null) row("Elapsed", j.elapsed + "s");
    row("Written by", j.composer);
    const w = j.wishes || {};
    const fromYou = [w.energy, w.scene, w.era, (w.instruments || []).join(", ")].filter(Boolean);
    if (!j.genre && (w.genres || []).length) fromYou.push(w.genres.join(" + "));
    if (!j.mood && w.mood) fromYou.push(w.mood);
    row("From you", fromYou.join(" · "));
    box.append(dl);
    const cap = document.createElement("h3"); cap.className = "job-label"; cap.textContent = "Prompt"; box.append(cap);
    const prompt = document.createElement("p"); prompt.className = "job-prompt";
    prompt.textContent = j.prompt || "Still being written.";
    box.append(prompt);
    if (j.lyrics) {
      const det = document.createElement("details"); if (lyricsOpen) det.open = true;
      const sum = document.createElement("summary"); sum.textContent = "Lyrics";
      const pre = document.createElement("pre"); pre.textContent = j.lyrics;
      det.append(sum, pre); box.append(det);
    }
  });
}

function openModal(mode, opts) {
  opts = opts || {};
  modalMode = mode;
  modalOnYes = opts.onYes || null;
  modalConfirmed = false;
  modalReturn = document.activeElement;
  $("#sheet-title").textContent = opts.title || "";
  $("#sheet-settings").hidden = mode !== "settings";
  $("#sheet-job").hidden = mode !== "job";
  $("#sheet-delete").hidden = mode !== "delete";
  $("#sheet-share").hidden = mode !== "share";
  $("#sheet-station-delete").hidden = mode !== "station-delete";
  $("#sheet-station-rename").hidden = mode !== "station-rename";
  $("#sheet-go").hidden = mode === "station-delete";
  if (mode === "share") $("#share-url").value = opts.url || "";
  $("#sheet-cancel").hidden = !opts.cancel;
  if (opts.cancel) $("#sheet-cancel").textContent = opts.cancel;
  $("#sheet-go").textContent = opts.go || "Done";
  $("#sheet-go").classList.toggle("danger", !!opts.danger);
  if (mode === "delete") $("#delete-copy").textContent = opts.body || "";
  if (mode === "job") fillJob();
  if (mode === "settings") { renderFormat(); renderVibe(); }
  const sheet = $("#sheet");
  const body = $(".sheet-body", sheet);
  if (!sheet.open) { sheet.showModal(); if (body) body.scrollTop = 0; }
  $("#sheet-go").focus();
}

// ---------- share: one public, read-only link per song ----------
async function copyText(text) {
  try { await navigator.clipboard.writeText(text); return true; } catch (e) { return false; }
}

async function shareTrack(t) {
  if (document.documentElement.dataset.ui === "tv") return;   // no sharing on a TV
  if (!t || !t.id) return;
  let link;
  try { link = (await api("/api/tracks/" + encodeURIComponent(t.id) + "/share", {})).data; }
  catch (e) { toast("Couldn't make a share link."); return; }
  const url = new URL(link.url, location.origin).href;
  const touch = matchMedia("(pointer: coarse)").matches;
  if (touch && navigator.share) {
    try { await navigator.share({ title: t.title, url }); return; }
    catch (e) { if (e && e.name === "AbortError") return; }
  }
  if (await copyText(url)) { toast("Link copied. Anyone with it can listen to “" + t.title + "”."); return; }
  openModal("share", {
    title: "Share “" + t.title + "”", url, go: "Copy link", cancel: "Close",
    onYes: async () => { toast((await copyText(url)) ? "Link copied." : "Select the link and copy it."); },
  });
}

function askDelete(t) {
  openModal("delete", {
    title: "Remove this song?",
    body: "“" + t.title + "” leaves your station, and the recording goes with it.",
    go: "Remove it",
    cancel: "Keep it",
    danger: true,
    onYes: () => doDelete(t),
  });
}

function openJob() {
  if (!((S.state && S.state.making) || []).length) return;
  openModal("job", { title: "What's being made", go: "Close" });
}

function openSettings() {
  openModal("settings", { title: "Your station", go: "Done" });
  loadTickets();
  loadInvites();
}

// ---------- tickets: one free song for someone without an account ----------
const ICON_COPY = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9 3.5h9A2.5 2.5 0 0 1 20.5 6v9a2.5 2.5 0 0 1-2.5 2.5H9A2.5 2.5 0 0 1 6.5 15V6A2.5 2.5 0 0 1 9 3.5z"/><path d="M4.5 8.5v10A1.5 1.5 0 0 0 6 20h10.5v-1.5H6v-10z"/></svg>';
const ICON_SHARE = $("#share svg") ? $("#share svg").outerHTML : "";
const ICON_TRASH = '<svg viewBox="0 0 24 24" aria-hidden="true"><path fill-rule="evenodd" d="M9 3.25h6c.4 0 .75.3.75.7V5.5h3.5c.55 0 1 .45 1 1s-.45 1-1 1h-.45l-.7 11.05A2.25 2.25 0 0 1 15.86 20.75H8.14a2.25 2.25 0 0 1-2.24-2.2L5.2 7.5H4.75c-.55 0-1-.45-1-1s.45-1 1-1H8.25V3.95c0-.4.34-.7.75-.7zM10.1 10.2h1.5v6.1h-1.5zM13.4 10.2h1.5v6.1h-1.5z"/></svg>';

function ticketLine(t) {
  const left = Math.max(0, t.expires * 1000 - Date.now());
  const h = Math.floor(left / 3600000);
  const until = h >= 24 ? Math.floor(h / 24) + "d " + (h % 24) + "h left" : h >= 1 ? h + "h left" : "under an hour left";
  if (t.status === "done") return "Used: “" + t.title + "” · " + until;
  if (t.status === "making") return "Being made now · " + until;
  return "Not used yet · " + until;
}

function paintTickets(items) {
  const ul = $("#tickets");
  ul.replaceChildren();
  for (const t of items) {
    const li = document.createElement("li");
    const url = new URL(t.url, location.origin).href;
    li.innerHTML = '<span class="t-line"></span><span class="t-btns"><button type="button" class="t-btn" data-act="copy"></button><button type="button" class="t-btn" data-act="share"></button><button type="button" class="t-btn" data-act="revoke"></button></span>';
    $(".t-line", li).textContent = ticketLine(t);
    const [copy, share, revoke] = $$(".t-btn", li);
    copy.innerHTML = ICON_COPY; copy.setAttribute("aria-label", "Copy ticket link"); copy.title = "Copy link";
    share.innerHTML = ICON_SHARE; share.setAttribute("aria-label", "Share ticket link"); share.title = "Share";
    share.hidden = !navigator.share;
    revoke.innerHTML = ICON_TRASH; revoke.setAttribute("aria-label", "Revoke ticket"); revoke.title = "Revoke";
    copy.onclick = async () => toast((await copyText(url)) ? "Ticket link copied." : "Couldn't copy. Long-press the link instead.");
    share.onclick = async () => { try { await navigator.share({ title: "A song, just for you", url }); } catch (e) { /* dismissed */ } };
    revoke.onclick = async () => {
      try { await api("/api/tickets/" + encodeURIComponent(t.token), undefined, "DELETE"); toast("Ticket revoked. The link no longer works."); loadTickets(); }
      catch (e) { toast("Couldn't revoke that ticket."); }
    };
    ul.append(li);
  }
}

async function loadTickets() {
  try { paintTickets((await api("/api/tickets")).data.items || []); } catch (e) { /* settings still work */ }
}

async function newTicket() {
  if (document.documentElement.dataset.ui === "tv") return;   // no tickets on a TV
  try {
    const t = (await api("/api/tickets", {})).data;
    await loadTickets();
    const url = new URL(t.url, location.origin).href;
    toast((await copyText(url)) ? "Ticket made and its link copied." : "Ticket made. Copy its link below.");
  } catch (e) { toast(String(e.message || "").includes("live tickets") ? "You have plenty of live tickets. Revoke one first." : "Couldn't make a ticket."); }
}

// ---------- invites (owner only): a link that makes someone a listener account ----------
function inviteLine(t) {
  if (t.status === "used") return "Joined as " + t.used_by;
  const left = Math.max(0, t.expires * 1000 - Date.now());
  const h = Math.floor(left / 3600000);
  return "Not used yet · " + (h >= 24 ? Math.floor(h / 24) + "d " + (h % 24) + "h left" : h >= 1 ? h + "h left" : "under an hour left");
}

function paintInvites(items) {
  const ul = $("#invites");
  ul.replaceChildren();
  for (const t of items) {
    const li = document.createElement("li");
    const url = new URL(t.url, location.origin).href;
    li.innerHTML = '<span class="t-line"></span><span class="t-btns"><button type="button" class="t-btn"></button><button type="button" class="t-btn"></button><button type="button" class="t-btn"></button></span>';
    $(".t-line", li).textContent = inviteLine(t);
    const [copy, share, revoke] = $$(".t-btn", li);
    copy.innerHTML = ICON_COPY; copy.setAttribute("aria-label", "Copy invite link"); copy.title = "Copy link";
    share.innerHTML = ICON_SHARE; share.setAttribute("aria-label", "Share invite link"); share.title = "Share";
    revoke.innerHTML = ICON_TRASH; revoke.setAttribute("aria-label", "Revoke invite"); revoke.title = "Revoke";
    const open = t.status === "open";
    copy.hidden = !open; share.hidden = !open || !navigator.share; revoke.hidden = !open;
    copy.onclick = async () => toast((await copyText(url)) ? "Invite link copied." : "Couldn't copy. Long-press the link instead.");
    share.onclick = async () => { try { await navigator.share({ title: "Your own radio station", url }); } catch (e) { /* dismissed */ } };
    revoke.onclick = async () => {
      try { await api("/api/invites/" + encodeURIComponent(t.token), undefined, "DELETE"); toast("Invite revoked. The link no longer works."); loadInvites(); }
      catch (e) { toast("Couldn't revoke that invite."); }
    };
    ul.append(li);
  }
}

async function loadInvites() {
  try {
    const r = await fetch("/api/invites", { credentials: "same-origin" });
    $("#invite-ask").hidden = !r.ok;
    if (r.ok) paintInvites((await r.json()).items || []);
  } catch (e) { $("#invite-ask").hidden = true; }
}

async function newInvite(days) {
  if (document.documentElement.dataset.ui === "tv") return;   // no invite links on a TV
  try {
    const t = (await api("/api/invites", { days })).data;
    await loadInvites();
    const url = new URL(t.url, location.origin).href;
    toast((await copyText(url)) ? "Invite made and its link copied." : "Invite made. Copy its link below.");
  } catch (e) { toast(String(e.message || "").includes("open invites") ? "Plenty of invites are open. Revoke one first." : "Couldn't make an invite."); }
}

// ---------- the shared Guest section (ticket songs) ----------
function guestRow(t) {
  const li = document.createElement("li");
  li.innerHTML = '<img alt="" loading="lazy"><div class="h-main"><div class="h-title"><b></b></div><div class="h-meta"></div></div><div class="h-dl"><a class="pill" data-f="mp3">MP3</a><a class="pill" data-f="flac">FLAC</a></div>';
  $("img", li).src = t.cover || "/static/icons/placeholder.png";
  $("b", li).textContent = t.title;
  placeArt(li, t);
  $(".h-meta", li).textContent = [String(t.genre || "").split(/\s*\+\s*/).filter(Boolean).join(", "), t.mood, libDate(t.created)].filter(Boolean).join(" · ");
  $$(".h-dl a", li).forEach(a => { a.href = "/api/tracks/" + t.id + "/download?format=" + a.dataset.f; a.setAttribute("download", ""); a.onclick = e => e.stopPropagation(); });
  li.tabIndex = 0;
  li.setAttribute("role", "button");
  li.setAttribute("aria-label", "Play " + t.title);
  li.onclick = e => { if (e.target.closest("a, button")) return; playAgain(t); };
  li.onkeydown = e => { if ((e.key === "Enter" || e.key === " ") && e.target === li) { e.preventDefault(); playAgain(t); } };
  if (S.track && S.track.id === t.id) li.classList.add("current");
  return li;
}

async function loadGuest() {
  try {
    const items = (await api("/api/guest")).data.items || [];
    $("#guest").replaceChildren(...items.map(guestRow));
    $("#guest-section").hidden = !items.length;
  } catch (e) { $("#guest-section").hidden = true; }
}


// ---------- Vibe Play (timestamped + clean wait, no decoy track) ----------
async function playVibe() {
  const steerEl = $("#steer");
  const typed = steerEl ? steerEl.value.trim() : "";
  try {
    const { data } = await api("/api/vibe/play", typed ? { steer: typed } : {});
    if (steerEl && typed) steerEl.value = "";
    S.settings = data.settings || S.settings;
    S.activeStation = null;
    resetPreload();
    audio.pause();
    audio.removeAttribute("src");
    audio.load();
    S.track = null;
    S.started = true;
    S.waiting = true;
    S.waitFresh = true;
    navigate("lyrics");
    render();
    loadLyrics();
    clearTimeout(next.t);
    next.t = setTimeout(() => S.waiting && S.started && next(), 4000);
    refresh();
  } catch (e) {
    toast("Couldn't start that Vibe.");
  }
}

// ---------- Station Lyrics / Subtitles language dropdowns (custom, SVG flags) ----------
const LANGS = [
  { id: "", name: "Any language", flag: "" },
  { id: "en", name: "English", flag: "us" },
  { id: "pt", name: "Portuguese", flag: "br" },
  { id: "es", name: "Spanish", flag: "es" },
  { id: "it", name: "Italian", flag: "it" },
  { id: "zh", name: "Chinese", flag: "cn" },
];
const FLAG_SVG = {
  us: '<svg viewBox="0 0 26 18" aria-hidden="true"><rect width="26" height="18" fill="#b22234"/><path fill="#fff" d="M0 2h26v2H0zm0 4h26v2H0zm0 4h26v2H0zm0 4h26v2H0z"/><rect width="11" height="10" fill="#3c3b6e"/></svg>',
  br: '<svg viewBox="0 0 26 18" aria-hidden="true"><rect width="26" height="18" fill="#009c3b"/><polygon points="13,2.2 23.4,9 13,15.8 2.6,9" fill="#ffdf00"/><circle cx="13" cy="9" r="3.5" fill="#002776"/></svg>',
  es: '<svg viewBox="0 0 26 18" aria-hidden="true"><rect width="26" height="18" fill="#c60b1e"/><rect y="4.5" width="26" height="9" fill="#ffc400"/></svg>',
  it: '<svg viewBox="0 0 26 18" aria-hidden="true"><rect width="26" height="18" fill="#fff"/><rect width="8.67" height="18" fill="#009246"/><rect x="17.33" width="8.67" height="18" fill="#ce2b37"/></svg>',
  cn: '<svg viewBox="0 0 26 18" aria-hidden="true"><rect width="26" height="18" fill="#de2910"/><polygon fill="#ffde00" points="5.2,3.1 5.9,5.2 8.1,5.2 6.3,6.5 7,8.6 5.2,7.3 3.4,8.6 4.1,6.5 2.3,5.2 4.5,5.2"/></svg>',
};
const CHECK_SVG = '<svg class="lang-check" viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12.5 10 17.5 19 7"/></svg>';
const CARET_SVG = '<svg class="lang-caret" viewBox="0 0 24 24" aria-hidden="true"><path d="M6 9l6 6 6-6"/></svg>';

function flagBadge(code) {
  const lang = LANGS.find(x => x.id === code);
  const el = document.createElement("span");
  el.className = "flag-badge" + (lang && lang.flag ? "" : " empty");
  if (lang && lang.flag) el.innerHTML = FLAG_SVG[lang.flag];
  return el;
}

function langName(code, emptyLabel) {
  const hit = LANGS.find(x => x.id === (code || ""));
  return hit && hit.id ? hit.name : (emptyLabel || "Any language");
}

function closeLangDrops(except) {
  $$(".lang-drop.open").forEach(d => { if (d !== except) d._close && d._close(); });
}

function mountLangDrop(host, opts) {
  if (!host) return null;
  opts = opts || {};
  const emptyLabel = opts.emptyLabel || "Any language";
  host.innerHTML = "";
  host.classList.add("lang-drop");
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "lang-drop-btn";
  btn.setAttribute("aria-haspopup", "listbox");
  btn.setAttribute("aria-expanded", "false");
  if (opts.labelledBy) btn.setAttribute("aria-labelledby", opts.labelledBy);
  if (opts.ariaLabel) btn.setAttribute("aria-label", opts.ariaLabel);
  const list = document.createElement("ul");
  list.className = "lang-drop-list";
  list.hidden = true;
  list.setAttribute("role", "listbox");
  host.append(btn, list);
  let value = opts.value || "";
  let hi = 0;
  const excluded = () => {
    const skip = typeof opts.exclude === "function" ? opts.exclude() : opts.exclude;
    return skip || "";
  };
  const choices = () => LANGS
    .filter(x => !x.id || x.id !== excluded())
    .map(x => x.id === "" ? { ...x, name: emptyLabel } : x);

  function paintBtn() {
    btn.innerHTML = "";
    btn.append(flagBadge(value));
    const name = document.createElement("span"); name.className = "lang-name";
    name.textContent = langName(value, emptyLabel);
    btn.append(name);
    btn.insertAdjacentHTML("beforeend", CARET_SVG);
    btn.disabled = !!opts.disabled;
  }
  function paintList() {
    list.innerHTML = "";
    choices().forEach((lang, i) => {
      const li = document.createElement("li");
      const b = document.createElement("button");
      b.type = "button";
      b.className = "lang-opt" + (i === hi ? " hi" : "");
      b.setAttribute("role", "option");
      b.setAttribute("aria-selected", String((lang.id || "") === (value || "")));
      b.dataset.value = lang.id;
      b.append(flagBadge(lang.id));
      const name = document.createElement("span"); name.className = "lang-name"; name.textContent = lang.name;
      b.append(name);
      b.insertAdjacentHTML("beforeend", CHECK_SVG);
      b.onclick = e => { e.preventDefault(); choose(lang.id); };
      li.append(b);
      list.append(li);
    });
  }
  function clipBox() {
    let top = 0, bottom = window.innerHeight || 0;
    let el = host.parentElement;
    while (el) {
      const st = getComputedStyle(el);
      const oy = st.overflowY || st.overflow;
      if (oy === "auto" || oy === "scroll" || oy === "hidden" || oy === "clip") {
        const r = el.getBoundingClientRect();
        top = Math.max(top, r.top);
        bottom = Math.min(bottom, r.bottom);
      }
      el = el.parentElement;
    }
    return { top, bottom };
  }
  function placeList() {
    host.classList.remove("drop-up");
    const btnRect = btn.getBoundingClientRect();
    const box = clipBox();
    const below = box.bottom - btnRect.bottom;
    const above = btnRect.top - box.top;
    const need = Math.min(Math.max(list.scrollHeight || 0, 160), 320);
    if (below < need && above > below) host.classList.add("drop-up");
  }
  function open() {
    if (btn.disabled) return;
    closeLangDrops(host);
    host.classList.add("open");
    list.hidden = false;
    btn.setAttribute("aria-expanded", "true");
    hi = Math.max(0, choices().findIndex(x => (x.id || "") === (value || "")));
    paintList();
    placeList();
    const cur = list.querySelector('[aria-selected=true]') || list.querySelector(".lang-opt");
    if (cur) try { cur.focus({ preventScroll: true }); } catch (e) { cur.focus(); }
  }
  function close(focusBtn) {
    host.classList.remove("open");
    host.classList.remove("drop-up");
    list.hidden = true;
    btn.setAttribute("aria-expanded", "false");
    if (focusBtn) btn.focus();
  }
  function choose(id) {
    const next = id || "";
    if (next && next === excluded()) return;
    value = next;
    paintBtn();
    close(true);
    if (opts.onChange) opts.onChange(value);
  }
  function move(dir) {
    const items = [...list.querySelectorAll(".lang-opt")];
    if (!items.length) return;
    hi = dir === "down" ? (hi + 1) % items.length : (hi - 1 + items.length) % items.length;
    items.forEach((el, i) => el.classList.toggle("hi", i === hi));
    try { items[hi].focus({ preventScroll: true }); } catch (e) { items[hi].focus(); }
  }
  btn.onclick = e => { e.preventDefault(); host.classList.contains("open") ? close(true) : open(); };
  btn.onkeydown = e => {
    if (e.key === "ArrowDown" || e.key === "ArrowUp" || e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      if (!host.classList.contains("open")) open();
    }
  };
  host.addEventListener("keydown", e => {
    if (!host.classList.contains("open")) return;
    if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); close(true); }
    else if (e.key === "ArrowDown") { e.preventDefault(); e.stopPropagation(); move("down"); }
    else if (e.key === "ArrowUp") { e.preventDefault(); e.stopPropagation(); move("up"); }
    else if (e.key === "Enter" || e.key === " ") {
      const cur = list.querySelector(".lang-opt.hi") || document.activeElement;
      if (cur && cur.dataset) { e.preventDefault(); choose(cur.dataset.value || ""); }
    }
  });
  host._close = () => close(false);
  host._move = move;
  host._choose = () => {
    const cur = list.querySelector(".lang-opt.hi") || list.querySelector(".lang-opt:focus");
    if (cur) choose(cur.dataset.value || "");
  };
  host._open = open;
  host.getValue = () => value || "";
  host.setValue = v => {
    const next = v || "";
    value = next && next === excluded() ? "" : next;
    paintBtn();
    if (host.classList.contains("open")) paintList();
  };
  host.refresh = () => {
    if (value && value === excluded()) value = "";
    paintBtn();
    if (host.classList.contains("open")) paintList();
  };
  host.setDisabled = d => { opts.disabled = !!d; btn.disabled = !!d; if (d) close(false); paintBtn(); };
  paintBtn();
  return host;
}

document.addEventListener("pointerdown", e => {
  if (!e.target.closest || !e.target.closest(".lang-drop")) closeLangDrops();
});

function bindStationLangPair(lyricsHost, subsHost, hintEl, initial) {
  const lyrics = mountLangDrop(lyricsHost, {
    emptyLabel: "Any language",
    ariaLabel: "Lyrics",
    value: (initial && initial.language) || "",
    onChange: () => sync(),
  });
  const subs = mountLangDrop(subsHost, {
    emptyLabel: "None",
    ariaLabel: "Subtitles",
    value: (initial && initial.subtitle) || "",
    exclude: () => lyrics.getValue(),
  });
  function sync() {
    const lang = lyrics.getValue();
    if (!lang) {
      if (subs.getValue()) subs.setValue("");
      subs.setDisabled(true);
      if (hintEl) hintEl.hidden = false;
    } else {
      if (subs.getValue() === lang) subs.setValue("");
      subs.setDisabled(false);
      if (hintEl) hintEl.hidden = true;
    }
    if (subs.refresh) subs.refresh();
  }
  lyrics._sync = sync;
  sync();
  return { lyrics, subs, sync };
}

let createLangs = null, editLangs = null, singleLangs = null;

function stationLangPayload(pair) {
  const language = pair && pair.lyrics ? pair.lyrics.getValue() : "";
  const subtitle = pair && pair.subs ? pair.subs.getValue() : "";
  return { language: language || null, subtitle: language && subtitle ? subtitle : null };
}

function setLangPairVisible(pairEl, pair, on, hintEl) {
  if (pairEl) pairEl.hidden = !on;
  if (!pair) return;
  if (!on) {
    if (pair.lyrics) { pair.lyrics.setValue(""); pair.lyrics.setDisabled(true); }
    if (pair.subs) { pair.subs.setValue(""); pair.subs.setDisabled(true); }
    if (hintEl) hintEl.hidden = true;
    return;
  }
  if (pair.lyrics) pair.lyrics.setDisabled(false);
  if (pair.sync) pair.sync();
}

function syncSingleLangs() {
  setLangPairVisible($("#single-lang-pair"), singleLangs, !!S.singleVocals, $("#single-subs-hint"));
}

function syncStationLangs() {
  setLangPairVisible($("#station-lang-pair"), createLangs, !!S.stationVocals, $("#station-subs-hint"));
}

function syncStationEditLangs() {
  setLangPairVisible($("#station-edit-lang-pair"), editLangs, !!S.stationEditVocals, $("#station-edit-subs-hint"));
}

function paintStationVoice(attr, vocals) {
  $$("[" + attr + "]").forEach(b => b.setAttribute("aria-pressed", String((b.dataset[attr === "data-station-vocals" ? "stationVocals" : "stationEditVocals"] === "1") === !!vocals)));
}

function apiErrorText(err, fallback) {
  const raw = String((err && err.message) || "");
  try {
    const data = JSON.parse(raw);
    if (data && typeof data.detail === "string" && data.detail.trim()) return data.detail;
  } catch (e) { /* plain text error */ }
  return raw || fallback;
}

function styleById(id) {
  if (!id) return null;
  return (S.styles || []).find(x => x.id === id) || null;
}

function styleLabel(st) {
  const row = styleById(st && st.lora_id);
  if (row) return row.name;
  return st && st.lora_id ? "Saved style" : "None";
}

function paintCreateStyles() {
  const box = $("#station-style-pick");
  if (!box) return;
  const styles = S.styles || [];
  if (S.stationStyle && !styleById(S.stationStyle)) S.stationStyle = "";
  box.replaceChildren();
  const none = document.createElement("button");
  none.type = "button";
  none.setAttribute("role", "radio");
  none.dataset.style = "";
  none.textContent = "None";
  none.setAttribute("aria-checked", String(!S.stationStyle));
  none.onclick = () => { S.stationStyle = ""; paintCreateStyles(); };
  box.append(none);
  for (const row of styles) {
    const b = document.createElement("button");
    b.type = "button";
    b.setAttribute("role", "radio");
    b.dataset.style = row.id;
    b.textContent = row.name;
    b.setAttribute("aria-checked", String(S.stationStyle === row.id));
    b.onclick = () => { S.stationStyle = row.id; paintCreateStyles(); };
    box.append(b);
  }
  const empty = $("#station-style-empty");
  if (empty) empty.hidden = styles.length > 0;
  const personal = $("#station-style-personal");
  const picked = styleById(S.stationStyle);
  if (personal) personal.hidden = !(picked && picked.is_personal);
}

function stationLangBadges(st) {
  if (!st || (!st.language && !st.subtitle)) return null;
  const wrap = document.createElement("div");
  wrap.className = "station-langs";
  wrap.setAttribute("aria-label", [st.language && ("Lyrics " + langName(st.language)), st.subtitle && ("Subtitles " + langName(st.subtitle))].filter(Boolean).join(", "));
  if (st.language) wrap.append(flagBadge(st.language));
  if (st.language && st.subtitle) {
    const arrow = document.createElement("span"); arrow.className = "lang-arrow"; arrow.textContent = "→";
    wrap.append(arrow);
  }
  if (st.subtitle) wrap.append(flagBadge(st.subtitle));
  return wrap;
}

function subtitleMap(lyrics, subtitles) {
  const src = String(lyrics || "").split("\n");
  const dst = String(subtitles || "").split("\n");
  if (!subtitles || !String(subtitles).trim()) return null;
  const map = [];
  for (let i = 0; i < src.length; i++) map.push((dst[i] || "").trim());
  return map;
}

function subtitleForLine(lyrics, subtitles, text) {
  const map = subtitleMap(lyrics, subtitles);
  if (!map) return "";
  const want = String(text || "").replace(/\s+/g, " ").trim().toLowerCase();
  const src = String(lyrics || "").split("\n");
  for (let i = 0; i < src.length; i++) {
    const line = src[i].trim();
    if (!line || /^\[.+\]$/.test(line)) continue;
    if (line.replace(/\s+/g, " ").trim().toLowerCase() === want) return map[i] && !/^\[.+\]$/.test(map[i]) ? map[i] : "";
  }
  return "";
}

function appendLyricSub(parent, text) {
  if (!text) return;
  const s = document.createElement("span");
  s.className = "lyric-sub";
  s.textContent = text;
  parent.append(s);
}

// ---------- Sub-stations (immutable description <= 500 chars, editable title) ----------
async function loadStations() {
  try {
    const { data } = await api("/api/stations");
    S.stations = data.items || [];
    S.styles = data.styles || [];
    paintCreateStyles();
    if (data.active) {
      S.activeStation = S.stations.find(x => x.id === data.active) || S.activeStation;
    } else {
      S.activeStation = null;
    }
    renderStations();
  } catch {}
}

function renderStations() {
  const list = $("#stations-list"), empty = $("#stations-empty");
  if (!list) return;
  list.innerHTML = "";
  const items = S.stations || [];
  if (empty) empty.hidden = items.length > 0;
  const activeId = S.activeStation ? S.activeStation.id : null;
  for (const st of items) {
    const li = document.createElement("li");
    li.className = "station-card" + (st.id === activeId ? " active" : "");
    li.dataset.station = st.id;

    const head = document.createElement("div"); head.className = "station-card-head";
    const title = document.createElement("b"); title.textContent = st.title;
    const count = document.createElement("span"); count.className = "station-count";
    count.textContent = st.track_count === 1 ? "1 song" : st.track_count + " songs";
    head.append(title, count);

    const desc = document.createElement("p"); desc.className = "station-desc"; desc.textContent = st.description;
    const langs = stationLangBadges(st);

    const acts = document.createElement("div"); acts.className = "station-actions";
    const playBtn = document.createElement("button"); playBtn.type = "button"; playBtn.className = "pill primary-pill";
    playBtn.textContent = st.id === activeId ? "Playing" : "Play";
    playBtn.onclick = () => playSubStation(st);

    const renameBtn = document.createElement("button"); renameBtn.type = "button"; renameBtn.className = "pill";
    renameBtn.textContent = "Edit";
    renameBtn.onclick = () => openRenameStation(st);

    const songsBtn = document.createElement("button"); songsBtn.type = "button"; songsBtn.className = "pill";
    songsBtn.textContent = "Songs";
    const tracksBox = document.createElement("ul"); tracksBox.className = "history station-tracks"; tracksBox.hidden = true;
    const shareBtn = document.createElement("button"); shareBtn.type = "button"; shareBtn.className = "pill";
    shareBtn.className = "icon-btn-sm share-btn";
    shareBtn.innerHTML = ICON_SHARE;
    shareBtn.title = "Share";
    shareBtn.setAttribute("aria-label", "Share " + st.title);
    shareBtn.onclick = () => shareStation(st, shareBtn);

    const delBtn = document.createElement("button"); delBtn.type = "button"; delBtn.className = "pill";
    delBtn.className = "icon-btn-sm remove";
    delBtn.innerHTML = ICON_TRASH;
    delBtn.title = "Delete";
    delBtn.setAttribute("aria-label", "Delete " + st.title);
    delBtn.onclick = () => openDeleteStation(st);

    acts.append(playBtn, renameBtn, songsBtn, shareBtn, delBtn);

    songsBtn.onclick = async () => {
      if (!tracksBox.hidden) { tracksBox.hidden = true; if (location.pathname !== "/stations") writeUrl("/stations", false); return; }
      if (location.pathname !== "/stations/" + encodeURIComponent(st.id)) writeUrl("/stations/" + encodeURIComponent(st.id), false);
      await openStationSongs(tracksBox, st, songsBtn);
    };
    li._openSongs = () => { if (tracksBox.hidden) songsBtn.onclick(); };
    li.append(head, desc);
    if (langs && st.vocals !== false && st.vocals !== 0) li.append(langs);
    if (st.vocals === false || st.vocals === 0) {
      const voice = document.createElement("p"); voice.className = "station-desc"; voice.textContent = "Instrumental";
      li.append(voice);
    }
    const styleLine = document.createElement("p");
    styleLine.className = "station-style";
    styleLine.textContent = "Style: " + styleLabel(st);
    li.append(styleLine);
    li.append(acts, tracksBox);
    list.append(li);
  }
  openRouteStation();
}

async function openStationSongs(tracksBox, st, songsBtn) {
      try {
        const { data } = await api("/api/stations/" + encodeURIComponent(st.id) + "/tracks");
        tracksBox.innerHTML = "";
        if (!(data.items || []).length) {
          const p = document.createElement("li"); p.className = "station-empty-row"; p.textContent = "No songs recorded yet.";
          tracksBox.append(p);
        } else {
          for (const t of data.items) tracksBox.append(simpleTrackRow(t, { onDeleted: () => { loadStations(); songsBtn.click(); } }));
        }
        tracksBox.hidden = false;
      } catch { toast("Couldn't load station songs."); }
}

async function shareStation(st, btn) {
  const url = location.origin + "/stations/" + encodeURIComponent(st.id);
  const touch = matchMedia("(pointer: coarse)").matches;
  if (touch && navigator.share) {
    try { await navigator.share({ title: st.title, url }); return; }
    catch (e) { if (e && e.name === "AbortError") return; }
  }
  if (await copyText(url)) {
    toast("Copied");
    if (btn) {
      const was = btn.innerHTML;
      btn.textContent = "Copied";
      setTimeout(() => { btn.innerHTML = was; }, 1600);
    }
  } else {
    toast(url);
  }
}

function openRouteStation() {
  const cards = $$("#stations-list .station-card");
  for (const c of cards) {
    const open = !!routeStation && c.dataset.station === routeStation;
    c.classList.toggle("opened", open);
    const box = $(".station-tracks", c);
    if (!open && box && !box.hidden && location.pathname.replace(/\/+$/, "") === "/stations") box.hidden = true;
  }
  if (!routeStation || S.tab !== "stations") return;
  const card = cards.find(c => c.dataset.station === routeStation);
  if (card && card._openSongs) { card._openSongs(); card.scrollIntoView({ block: "nearest" }); }
}

async function createStation() {
  const descEl = $("#station-desc"), titleEl = $("#station-title-in");
  const description = (descEl.value || "").trim();
  const title = (titleEl.value || "").trim();
  if (!description) { toast("Describe the station first."); descEl.focus(); return; }
  if (description.length > 500) { toast("Keep descriptions under 500 characters."); return; }
  const langs = S.stationVocals ? stationLangPayload(createLangs) : { language: null, subtitle: null };
  if (langs.subtitle && !langs.language) { toast("Choose Lyrics before adding Subtitles."); return; }
  if (langs.subtitle && langs.subtitle === langs.language) { toast("Subtitles language must differ from Lyrics language."); return; }
  try {
    await api("/api/stations", {
      description, title: title || undefined, vocals: !!S.stationVocals,
      language: langs.language, subtitle: langs.subtitle,
      lora_id: S.stationStyle || undefined,
    });
    descEl.value = "";
    titleEl.value = "";
    $("#station-chars").textContent = "0 / 500";
    S.stationVocals = true;
    S.stationStyle = "";
    paintStationVoice("data-station-vocals", true);
    paintCreateStyles();
    if (createLangs) { createLangs.lyrics.setValue(""); createLangs.subs.setValue(""); createLangs.sync(); }
    syncStationLangs();
    toast("Station created.");
    loadStations();
  } catch (e) {
    toast(apiErrorText(e, "Couldn't create station."));
  }
}

async function playSubStation(st) {
  try {
    const { status, data } = await api("/api/stations/" + encodeURIComponent(st.id) + "/play", {});
    S.activeStation = data.station || st;
    S.started = true;
    if (status === 202 || data.waiting) {
      resetPreload();
      audio.pause();
      audio.removeAttribute("src");
      audio.load();
      S.track = null;
      S.waiting = true;
      S.waitFresh = true;
      navigate("lyrics");
      render();
      loadLyrics();
      clearTimeout(next.t);
      next.t = setTimeout(() => S.waiting && S.started && next(), 4000);
    } else if (data.track) {
      S.waiting = false;
      S.waitFresh = false;
      navigate("lyrics");
      resetPreload();
      load(data.track);
    }
    renderStations();
    refresh();
  } catch (e) {
    toast("Couldn't start that station.");
  }
}

async function exitSubStation() {
  try {
    await api("/api/stations/exit", {});
    resetPreload();   // what comes next is chosen from the main Vibe again
    S.activeStation = null;
    S.waitFresh = false;
    render();
    if (S.tab === "stations") renderStations();
    toast("Back to your main Vibe.");
    refresh();
  } catch {}
}

function openRenameStation(st) {
  const inp = $("#station-rename-input");
  inp.value = st.title || "";
  S.stationEditVocals = st.vocals !== false && st.vocals !== 0;
  const voiceRead = $("#station-edit-voice-read");
  if (voiceRead) voiceRead.textContent = S.stationEditVocals ? "Voice: Vocals. Locked after the station is created." : "Voice: Instrumental. Locked after the station is created.";
  const styleRead = $("#station-edit-style-read");
  if (styleRead) styleRead.textContent = "Style: " + styleLabel(st) + ". Locked after the station is created.";
  editLangs = bindStationLangPair($("#station-edit-lyrics"), $("#station-edit-subs"), $("#station-edit-subs-hint"), st);
  syncStationEditLangs();
  openModal("station-rename", {
    title: "Edit station",
    cancel: "Cancel",
    go: "Save",
    onYes: async () => {
      const nextTitle = inp.value.trim();
      if (!nextTitle) return;
      const langs = S.stationEditVocals ? stationLangPayload(editLangs) : { language: null, subtitle: null };
      if (langs.subtitle && langs.subtitle === langs.language) {
        toast("Subtitles language must differ from Lyrics language.");
        return;
      }
      try {
        const body = { title: nextTitle };
        if (S.stationEditVocals) {
          body.language = langs.language;
          body.subtitle = langs.subtitle;
        }
        const { data } = await api("/api/stations/" + encodeURIComponent(st.id), body, "PATCH");
        if (S.activeStation && S.activeStation.id === st.id) S.activeStation = data.station;
        toast("Station saved.");
        loadStations();
        render();
      } catch (e) { toast(apiErrorText(e, "Couldn't save station.")); }
    },
  });
  setTimeout(() => { inp.focus(); inp.select(); }, 30);
}

function openDeleteStation(st) {
  const copy = $("#station-delete-copy");
  const n = st.track_count || 0;
  copy.textContent = n
    ? "Delete \"" + st.title + "\"? Choose what to do with its " + (n === 1 ? "1 song" : n + " songs") + "."
    : "Delete \"" + st.title + "\"? It has no songs yet.";
  const finish = async mode => {
    $("#sheet").close();
    try {
      await api("/api/stations/" + encodeURIComponent(st.id) + "?mode=" + mode, undefined, "DELETE");
      if (S.activeStation && S.activeStation.id === st.id) S.activeStation = null;
      toast(mode === "transfer" ? "Songs moved to your library." : "Station and its songs deleted.");
      loadStations();
      render();
      refresh();
    } catch { toast("Couldn't delete station."); }
  };
  $("#station-del-transfer").hidden = n === 0;
  $("#station-del-transfer").onclick = () => finish("transfer");
  $("#station-del-purge").textContent = n ? "Delete songs & station" : "Delete station";
  $("#station-del-purge").onclick = () => finish("delete");
  openModal("station-delete", { title: "Delete station", cancel: "Keep it", go: "Done" });
}

// ---------- Logged-in user Singles ("<User>'s Singles") ----------
let singlesTimer = 0;

function simpleTrackRow(t, opts) {
  opts = opts || {};
  const li = document.createElement("li");
  const img = document.createElement("img"); img.src = t.cover; img.alt = ""; img.loading = "lazy";
  const art = artBox(img, t.seconds);
  const main = document.createElement("div"); main.className = "h-main";
  const b = document.createElement("b"); b.textContent = t.title;
  const sp = document.createElement("span");
  sp.textContent = [t.genre, t.mood].filter(Boolean).join(" · ");
  main.append(b, sp);
  const dl = document.createElement("div"); dl.className = "h-dl";
  if (opts.onAddToLibrary) {
    const add = document.createElement("button"); add.type = "button"; add.className = "pill primary-pill";
    add.textContent = "Add to library";
    add.onclick = e => { e.stopPropagation(); opts.onAddToLibrary(t); };
    dl.append(add);
  }
  for (const f of ["mp3", "flac"]) {
    const a = document.createElement("a"); a.className = "pill"; a.textContent = f.toUpperCase();
    a.href = "/api/tracks/" + encodeURIComponent(t.id) + "/download?format=" + f;
    a.setAttribute("download", "");
    a.onclick = e => e.stopPropagation();
    dl.append(a);
  }
  if (document.documentElement.dataset.ui !== "tv") {
    const sh = document.createElement("button"); sh.type = "button"; sh.className = "icon-btn-sm share-btn"; sh.innerHTML = ICON_SHARE;
    sh.title = "Share"; sh.setAttribute("aria-label", "Share " + t.title);
    sh.onclick = e => { e.stopPropagation(); shareTrack(t); };
    dl.append(sh);
  }
  const rm = document.createElement("button"); rm.type = "button"; rm.className = "icon-btn-sm remove"; rm.innerHTML = ICON_TRASH;
  rm.title = "Delete"; rm.setAttribute("aria-label", "Delete " + t.title);
  rm.onclick = e => {
    e.stopPropagation();
    openModal("delete", {
      title: "Delete song",
      body: "Delete \"" + t.title + "\" permanently?",
      cancel: "Keep it",
      go: "Delete",
      danger: true,
      onYes: async () => {
        try {
          const { data: delRes } = await api((opts.deletePath || "/api/tracks/") + encodeURIComponent(t.id), undefined, "DELETE");
          toast("Deleted.");
          if (opts.onDeleted) opts.onDeleted(t, delRes);
        } catch { toast("Couldn't delete song."); }
      },
    });
  };
  dl.append(rm);
  li.append(art, main, dl);
  li.tabIndex = 0; li.setAttribute("role", "button");
  li.onclick = e => { if (e.target.closest("a, button")) return; playAgain(t); };
  li.onkeydown = e => { if ((e.key === "Enter" || e.key === " ") && e.target === li) { e.preventDefault(); playAgain(t); } };
  if (S.track && S.track.id === t.id) li.classList.add("current");
  return li;
}

async function loadSingles() {
  clearTimeout(singlesTimer);
  try {
    const { data } = await api("/api/singles");
    S.singles = data.items || [];
    S.singlesMaking = data.making || [];
    const sh = $("#singles-heading");
    if (sh && data.owner) sh.textContent = first(data.owner) + "'s Singles";
    renderSingles();
    if (S.singlesMaking.some(j => j.status === "queued" || j.status === "making")) {
      singlesTimer = setTimeout(() => { if (S.tab === "singles") loadSingles(); }, 4000);
    }
  } catch {}
}

function renderSingles() {
  const mk = $("#singles-making"), list = $("#singles-list"), empty = $("#singles-empty");
  if (!list) return;
  const active = (S.singlesMaking || []).filter(j => j.status === "queued" || j.status === "making" || j.status === "failed");
  if (mk) {
    mk.innerHTML = "";
    mk.hidden = !active.length;
    for (const j of active) {
      const div = document.createElement("div"); div.className = "single-job";
      const label = j.status === "failed"
        ? "Failed: " + (j.error || "Try again.")
        : (j.status === "making" ? "Crafting" + (j.title ? " \"" + j.title + "\"" : "") + "... takes about a minute." : "Queued: waiting for the studio...");
      const b = document.createElement("b"); b.textContent = label;
      const p = document.createElement("span"); p.textContent = j.prompt;
      div.append(b, p);
      mk.append(div);
    }
  }
  list.innerHTML = "";
  const items = S.singles || [];
  if (empty) empty.hidden = items.length > 0 || active.length > 0;
  for (const t of items) {
    list.append(simpleTrackRow(t, {
      onAddToLibrary: async track => {
        try {
          await api("/api/singles/" + encodeURIComponent(track.id) + "/add-to-library", {});
          toast("Added to your library.");
          loadSingles();
          refresh();
        } catch { toast("Couldn't add to library."); }
      },
      deletePath: "/api/singles/",
      onDeleted: (track, res) => { if (res && res.stopped) stopDeletedPlayback(); loadSingles(); refresh(); },
    }));
  }
  const clear = $("#singles-clear");
  if (clear) clear.hidden = items.length === 0;
}

function stopDeletedPlayback() {
  resetPreload();
  audio.pause();
  audio.removeAttribute("src");
  audio.load();
  S.track = null;
}

async function clearSingles() {
  openModal("delete", {
    title: "Clear all singles",
    body: "Delete all your singles permanently? Songs you added to your library stay.",
    cancel: "Keep them",
    go: "Clear all",
    danger: true,
    onYes: async () => {
      try {
        const { data } = await api("/api/singles", undefined, "DELETE");
        if (data.stopped) stopDeletedPlayback();
        toast(data.deleted === 1 ? "Deleted 1 single." : "Deleted " + data.deleted + " singles.");
        loadSingles();
        refresh();
      } catch { toast("Couldn't clear singles."); }
    },
  });
}

async function createSingle() {
  const el = $("#single-prompt");
  const prompt = (el.value || "").trim();
  if (!prompt) { toast("Describe the song you want."); el.focus(); return; }
  if (prompt.length > 500) { toast("Keep descriptions under 500 characters."); return; }
  const langs = S.singleVocals ? stationLangPayload(singleLangs) : { language: null, subtitle: null };
  if (langs.subtitle && !langs.language) { toast("Choose Lyrics before adding Subtitles."); return; }
  if (langs.subtitle && langs.subtitle === langs.language) { toast("Subtitles language must differ from Lyrics language."); return; }
  try {
    await api("/api/singles", {
      prompt, vocals: S.singleVocals,
      language: langs.language, subtitle_language: langs.subtitle,
    });
    el.value = "";
    $("#single-chars").textContent = "0 / 500";
    if (singleLangs) { singleLangs.lyrics.setValue(""); singleLangs.subs.setValue(""); }
    syncSingleLangs();
    toast("Crafting your single. Takes about a minute.");
    loadSingles();
  } catch {
    toast("Couldn't start that single.");
  }
}

// ---------- wire up ----------
function init() {
  $("#play").onclick = () => togglePlay();
  $("#prev").onclick = () => previous();
  $("#skip").onclick = () => next("skip");
  if ($("#skip-m")) $("#skip-m").onclick = () => next("skip");
  $("#like").onclick = () => rate(1);
  $("#dislike").onclick = () => rate(-1);
  $("#share").onclick = () => shareTrack(S.track);
  (() => {
    const more = $("#more"), menu = $("#more-menu");
    if (!more || !menu) return;
    const setMenu = open => { menu.hidden = !open; more.setAttribute("aria-expanded", open ? "true" : "false"); };
    more.onclick = e => { e.stopPropagation(); setMenu(menu.hidden); };
    menu.addEventListener("click", e => {
      const item = e.target.closest("[data-more], a.more-item");
      if (!item) return;
      const act = item.dataset.more;
      if (act === "like") $("#like").click();
      else if (act === "dislike") $("#dislike").click();
      else if (act === "prev") $("#prev").click();
      else if (act === "share") $("#share").click();
      else if (act === "cast") $("#cast").click();
      setMenu(false);
    });
    document.addEventListener("click", e => {
      if (!menu.hidden && !(e.target.closest && e.target.closest(".more-wrap"))) setMenu(false);
    });
    document.addEventListener("keydown", e => { if (e.key === "Escape") setMenu(false); });
    const cast = $("#cast");
    const castItem = menu.querySelector('[data-more="cast"]');
    if (cast && castItem) {
      const syncCast = () => { castItem.hidden = cast.hidden; };
      syncCast();
      new MutationObserver(syncCast).observe(cast, { attributes: true, attributeFilter: ["hidden"] });
    }
  })();
  bindSeek();
  drawWave();
  $$('[data-vocals]').forEach(b => b.onclick = () => setPref({ vocals: b.dataset.vocals === "1" }));
  $$('[data-format]').forEach(b => b.onclick = () => setPref({ format: b.dataset.format }));
  $$(".tabs [data-tab]").forEach(a => a.addEventListener("click", e => {
    if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;   // let the browser open a new tab
    e.preventDefault();
    navigate(a.dataset.tab);
  }));
  $("#steer-form").onsubmit = e => { e.preventDefault(); steer($("#steer").value); };
  $("#mood-form").onsubmit = e => { e.preventDefault(); const v = $("#mood-custom").value.trim(); if (v) { setPref({ mood: v }); $("#mood-custom").value = ""; } };
  $("#genre-form").onsubmit = e => { e.preventDefault(); const typed = $("#genre-custom").value.split(/[,+&]|\s+and\s+/i).map(x => x.trim()).filter(Boolean);
    if (typed.length) { const cur = pickedGenres(); setPref({ genres: [...cur, ...typed.filter(t => !cur.some(c => sameGenre(c, t)))] }); $("#genre-custom").value = ""; } };
  bindPhrase("#energy-form", "#energy-custom", "energy", VIBE.energy.map(x => x[0]));
  bindPhrase("#scene-form", "#scene-custom", "scene", VIBE.scene.map(x => x[0]));
  bindPhrase("#era-form", "#era-custom", "era", VIBE.era.map(x => x[0]));
  $("#instrument-form").onsubmit = e => {
    e.preventDefault();
    const v = $("#instrument-custom").value.trim();
    if (!v) return;
    const cur = S.settings.instruments || [];
    if (!cur.some(x => x.toLowerCase() === v.toLowerCase())) setPref({ instruments: [...cur, v] });
    $("#instrument-custom").value = "";
  };
  $("#settings-open").onclick = () => openSettings();
  if ($("#vibe-play-btn")) $("#vibe-play-btn").onclick = () => playVibe();
  if ($("#station-exit")) $("#station-exit").onclick = () => exitSubStation();
  if ($("#station-share")) {
    $("#station-share").innerHTML = ICON_SHARE;
    $("#station-share").onclick = () => {
      const sub = S.activeStation || (S.state && S.state.active_station);
      if (sub) shareStation(sub, $("#station-share"));
    };
  }
  if ($("#station-form")) $("#station-form").onsubmit = e => { e.preventDefault(); createStation(); };
  createLangs = bindStationLangPair($("#station-lyrics"), $("#station-subs"), $("#station-subs-hint"));
  syncStationLangs();
  $$("[data-station-vocals]").forEach(b => b.onclick = () => {
    S.stationVocals = b.dataset.stationVocals === "1";
    paintStationVoice("data-station-vocals", S.stationVocals);
    syncStationLangs();
  });
  paintCreateStyles();
  if ($("#station-desc")) $("#station-desc").addEventListener("input", () => {
    $("#station-chars").textContent = $("#station-desc").value.length + " / 500";
  });
  if ($("#singles-clear")) $("#singles-clear").onclick = clearSingles;
  if ($("#single-form")) $("#single-form").onsubmit = e => { e.preventDefault(); createSingle(); };
  singleLangs = bindStationLangPair($("#single-lyrics"), $("#single-subs"), $("#single-subs-hint"));
  syncSingleLangs();
  if ($("#single-prompt")) $("#single-prompt").addEventListener("input", () => {
    $("#single-chars").textContent = $("#single-prompt").value.length + " / 500";
  });
  $$("[data-single-vocals]").forEach(b => b.onclick = () => {
    S.singleVocals = b.dataset.singleVocals === "1";
    $$("[data-single-vocals]").forEach(x => x.setAttribute("aria-pressed", String((x.dataset.singleVocals === "1") === S.singleVocals)));
    syncSingleLangs();
  });
  $("#ticket-new").onclick = () => newTicket();
  for (const b of $$(".invite-new button")) b.onclick = () => newInvite(Number(b.dataset.days));
  $("#status").onclick = () => { if (document.documentElement.dataset.ui !== "tv") openJob(); };
  $("#library-search").onsubmit = e => { e.preventDefault(); $("#library-q").blur(); };
  $("#library-q").addEventListener("input", () => { syncFilterChrome(); syncLibraryUrl(true); queueLibrary(); });
  $("#library-sort").onchange = () => { S.libSort = $("#library-sort").value; syncLibraryUrl(false); restartLibrary(); };
  $("#filters-toggle").onclick = () => setFiltersOpen($("#library-filters").hidden);
  $("#filters-clear").onclick = () => { clearLibraryFilters(); syncLibraryUrl(false); };
  $$("#p-library [data-voice]").forEach(b => b.onclick = () => { S.libFilters.voice = b.dataset.voice; syncFilterChrome(); syncLibraryUrl(false); restartLibrary(); });
  $$("#p-library [data-rate]").forEach(b => b.onclick = () => { S.libFilters.rating = b.dataset.rate; syncFilterChrome(); syncLibraryUrl(false); restartLibrary(); });
  const watchSentinel = (id, tab, more) => {
    const el = $(id);
    if (!el || !("IntersectionObserver" in window)) return;
    new IntersectionObserver(entries => {
      if (entries.some(en => en.isIntersecting) && S.tab === tab) more();
    }, { rootMargin: "320px" }).observe(el);
  };
  watchSentinel("#library-sentinel", "library", moreLibrary);
  watchSentinel("#plays-sentinel", "history", moreHistory);
  const sheet = $("#sheet");
  sheet.addEventListener("cancel", () => { modalConfirmed = false; });
  sheet.addEventListener("close", () => {
    const fn = modalConfirmed ? modalOnYes : null;
    const back = modalReturn;
    modalOnYes = null; modalReturn = null; modalConfirmed = false; modalMode = "";
    if (back && back.isConnected && typeof back.focus === "function") back.focus();
    if (fn) fn();
  });
  sheet.addEventListener("click", e => { if (e.target === sheet) { modalConfirmed = false; sheet.close(); } });
  $("#sheet-go").onclick = () => { modalConfirmed = true; sheet.close(); };
  $("#sheet-cancel").onclick = () => { modalConfirmed = false; sheet.close(); };
  document.addEventListener("keydown", e => {
    if (sheet.open) {
      if (e.key === "Escape") { e.preventDefault(); modalConfirmed = false; sheet.close(); return; }
      const typing = e.target.closest && e.target.closest("input, textarea, .tickets button, #ticket-new, .invite-new button, a.signout, .lang-drop");
      // Enter confirms, unless the keyboard or a TV remote is on another control (a chip, Keep it): then it presses that.
      const ctl = e.target.closest && e.target.closest("button, a, select, summary, [role=button]");
      let keyed = false;
      if (ctl && ctl.id !== "sheet-go") { try { keyed = ctl.matches(":focus-visible"); } catch (x) { keyed = document.documentElement.dataset.remote === "1"; } }
      if (e.key === "Enter" && !typing && !keyed) { e.preventDefault(); modalConfirmed = true; sheet.close(); }
      return;
    }
    if (e.key === "Escape") {
      const filters = $("#library-filters");
      if (filters && !filters.hidden) { e.preventDefault(); setFiltersOpen(false); return; }
      if (e.target && e.target.id === "library-q") { e.target.blur(); return; }
    }
    if (e.target.closest("input, textarea, button, a, select")) return;
    if (e.code === "Space") { e.preventDefault(); togglePlay(); }
    if (e.key === "n" || e.key === "ArrowRight" && e.shiftKey) next("skip");
  });
  setupMediaSession();
  refresh(); loadSteers();
  setInterval(refresh, 5000);
  upgradeLegacyHash();
  applyRoute();
  window.addEventListener("popstate", () => { upgradeLegacyHash(); applyRoute(); });
  window.addEventListener("hashchange", () => { upgradeLegacyHash(); applyRoute(); });
  if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});
}
init();

// ---------- theme: light / dark / system (default), remembered per browser ----------
const THEME_COLORS = { light: "#f7efe6", dark: "#1d1613" };
const THEME_ICONS = {
  system: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 2.5a9.5 9.5 0 1 1 0 19 9.5 9.5 0 0 1 0-19zm0 2v15a7.5 7.5 0 0 0 0-15z"/></svg>',
  light: '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="4.5"/><path d="M11 2.5h2v3h-2zM11 18.5h2v3h-2zM2.5 11h3v2h-3zM18.5 11h3v2h-3zM4.6 6l1.4-1.4 2.1 2.1-1.4 1.4zM15.9 17.3l1.4-1.4 2.1 2.1-1.4 1.4zM4.6 18l2.1-2.1 1.4 1.4L6 19.4zM15.9 6.7 18 4.6l1.4 1.4-2.1 2.1z"/></svg>',
  dark: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M20.3 14.6A8.5 8.5 0 0 1 9.4 3.7a.75.75 0 0 0-1-.9 9.75 9.75 0 1 0 12.8 12.8.75.75 0 0 0-.9-1z"/></svg>'
};
const darkQuery = matchMedia("(prefers-color-scheme: dark)");
function applyTheme(pref) {
  if (!["light", "dark", "system"].includes(pref)) pref = "system";
  const dark = pref === "dark" || (pref === "system" && darkQuery.matches);
  const root = document.documentElement;
  root.dataset.theme = dark ? "dark" : "light";
  root.dataset.themePref = pref;
  document.querySelector('meta[name="theme-color"]').content = dark ? THEME_COLORS.dark : THEME_COLORS.light;
  $$("[data-theme-pick]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.themePick === pref)));
  const cycle = $("#theme-cycle");
  if (cycle) {
    cycle.innerHTML = THEME_ICONS[pref];
    cycle.setAttribute("aria-label", "Theme: " + pref + ". Change theme");
    cycle.title = { system: "Match system", light: "Light", dark: "Dark" }[pref];
  }
}
$$("[data-theme-pick]").forEach(b => b.onclick = () => {
  try { localStorage.setItem("radio-theme", b.dataset.themePick); } catch (e) {}
  applyTheme(b.dataset.themePick);
});
(() => {
  const cycle = $("#theme-cycle");
  if (!cycle) return;
  cycle.onclick = () => {
    const order = ["system", "light", "dark"];
    const next = order[(order.indexOf(document.documentElement.dataset.themePref || "system") + 1) % 3];
    try { localStorage.setItem("radio-theme", next); } catch (e) {}
    applyTheme(next);
  };
})();
darkQuery.addEventListener("change", () => applyTheme(document.documentElement.dataset.themePref || "system"));
applyTheme(document.documentElement.dataset.themePref || "system");
// Cast and AirPlay: a button that hands the player to a Chromecast (Remote Playback API, Chrome on Android) or an
// AirPlay receiver (Safari). A receiver fetches the audio itself and has no sign-in cookie, so while a cast session is
// on, the player uses a short-lived signed URL (/s/<token>/audio.mp3) for each track. Hidden when neither is supported.
//
// What a receiver is handed is the element's currentSrc, not its src. Right after audio.src = signed URL, currentSrc
// still names the previous, signed-in /media/ URL until the new resource is selected, so a prompt() straight after the
// swap sent the TV the /media/ URL, which Authelia turns away (v0.13.1: the TV connected but never played, and never
// fetched anything). So the signed URL is put in place as soon as a receiver is around, and the picker only opens once
// currentSrc is the signed URL. Receivers get MP3 only.
(() => {
  const btn = $("#cast");
  if (!btn) return;
  const airplay = "WebKitPlaybackTargetAvailabilityEvent" in window && typeof audio.webkitShowPlaybackTargetPicker === "function";
  const remote = !airplay && !!audio.remote && typeof audio.remote.prompt === "function";
  if (!airplay && !remote) return;
  audio.setAttribute("x-webkit-airplay", "allow");

  const C = { on: false, avail: false, urls: new Map() };
  const wanted = () => C.on || C.avail;          // a signed URL should be in place: casting, or a receiver could be picked
  const isSigned = u => /\/s\/[A-Za-z0-9_-]{43}\/audio\.mp3$/.test(u || "");

  async function signedUrl(t) {
    const hit = C.urls.get(t.id);
    if (hit && hit.expires * 1000 > Date.now() + 60000) return hit.url;
    const r = await api("/api/tracks/" + t.id + "/cast?format=mp3", {});
    C.urls.set(t.id, { url: r.data.url, expires: r.data.expires });
    return r.data.url;
  }

  function swap(url) {
    const at = audio.currentTime, playing = !audio.paused;
    audio.src = url;
    if (at) audio.currentTime = at;
    if (playing) audio.play().catch(() => {});
  }

  // Resolves true once the element is really on the current track's signed URL (currentSrc), false if it can't be.
  let pending = null;
  function useSigned() {
    const t = S.track;
    if (!t || !wanted()) return Promise.resolve(false);
    if (pending && pending.track === t) return pending.promise;
    const promise = (async () => {
      let url;
      try { url = await signedUrl(t); } catch (e) { return false; }
      if (!wanted() || S.track !== t) return false;
      if (!audio.src.endsWith(url)) swap(url);
      if (audio.currentSrc.endsWith(url)) return true;
      return await new Promise(done => {
        const check = () => {
          if (audio.currentSrc.endsWith(url)) { cleanup(); done(true); }
          else if (S.track !== t || !audio.src.endsWith(url)) { cleanup(); done(false); }
        };
        const timer = setTimeout(() => { cleanup(); done(audio.currentSrc.endsWith(url)); }, 8000);
        const cleanup = () => { clearTimeout(timer); audio.removeEventListener("loadedmetadata", check); audio.removeEventListener("loadstart", check); audio.removeEventListener("error", fail); };
        const fail = () => { cleanup(); done(false); };
        audio.addEventListener("loadedmetadata", check);
        audio.addEventListener("loadstart", check);
        audio.addEventListener("error", fail);
      });
    })();
    pending = { track: t, promise };
    promise.finally(() => { if (pending && pending.promise === promise) pending = null; });
    return promise;
  }

  function useLocal() {
    if (S.track && !audio.src.includes("/media/")) swap(S.track[S.settings.format] || S.track.mp3);
  }

  function setOn(on) {
    if (on === C.on) return;
    C.on = on;
    btn.setAttribute("aria-pressed", String(on));
    if (on) useSigned();
    else if (!C.avail) useLocal();
  }

  function setAvail(on) {
    C.avail = on;
    btn.hidden = !on && !C.on;
    if (on) useSigned();
    else if (!C.on) useLocal();
  }

  // Every track change goes through audio.src = ...; while a receiver is around, swap in that track's own signed URL.
  audio.addEventListener("loadstart", () => { if (wanted() && audio.src.includes("/media/")) useSigned(); });
  btn.setAttribute("aria-pressed", "false");
  btn.hidden = true;

  // Make sure the picker opens on the signed URL. Normally it is already in place; if not, put it there and wait for
  // currentSrc. Returns false when the signed URL can't be used, and then the picker stays closed.
  async function ready() {
    const t = S.track;
    if (!t) return false;
    const hit = C.urls.get(t.id);
    if (hit && hit.expires * 1000 > Date.now() + 60000 && isSigned(audio.currentSrc) && audio.currentSrc.endsWith(hit.url)) return true;
    const ok = await useSigned();
    if (!ok) toast("Couldn't prepare this song for casting");
    return ok;
  }

  if (airplay) {
    audio.addEventListener("webkitplaybacktargetavailabilitychanged", e => setAvail(e.availability === "available"));
    audio.addEventListener("webkitcurrentplaybacktargetiswirelesschanged", () => setOn(!!audio.webkitCurrentPlaybackTargetIsWireless));
    btn.addEventListener("click", async () => {
      // Safari only lets the picker open straight from the tap: open it now if the signed URL is already currentSrc.
      const t = S.track, hit = t && C.urls.get(t.id);
      if (hit && audio.currentSrc.endsWith(hit.url)) { audio.webkitShowPlaybackTargetPicker(); return; }
      if (await ready()) toast("Ready to cast: tap Cast again");
    });
  } else {
    audio.remote.watchAvailability(available => { setAvail(available); return undefined; }).catch(() => { btn.hidden = true; });
    audio.remote.addEventListener("connecting", () => setOn(true));
    audio.remote.addEventListener("connect", () => setOn(true));
    audio.remote.addEventListener("disconnect", () => setOn(false));
    btn.addEventListener("click", async () => {
      if (audio.remote.state === "connected" || audio.remote.state === "connecting") {   // already casting: this ends the session
        try { audio.disableRemotePlayback = true; audio.disableRemotePlayback = false; } catch (e) { /* ignore */ }
        return;
      }
      if (!(await ready())) return;
      try { await audio.remote.prompt(); } catch (e) { if (audio.remote.state !== "connected") setOn(false); }
    });
  }
})();


// ---------- song metadata: one chip per item, never split mid-item ----------
// Used by the player card (desktop, TV, mobile) and the Library rows.
function songChip(emo, text, kind) {
  const c = document.createElement("span");
  c.className = "h-tag" + (kind ? " h-tag-" + kind : "");
  if (emo) { const e = document.createElement("span"); e.setAttribute("aria-hidden", "true"); e.textContent = emo; c.append(e); }
  c.append(document.createTextNode(text));
  return c;
}
function fillSongTags(box, t, opt) {
  opt = opt || {};
  box.replaceChildren();
  for (const g of String(t.genre || "").split(/\s*\+\s*/).map(x => x.trim()).filter(Boolean)) box.append(songChip(genreEmoji(g), g, "genre"));
  if (t.mood) box.append(songChip(moodIcon(t.mood), t.mood, "mood"));
  if (opt.player) {
    if (t.bpm) box.append(songChip("", t.bpm + " BPM", "bpm"));
    if (t.key) box.append(songChip("", t.key, "key"));
  }
  if (t.instrumental) box.append(songChip("", "Instrumental", "instrumental"));
  if (opt.player && t.source === "replay") box.append(songChip("", "From your library", "source"));
}
function paintSongMeta(box, t, opt) {
  box.classList.add("song-meta", "h-tags");
  fillSongTags(box, t, opt);
}

// ---------- player title: one line ----------
// Desktop and TV: shrink to fit (down to 75% of the base size), then a slow marquee if it still doesn't fit.
// Reduced motion: a clean ellipsis instead of the marquee. Phones keep their wrapping title.
const titleMQ = matchMedia("(min-width: 901px)");
function titleOneLine() { return titleMQ.matches || document.documentElement.dataset.ui === "tv"; }
function setTitle(text) {
  const h1 = $("#title");
  let inner = h1.querySelector(".t-in");
  if (!inner) { inner = document.createElement("span"); inner.className = "t-in"; h1.replaceChildren(inner); }
  if (inner.textContent !== text) inner.textContent = text;
  fitTitle();
}
function fitTitle() {
  const h1 = $("#title");
  const inner = h1.querySelector(".t-in");
  if (!inner) { const txt = h1.textContent; h1.replaceChildren(); const s = document.createElement("span"); s.className = "t-in"; s.textContent = txt; h1.append(s); return fitTitle(); }
  h1.classList.remove("is-marquee", "is-ellipsis");
  h1.style.removeProperty("--t-scale");
  inner.style.removeProperty("transform");
  if (inner._mq) { inner._mq.cancel(); inner._mq = null; }
  if (!titleOneLine()) { h1.classList.remove("one-line"); return; }
  h1.classList.add("one-line");
  const avail = h1.clientWidth;
  const need = inner.scrollWidth;
  if (!avail || need <= avail + 1) return;
  const scale = Math.max(0.75, avail / need);
  h1.style.setProperty("--t-scale", scale.toFixed(3));
  const need2 = inner.scrollWidth * 1;   // scrollWidth is untransformed layout width
  if (need2 * scale <= avail + 1) return;
  if (matchMedia("(prefers-reduced-motion: reduce)").matches) { h1.classList.add("is-ellipsis"); return; }
  const over = Math.ceil(need2 * scale - avail);
  h1.classList.add("is-marquee");
  inner.style.setProperty("--t-shift", -over + "px");
  const travel = Math.max(3, over / 28);            // gentle: about 28 px a second
  const total = 2 + travel + 2 + travel;            // pause, scroll, pause, scroll back
  // pause 2 s, glide to the end, pause 2 s, glide back, loop
  const end = "translateX(" + (-over) + "px)", ease = "ease-in-out";
  inner._mq = inner.animate([
    { transform: "translateX(0)", offset: 0, easing: ease },
    { transform: "translateX(0)", offset: 2 / total, easing: ease },
    { transform: end, offset: (2 + travel) / total },
    { transform: end, offset: (4 + travel) / total, easing: ease },
    { transform: "translateX(0)", offset: 1 },
  ], { duration: total * 1000, iterations: Infinity });
}
(() => {
  const h1 = $("#title");
  if (!h1) return;
  if (window.ResizeObserver) new ResizeObserver(() => fitTitle()).observe(h1);
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(() => fitTitle());
  window.addEventListener("resize", () => fitTitle());
  new MutationObserver(() => fitTitle()).observe(document.documentElement, { attributes: true, attributeFilter: ["data-ui"] });
  titleMQ.addEventListener?.("change", () => fitTitle());
})();

/* Mobile station header: the now-playing title (and artist, only when there is comfortable room)
   sits in the otherwise empty left side of the tune / theme row. Desktop and TV never show it. */
function setMobileNow(title, artist) {
  const box = $("#who-now");
  if (!box) return;
  const tEl = $("#who-now-title"), aEl = $("#who-now-artist");
  title = String(title || "").trim();
  artist = String(artist || "").trim();
  if (tEl.textContent !== title) tEl.textContent = title;
  if (aEl.textContent !== artist) aEl.textContent = artist;
  box.hidden = !title;
  box.title = title && artist ? title + " \u00b7 " + artist : title;
  fitMobileNow();
}
function fitMobileNow() {
  const box = $("#who-now");
  if (!box || box.hidden) return;
  const tEl = $("#who-now-title"), aEl = $("#who-now-artist");
  // Show the artist only if both lines fit in full; otherwise the title gets the row to itself.
  aEl.hidden = false;
  const titleFits = tEl.scrollWidth <= tEl.clientWidth + 1;
  const artistFits = !!aEl.textContent && aEl.scrollWidth <= aEl.clientWidth + 1;
  aEl.hidden = !(titleFits && artistFits);
}
window.addEventListener("resize", fitMobileNow);
if (document.fonts && document.fonts.ready) document.fonts.ready.then(fitMobileNow);
if (document.fonts && document.fonts.addEventListener) document.fonts.addEventListener("loadingdone", fitMobileNow);
if (window.ResizeObserver) {
  const whoNow = $("#who-now");
  if (whoNow) new ResizeObserver(fitMobileNow).observe(whoNow);
}
