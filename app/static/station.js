// Public read-only station page (/stations/<id> for visitors). Plays only the station's existing songs.
(() => {
  const stop = e => { e.preventDefault(); };
  ["gesturestart", "gesturechange", "gestureend"].forEach(ev => document.addEventListener(ev, stop, { passive: false }));
  document.addEventListener("touchmove", e => { if (e.touches.length > 1) e.preventDefault(); }, { passive: false });
  const COLORS = { light: "#f7efe6", dark: "#1d1613" };
  const dark = matchMedia("(prefers-color-scheme: dark)");
  const ICONS = {
    system: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 2.5a9.5 9.5 0 1 1 0 19 9.5 9.5 0 0 1 0-19zm0 2v15a7.5 7.5 0 0 0 0-15z"/></svg>',
    light: '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="4.5"/><path d="M11 2.5h2v3h-2zM11 18.5h2v3h-2zM2.5 11h3v2h-3zM18.5 11h3v2h-3zM4.6 6l1.4-1.4 2.1 2.1-1.4 1.4zM15.9 17.3l1.4-1.4 2.1 2.1-1.4 1.4zM4.6 18l2.1-2.1 1.4 1.4L6 19.4zM15.9 6.7 18 4.6l1.4 1.4-2.1 2.1z"/></svg>',
    dark: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M20.3 14.6A8.5 8.5 0 0 1 9.4 3.7a.75.75 0 0 0-1-.9 9.75 9.75 0 1 0 12.8 12.8.75.75 0 0 0-.9-1z"/></svg>'
  };
  function pref() { let p = "system"; try { p = localStorage.getItem("radio-theme") || "system"; } catch (e) {} return ["light", "dark", "system"].includes(p) ? p : "system"; }
  function applyTheme(p) {
    const isDark = p === "dark" || (p === "system" && dark.matches);
    const root = document.documentElement;
    root.dataset.theme = isDark ? "dark" : "light";
    root.dataset.themePref = p;
    const m = document.querySelector('meta[name="theme-color"]');
    if (m) m.content = isDark ? COLORS.dark : COLORS.light;
    const b = document.getElementById("theme");
    if (b) { b.innerHTML = ICONS[p]; b.setAttribute("aria-label", "Theme: " + p + ". Change theme"); }
  }
  applyTheme(pref());
  dark.addEventListener("change", () => applyTheme(document.documentElement.dataset.themePref || "system"));
  const themeBtn = document.getElementById("theme");
  if (themeBtn) themeBtn.onclick = () => {
    const order = ["system", "light", "dark"];
    const next = order[(order.indexOf(document.documentElement.dataset.themePref || "system") + 1) % 3];
    try { localStorage.setItem("radio-theme", next); } catch (e) {}
    applyTheme(next);
  };
  const data = JSON.parse(document.getElementById("station-data").textContent);
  const audio = document.getElementById("audio");
  const $ = s => document.querySelector(s);
  if (!audio || !$("#play")) return;
  const tracks = data.tracks || [];
  let order = tracks.map((_, i) => i);
  let pos = -1;
  let shuffle = false;
  const fmt = s => { s = Math.max(0, Math.floor(s || 0)); return Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0"); };

  function shuffled(list) {
    const a = list.slice();
    for (let i = a.length - 1; i > 0; i--) { const j = Math.floor(Math.random() * (i + 1)); [a[i], a[j]] = [a[j], a[i]]; }
    return a;
  }

  function showLyrics(t) {
    const box = $("#lyrics");
    box.innerHTML = "";
    const text = (t.lyrics || "").trim();
    if (!text) { const p = document.createElement("p"); p.className = "empty"; p.textContent = "Instrumental, no lyrics."; box.append(p); return; }
    const src = (t.lyrics || "").split("\n");
    const dst = (t.subtitles || "").split("\n");
    const hasSubs = !!(t.subtitles || "").trim();
    let idx = 0;
    for (const block of text.split(/\n\s*\n/)) {
      const lines = block.split("\n").map(l => l.trim()).filter(Boolean);
      if (!lines.length) continue;
      const p = document.createElement("p");
      for (const l of lines) {
        while (idx < src.length && src[idx].trim() !== l && src[idx].trim() === "") idx++;
        const m = l.match(/^\[(.+)\]$/);
        const el = document.createElement(m ? "small" : "span");
        el.textContent = m ? m[1] : l;
        p.append(el);
        if (hasSubs && !m && dst[idx] && !/^\[.+\]$/.test(dst[idx].trim())) {
          const sub = document.createElement("span"); sub.className = "lyric-sub"; sub.textContent = dst[idx].trim();
          p.append(sub);
        }
        idx++;
      }
      box.append(p);
      while (idx < src.length && src[idx].trim() === "") idx++;
    }
  }

  function paintList() {
    document.querySelectorAll("#list li").forEach(li => li.classList.toggle("current", pos >= 0 && +li.dataset.i === order[pos]));
  }

  // Next-song preload: near the end of a song (75% played, or 30 s left, whichever comes first) the next song in the
  // current order is downloaded into a Blob, and the same <audio> element plays it from an object URL, so the change is
  // instant on a slow connection. Picking another song, or toggling shuffle, drops a held song that is no longer next.
  const PL = { idx: null, blobUrl: null, ctrl: null, playing: null };
  function dropPreload() {
    if (PL.ctrl) { PL.ctrl.abort(); PL.ctrl = null; }
    if (PL.blobUrl) URL.revokeObjectURL(PL.blobUrl);
    PL.blobUrl = null; PL.idx = null;
  }
  function nextIndex() { return tracks.length > 1 && pos >= 0 ? order[(pos + 1) % order.length] : null; }
  async function preloadNext() {
    if (pos < 0 || audio.paused || audio.readyState < 3 || !isFinite(audio.duration) || audio.duration <= 0) return;
    if (navigator.connection && navigator.connection.saveData) return;
    if (!(audio.currentTime / audio.duration >= 0.75 || audio.duration - audio.currentTime <= 30)) return;
    const ni = nextIndex();
    if (ni === null) return;
    if (PL.idx !== null && PL.idx !== ni) dropPreload();
    if (PL.idx === ni) return;                               // held or downloading already: never twice
    const t = tracks[ni];
    PL.idx = ni;
    if (t.cover) { const img = new Image(); img.src = t.cover; }
    const ctrl = new AbortController();
    PL.ctrl = ctrl;
    try {
      const r = await fetch(t.mp3, { signal: ctrl.signal });
      const type = (r.headers.get("content-type") || "").toLowerCase();
      if (!r.ok || !type.startsWith("audio/")) throw new Error("not audio");
      const blob = await r.blob();
      if (PL.idx !== ni || PL.ctrl !== ctrl || !blob.size) return;
      PL.blobUrl = URL.createObjectURL(blob);
    } catch (e) {
      if (!ctrl.signal.aborted && PL.idx === ni) PL.idx = null;
    } finally {
      if (PL.ctrl === ctrl) PL.ctrl = null;
    }
  }

  function playAt(n, autoplay = true) {
    if (!tracks.length) return;
    pos = (n + order.length) % order.length;   // loops through the existing songs
    const t = tracks[order[pos]];
    const wasBlob = PL.playing;
    if (PL.blobUrl && PL.idx === order[pos]) {
      audio.src = PL.playing = PL.blobUrl;
      PL.blobUrl = null; PL.idx = null;
    } else {
      dropPreload();
      PL.playing = null;
      audio.src = t.mp3;
    }
    if (wasBlob && wasBlob !== PL.playing) URL.revokeObjectURL(wasBlob);
    $("#title").textContent = t.title;
    $("#meta").textContent = [t.genre, t.mood].filter(Boolean).join(" · ");
    if (t.cover) $("#art").src = t.cover;
    showLyrics(t);
    $("#words").hidden = false;
    paintList();
    if (autoplay) audio.play().catch(() => {});
  }

  function setPlayIcon() {
    $("#play").classList.toggle("playing", !audio.paused);
    $("#play").setAttribute("aria-label", audio.paused ? "Play" : "Pause");
  }

  $("#play").onclick = () => {
    if (pos < 0) return playAt(0);
    if (audio.paused) audio.play().catch(() => {}); else audio.pause();
  };
  $("#prev").onclick = () => { if (pos < 0) return playAt(0); if (audio.currentTime > 3) { audio.currentTime = 0; return; } playAt(pos - 1); };
  $("#next").onclick = () => playAt(pos < 0 ? 0 : pos + 1);
  if ($("#next-m")) $("#next-m").onclick = () => $("#next").click();
  const more = $("#more"), menu = $("#more-menu");
  function setMenu(open) {
    if (!more || !menu) return;
    menu.hidden = !open;
    more.setAttribute("aria-expanded", open ? "true" : "false");
  }
  if (more && menu) {
    more.onclick = e => { e.stopPropagation(); setMenu(menu.hidden); };
    menu.addEventListener("click", e => {
      const item = e.target.closest("[data-more]");
      if (!item) return;
      if (item.dataset.more === "prev") $("#prev").click();
      if (item.dataset.more === "shuffle") $("#shuffle").click();
      setMenu(false);
    });
    document.addEventListener("click", e => {
      if (!menu.hidden && !(e.target.closest && e.target.closest(".more-wrap"))) setMenu(false);
    });
    document.addEventListener("keydown", e => { if (e.key === "Escape") setMenu(false); });
  }
  $("#shuffle").onclick = () => {
    shuffle = !shuffle;
    $("#shuffle").setAttribute("aria-pressed", String(shuffle));
    const cur = pos >= 0 ? order[pos] : null;
    order = shuffle ? shuffled(tracks.map((_, i) => i)) : tracks.map((_, i) => i);
    if (cur !== null) pos = order.indexOf(cur);
    if (PL.idx !== null && PL.idx !== nextIndex()) dropPreload();   // shuffle changed what comes next
    paintList();
  };
  audio.addEventListener("ended", () => playAt(pos + 1));
  audio.addEventListener("error", () => {
    const t = pos >= 0 ? tracks[order[pos]] : null;
    if (t && PL.playing && (audio.getAttribute("src") || "").startsWith("blob:")) {
      URL.revokeObjectURL(PL.playing); PL.playing = null;
      audio.src = t.mp3; audio.play().catch(() => {});
    }
  });
  audio.addEventListener("play", setPlayIcon);
  audio.addEventListener("pause", setPlayIcon);
  audio.addEventListener("timeupdate", () => {
    preloadNext();
    $("#pos").textContent = fmt(audio.currentTime);
    $("#dur").textContent = fmt(audio.duration);
    const pct = audio.duration ? (audio.currentTime / audio.duration) * 100 : 0;
    $("#bar").firstElementChild.style.width = pct + "%";
    $("#bar").setAttribute("aria-valuenow", String(Math.round(pct)));
  });
  $("#bar").onclick = e => {
    if (!audio.duration) return;
    const r = e.currentTarget.getBoundingClientRect();
    audio.currentTime = Math.max(0, Math.min(1, (e.clientX - r.left) / r.width)) * audio.duration;
  };

  const list = $("#list");
  tracks.forEach((t, i) => {
    const li = document.createElement("li");
    li.dataset.i = String(i);
    li.tabIndex = 0;
    li.setAttribute("role", "button");
    li.setAttribute("aria-label", "Play " + t.title);
    const img = document.createElement("img"); img.src = t.cover || ""; img.alt = ""; img.loading = "lazy";
    const b = document.createElement("b"); b.textContent = t.title;
    const sp = document.createElement("span"); sp.textContent = [t.genre, t.mood, t.seconds ? fmt(t.seconds) : ""].filter(Boolean).join(" · ");
    const main = document.createElement("div"); main.append(b, sp);
    li.append(img, main);
    const go = () => { order = shuffle ? order : tracks.map((_, k) => k); playAt(order.indexOf(i)); };
    li.onclick = go;
    li.onkeydown = e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); go(); } };
    list.append(li);
  });
  if (tracks.length) {
    const t = tracks[0];
    $("#title").textContent = t.title;
    $("#meta").textContent = [t.genre, t.mood].filter(Boolean).join(" · ");
    if (t.cover) $("#art").src = t.cover;
  }
})();
