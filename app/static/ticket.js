// helv.io Radio ticket page (/t/<token>): one prompt in, one song out. It knows no other route.
(function () {
  "use strict";
  function $(id) { return document.getElementById(id); }
  var base = location.pathname.replace(/\/+$/, "");
  function data() { try { return JSON.parse($("share-data").textContent || "{}"); } catch (e) { return {}; } }

  function show(which) {
    $("ticket").hidden = which !== "form";
    $("making").hidden = which !== "making";
  }

  var timer = 0;
  function poll() {
    clearTimeout(timer);
    timer = setTimeout(function () {
      fetch(base + "/state", { cache: "no-store" }).then(function (r) { return r.ok ? r.json() : null; }).then(function (d) {
        if (!d) { location.reload(); return; }
        if (d.status === "done") { location.reload(); return; }
        if (d.status === "open") { show("form"); say(d.error || "That didn't work out. Your ticket is still good, so try again."); return; }
        poll();
      }).catch(poll);
    }, 5000);
  }

  function say(text) { var h = $("ticket-count"); h.textContent = text; h.classList.toggle("warn", !!text && !/left$/.test(text)); }
  function count() { var t = $("ticket-prompt"); say((300 - t.value.length) + " left"); }

  var LANGS = [
    { id: "", name: "Any language", flag: "" },
    { id: "en", name: "English", flag: "us" },
    { id: "pt", name: "Portuguese", flag: "br" },
    { id: "es", name: "Spanish", flag: "es" },
    { id: "it", name: "Italian", flag: "it" },
    { id: "zh", name: "Chinese", flag: "cn" }
  ];
  var FLAG_SVG = {
    us: '<svg viewBox="0 0 26 18" aria-hidden="true"><rect width="26" height="18" fill="#b22234"/><path fill="#fff" d="M0 2h26v2H0zm0 4h26v2H0zm0 4h26v2H0zm0 4h26v2H0z"/><rect width="11" height="10" fill="#3c3b6e"/></svg>',
    br: '<svg viewBox="0 0 26 18" aria-hidden="true"><rect width="26" height="18" fill="#009c3b"/><polygon points="13,2.2 23.4,9 13,15.8 2.6,9" fill="#ffdf00"/><circle cx="13" cy="9" r="3.5" fill="#002776"/></svg>',
    es: '<svg viewBox="0 0 26 18" aria-hidden="true"><rect width="26" height="18" fill="#c60b1e"/><rect y="4.5" width="26" height="9" fill="#ffc400"/></svg>',
    it: '<svg viewBox="0 0 26 18" aria-hidden="true"><rect width="26" height="18" fill="#fff"/><rect width="8.67" height="18" fill="#009246"/><rect x="17.33" width="8.67" height="18" fill="#ce2b37"/></svg>',
    cn: '<svg viewBox="0 0 26 18" aria-hidden="true"><rect width="26" height="18" fill="#de2910"/><polygon fill="#ffde00" points="5.2,3.1 5.9,5.2 8.1,5.2 6.3,6.5 7,8.6 5.2,7.3 3.4,8.6 4.1,6.5 2.3,5.2 4.5,5.2"/></svg>'
  };
  var CHECK_SVG = '<svg class="lang-check" viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12.5 10 17.5 19 7"/></svg>';
  var CARET_SVG = '<svg class="lang-caret" viewBox="0 0 24 24" aria-hidden="true"><path d="M6 9l6 6 6-6"/></svg>';

  function flagBadge(code) {
    var lang = LANGS.filter(function (x) { return x.id === code; })[0];
    var el = document.createElement("span");
    el.className = "flag-badge" + (lang && lang.flag ? "" : " empty");
    if (lang && lang.flag) el.innerHTML = FLAG_SVG[lang.flag];
    return el;
  }
  function langName(code, emptyLabel) {
    var hit = LANGS.filter(function (x) { return x.id === (code || ""); })[0];
    return hit && hit.id ? hit.name : (emptyLabel || "Any language");
  }
  function closeLangDrops(except) {
    Array.prototype.forEach.call(document.querySelectorAll(".lang-drop.open"), function (d) {
      if (d !== except && d._close) d._close();
    });
  }
  function mountLangDrop(host, opts) {
    if (!host) return null;
    opts = opts || {};
    var emptyLabel = opts.emptyLabel || "Any language";
    host.innerHTML = "";
    host.classList.add("lang-drop");
    var btn = document.createElement("button");
    btn.type = "button";
    btn.className = "lang-drop-btn";
    btn.setAttribute("aria-haspopup", "listbox");
    btn.setAttribute("aria-expanded", "false");
    if (opts.labelledBy) btn.setAttribute("aria-labelledby", opts.labelledBy);
    if (opts.ariaLabel) btn.setAttribute("aria-label", opts.ariaLabel);
    var list = document.createElement("ul");
    list.className = "lang-drop-list";
    list.hidden = true;
    list.setAttribute("role", "listbox");
    host.appendChild(btn);
    host.appendChild(list);
    var value = opts.value || "";
    var hi = 0;
    function excluded() {
      var skip = typeof opts.exclude === "function" ? opts.exclude() : opts.exclude;
      return skip || "";
    }
    function choices() {
      return LANGS.filter(function (x) { return !x.id || x.id !== excluded(); }).map(function (x) {
        return x.id === "" ? { id: "", name: emptyLabel, flag: "" } : x;
      });
    }
    function paintBtn() {
      btn.innerHTML = "";
      btn.appendChild(flagBadge(value));
      var name = document.createElement("span"); name.className = "lang-name";
      name.textContent = langName(value, emptyLabel);
      btn.appendChild(name);
      btn.insertAdjacentHTML("beforeend", CARET_SVG);
      btn.disabled = !!opts.disabled;
    }
    function paintList() {
      list.innerHTML = "";
      choices().forEach(function (lang, i) {
        var li = document.createElement("li");
        var b = document.createElement("button");
        b.type = "button";
        b.className = "lang-opt" + (i === hi ? " hi" : "");
        b.setAttribute("role", "option");
        b.setAttribute("aria-selected", String((lang.id || "") === (value || "")));
        b.dataset.value = lang.id;
        b.appendChild(flagBadge(lang.id));
        var name = document.createElement("span"); name.className = "lang-name"; name.textContent = lang.name;
        b.appendChild(name);
        b.insertAdjacentHTML("beforeend", CHECK_SVG);
        b.onclick = function (e) { e.preventDefault(); choose(lang.id); };
        li.appendChild(b);
        list.appendChild(li);
      });
    }
    function clipBox() {
      var top = 0, bottom = window.innerHeight || 0;
      var el = host.parentElement;
      while (el) {
        var st = getComputedStyle(el);
        var oy = st.overflowY || st.overflow;
        if (oy === "auto" || oy === "scroll" || oy === "hidden" || oy === "clip") {
          var r = el.getBoundingClientRect();
          top = Math.max(top, r.top);
          bottom = Math.min(bottom, r.bottom);
        }
        el = el.parentElement;
      }
      return { top: top, bottom: bottom };
    }
    function placeList() {
      host.classList.remove("drop-up");
      var btnRect = btn.getBoundingClientRect();
      var box = clipBox();
      var below = box.bottom - btnRect.bottom;
      var above = btnRect.top - box.top;
      var need = Math.min(Math.max(list.scrollHeight || 0, 160), 320);
      if (below < need && above > below) host.classList.add("drop-up");
    }
    function open() {
      if (btn.disabled) return;
      closeLangDrops(host);
      host.classList.add("open");
      list.hidden = false;
      btn.setAttribute("aria-expanded", "true");
      var ids = choices().map(function (x) { return x.id || ""; });
      hi = Math.max(0, ids.indexOf(value || ""));
      paintList();
      placeList();
      var cur = list.querySelector("[aria-selected=true]") || list.querySelector(".lang-opt");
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
      var next = id || "";
      if (next && next === excluded()) return;
      value = next;
      paintBtn();
      close(true);
      if (opts.onChange) opts.onChange(value);
    }
    function move(dir) {
      var items = list.querySelectorAll(".lang-opt");
      if (!items.length) return;
      hi = dir === "down" ? (hi + 1) % items.length : (hi - 1 + items.length) % items.length;
      Array.prototype.forEach.call(items, function (el, i) { el.classList.toggle("hi", i === hi); });
      try { items[hi].focus({ preventScroll: true }); } catch (e) { items[hi].focus(); }
    }
    btn.onclick = function (e) { e.preventDefault(); host.classList.contains("open") ? close(true) : open(); };
    btn.onkeydown = function (e) {
      if (e.key === "ArrowDown" || e.key === "ArrowUp" || e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        if (!host.classList.contains("open")) open();
      }
    };
    host.addEventListener("keydown", function (e) {
      if (!host.classList.contains("open")) return;
      if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); close(true); }
      else if (e.key === "ArrowDown") { e.preventDefault(); e.stopPropagation(); move("down"); }
      else if (e.key === "ArrowUp") { e.preventDefault(); e.stopPropagation(); move("up"); }
      else if (e.key === "Enter" || e.key === " ") {
        var cur = list.querySelector(".lang-opt.hi") || document.activeElement;
        if (cur && cur.dataset) { e.preventDefault(); choose(cur.dataset.value || ""); }
      }
    });
    host._close = function () { close(false); };
    host.getValue = function () { return value || ""; };
    host.setValue = function (v) {
      var next = v || "";
      value = next && next === excluded() ? "" : next;
      paintBtn();
      if (host.classList.contains("open")) paintList();
    };
    host.refresh = function () {
      if (value && value === excluded()) value = "";
      paintBtn();
      if (host.classList.contains("open")) paintList();
    };
    host.setDisabled = function (d) { opts.disabled = !!d; btn.disabled = !!d; if (d) close(false); paintBtn(); };
    paintBtn();
    return host;
  }

  document.addEventListener("pointerdown", function (e) {
    if (!e.target.closest || !e.target.closest(".lang-drop")) closeLangDrops();
  });

  function bindLangPair(lyricsHost, subsHost, hintEl) {
    var lyrics = mountLangDrop(lyricsHost, {
      emptyLabel: "Any language",
      ariaLabel: "Lyrics",
      labelledBy: "ticket-lyrics-label",
      onChange: function () { sync(); }
    });
    var subs = mountLangDrop(subsHost, {
      emptyLabel: "None",
      ariaLabel: "Subtitles",
      labelledBy: "ticket-subs-label",
      exclude: function () { return lyrics.getValue(); }
    });
    function sync() {
      var lang = lyrics.getValue();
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
    return { lyrics: lyrics, subs: subs, sync: sync };
  }

  function langPayload(pair) {
    var language = pair && pair.lyrics ? pair.lyrics.getValue() : "";
    var subtitle = pair && pair.subs ? pair.subs.getValue() : "";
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

  function start() {
    var d = data().ticket;
    if (!d || !$("ticket-form")) return;
    var form = $("ticket-form"), ta = $("ticket-prompt"), go = $("ticket-go");
    var vocals = true;
    var langs = bindLangPair($("ticket-lyrics"), $("ticket-subs"), $("ticket-subs-hint"));
    function syncLangs() { setLangPairVisible($("ticket-lang-pair"), langs, vocals, $("ticket-subs-hint")); }
    Array.prototype.forEach.call(document.querySelectorAll("[data-ticket-vocals]"), function (b) {
      b.onclick = function () {
        vocals = b.dataset.ticketVocals === "1";
        Array.prototype.forEach.call(document.querySelectorAll("[data-ticket-vocals]"), function (x) {
          x.setAttribute("aria-pressed", String((x.dataset.ticketVocals === "1") === vocals));
        });
        syncLangs();
      };
    });
    syncLangs();
    ta.addEventListener("input", count);
    ta.addEventListener("keydown", function (e) {
      if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); form.requestSubmit(); }
      if (e.key === "Escape") { ta.value = ""; count(); }
    });
    form.addEventListener("submit", function (e) {
      e.preventDefault();
      var prompt = ta.value.trim();
      if (prompt.length < 3) { say("Tell us a little more about the song you'd like."); ta.focus(); return; }
      var picked = vocals ? langPayload(langs) : { language: null, subtitle: null };
      if (picked.subtitle && !picked.language) { say("Choose Lyrics before adding Subtitles."); return; }
      if (picked.subtitle && picked.subtitle === picked.language) { say("Subtitles language must differ from Lyrics language."); return; }
      go.disabled = true;
      fetch(base + "/go", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          prompt: prompt,
          vocals: vocals,
          language: picked.language,
          subtitle_language: picked.subtitle
        })
      })
        .then(function (r) { return r.json().catch(function () { return {}; }).then(function (b) { return { ok: r.ok, b: b }; }); })
        .then(function (res) {
          go.disabled = false;
          if (res.ok) { show("making"); poll(); return; }
          say((res.b && res.b.detail) || "That didn't go through. Try again.");
        })
        .catch(function () { go.disabled = false; say("No connection. Try again."); });
    });
    count();
    if (d.status === "making") { show("making"); poll(); } else { show("form"); ta.focus(); }
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start); else start();
})();
