// helv.io Radio share page: plays the one song this link points at. It knows no other route.
(function () {
  "use strict";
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

  function plainLyrics(box, lyrics) {
    var ly = document.createElement("div"); ly.className = "lyrics-text";
    lyrics.split(/\n\s*\n/).forEach(function (block) {
      var p = document.createElement("p");
      block.split("\n").forEach(function (line) {
        var m = line.match(/^\[(.+?)\]$/);
        var s = document.createElement(m ? "small" : "span");
        s.textContent = m ? m[1].split(" - ")[0] : line;
        p.append(s);
      });
      ly.append(p);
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
    audio.src = d.audio;
    if (d.seconds) $("dur").textContent = fmt(d.seconds);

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
    audio.addEventListener("loadedmetadata", function () { $("dur").textContent = fmt(audio.duration); });
    audio.addEventListener("timeupdate", function () {
      var dur = audio.duration || d.seconds || 0, p = dur ? audio.currentTime / dur : 0;
      bar.style.setProperty("--p", (p * 100).toFixed(2) + "%");
      bar.setAttribute("aria-valuenow", String(Math.round(p * 100)));
      $("pos").textContent = fmt(audio.currentTime);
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
    function tick() {
      if (!lines.length) return;
      var t = audio.currentTime, i = -1;
      for (var n = 0; n < lines.length; n++) { if (lines[n].t <= t + 0.15) i = n; else break; }
      if (i === cur) return;
      if (cur >= 0 && lineEls[cur]) lineEls[cur].classList.remove("on");
      cur = i;
      var el = lineEls[i];
      if (!el) return;
      el.classList.add("on");
      var box = el.parentNode;
      box.scrollTo({ top: Math.max(0, el.offsetTop - (box.clientHeight - el.offsetHeight) / 2), behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
    }
    function showWords(lrc) {
      var box = $("lyrics");
      $("caption").textContent = d.caption || "";
      lines = parseLrc(lrc);
      if (lines.length) {
        var ly = document.createElement("div"); ly.className = "lyrics-sync";
        lines.forEach(function (line) {
          var p = document.createElement("p");
          p.textContent = line.text; p.tabIndex = 0; p.setAttribute("role", "button");
          var jump = function () { audio.currentTime = Math.max(0, line.t - 1); if (audio.paused) audio.play().catch(function () {}); };
          p.onclick = jump;
          p.onkeydown = function (e) { if (e.key === "Enter" || e.code === "Space") { e.preventDefault(); jump(); } };
          ly.append(p); lineEls.push(p);
        });
        box.append(ly);
      } else if (d.lyrics && !d.instrumental) plainLyrics(box, d.lyrics);
      if (box.childNodes.length || d.caption) { $("words").hidden = false; share.classList.add("two"); }
    }
    fetch(d.lrc, { credentials: "omit", cache: "no-cache" }).then(function (r) { return r.ok ? r.text() : ""; })
      .catch(function () { return ""; }).then(showWords);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start); else start();
})();
