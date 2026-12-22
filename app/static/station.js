// Public read-only station page (/stations/<id> for visitors). Plays only the station's existing songs.
(() => {
  const stop = e => { e.preventDefault(); };
  ["gesturestart", "gesturechange", "gestureend"].forEach(ev => document.addEventListener(ev, stop, { passive: false }));
  document.addEventListener("touchmove", e => { if (e.touches.length > 1) e.preventDefault(); }, { passive: false });
  const data = JSON.parse(document.getElementById("station-data").textContent);
  const audio = document.getElementById("audio");
  const $ = s => document.querySelector(s);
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
