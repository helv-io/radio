// radio.helv.io player
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const audio = new Audio();
audio.preload = "auto";
const S = { state: null, track: null, settings: { format: "mp3", vocals: true, genre: "", genres: [] }, waiting: false, started: false, tab: "tune" };

async function api(path, body) {
  const opt = body === undefined ? {} : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
  const r = await fetch(path, { credentials: "same-origin", ...opt });
  if (r.status === 401) { location.reload(); throw new Error("signed out"); }
  if (!r.ok && r.status !== 202) throw new Error((await r.text()) || r.statusText);
  return { status: r.status, data: await r.json() };
}

const when = ts => { const d = new Date(ts * 1000), now = new Date(); const time = d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" }); if (d.toDateString() === now.toDateString()) return time; const y = new Date(now - 864e5); if (d.toDateString() === y.toDateString()) return "Yesterday " + time; return d.toLocaleDateString([], { month: "short", day: "numeric" }); };
const fmt = s => { s = Math.max(0, Math.floor(s || 0)); return Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0"); };
const first = n => (n || "").split(/[\s@._-]/)[0].replace(/^./, c => c.toUpperCase());

function toast(msg) {
  const t = $("#toast"); t.textContent = msg; t.classList.add("show");
  clearTimeout(toast.t); toast.t = setTimeout(() => t.classList.remove("show"), 2600);
}

function setHue(h) {
  document.documentElement.style.setProperty("--hue", h ?? 24);
}

// ---------- playback ----------
async function next(reason) {
  if (S.track && reason === "skip") api("/api/skip", { track_id: S.track.id, position: audio.currentTime }).catch(() => {});
  const { status, data } = await api("/api/next", {});
  if (status === 202) { S.waiting = true; render(); setTimeout(() => S.waiting && S.started && next(), 4000); return; }
  S.waiting = false;
  load(data);
}

function load(t) {
  S.track = t;
  audio.src = t[S.settings.format] || t.mp3;
  audio.play().catch(() => {});
  setHue(t.hue);
  render();
  mediaSession(t);
  cacheTrack(t);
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
audio.addEventListener("play", () => { render(); beat(); });
audio.addEventListener("pause", () => { render(); beat(); });
audio.addEventListener("timeupdate", progress);
audio.addEventListener("loadedmetadata", progress);
audio.addEventListener("error", () => { if (S.track) { toast("That track wouldn't load, moving on"); setTimeout(() => next("error"), 1200); } });

async function preloadNext() {
  try {
    const { data } = await api("/api/peek");
    if (data && data.id !== S.preloaded) {
      S.preloaded = data.id;
      cacheTrack(data);                       // service worker keeps a copy
      const img = new Image(); img.src = data.cover;
      if (!navigator.serviceWorker?.controller) fetch(data[S.settings.format] || data.mp3, { credentials: "same-origin" }).catch(() => {});
    }
  } catch {}
}

function progress() {
  const d = audio.duration || S.track?.seconds || 0, c = audio.currentTime || 0;
  if (d && d - c < 25 && S.preloadFor !== S.track?.id) { S.preloadFor = S.track?.id; preloadNext(); }
  $("#bar").style.setProperty("--p", d ? (c / d) * 100 + "%" : "0%");
  $("#t-cur").textContent = fmt(c);
  $("#t-dur").textContent = fmt(d);
  if ("mediaSession" in navigator && d && isFinite(d)) {
    try { navigator.mediaSession.setPositionState({ duration: d, position: Math.min(c, d), playbackRate: 1 }); } catch {}
  }
}

function seek(e) {
  const r = $("#bar").getBoundingClientRect();
  const d = audio.duration; if (!d) return;
  audio.currentTime = Math.min(d, Math.max(0, ((e.clientX - r.left) / r.width) * d));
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
  if (nv === 1) toast("Noted. More like this.");
  if (nv === -1) { toast("Got it. Less like this."); next("skip"); }
}

async function setPref(p) {
  const { data } = await api("/api/settings", p);
  const fmtChanged = p.format && p.format !== S.settings.format;
  S.settings = data.settings;
  if (fmtChanged && S.track) { const t = audio.currentTime, playing = !audio.paused; audio.src = S.track[S.settings.format]; audio.currentTime = t; if (playing) audio.play(); }
  if (p.genres !== undefined) { const gs = S.settings.genres || []; toast(gs.length ? "Tuning to " + listWords(gs) + ". The next new song will follow." : "Back to surprise me"); }
  if (p.mood !== undefined) toast(p.mood ? "Mood set to " + p.mood.toLowerCase() + ". Maestro is on it." : "Maestro will read your mood from what you play");
  if (p.vocals !== undefined) toast(p.vocals ? "Songs with vocals from the next track" : "Instrumentals from the next track");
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
async function loadHistory() {
  const { data } = await api("/api/history");
  const list = $("#history");
  list.innerHTML = data.length ? "" : '<p class="empty">Songs you hear will show up here.</p>';
  for (const t of data) {
    const li = document.createElement("li");
    li.innerHTML = '<img alt="" loading="lazy"><div class="h-main"><b></b><span></span></div><div class="h-dl"><a class="pill" data-f="mp3">MP3</a><a class="pill" data-f="flac">FLAC</a></div>';
    $("img", li).src = t.cover;
    $("b", li).textContent = t.title;
    $("span", li).textContent = [t.rating > 0 ? "Liked" : t.rating < 0 ? "Disliked" : "", t.genre, when(t.played_at), t.source === "replay" ? "Replay" : ""].filter(Boolean).join(" · ");
    $$(".h-dl a", li).forEach(a => { a.href = "/api/tracks/" + t.id + "/download?format=" + a.dataset.f; a.setAttribute("download", ""); a.onclick = e => e.stopPropagation(); });
    li.tabIndex = 0; li.setAttribute("role", "button"); li.setAttribute("aria-label", "Play " + t.title + " again");
    const again = async () => { const { data } = await api("/api/replay", { track_id: t.id }); S.started = true; load(data); toast("Playing “" + t.title + "” again"); };
    li.onclick = again; li.onkeydown = e => { if (e.key === "Enter") again(); };
    if (S.track && S.track.id === t.id) li.classList.add("current");
    list.append(li);
  }
}

async function loadLyrics() {
  const box = $("#lyrics");
  if (!S.track) { box.innerHTML = '<p class="empty">Lyrics and the prompt appear once a song is playing.</p>'; return; }
  const { data } = await api("/api/tracks/" + S.track.id + "/tags?format=" + S.settings.format);
  let prompt = {}; try { prompt = JSON.parse(data.prompt); } catch {}
  box.innerHTML = "";
  const h = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; box.append(e); return e; };
  if (data.lyrics) {
    const ly = h("div", "lyrics-text");
    for (const block of data.lyrics.split(/\n\s*\n/)) {
      const p = document.createElement("p");
      for (const line of block.split("\n")) {
        const m = line.match(/^\[(.+?)\]$/);
        const s = document.createElement(m ? "small" : "span");
        s.textContent = m ? m[1].split(" - ")[0] : line;
        p.append(s);
      }
      ly.append(p);
    }
  } else h("p", "empty", "Instrumental, no lyrics.");
  const det = h("details", "prompt");
  const sum = document.createElement("summary"); sum.textContent = "Show the prompt"; det.append(sum);
  const dl = document.createElement("dl"); det.append(dl);
  const row = (k, v) => { if (!v) return; const dt = document.createElement("dt"); dt.textContent = k; const dd = document.createElement("dd"); dd.textContent = v; dl.append(dt, dd); };
  row("Caption", prompt.caption);
  row("Written by", prompt.composer);
  row("Rendered on", prompt.ace?.node && (prompt.ace.node + (prompt.ace.gen_seconds ? " in " + Math.round(prompt.ace.gen_seconds) + "s" : "")));
  row("Plan", prompt.ace?.plan && [prompt.ace.plan.bpm && prompt.ace.plan.bpm + " BPM", prompt.ace.plan.keyscale, prompt.ace.plan.timesignature && prompt.ace.plan.timesignature + "/4"].filter(Boolean).join(" · "));
  row("What OpenBot knew about you", prompt.listener_brief);
  const raw = document.createElement("pre"); raw.textContent = data.prompt; 
  const rawd = document.createElement("details"); const rs = document.createElement("summary"); rs.textContent = "Raw, as stored in the " + data.source; rawd.append(rs, raw); det.append(rawd);
}

function showTab(tab) {
  S.tab = tab;
  $$(".tabs button").forEach(b => b.setAttribute("aria-selected", b.dataset.tab === tab));
  $$(".panel").forEach(p => p.hidden = p.id !== "p-" + tab);
  if (tab === "history") loadHistory();
  if (tab === "lyrics") loadLyrics();
}

// ---------- render ----------
const IDEAS = ["rainy-day bossa nova", "more upbeat", "a song about the beach", "slow and acoustic", "something to dance to in the kitchen"];
function renderSteers() {
  const box = $("#steer-recent"); box.innerHTML = "";
  const recent = (S.steers || []).slice(0, 4);
  const list = recent.length ? recent : IDEAS.slice(0, 4);
  const label = document.createElement("span"); label.className = "chips-label"; label.textContent = recent.length ? "Again:" : "Ideas:"; box.append(label);
  for (const s of list) {
    const b = document.createElement("button"); b.className = "chip ghost"; b.type = "button"; b.textContent = s;
    b.onclick = () => steer(s); box.append(b);
  }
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

const GENRE_SVG = {
  "pop": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"1.9\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><rect x=\"9\" y=\"2.5\" width=\"6\" height=\"11\" rx=\"3\"/><path d=\"M5.5 11a6.5 6.5 0 0 0 13 0M12 17.5v4M8.5 21.5h7\"/></svg>",
  "indie": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"1.9\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><path d=\"M12 21c0-5 1.5-9 5.5-12.5\"/><path d=\"M12 14c-3.5 0-6-2.2-6.5-6 4-.3 6.3 1.8 6.5 6z\"/><path d=\"M13 10.5c.3-3.6 2.6-5.8 6.5-5.5-.3 3.8-2.6 5.8-6.5 5.5z\"/></svg>",
  "lofi": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"1.9\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><path d=\"M4 14v-2a8 8 0 0 1 16 0v2\"/><rect x=\"3\" y=\"13.5\" width=\"4.5\" height=\"7\" rx=\"2\"/><rect x=\"16.5\" y=\"13.5\" width=\"4.5\" height=\"7\" rx=\"2\"/></svg>",
  "jazz": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"1.9\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><path d=\"M9 3.5h5l-1.2 3H10z\"/><path d=\"M10.5 6.5c-.3 4 .2 7.5-2.5 10.5a3.6 3.6 0 1 0 6.3 1.2c.6-4-.8-8-.6-11.7\"/><circle cx=\"12\" cy=\"10\" r=\".6\"/><circle cx=\"12.3\" cy=\"13\" r=\".6\"/></svg>",
  "soul": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"1.9\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><path d=\"M12 20.5S3.5 15.4 3.5 9.4A4.4 4.4 0 0 1 12 7.6a4.4 4.4 0 0 1 8.5 1.8c0 6-8.5 11.1-8.5 11.1z\"/></svg>",
  "hiphop": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"1.9\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><rect x=\"6\" y=\"9\" width=\"2.6\" height=\"6\" rx=\"1.3\"/><rect x=\"10.7\" y=\"4.5\" width=\"2.6\" height=\"15\" rx=\"1.3\"/><rect x=\"15.4\" y=\"7\" width=\"2.6\" height=\"10\" rx=\"1.3\"/></svg>",
  "electronic": "<svg viewBox=\"0 0 24 24\" fill=\"currentColor\"><rect x=\"3\" y=\"13\" width=\"3.4\" height=\"7\" rx=\"1.2\"/><rect x=\"7.9\" y=\"8\" width=\"3.4\" height=\"12\" rx=\"1.2\"/><rect x=\"12.8\" y=\"4\" width=\"3.4\" height=\"16\" rx=\"1.2\"/><rect x=\"17.6\" y=\"10\" width=\"3.4\" height=\"10\" rx=\"1.2\"/></svg>",
  "house": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"1.9\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><circle cx=\"12\" cy=\"12\" r=\"9\"/><path d=\"M12 3a13 13 0 0 0 0 18M12 3a13 13 0 0 1 0 18M3.3 9.5h17.4M3.3 14.5h17.4\"/></svg>",
  "synth": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"1.9\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><path d=\"M3 18.5h18\"/><path d=\"M6.5 18.5a5.5 5.5 0 0 1 11 0\"/><path d=\"M12 3.5v3M4.5 7l2 2M19.5 7l-2 2\"/></svg>",
  "rock": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"1.9\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><circle cx=\"8\" cy=\"16\" r=\"4.5\"/><path d=\"M11.2 12.8 19 5l1.5 1.5-1.3 1.3 1.3 1.3-2 2-1.3-1.3-2.8 2.8\"/><circle cx=\"8\" cy=\"16\" r=\"1\"/></svg>",
  "folk": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"1.9\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><circle cx=\"12\" cy=\"15\" r=\"5.5\"/><path d=\"M12 9.5V3M9.8 3h4.4\"/><circle cx=\"12\" cy=\"15\" r=\"1.6\"/></svg>",
  "country": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"1.9\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><path d=\"M3 10.5c3 0 4.5-1.5 5-4 .3-1.5 1.5-2.5 4-2.5s3.7 1 4 2.5c.5 2.5 2 4 5 4-1.5 1.2-3.5 1.3-5 .8H8c-1.5.5-3.5.4-5-.8z\"/><path d=\"M7.5 11.2c0 2 2 3 4.5 3s4.5-1 4.5-3\"/></svg>",
  "tropical": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"1.9\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><path d=\"M12 21c0-6 .5-10 2-13\"/><path d=\"M14 8C11 5.5 7.5 6 5.5 8.5c2.5-.8 4.5-.3 6 .8M14 8c1-3.5 4-5 7-4.3-2.3 1-3.8 2.6-4.5 4.6M14 8c3-.8 6 .3 7.5 2.8-2.4-1-4.6-.8-6.3.3\"/></svg>",
  "latin": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"1.9\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><path d=\"M9 18V5.5l10-2V16\"/><circle cx=\"6.5\" cy=\"18\" r=\"2.5\"/><circle cx=\"16.5\" cy=\"16\" r=\"2.5\"/></svg>",
  "funk": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"1.9\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><path d=\"M9 18V5.5l10-2V16\"/><circle cx=\"6.5\" cy=\"18\" r=\"2.5\"/><circle cx=\"16.5\" cy=\"16\" r=\"2.5\"/></svg>",
  "blues": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"1.9\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><path d=\"M9 18V5.5l10-2V16\"/><circle cx=\"6.5\" cy=\"18\" r=\"2.5\"/><circle cx=\"16.5\" cy=\"16\" r=\"2.5\"/></svg>",
  "classical": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"1.9\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><path d=\"M9 18V5.5l10-2V16\"/><circle cx=\"6.5\" cy=\"18\" r=\"2.5\"/><circle cx=\"16.5\" cy=\"16\" r=\"2.5\"/></svg>",
  "ambient": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"1.9\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><path d=\"M7 18h10a4 4 0 0 0 .6-7.95A5.5 5.5 0 0 0 7 8.6 4.7 4.7 0 0 0 7 18z\"/></svg>",
  "cinema": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"1.9\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><rect x=\"3\" y=\"5\" width=\"18\" height=\"14\" rx=\"2.5\"/><path d=\"M3 9.5h18M3 14.5h18M8 5v14M16 5v14\"/></svg>",
  "metal": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"1.9\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><path d=\"M13.5 2.5 5 13.5h6l-1 8 8.5-11h-6z\"/></svg>",
  "tape": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"1.9\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><rect x=\"2.5\" y=\"6\" width=\"19\" height=\"12\" rx=\"2\"/><circle cx=\"8.5\" cy=\"12\" r=\"2\"/><circle cx=\"15.5\" cy=\"12\" r=\"2\"/><path d=\"M8.5 12h7\"/></svg>",
  "disc": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"1.9\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><circle cx=\"12\" cy=\"12\" r=\"9\"/><circle cx=\"12\" cy=\"12\" r=\"2.2\"/></svg>",
  "kids": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"1.9\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><path d=\"M12 3.5l2.6 5.4 5.9.8-4.3 4.1 1.1 5.9L12 16.9l-5.3 2.8 1.1-5.9L3.5 9.7l5.9-.8z\"/></svg>",
  "piano": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"1.9\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><rect x=\"3\" y=\"5\" width=\"18\" height=\"14\" rx=\"2\"/><path d=\"M8 5v8M12 5v8M16 5v8\"/></svg>",
  "drums": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"1.9\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><ellipse cx=\"12\" cy=\"7.5\" rx=\"8\" ry=\"3\"/><path d=\"M4 7.5v9c0 1.7 3.6 3 8 3s8-1.3 8-3v-9\"/></svg>"
};
const GENRE_KIND = {
  "pop": "pop", "indie": "indie", "lo-fi": "lofi", "lofi": "lofi", "jazz": "jazz", "soul": "soul", "soul & r&b": "soul",
  "r&b": "soul", "rnb": "soul", "hip-hop": "hiphop", "hip hop": "hiphop", "rap": "hiphop", "electronic": "electronic", "edm": "electronic",
  "house": "house", "synthwave": "synth", "synth": "synth", "rock": "rock", "folk": "folk", "folk & acoustic": "folk",
  "acoustic": "folk", "country": "country", "bossa nova": "tropical", "bossa": "tropical", "mpb": "tropical", "latin": "latin",
  "reggae": "drums", "funk": "funk", "blues": "blues", "classical": "classical", "ambient": "ambient", "cinematic": "cinema",
  "metal": "metal", "80s": "tape", "90s": "disc", "kids": "kids", "piano": "piano", "drums": "drums",
};
const SURPRISE_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="3.5" y="3.5" width="17" height="17" rx="4"/><circle cx="8.5" cy="8.5" r="1.2" fill="currentColor"/><circle cx="15.5" cy="8.5" r="1.2" fill="currentColor"/><circle cx="12" cy="12" r="1.2" fill="currentColor"/><circle cx="8.5" cy="15.5" r="1.2" fill="currentColor"/><circle cx="15.5" cy="15.5" r="1.2" fill="currentColor"/></svg>';
function genreIcon(g) {
  const k = g.trim().toLowerCase();
  if (GENRE_KIND[k]) return GENRE_SVG[GENRE_KIND[k]];
  for (const key of Object.keys(GENRE_KIND)) if (key.length > 2 && k.includes(key)) return GENRE_SVG[GENRE_KIND[key]];
  return GENRE_SVG.electronic === undefined ? "" : "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"1.9\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><path d=\"M9 18V5.5l10-2V16\"/><circle cx=\"6.5\" cy=\"18\" r=\"2.5\"/><circle cx=\"16.5\" cy=\"16\" r=\"2.5\"/></svg>";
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
    b.firstChild.innerHTML = g ? genreIcon(g) : SURPRISE_SVG;
    b.lastChild.textContent = g || "Surprise me";
    b.onclick = () => toggleGenre(g); box.append(b);
  }
}

const MOOD_SVG = {
  "auto": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"1.9\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><path d=\"M12 3.5l1.8 4.7 4.7 1.8-4.7 1.8L12 16.5l-1.8-4.7L5.5 10l4.7-1.8z\"/><path d=\"M18.5 16.5l.7 1.8 1.8.7-1.8.7-.7 1.8-.7-1.8-1.8-.7 1.8-.7z\"/></svg>",
  "chill": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"1.9\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><path d=\"M5 19C5 10 10 5 19.5 4.5 19 14 14 19 5 19z\"/><path d=\"M5 19c3-4 6.5-7.5 10.5-10\"/></svg>",
  "focus": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"1.9\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><circle cx=\"12\" cy=\"12\" r=\"8.5\"/><circle cx=\"12\" cy=\"12\" r=\"4.8\"/><circle cx=\"12\" cy=\"12\" r=\"1.3\" fill=\"currentColor\"/></svg>",
  "happy": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"1.9\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><circle cx=\"12\" cy=\"12\" r=\"4.2\"/><path d=\"M12 2.5v2.3M12 19.2v2.3M2.5 12h2.3M19.2 12h2.3M5.3 5.3l1.6 1.6M17.1 17.1l1.6 1.6M5.3 18.7l1.6-1.6M17.1 6.9l1.6-1.6\"/></svg>",
  "hype": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"1.9\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><path d=\"M13.5 2.5 5 13.5h6l-1 8 8.5-11h-6z\"/></svg>",
  "cozy": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"1.9\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><path d=\"M4.5 10h12v5.5a4.5 4.5 0 0 1-4.5 4.5H9a4.5 4.5 0 0 1-4.5-4.5z\"/><path d=\"M16.5 11.5H18a2.5 2.5 0 0 1 0 5h-1.7\"/><path d=\"M8 6.5c0-1 .8-1.3.8-2.3M12 6.5c0-1 .8-1.3.8-2.3\"/></svg>",
  "melancholy": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"1.9\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><path d=\"M7 15.5h10a4 4 0 0 0 .6-7.95A5.5 5.5 0 0 0 7 6.1a4.7 4.7 0 0 0 0 9.4z\"/><path d=\"M8.5 18.5l-.7 2M12 18.5l-.7 2M15.5 18.5l-.7 2\"/></svg>",
  "romantic": "<svg viewBox=\"0 0 24 24\" fill=\"currentColor\"><path d=\"M12 20.5S3.5 15.4 3.5 9.4A4.4 4.4 0 0 1 12 7.6a4.4 4.4 0 0 1 8.5 1.8c0 6-8.5 11.1-8.5 11.1z\"/></svg>",
  "dreamy": "<svg viewBox=\"0 0 24 24\" fill=\"currentColor\"><path d=\"M20.5 14.2A8.5 8.5 0 0 1 9.8 3.5a8.5 8.5 0 1 0 10.7 10.7z\"/></svg>",
  "custom": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"1.9\" stroke-linecap=\"round\" stroke-linejoin=\"round\"><path d=\"M9 18V5.5l10-2V16\"/><circle cx=\"6.5\" cy=\"18\" r=\"2.5\"/><circle cx=\"16.5\" cy=\"16\" r=\"2.5\"/></svg>"
};
function renderMoods() {
  const box = $("#moods"); box.innerHTML = "";
  const all = ["", ...(S.state?.moods || [])];
  const cur = S.settings.mood || "";
  if (cur && !all.includes(cur)) all.splice(1, 0, cur);
  for (const m of all) {
    const b = document.createElement("button"); b.type = "button"; b.className = "chip";
    const icon = m ? (MOOD_SVG[m.toLowerCase()] || MOOD_SVG.custom) : MOOD_SVG.auto;
    b.innerHTML = '<span class="emo" aria-hidden="true"></span><span></span>';
    b.firstChild.innerHTML = icon; b.lastChild.textContent = m || "Read my mood";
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
    $("#title").textContent = t.title;
    $("#artist").textContent = t.artist;
    $("#meta").textContent = [t.genre, t.mood, t.bpm && t.bpm + " BPM", t.key, t.instrumental ? "Instrumental" : null, t.source === "replay" ? "From your library" : null].filter(Boolean).join(" · ");
    $("#like").setAttribute("aria-pressed", t.rating === 1);
    $("#dislike").setAttribute("aria-pressed", t.rating === -1);
    $("#dl-mp3").href = "/api/tracks/" + t.id + "/download?format=mp3";
    $("#dl-flac").href = "/api/tracks/" + t.id + "/download?format=flac";
  } else {
    $("#title").textContent = S.started ? "Warming up the studio" : "Your own radio station";
    $("#art").src = "/static/icons/placeholder.png";
    $("#artist").textContent = "";
    $("#meta").textContent = S.started ? "Writing and recording your first song. This takes a couple of minutes the first time." : "Original songs written and recorded for you, shaped by what you like.";
  }
  $$('[data-vocals]').forEach(b => b.setAttribute("aria-pressed", String(b.dataset.vocals === "1") === String(!!S.settings.vocals)));
  $$('[data-format]').forEach(b => b.setAttribute("aria-pressed", b.dataset.format === S.settings.format));
  renderGenres();
  renderMoods();
  renderStatus();
}

function renderStatus() {
  const st = S.state; if (!st) return;
  const box = $("#status");
  const parts = [];
  for (const m of st.making || []) parts.push((m.stage === "composing" ? "Writing " : "Recording ") + (m.title ? "“" + m.title + "”" : "a new song") + " on " + m.node);
  if (S.waiting && !S.track && !parts.length) parts.push("Maestro is writing your first song");
  if (!parts.length) parts.push(st.upcoming ? "Next song is ready" : (st.active ? "Lining up the next song" : "Paused. New songs are made while you listen."));
  box.textContent = parts.join(" · ");
  box.className = "status " + ((st.making || []).length ? "busy" : st.upcoming ? "ready" : "idle");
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
    if (S.loadedSettings) { S.settings.mood_read = data.settings.mood_read; S.settings.mood_reason = data.settings.mood_reason; }
    if (!S.loadedSettings) {
      S.settings = data.settings; S.loadedSettings = true;
      if (!S.track && data.current) { S.track = data.current; audio.src = data.current[S.settings.format] || data.current.mp3; setHue(data.current.hue); mediaSession(data.current); if (S.tab === "lyrics") loadLyrics(); }
    }
    render();
  } catch (e) { console.warn(e); }
}

// ---------- wire up ----------
function init() {
  $("#play").onclick = () => togglePlay();
  $("#skip").onclick = () => next("skip");
  $("#like").onclick = () => rate(1);
  $("#dislike").onclick = () => rate(-1);
  $("#bar").addEventListener("click", seek);
  $$('[data-vocals]').forEach(b => b.onclick = () => setPref({ vocals: b.dataset.vocals === "1" }));
  $$('[data-format]').forEach(b => b.onclick = () => setPref({ format: b.dataset.format }));
  $$(".tabs button").forEach(b => b.onclick = () => showTab(b.dataset.tab));
  $("#steer-form").onsubmit = e => { e.preventDefault(); steer($("#steer").value); };
  $("#mood-form").onsubmit = e => { e.preventDefault(); const v = $("#mood-custom").value.trim(); if (v) { setPref({ mood: v }); $("#mood-custom").value = ""; } };
  $("#genre-form").onsubmit = e => { e.preventDefault(); const typed = $("#genre-custom").value.split(/[,+&]|\s+and\s+/i).map(x => x.trim()).filter(Boolean);
    if (typed.length) { const cur = pickedGenres(); setPref({ genres: [...cur, ...typed.filter(t => !cur.some(c => sameGenre(c, t)))] }); $("#genre-custom").value = ""; } };
  document.addEventListener("keydown", e => {
    if (e.target.closest("input,textarea")) return;
    if (e.code === "Space") { e.preventDefault(); togglePlay(); }
    if (e.key === "n" || e.key === "ArrowRight" && e.shiftKey) next("skip");
  });
  setupMediaSession();
  refresh(); loadSteers();
  setInterval(refresh, 5000);
  showTab(["lyrics", "history"].includes(location.hash.slice(1)) ? location.hash.slice(1) : "tune");
  if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});
}
init();

// ---------- theme: light / dark / system (default), remembered per browser ----------
const THEME_COLORS = { light: "#f7efe6", dark: "#1d1613" };
const darkQuery = matchMedia("(prefers-color-scheme: dark)");
function applyTheme(pref) {
  if (!["light", "dark", "system"].includes(pref)) pref = "system";
  const dark = pref === "dark" || (pref === "system" && darkQuery.matches);
  const root = document.documentElement;
  root.dataset.theme = dark ? "dark" : "light";
  root.dataset.themePref = pref;
  document.querySelector('meta[name="theme-color"]').content = dark ? THEME_COLORS.dark : THEME_COLORS.light;
  $$("[data-theme-pick]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.themePick === pref)));
}
$$("[data-theme-pick]").forEach(b => b.onclick = () => {
  try { localStorage.setItem("radio-theme", b.dataset.themePick); } catch (e) {}
  applyTheme(b.dataset.themePick);
});
darkQuery.addEventListener("change", () => applyTheme(document.documentElement.dataset.themePref || "system"));
applyTheme(document.documentElement.dataset.themePref || "system");
