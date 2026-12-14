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
    $("span", li).textContent = [t.rating > 0 ? "♥ Liked" : t.rating < 0 ? "Disliked" : "", t.genre, when(t.played_at), t.source === "replay" ? "Replay" : ""].filter(Boolean).join(" · ");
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

const GENRE_EMOJI = {
  "pop": "🎤", "indie": "🌼", "lo-fi": "🎧", "lofi": "🎧", "jazz": "🎷", "soul": "🎙️", "soul & r&b": "🎙️",
  "r&b": "🎙️", "rnb": "🎙️", "hip-hop": "🧢", "hip hop": "🧢", "rap": "🧢", "electronic": "🎛️", "edm": "🎛️",
  "house": "🪩", "synthwave": "🌆", "synth": "🌆", "rock": "🎸", "folk": "🪕", "folk & acoustic": "🪕",
  "acoustic": "🪕", "country": "🤠", "bossa nova": "🌴", "bossa": "🌴", "mpb": "🇧🇷", "latin": "💃",
  "reggae": "🌴", "funk": "🕺", "blues": "🎺", "classical": "🎻", "ambient": "🌫️", "cinematic": "🎬",
  "metal": "🤘", "80s": "📼", "90s": "💿", "kids": "🧸", "piano": "🎹", "drums": "🥁",
};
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

const MOOD_ICONS = { Chill: "🌿", Focus: "🎯", Happy: "☀️", Hype: "🔥", Cozy: "☕", Melancholy: "🌧️", Romantic: "💗", Dreamy: "🌙" };
function renderMoods() {
  const box = $("#moods"); box.innerHTML = "";
  const all = ["", ...(S.state?.moods || [])];
  const cur = S.settings.mood || "";
  if (cur && !all.includes(cur)) all.splice(1, 0, cur);
  for (const m of all) {
    const b = document.createElement("button"); b.type = "button"; b.className = "chip";
    const icon = m ? (MOOD_ICONS[m] || "✨") : "🪄";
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
