// helv.io Radio share page: plays the one song this link points at. It knows no other route.
(function () {
  "use strict";
  var stop = function (e) { e.preventDefault(); };
  ["gesturestart", "gesturechange", "gestureend"].forEach(function (ev) { document.addEventListener(ev, stop, { passive: false }); });
  document.addEventListener("touchmove", function (e) { if (e.touches.length > 1) e.preventDefault(); }, { passive: false });
  var COLORS = { light: "#f7efe6", dark: "#1d1613" };
  var dark = matchMedia("(prefers-color-scheme: dark)");
  function pref() { var p = "system"; try { p = localStorage.getItem("radio-theme") || "system"; } catch (e) {} return ["light", "dark", "system"].indexOf(p) >= 0 ? p : "system"; }
  function applyTheme(p) {
    var isDark = p === "dark" || (p === "system" && dark.matches);
    var root = document.documentElement;
    root.dataset.theme = isDark ? "dark" : "light";
    root.dataset.themePref = p;
    var m = document.querySelector('meta[name="theme-color"]');
    if (m) m.content = isDark ? COLORS.dark : COLORS.light;
    var b = document.getElementById("theme");
    if (b) { b.innerHTML = ICONS[p]; b.setAttribute("aria-label", "Theme: " + p + ". Change theme"); }
  }
  var ICONS = {
    system: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 2.75a9.25 9.25 0 1 0 0 18.5 9.25 9.25 0 0 0 0-18.5zm0 2v14.5a7.25 7.25 0 0 1 0-14.5z"/></svg>',
    light: '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="4.5"/><path d="M11 2.5h2v3h-2zM11 18.5h2v3h-2zM2.5 11h3v2h-3zM18.5 11h3v2h-3zM4.6 6l1.4-1.4 2.1 2.1-1.4 1.4zM15.9 17.3l1.4-1.4 2.1 2.1-1.4 1.4zM4.6 18l2.1-2.1 1.4 1.4L6 19.4zM15.9 6.7 18 4.6l1.4 1.4-2.1 2.1z"/></svg>',
    dark: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M20.3 14.6A8.5 8.5 0 0 1 9.4 3.7a.75.75 0 0 0-1-.9 9.75 9.75 0 1 0 12.8 12.8.75.75 0 0 0-.9-1z"/></svg>'
  };
  applyTheme(pref());
  dark.addEventListener("change", function () { applyTheme(document.documentElement.dataset.themePref || "system"); });

  function $(id) { return document.getElementById(id); }
  function fmt(s) { s = Math.max(0, Math.floor(s || 0)); return Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0"); }
  function mobileShare() { try { return matchMedia("(max-width: 900px)").matches; } catch (e) { return false; } }
  function cssColor(name, fallback) {
    var v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    return v || fallback;
  }
  function fallbackPeaks(n) {
    var out = [], i, t;
    for (i = 0; i < n; i++) {
      t = n === 1 ? 0 : i / (n - 1);
      out.push(0.18 + 0.10 * Math.pow(Math.sin(t * Math.PI * 5), 2) + 0.05 * Math.pow(Math.sin(t * Math.PI * 11), 2));
    }
    return out;
  }
  function samplePeak(peaks, x, w) {
    var n = peaks.length, t, i, f, a, b, u;
    if (!n) return 0.2;
    t = w <= 1 ? 0 : (x / (w - 1)) * (n - 1);
    i = Math.floor(t); f = t - i;
    a = peaks[Math.max(0, Math.min(n - 1, i))] || 0;
    b = peaks[Math.max(0, Math.min(n - 1, i + 1))] || 0;
    u = (1 - Math.cos(f * Math.PI)) / 2;
    return a + (b - a) * u;
  }

  function parseLrc(text) {
    var offset = 0, lines = [];
    String(text || "").split(/\r?\n/).forEach(function (raw) {
      var off = raw.match(/^\[offset:([+-]?\d+)\]\s*$/i);
      if (off) { offset = parseInt(off[1], 10) / 1000; return; }
      var tags = Array.from(raw.matchAll(/\[(\d{1,3}):(\d{1,2}(?:\.\d{1,3})?)\]/g));
      if (!tags.length) return;
      var words = raw.replace(/\[\d{1,3}:\d{1,2}(?:\.\d{1,3})?\]/g, " ").replace(/<\d+:\d+(?:\.\d+)?>/g, " ").replace(/\s+/g, " ").trim();
      if (!words) return;
      tags.forEach(function (t) { lines.push({ t: (+t[1]) * 60 + parseFloat(t[2]) + offset, text: words }); });
    });
    return lines.sort(function (a, b) { return a.t - b.t; });
  }

  function subtitleMap(lyrics, subtitles) {
    if (!subtitles || !String(subtitles).trim()) return null;
    var src = String(lyrics || "").split("\n"), dst = String(subtitles || "").split("\n"), map = [];
    for (var i = 0; i < src.length; i++) map.push((dst[i] || "").trim());
    return map;
  }
  function subtitleForLine(lyrics, subtitles, text) {
    var map = subtitleMap(lyrics, subtitles);
    if (!map) return "";
    var want = String(text || "").replace(/\s+/g, " ").trim().toLowerCase();
    var src = String(lyrics || "").split("\n");
    for (var i = 0; i < src.length; i++) {
      var line = src[i].trim();
      if (!line || /^\[.+\]$/.test(line)) continue;
      if (line.replace(/\s+/g, " ").trim().toLowerCase() === want) return map[i] && !/^\[.+\]$/.test(map[i]) ? map[i] : "";
    }
    return "";
  }
  function addSub(parent, text) {
    if (!text) return;
    var s = document.createElement("span"); s.className = "lyric-sub"; s.textContent = text; parent.append(s);
  }

  function plainLyrics(box, lyrics, subtitles) {
    var ly = document.createElement("div"); ly.className = "lyrics-text";
    var map = subtitleMap(lyrics, subtitles);
    if (map) ly.className += " has-subs";
    var idx = 0, raw = String(lyrics || "").split("\n");
    lyrics.split(/\n\s*\n/).forEach(function (block) {
      var p = document.createElement("p");
      block.split("\n").forEach(function (line) {
        while (idx < raw.length && raw[idx] !== line && raw[idx].trim() === "") idx++;
        var m = line.match(/^\[(.+?)\]$/);
        var s = document.createElement(m ? "small" : "span");
        s.textContent = m ? m[1].split(" - ")[0] : line;
        p.append(s);
        if (map && !m) addSub(p, map[idx] && !/^\[.+\]$/.test(map[idx]) ? map[idx] : "");
        idx++;
      });
      ly.append(p);
      while (idx < raw.length && raw[idx].trim() === "") idx++;
    });
    box.append(ly);
  }

  function start() {
    var holder = $("share-data");
    var d = {};
    try { d = JSON.parse(holder ? holder.textContent : "{}"); } catch (e) {}
    var brand = document.querySelector(".brand");
    if (brand) {
      var tb = document.createElement("button");
      tb.type = "button"; tb.id = "theme"; tb.className = "theme-btn";
      tb.onclick = function () {
        var order = ["system", "light", "dark"];
        var next = order[(order.indexOf(document.documentElement.dataset.themePref || "system") + 1) % 3];
        try { localStorage.setItem("radio-theme", next); } catch (e) {}
        applyTheme(next);
      };
      brand.append(tb);
      applyTheme(pref());
    }
    if (!d.audio) return;   // the expired / not-found page

    var audio = $("audio"), play = $("play"), bar = $("bar"), share = document.querySelector(".share");
    if (d.hue != null) document.documentElement.style.setProperty("--hue", String(d.hue));
    $("title").textContent = d.title || "Untitled";
    $("meta").textContent = [d.genre, d.mood, d.bpm ? d.bpm + " BPM" : "", d.key, d.instrumental ? "Instrumental" : ""].filter(Boolean).join(" · ");
    $("art").src = d.cover; $("art").alt = "Cover art for " + (d.title || "this song");
    $("art").onerror = function () { this.onerror = null; this.src = "/s/-/placeholder.png"; };
    $("dl-mp3").href = d.mp3; $("dl-flac").href = d.flac;
    if ($("dl-mp3-m")) $("dl-mp3-m").href = d.mp3;
    if ($("dl-flac-m")) $("dl-flac-m").href = d.flac;
    audio.src = d.audio;
    if (d.seconds) $("dur").textContent = fmt(d.seconds);

    var wavePeaks = null, waveCanvas = $("wave");
    function drawWave() {
      if (!waveCanvas || !mobileShare()) return;
      var w = Math.max(1, bar.clientWidth), h = Math.max(1, bar.clientHeight);
      if (!w || !h) return;
      var dpr = Math.min(2, window.devicePixelRatio || 1);
      var bw = Math.round(w * dpr), bh = Math.round(h * dpr);
      if (waveCanvas.width !== bw || waveCanvas.height !== bh) {
        waveCanvas.width = bw; waveCanvas.height = bh;
        waveCanvas.style.width = w + "px"; waveCanvas.style.height = h + "px";
      }
      var ctx = waveCanvas.getContext("2d");
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, w, h);
      var peaks = (wavePeaks && wavePeaks.length) ? wavePeaks : fallbackPeaks(64);
      var mid = h / 2, amp = Math.max(3, mid - 2);
      var dur = audio.duration || d.seconds || 0;
      var pos = dur ? Math.min(1, Math.max(0, (audio.currentTime || 0) / dur)) : 0;
      var px = pos * w;
      var coral = cssColor("--coral", "#e8735a");
      var muted = cssColor("--line", "#ecdccb");
      var ink = cssColor("--ink", "#2d221c");
      var trace = function () {
        var x;
        ctx.beginPath();
        ctx.moveTo(0, mid);
        for (x = 0; x <= w; x++) ctx.lineTo(x, mid - Math.max(0.08, samplePeak(peaks, x, w)) * amp);
        for (x = w; x >= 0; x--) ctx.lineTo(x, mid + Math.max(0.08, samplePeak(peaks, x, w)) * amp);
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
      var hx = Math.max(1, Math.min(w - 2, Math.round(px)));
      ctx.fillStyle = ink;
      ctx.fillRect(hx - 1, 1, 2.5, h - 2);
    }
    if (waveCanvas) {
      if (window.ResizeObserver) new ResizeObserver(drawWave).observe(bar);
      window.addEventListener("resize", drawWave);
      new MutationObserver(drawWave).observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
      var peaksUrl = d.peaks || (d.audio ? String(d.audio).replace(/\/audio\.mp3$/, "/peaks") : "");
      if (peaksUrl) {
        fetch(peaksUrl, { credentials: "omit", cache: "no-cache" }).then(function (r) { return r.ok ? r.json() : null; })
          .then(function (body) { if (body && body.peaks) { wavePeaks = body.peaks; drawWave(); } })
          .catch(function () {});
      }
      drawWave();
    }

    var more = $("more"), menu = $("more-menu");
    function setMenu(open) {
      if (!more || !menu) return;
      menu.hidden = !open;
      more.setAttribute("aria-expanded", open ? "true" : "false");
    }
    if (more && menu) {
      more.onclick = function (e) { e.stopPropagation(); setMenu(menu.hidden); };
      menu.addEventListener("click", function () { setMenu(false); });
      document.addEventListener("click", function (e) {
        if (!menu.hidden && !(e.target.closest && e.target.closest(".more-wrap"))) setMenu(false);
      });
      document.addEventListener("keydown", function (e) { if (e.key === "Escape") setMenu(false); });
    }

    function paint() {
      var on = !audio.paused;
      document.body.classList.toggle("playing", on);
      play.classList.toggle("is-playing", on);
      play.setAttribute("aria-label", on ? "Pause" : "Play");
    }
    function toggle() { if (audio.paused) audio.play().catch(function () {}); else audio.pause(); }
    play.onclick = toggle;
    audio.addEventListener("play", paint);
    audio.addEventListener("pause", paint);
    audio.addEventListener("ended", paint);
    audio.addEventListener("loadedmetadata", function () { $("dur").textContent = fmt(audio.duration); drawWave(); });
    audio.addEventListener("timeupdate", function () {
      var dur = audio.duration || d.seconds || 0, p = dur ? audio.currentTime / dur : 0;
      bar.style.setProperty("--p", (p * 100).toFixed(2) + "%");
      bar.setAttribute("aria-valuenow", String(Math.round(p * 100)));
      $("pos").textContent = fmt(audio.currentTime);
      drawWave();
      tick();
    });
    function seekTo(clientX) {
      var r = bar.getBoundingClientRect(), dur = audio.duration || d.seconds || 0;
      if (!dur || !r.width) return;
      audio.currentTime = Math.max(0, Math.min(1, (clientX - r.left) / r.width)) * dur;
    }
    bar.addEventListener("pointerdown", function (e) {
      seekTo(e.clientX);
      bar.setPointerCapture(e.pointerId);
      var move = function (ev) { seekTo(ev.clientX); };
      var up = function () { bar.removeEventListener("pointermove", move); bar.removeEventListener("pointerup", up); bar.removeEventListener("pointercancel", up); };
      bar.addEventListener("pointermove", move); bar.addEventListener("pointerup", up); bar.addEventListener("pointercancel", up);
    });
    bar.addEventListener("keydown", function (e) {
      var step = e.key === "ArrowRight" ? 5 : e.key === "ArrowLeft" ? -5 : 0;
      if (step) { e.preventDefault(); audio.currentTime = Math.max(0, audio.currentTime + step); }
    });
    document.addEventListener("keydown", function (e) {
      if (e.target.closest && e.target.closest("button, a, input, textarea, [role=slider], [role=button]")) return;
      if (e.code === "Space") { e.preventDefault(); toggle(); }
    });
    if ("mediaSession" in navigator) {
      navigator.mediaSession.metadata = new MediaMetadata({ title: d.title || "", artist: "helv.io Radio", artwork: [{ src: d.cover, type: "image/png" }] });
      navigator.mediaSession.setActionHandler("play", function () { audio.play().catch(function () {}); });
      navigator.mediaSession.setActionHandler("pause", function () { audio.pause(); });
    }

    var lines = [], lineEls = [], cur = -1;
    // Synced lyrics turn like a drum, the same way as in the app: the active line sits centred, frontmost and full
    // size, and lines above and below tilt back, shrink and fade with their distance from the centre. Scrolling stays
    // native, so wheel, touch and keys work; after a short idle the drum turns back to the active line.
    var LYRIC_IDLE = 2500, userAt = 0, autoAt = 0, drumFrameId = 0;
    function reduceMotion() { return matchMedia("(prefers-reduced-motion: reduce)").matches; }
    function drum() { return lineEls.length ? lineEls[0].parentNode : null; }
    // Top of a line within the drum, in the drum's untransformed layout. The drum is position:relative, so it is the
    // lines' offsetParent; before that it was the page's .share grid, and offsetTop included everything above the
    // lyrics, which sent the drum straight to the bottom. Bounding rects are avoided because the drum tilts lines.
    function lineTop(box, el) {
      var top = 0;
      for (var n = el; n && n !== box; n = n.offsetParent) top += n.offsetTop;
      return top;
    }
    function followLyric(changed) {
      var box = drum(), el = lineEls[Math.max(0, cur)];
      if (!box || !el || Date.now() - userAt < LYRIC_IDLE) return;
      var target = Math.max(0, lineTop(box, el) + el.offsetHeight / 2 - box.clientHeight / 2);
      if (!changed && Math.abs(box.scrollTop - target) < 3) return;
      if (!changed && Date.now() - autoAt < 700) return;   // a smooth turn is still under way
      autoAt = Date.now();
      box.scrollTo({ top: target, behavior: reduceMotion() ? "auto" : "smooth" });
      var a = document.activeElement;
      if (a && a !== el && a.parentElement === box) { try { el.focus({ preventScroll: true }); } catch (e) { el.focus(); } }
    }
    function paintDrum() {
      drumFrameId = 0;
      var box = drum();
      if (!box) return;
      var mid = box.scrollTop + box.clientHeight / 2, half = Math.max(1, box.clientHeight / 2), reduce = reduceMotion();
      lineEls.forEach(function (p) {
        var d = Math.max(-1, Math.min(1, (lineTop(box, p) + p.offsetHeight / 2 - mid) / half));
        var a = Math.abs(d);
        var op = Math.max(0, 1 - Math.pow(a, 1.6) * 1.05);
        p.style.opacity = op.toFixed(3);
        p.style.visibility = op < 0.02 ? "hidden" : "";
        p.style.transform = reduce ? "" : "rotateX(" + (-d * 62).toFixed(2) + "deg) scale(" + (1 - a * 0.22).toFixed(3) + ")";
      });
    }
    function drumFrame() { if (!drumFrameId) drumFrameId = requestAnimationFrame(paintDrum); }
    function mountDrum(box) {
      var user = function () { userAt = Date.now(); };
      box.addEventListener("scroll", drumFrame, { passive: true });
      ["wheel", "touchstart", "touchmove", "pointerdown", "keydown"].forEach(function (ev) { box.addEventListener(ev, user, { passive: true }); });
      box.addEventListener("focusin", function () { if (Date.now() - autoAt > 300) user(); });
      window.addEventListener("resize", function () { followLyric(true); drumFrame(); });
      if (document.fonts && document.fonts.ready) document.fonts.ready.then(function () { followLyric(true); drumFrame(); });
      requestAnimationFrame(function () { followLyric(true); paintDrum(); });
    }
    function tick() {
      if (!lines.length) return;
      var t = audio.currentTime, i = -1;
      for (var n = 0; n < lines.length; n++) { if (lines[n].t <= t + 0.15) i = n; else break; }
      if (i === cur) { followLyric(false); return; }
      if (cur >= 0 && lineEls[cur]) { lineEls[cur].classList.remove("on"); lineEls[cur].removeAttribute("aria-current"); }
      cur = i;
      if (i >= 0 && lineEls[i]) { lineEls[i].classList.add("on"); lineEls[i].setAttribute("aria-current", "true"); }
      followLyric(true);
      drumFrame();
    }
    function showWords(lrc) {
      var box = $("lyrics");
      $("caption").textContent = d.caption || "";
      lines = parseLrc(lrc);
      if (lines.length) {
        var ly = document.createElement("div"); ly.className = "lyrics-sync";
        if (d.subtitles) ly.className += " has-subs";
        ly.setAttribute("aria-live", "off");
        lines.forEach(function (line) {
          var p = document.createElement("p");
          var sub = subtitleForLine(d.lyrics, d.subtitles, line.text);
          if (sub) {
            p.className = "has-sub";
            var main = document.createElement("span"); main.className = "lyric-line"; main.textContent = line.text;
            p.append(main); addSub(p, sub);
          } else p.textContent = line.text;
          p.tabIndex = 0; p.setAttribute("role", "button");
          var jump = function () { audio.currentTime = Math.max(0, line.t - 1); if (audio.paused) audio.play().catch(function () {}); };
          p.onclick = jump;
          p.onkeydown = function (e) { if (e.key === "Enter" || e.code === "Space") { e.preventDefault(); jump(); } };
          ly.append(p); lineEls.push(p);
        });
        box.append(ly);
        mountDrum(ly);
      } else if (d.lyrics && !d.instrumental) plainLyrics(box, d.lyrics, d.subtitles);
      if (box.childNodes.length || d.caption) { $("words").hidden = false; share.classList.add("two"); }
    }
    fetch(d.lrc, { credentials: "omit", cache: "no-cache" }).then(function (r) { return r.ok ? r.text() : ""; })
      .catch(function () { return ""; }).then(showWords);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start); else start();
})();
