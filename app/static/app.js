// radio.helv.io player
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const audio = new Audio();
audio.preload = "auto";
const S = { state: null, track: null, back: [], settings: { format: "mp3", vocals: true, genre: "", genres: [] }, waiting: false, started: false, tab: "tune",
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
async function next(reason) {
  if (S.track && reason === "skip") api("/api/skip", { track_id: S.track.id, position: audio.currentTime }).catch(() => {});
  const { status, data } = await api("/api/next", {});
  if (status === 202) { S.waiting = true; render(); setTimeout(() => S.waiting && S.started && next(), 4000); return; }
  S.waiting = false;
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
  audio.src = t[S.settings.format] || t.mp3;
  audio.play().catch(() => {});
  setHue(t.hue);
  render();
  if (S.tab === "library" && S.lib) paintLibrary();
  if (S.tab === "history" && S.plays) paintHistory();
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
audio.addEventListener("play", () => { render(); beat(); tickLyrics(); });
audio.addEventListener("pause", () => { render(); beat(); tickLyrics(); });
audio.addEventListener("timeupdate", () => { progress(); tickLyrics(); });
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
  if (fmtChanged && S.track) { const t = audio.currentTime, playing = !audio.paused; audio.src = S.track[S.settings.format]; audio.currentTime = t; if (playing) audio.play(); }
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
    pair: (lo, hi) => lo === hi ? lo + " BPM" : lo + " – " + hi + " BPM",
    same: v => "Everything sits around " + v + " BPM",
    voice: v => v + " BPM",
    get: () => S.libFilters.bpm, set: v => { S.libFilters.bpm = v; },
  });
  bindRange($("#lib-dur"), {
    min: sec && sec.min, max: sec && sec.max, step: 5, value: S.libFilters.dur, aria: "duration",
    any: "Any length",
    pair: (lo, hi) => lo === hi ? fmt(lo) : fmt(lo) + " – " + fmt(hi),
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

function libraryRow(t) {
  const li = document.createElement("li");
  li.innerHTML = '<img alt="" loading="lazy"><div class="h-main"><div class="h-title"><b></b><span class="h-dur"></span></div><div class="h-tags"></div><div class="h-meta"></div></div><div class="h-dl"><a class="pill" data-f="mp3">MP3</a><a class="pill" data-f="flac">FLAC</a><button type="button" class="share-btn"><svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="18" cy="5.5" r="3"/><circle cx="6" cy="12" r="3"/><circle cx="18" cy="18.5" r="3"/><path d="M6.43 12.79 18.43 6.29 17.57 4.71 5.57 11.21zM5.57 12.79l12 6.5.86-1.58-12-6.5z"/></svg></button><button type="button" class="remove"><svg viewBox="0 0 24 24" aria-hidden="true"><path fill-rule="evenodd" d="M9 3.25h6c.4 0 .75.3.75.7V5.5h3.5c.55 0 1 .45 1 1s-.45 1-1 1h-.45l-.7 11.05A2.25 2.25 0 0 1 15.86 20.75H8.14a2.25 2.25 0 0 1-2.24-2.2L5.2 7.5H4.75c-.55 0-1-.45-1-1s.45-1 1-1H8.25V3.95c0-.4.34-.7.75-.7zM10.1 10.2h1.5v6.1h-1.5zM13.4 10.2h1.5v6.1h-1.5z"/></svg></button></div>';
  $("img", li).src = t.cover;
  $("b", li).textContent = t.title;
  $(".h-dur", li).textContent = t.seconds ? fmt(t.seconds) : "";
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
  if (S.track && S.track.id === t.id) {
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
function lyricCenter(box, el) { return el.offsetTop + el.offsetHeight / 2 - box.clientHeight / 2; }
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
  const half = Math.max(1, box.clientHeight / 2), mid = box.scrollTop + half, reduce = reduceMotion();
  for (const p of lines) {
    const d = Math.max(-1, Math.min(1, (p.offsetTop + p.offsetHeight / 2 - mid) / half));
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

function renderPlainLyrics(box, h, lyrics) {
  if (!lyrics) { h("p", "empty", "Instrumental, no lyrics."); return; }
  const ly = h("div", "lyrics-text");
  for (const block of lyrics.split(/\n\s*\n/)) {
    const p = document.createElement("p");
    for (const line of block.split("\n")) {
      const m = line.match(/^\[(.+?)\]$/);
      const s = document.createElement(m ? "small" : "span");
      s.textContent = m ? m[1].split(" - ")[0] : line;
      p.append(s);
    }
    ly.append(p);
  }
}

async function loadLyrics() {
  const box = $("#lyrics");
  stopLyricClock();
  S.lyricLines = null;
  if (!S.track) { box.innerHTML = '<p class="empty">Lyrics and the prompt appear once a song is playing.</p>'; return; }
  const id = S.track.id;
  const token = ++lyricToken;
  const [{ data }, lrcText] = await Promise.all([
    api("/api/tracks/" + id + "/tags?format=" + S.settings.format),
    fetchLrc(id),
  ]);
  if (token !== lyricToken || !S.track || S.track.id !== id) return;
  let prompt = {}; try { prompt = JSON.parse(data.prompt); } catch {}
  box.innerHTML = "";
  const h = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; box.append(e); return e; };
  const lines = parseLrc(lrcText);
  if (lines.length) {
    S.lyricLines = lines;
    const ly = h("div", "lyrics-sync");
    ly.setAttribute("aria-live", "off");
    lines.forEach((line, n) => {
      const p = document.createElement("p");
      p.dataset.i = String(n);
      p.textContent = line.text;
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
  } else renderPlainLyrics(box, h, data.lyrics);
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

function tabNames() {
  return new Set($$(".tabs button").map(b => b.dataset.tab).filter(Boolean));
}

function tabFromHash() {
  const name = decodeURIComponent(location.hash.replace(/^#/, ""));
  return tabNames().has(name) ? name : "tune";
}

function showTab(tab) {
  if (!tabNames().has(tab)) tab = "tune";
  const next = "#" + tab;
  if (location.hash !== next) history.replaceState(null, "", next);
  if (S.tab === tab && $$(".tabs button").some(b => b.dataset.tab === tab && b.getAttribute("aria-selected") === "true")) return;
  S.tab = tab;
  $$(".tabs button").forEach(b => b.setAttribute("aria-selected", b.dataset.tab === tab));
  $$(".panel").forEach(p => p.hidden = p.id !== "p-" + tab);
  if (tab !== "lyrics") stopLyricClock();
  if (tab === "library") { startLibrary(); loadGuest(); }
  if (tab === "history") startHistory();
  if (tab === "lyrics") loadLyrics();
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
    paintSongMeta($("#meta"), t, { player: true });
    $("#like").setAttribute("aria-pressed", t.rating === 1);
    $("#dislike").setAttribute("aria-pressed", t.rating === -1);
    $("#dl-mp3").href = "/api/tracks/" + t.id + "/download?format=mp3";
    $("#dl-flac").href = "/api/tracks/" + t.id + "/download?format=flac";
  } else {
    setTitle(S.started ? "Warming up the studio" : "Your own radio station");
    $("#art").src = "/static/icons/placeholder.png";
    $("#artist").textContent = "";
    const meta = $("#meta"); meta.classList.remove("song-meta"); meta.replaceChildren(document.createTextNode(S.started ? "Writing and recording your first song. This takes a couple of minutes the first time." : "Original songs written and recorded for you, shaped by what you like."));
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
  renderStudioOffline(st);
}

async function refresh() {
  try {
    const { data } = await api("/api/state");
    S.state = data;
    maybeAutoResumeBrowserWorker(data);
    if (S.loadedSettings) { S.settings.mood_read = data.settings.mood_read; S.settings.mood_reason = data.settings.mood_reason; }
    if (!S.loadedSettings) {
      S.settings = data.settings; S.loadedSettings = true;
      if (!S.track && data.current) { S.track = data.current; audio.src = data.current[S.settings.format] || data.current.mp3; setHue(data.current.hue); mediaSession(data.current); if (S.tab === "lyrics") loadLyrics(); }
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

function openSettings(focusSelector) {
  openModal("settings", { title: "Your station", go: "Done" });
  loadTickets();
  loadInvites();
  refreshBrowserWorkerUi();
  if (focusSelector) {
    const el = $(focusSelector);
    if (el && typeof el.scrollIntoView === "function") el.scrollIntoView({ behavior: "smooth", block: "center" });
  }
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
  li.innerHTML = '<img alt="" loading="lazy"><div class="h-main"><div class="h-title"><b></b><span class="h-dur"></span></div><div class="h-meta"></div></div><div class="h-dl"><a class="pill" data-f="mp3">MP3</a><a class="pill" data-f="flac">FLAC</a></div>';
  $("img", li).src = t.cover || "/static/icons/placeholder.png";
  $("b", li).textContent = t.title;
  $(".h-dur", li).textContent = t.seconds ? fmt(t.seconds) : "";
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

// ---------- wire up ----------
function init() {
  $("#play").onclick = () => togglePlay();
  $("#prev").onclick = () => previous();
  $("#skip").onclick = () => next("skip");
  $("#like").onclick = () => rate(1);
  $("#dislike").onclick = () => rate(-1);
  $("#share").onclick = () => shareTrack(S.track);
  $("#bar").addEventListener("click", seek);
  $$('[data-vocals]').forEach(b => b.onclick = () => setPref({ vocals: b.dataset.vocals === "1" }));
  $$('[data-format]').forEach(b => b.onclick = () => setPref({ format: b.dataset.format }));
  $$(".tabs button").forEach(b => b.onclick = () => showTab(b.dataset.tab));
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
  const bwToggle = $("#bw-toggle");
  if (bwToggle) bwToggle.onclick = () => toggleBrowserWorker();
  const offlineBw = $("#studio-offline-bw");
  if (offlineBw) offlineBw.onclick = () => openSettings("#browser-worker-ask");
  $("#ticket-new").onclick = () => newTicket();
  for (const b of $$(".invite-new button")) b.onclick = () => newInvite(Number(b.dataset.days));
  $("#status").onclick = () => { if (document.documentElement.dataset.ui !== "tv") openJob(); };
  $("#library-search").onsubmit = e => { e.preventDefault(); $("#library-q").blur(); };
  $("#library-q").addEventListener("input", () => { syncFilterChrome(); queueLibrary(); });
  $("#library-sort").onchange = () => { S.libSort = $("#library-sort").value; restartLibrary(); };
  $("#filters-toggle").onclick = () => setFiltersOpen($("#library-filters").hidden);
  $("#filters-clear").onclick = () => clearLibraryFilters();
  $$("#p-library [data-voice]").forEach(b => b.onclick = () => { S.libFilters.voice = b.dataset.voice; syncFilterChrome(); restartLibrary(); });
  $$("#p-library [data-rate]").forEach(b => b.onclick = () => { S.libFilters.rating = b.dataset.rate; syncFilterChrome(); restartLibrary(); });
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
      const typing = e.target.closest && e.target.closest("input, textarea, .tickets button, #ticket-new, #bw-toggle, #browser-worker-ask button, #browser-worker-ask input, .invite-new button, a.signout");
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
  showTab(tabFromHash());
  window.addEventListener("hashchange", () => showTab(tabFromHash()));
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


// ---------- opt-in WebGPU Browser Worker & Model Management ----------
const BW_PREF_KEY = "radio-browser-worker";
const BW_STAGES_KEY = "radio-browser-worker-stages";
const BW_LOCAL_KEY = "radio-browser-worker-local-only";
const BW_MODEL_META = [
  { key: "text", title: "Maestro · Text", approx: "~2.5 GB", required: false },
  { key: "audio", title: "ACE-Step · Audio", approx: "~10.8 GB", required: true },
  { key: "art", title: "Qwen-Image · Art", approx: "~9.3 GB", required: false },
  { key: "align", title: "Whisper · Sync", approx: "~1.6 GB", required: false },
];

const BW = {
  mod: null,
  instance: null,
  autoTried: false,
  checked: false,
  supported: false,
  reason: "",
  state: { phase: "idle", label: "Off", progress: null, error: "", ready: false },
  models: {},
  storage: null,
  confirmDelete: "",
  confirmTimer: 0,
};

function isDesktopWebGpuEnv() {
  if (document.documentElement.dataset.ui === "tv") return false;
  const ua = navigator.userAgent || "";
  if (/Mobile|iPhone|iPad|iPod|Android/i.test(ua)) return false;
  try { if (matchMedia("(pointer: coarse)").matches) return false; } catch {}
  return typeof navigator !== "undefined" && !!navigator.gpu;
}

function getBwOptInPref() {
  try { return localStorage.getItem(BW_PREF_KEY) === "1"; } catch { return false; }
}

function setBwOptInPref(on) {
  try { localStorage.setItem(BW_PREF_KEY, on ? "1" : "0"); } catch {}
}

function getBwStages() {
  try {
    const raw = JSON.parse(localStorage.getItem(BW_STAGES_KEY) || "{}");
    return { text: raw.text !== false, audio: true, art: raw.art !== false, align: raw.align !== false };
  } catch {
    return { text: true, audio: true, art: true, align: true };
  }
}

function getBwLocalOnly() {
  try { return localStorage.getItem(BW_LOCAL_KEY) === "1"; } catch { return false; }
}

function setBwLocalOnly(on) {
  try { localStorage.setItem(BW_LOCAL_KEY, on ? "1" : "0"); } catch {}
  if (on) setBwStages({ text: true, audio: true, art: true, align: true });
  if (BW.instance && BW.instance.setLocalOnly) BW.instance.setLocalOnly(on);
  paintBrowserWorkerUi();
}

function setBwStages(next) {
  const clean = { text: next.text !== false, audio: true, art: next.art !== false, align: next.align !== false };
  try { localStorage.setItem(BW_STAGES_KEY, JSON.stringify(clean)); } catch {}
  if (BW.instance) BW.instance.setStages(clean);
}

function fmtBytes(n) {
  if (!n || n <= 0) return "0 B";
  if (n >= 1e9) return (n / 1e9).toFixed(n >= 10e9 ? 1 : 2) + " GB";
  if (n >= 1e6) return (n / 1e6).toFixed(n >= 100e6 ? 0 : 1) + " MB";
  if (n >= 1e3) return Math.round(n / 1e3) + " KB";
  return n + " B";
}

function armConfirm(key) {
  clearTimeout(BW.confirmTimer);
  BW.confirmDelete = key;
  paintBrowserWorkerUi();
  BW.confirmTimer = setTimeout(() => {
    if (BW.confirmDelete === key) { BW.confirmDelete = ""; paintBrowserWorkerUi(); }
  }, 4000);
}

function clearConfirm() {
  clearTimeout(BW.confirmTimer);
  BW.confirmDelete = "";
}

async function ensureBwModule() {
  if (!BW.mod) {
    const ver = (S.state && S.state.version) ? ("?v=" + encodeURIComponent(S.state.version)) : "";
    BW.mod = await import("/static/browser-worker.js" + ver);
  }
  if (!BW.instance) {
    BW.instance = BW.mod.createBrowserWorker({
      getStages: getBwStages,
      getLocalOnly: getBwLocalOnly,
      onStatus: (st) => {
        BW.state = st;
        paintBrowserWorkerUi();
        if (S.state) renderStudioOffline(S.state);
      },
      onModels: (models) => {
        BW.models = models;
        paintBrowserWorkerUi();
      },
      onStorage: (info) => {
        BW.storage = info;
        paintBrowserWorkerUi();
      },
      onTrackReady: () => { refresh(); },
    });
  }
  return BW.instance;
}

function renderStudioOffline(st) {
  const bar = $("#studio-offline");
  if (!bar) return;
  const err = (st && st.error) || "";
  if (!err) { bar.hidden = true; return; }
  $("#studio-offline-text").textContent = err;
  const btn = $("#studio-offline-bw");
  const isOfflineMsg = /studio is offline/i.test(err);
  const running = !!(BW.instance && BW.instance.isRunning());
  if (btn) btn.hidden = !(isOfflineMsg && isDesktopWebGpuEnv() && !running);
  bar.hidden = false;
}

function paintStorageUi() {
  const box = $("#bw-storage");
  if (!box) return;
  if (!BW.supported) { box.hidden = true; const lr = $("#bw-local"); if (lr) lr.hidden = true; return; }
  box.hidden = false;
  const info = BW.storage;
  const textEl = $("#bw-storage-text");
  const persistBtn = $("#bw-persist");
  const persistedTag = $("#bw-persisted-tag");
  const bar = $("#bw-storage-bar");
  const delAll = $("#bw-del-all");
  const dlAll = $("#bw-dl-all");
  if (!info) {
    textEl.textContent = "Checking cache…";
    if (persistBtn) persistBtn.hidden = true;
    if (persistedTag) persistedTag.hidden = true;
    return;
  }
  const quotaPart = info.originQuota > 0 ? (" · " + fmtBytes(info.originUsage) + " / " + fmtBytes(info.originQuota)) : "";
  textEl.textContent = fmtBytes(info.totalModelBytes) + " cached" + quotaPart;
  if (bar && bar.firstElementChild) {
    const pct = info.originQuota > 0 ? Math.max(0, Math.min(100, (info.originUsage / info.originQuota) * 100)) : 0;
    bar.firstElementChild.style.width = pct.toFixed(1) + "%";
  }
  const canPersist = !!(navigator.storage && typeof navigator.storage.persist === "function");
  if (persistBtn) persistBtn.hidden = !canPersist || info.persisted;
  if (persistedTag) persistedTag.hidden = !info.persisted;
  const allCached = BW_MODEL_META.every(m => info.models[m.key] && info.models[m.key].cached);
  const anyCached = BW_MODEL_META.some(m => info.models[m.key] && info.models[m.key].bytes > 0);
  const anyBusy = BW_MODEL_META.some(m => {
    const rt = BW.models[m.key];
    return rt && (rt.phase === "checking" || rt.phase === "downloading" || rt.phase === "running");
  });
  if (dlAll) dlAll.disabled = allCached || anyBusy;
  if (delAll) {
    delAll.disabled = !anyCached;
    delAll.textContent = BW.confirmDelete === "__all__" ? "Confirm delete" : "Delete all";
    delAll.classList.toggle("bw-btn-confirm", BW.confirmDelete === "__all__");
  }
}

function paintModelsUi() {
  const list = $("#bw-models");
  if (!list) return;
  if (!BW.supported) { list.hidden = true; return; }
  list.hidden = false;
  const localRow = $("#bw-local");
  if (localRow) {
    localRow.hidden = false;
    const localCb = $("#bw-local-toggle");
    if (localCb) localCb.checked = getBwLocalOnly();
  }
  const stages = getBwStages();
  const storageModels = (BW.storage && BW.storage.models) || {};
  list.replaceChildren();
  for (const meta of BW_MODEL_META) {
    const rt = BW.models[meta.key] || { phase: "idle" };
    const st = storageModels[meta.key] || { bytes: 0, files: 0, cached: false };
    const row = document.createElement("div");
    row.className = "bw-model";

    const head = document.createElement("div");
    head.className = "bw-model-head";

    const label = document.createElement("label");
    label.className = "bw-model-label";
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = meta.required ? true : !!stages[meta.key];
    cb.disabled = meta.required;
    cb.onchange = () => {
      const cur = getBwStages();
      cur[meta.key] = cb.checked;
      setBwStages(cur);
    };
    const titleSpan = document.createElement("span");
    titleSpan.textContent = meta.title;
    label.append(cb, titleSpan);

    const status = document.createElement("span");
    status.className = "bw-model-status" + (rt.phase === "error" ? " is-error" : "");
    if (rt.phase === "checking") {
      status.textContent = "Checking";
    } else if (rt.phase === "downloading") {
      status.textContent = "Downloading";
    } else if (rt.phase === "running") {
      status.textContent = "Running";
    } else if (rt.phase === "loaded") {
      status.textContent = "Loaded · " + (st.bytes ? fmtBytes(st.bytes) : meta.approx);
    } else if (rt.phase === "error") {
      status.textContent = rt.error || "Error";
    } else if (st.cached) {
      status.textContent = fmtBytes(st.bytes) + " · Cached";
    } else if (st.bytes > 0) {
      status.textContent = fmtBytes(st.bytes) + " · Partial";
    } else {
      status.textContent = meta.approx + " · Not downloaded";
    }
    head.append(label, status);
    row.append(head);

    if ((rt.phase === "checking" && typeof rt.progress === "number") || rt.phase === "downloading" || rt.phase === "running") {
      const bar = document.createElement("div");
      bar.className = "bw-bar";
      const fill = document.createElement("span");
      const pct = typeof rt.progress === "number" ? Math.max(0, Math.min(100, Math.round(rt.progress * 100))) : 0;
      fill.style.width = pct + "%";
      bar.append(fill);
      row.append(bar);

      const parts = [];
      if (typeof rt.progress === "number") parts.push(pct + "%");
      if (rt.totalBytes > 0) parts.push(fmtBytes(rt.loadedBytes) + " / " + fmtBytes(rt.totalBytes));
      if (rt.speedBps > 1e5) parts.push((rt.speedBps / 1e6).toFixed(1) + " MB/s");
      if (rt.filesTotal > 0) parts.push(rt.filesDone + "/" + rt.filesTotal);
      if (rt.fileName) parts.push(rt.fileName);
      if (parts.length) {
        const prog = document.createElement("div");
        prog.className = "bw-model-prog";
        prog.textContent = parts.join(" · ");
        row.append(prog);
      }
    }

    const foot = document.createElement("div");
    foot.className = "bw-model-foot";
    const filesMeta = document.createElement("span");
    filesMeta.className = "bw-meta";
    filesMeta.textContent = st.files > 0 ? (st.files + (st.files === 1 ? " file" : " files")) : "";

    const actions = document.createElement("div");
    actions.className = "bw-model-actions";
    if (rt.phase === "checking" || rt.phase === "downloading") {
      const cancelBtn = document.createElement("button");
      cancelBtn.type = "button";
      cancelBtn.className = "pill share-pill bw-btn-sm";
      cancelBtn.textContent = "Cancel";
      cancelBtn.onclick = () => { if (BW.instance) BW.instance.cancelDownload(meta.key); };
      actions.append(cancelBtn);
    } else {
      const dlBtn = document.createElement("button");
      dlBtn.type = "button";
      dlBtn.className = "pill share-pill bw-btn-sm";
      dlBtn.textContent = st.cached ? "Verify" : "Download";
      dlBtn.disabled = rt.phase === "running";
      dlBtn.onclick = async () => {
        clearConfirm();
        const inst = await ensureBwModule();
        inst.downloadModel(meta.key, { verify: st.cached });
      };
      actions.append(dlBtn);
    }
    if (st.bytes > 0) {
      const delBtn = document.createElement("button");
      delBtn.type = "button";
      const armed = BW.confirmDelete === meta.key;
      delBtn.className = "pill share-pill bw-btn-sm" + (armed ? " bw-btn-confirm" : "");
      delBtn.textContent = armed ? "Confirm" : "Delete";
      delBtn.onclick = async () => {
        if (!armed) { armConfirm(meta.key); return; }
        clearConfirm();
        const inst = await ensureBwModule();
        await inst.deleteModel(meta.key);
      };
      actions.append(delBtn);
    }
    foot.append(filesMeta, actions);
    row.append(foot);
    list.append(row);
  }
}

function paintBrowserWorkerUi() {
  const ask = $("#browser-worker-ask");
  if (!ask) return;
  if (document.documentElement.dataset.ui === "tv") { ask.hidden = true; return; }
  ask.hidden = false;
  const statusEl = $("#bw-status");
  const btn = $("#bw-toggle");
  const bar = $("#bw-progress");
  const note = $("#bw-note");
  const running = !!(BW.instance && BW.instance.isRunning());
  if (BW.checked && !BW.supported) {
    statusEl.textContent = "Unavailable";
    statusEl.className = "bw-status";
    btn.textContent = "Enable";
    btn.disabled = true;
    bar.hidden = true;
    note.textContent = BW.reason || "Requires WebGPU";
    note.hidden = false;
    paintStorageUi();
    paintModelsUi();
    return;
  }
  btn.disabled = false;
  const st = BW.state;
  statusEl.textContent = st.label || (running ? "Ready" : "Off");
  statusEl.className = "bw-status" + (st.phase === "error" ? " is-error" : running ? " is-active" : "");
  btn.textContent = running ? "Stop" : "Enable";
  if (typeof st.progress === "number" && Number.isFinite(st.progress) && running) {
    const pct = Math.max(0, Math.min(100, Math.round(st.progress * 100)));
    bar.hidden = false;
    bar.setAttribute("aria-valuenow", String(pct));
    bar.firstElementChild.style.width = pct + "%";
  } else {
    bar.hidden = true;
  }
  note.hidden = true;
  paintStorageUi();
  paintModelsUi();
}

async function probeBwSupport() {
  if (BW.checked) return BW.supported;
  if (!isDesktopWebGpuEnv()) {
    BW.checked = true;
    BW.supported = false;
    BW.reason = "Requires desktop WebGPU";
    return false;
  }
  try {
    const adapter = await navigator.gpu.requestAdapter();
    BW.checked = true;
    BW.supported = !!adapter;
    BW.reason = adapter ? "" : "No WebGPU adapter";
  } catch {
    BW.checked = true;
    BW.supported = false;
    BW.reason = "Requires desktop WebGPU";
  }
  return BW.supported;
}

async function refreshBrowserWorkerUi() {
  if (document.documentElement.dataset.ui === "tv") return;
  const ok = await probeBwSupport();
  paintBrowserWorkerUi();
  if (ok) {
    try {
      const inst = await ensureBwModule();
      await inst.refreshStorage();
    } catch {}
  }
}

async function maybeAutoResumeBrowserWorker(stateData) {
  if (BW.autoTried) return;
  if (!stateData || !stateData.user || stateData.user === "guest") return;
  BW.autoTried = true;
  if (!getBwOptInPref()) return;
  if (document.documentElement.dataset.ui === "tv") return;
  const ok = await probeBwSupport();
  if (!ok) return;
  try {
    const inst = await ensureBwModule();
    if (!inst.isRunning()) await inst.start();
  } catch (e) {
    console.warn("Browser worker auto-resume failed:", e);
  }
}

async function toggleBrowserWorker() {
  if (document.documentElement.dataset.ui === "tv") return;
  clearConfirm();
  if (BW.instance && BW.instance.isRunning()) {
    setBwOptInPref(false);
    await BW.instance.stop();
    paintBrowserWorkerUi();
    if (S.state) renderStudioOffline(S.state);
    return;
  }
  const ok = await probeBwSupport();
  if (!ok) { paintBrowserWorkerUi(); return; }
  setBwOptInPref(true);
  BW.state = { phase: "loading", label: "Starting…", progress: null, error: "", ready: false };
  paintBrowserWorkerUi();
  try {
    const inst = await ensureBwModule();
    await inst.start();
    await inst.refreshStorage();
  } catch (e) {
    BW.state = { phase: "error", label: (e && e.message) || "Failed", progress: null, error: String(e), ready: false };
    paintBrowserWorkerUi();
  }
}

// Wire top-level storage management buttons once DOM is ready
(() => {
  const persistBtn = $("#bw-persist");
  if (persistBtn) persistBtn.onclick = async () => {
    const inst = await ensureBwModule();
    if (BW.mod) await BW.mod.requestPersistentStorage();
    await inst.refreshStorage();
  };
  const dlAll = $("#bw-dl-all");
  if (dlAll) dlAll.onclick = async () => {
    clearConfirm();
    const inst = await ensureBwModule();
    inst.downloadAll();
  };
  const localCb = $("#bw-local-toggle");
  if (localCb) localCb.onchange = () => { clearConfirm(); setBwLocalOnly(localCb.checked); };
  const delAll = $("#bw-del-all");
  if (delAll) delAll.onclick = async () => {
    if (BW.confirmDelete !== "__all__") { armConfirm("__all__"); return; }
    clearConfirm();
    const inst = await ensureBwModule();
    await inst.deleteAll();
  };
})();
