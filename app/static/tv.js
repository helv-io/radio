// helv.io Radio: the TV experience (a 10-foot layout driven by a remote) and remote-control navigation.
//
// Which experience runs is decided in index.html before first paint (html[data-ui] = tv | desktop, html[data-tv-device]
// when the device looks like a TV). This file adds the behaviour:
// - D-pad spatial navigation: arrows move focus to the nearest item in that direction, staying inside the current
//   zone (menu rail, player, panel) first, and coming back to the item you last used when you re-enter a zone.
//   Open dialogs trap focus. OK/Enter activates, Back closes a dialog, stops typing, closes filters, then returns to
//   the menu rail; from the rail the TV app may exit.
// - Focus is always visible and never lost: if the focused item disappears (a re-render, a closed dialog), focus moves
//   to its replacement or the nearest item in the same zone.
// - Text fields never pop the on-screen keyboard just because focus passed over them: OK starts typing, Up/Down/Back stop.
// - The layout is drawn on a 1280x720 canvas and scaled to the screen with CSS zoom, so a 960x540 WebView and a 4K
//   panel look the same.
// The Android TV and webOS wrappers inject their own remote script into every page; it stands down when
// window.__radioTv already exists, which index.html sets on TVs.
(function () {
  "use strict";
  var root = document.documentElement;
  var KEY = "radio-ui";
  var CANVAS_W = 1280, CANVAS_H = 720;
  var SEL = 'a[href],button,input:not([type=hidden]),select,textarea,summary,[tabindex]';
  var TEXT_TYPES = ["text", "search", "url", "email", "tel", "password", "number", ""];
  var mem = {};          // zone -> element last focused there
  var lastLost = null;   // { rect, zone, text } of the element that just lost focus
  var editing = null;    // the text input the remote is typing into
  var ringed = null;
  var pointerAt = 0;     // a mouse or touch focus is not a remote focus

  function isTv() { return root.dataset.ui === "tv"; }
  function tvDevice() { return root.dataset.tvDevice === "1"; }
  function remote() { return isTv() || tvDevice(); }

  // ---------- geometry and items ----------
  function shown(el) {
    if (!el || !el.isConnected || el.disabled || el.tabIndex < 0) return false;
    var r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    for (var n = el; n && n.nodeType === 1; n = n.parentElement) {
      if (n.hasAttribute("inert") || n.getAttribute("aria-hidden") === "true") return false;
      var s = getComputedStyle(n);
      if (s.display === "none" || s.visibility === "hidden" || (n === el && s.pointerEvents === "none")) return false;
    }
    return true;
  }
  function openDialog() {
    var d = document.querySelectorAll("dialog[open]");
    return d.length ? d[d.length - 1] : null;
  }
  function scope() { return openDialog() || document; }
  function items() {
    return Array.prototype.filter.call(scope().querySelectorAll(SEL), shown);
  }
  function zoneOf(el) {
    if (!el || !el.closest) return "page";
    if (el.closest("dialog")) return "dialog";
    var z = el.closest("[data-zone]");
    return z ? z.dataset.zone : "page";
  }
  function rect(el) { return el.getBoundingClientRect(); }
  function current() {
    var a = document.activeElement;
    return a && a !== document.body && a !== root ? a : null;
  }

  // The best candidate in one direction: it has to lie beyond the current item's edge, and items that overlap it on
  // the cross axis (same row, same column) win over diagonal ones.
  function best(from, list, dir) {
    var c = rect(from), cx = (c.left + c.right) / 2, cy = (c.top + c.bottom) / 2;
    var pick = null, score = Infinity;
    for (var i = 0; i < list.length; i++) {
      var el = list[i];
      if (el === from || el.contains(from) || from.contains(el)) continue;
      var e = rect(el), ex = (e.left + e.right) / 2, ey = (e.top + e.bottom) / 2;
      var gap, cross, overlap;
      if (dir === "left") { if (e.right > c.left + 4 && ex >= cx - 2) continue; if (ex >= cx) continue; gap = Math.max(0, c.left - e.right); }
      else if (dir === "right") { if (e.left < c.right - 4 && ex <= cx + 2) continue; if (ex <= cx) continue; gap = Math.max(0, e.left - c.right); }
      else if (dir === "up") { if (e.bottom > c.top + 4 && ey >= cy - 2) continue; if (ey >= cy) continue; gap = Math.max(0, c.top - e.bottom); }
      else { if (e.top < c.bottom - 4 && ey <= cy + 2) continue; if (ey <= cy) continue; gap = Math.max(0, e.top - c.bottom); }
      if (dir === "left" || dir === "right") {
        overlap = Math.min(c.bottom, e.bottom) - Math.max(c.top, e.top);
        cross = overlap > 0 ? 0 : Math.abs(ey - cy);
        // Left/right stay on the same row; a diagonal hop is allowed only when nothing on the row qualifies.
        if (overlap <= 0 && Math.abs(ey - cy) > Math.abs(ex - cx) * 1.5) continue;
      } else {
        overlap = Math.min(c.right, e.right) - Math.max(c.left, e.left);
        cross = overlap > 0 ? Math.abs(ex - cx) * 0.25 : Math.abs(ex - cx);
      }
      var s = gap + cross * 2 + (overlap > 0 ? 0 : 400);
      if (s < score) { score = s; pick = el; }
    }
    return pick;
  }

  function remembered(zone) {
    var el = mem[zone];
    return el && shown(el) && scope().contains(el) ? el : null;
  }
  function inView(el) {
    var r = rect(el);
    return r.bottom > 0 && r.top < window.innerHeight && r.right > 0 && r.left < window.innerWidth;
  }

  function move(dir) {
    var list = items();
    if (!list.length) return false;
    var cur = current();
    if (cur && list.indexOf(cur) < 0) {
      for (var p = cur.parentElement; p; p = p.parentElement) if (list.indexOf(p) >= 0) { cur = p; break; }
    }
    if (!cur || list.indexOf(cur) < 0) { focusEl(home(list)); return true; }
    var zone = zoneOf(cur);
    var same = list.filter(function (el) { return zoneOf(el) === zone; });
    var next = best(cur, same, dir);
    // Zones are columns: Up and Down stay inside one, Left and Right cross between them.
    if (!next && zone !== "dialog" && (zone === "page" || dir === "left" || dir === "right")) {
      var other = list.filter(function (el) { return zoneOf(el) !== zone; });
      next = best(cur, other, dir);
      if (next) {
        var nz = zoneOf(next), back = remembered(nz);
        // Coming back into a zone lands on the item used last there (if it's still on screen), not the geometric
        // neighbour, so stepping out to the menu and back returns you where you were. The menu's first stop is the
        // page you're on.
        if (!back && nz === "rail") back = document.querySelector('.tv-item[aria-current="page"]');
        if (back && inView(back) && shown(back)) next = back;
      }
    }
    // The menu is always one Left away from the content, and Right from the menu always returns to it, even when
    // nothing lines up geometrically (a short rail beside a tall card).
    if (!next && dir === "left" && zone !== "rail" && zone !== "dialog") {
      next = remembered("rail") || document.querySelector('.tv-item[aria-current="page"]');
      if (next && !shown(next)) next = null;
    }
    if (!next && dir === "right" && zone === "rail") next = remembered("panel") || remembered("player") || document.getElementById("play");
    if (next && !shown(next)) next = null;
    if (next) focusEl(next);
    return true;  // at an edge the key is still ours: the page must not scroll or lose focus
  }

  function home(list) {
    list = list || items();
    var d = openDialog();
    if (d) {
      var go = d.querySelector(".sheet-go");
      return shown(go) ? go : list[0];
    }
    if (isTv()) {
      var m = remembered("player") || remembered("panel") || remembered("rail");
      if (m) return m;
      var play = document.getElementById("play");
      if (shown(play)) return play;
    }
    var top = list[0], tr = top && rect(top);
    list.forEach(function (el) { var r = rect(el); if (r.top < tr.top - 4 || (Math.abs(r.top - tr.top) <= 4 && r.left < tr.left)) { top = el; tr = r; } });
    return top;
  }

  function isText(el) {
    return el && ((el.tagName === "INPUT" && TEXT_TYPES.indexOf((el.getAttribute("type") || "").toLowerCase()) >= 0) || el.tagName === "TEXTAREA");
  }
  function guardText(el) {
    // Passing over a text field must not raise the on-screen keyboard: it stays read-only until OK.
    if (isText(el) && !el.readOnly && el !== editing) { el.readOnly = true; el.dataset.tvRo = "1"; }
  }
  function releaseText(el) {
    if (el && el.dataset && el.dataset.tvRo) { el.readOnly = false; delete el.dataset.tvRo; }
  }

  function focusEl(el) {
    if (!el) return;
    if (remote()) guardText(el);
    try { el.focus({ preventScroll: true }); } catch (e) { el.focus(); }
    reveal(el);
    ring();
    syncRail();
  }
  function reveal(el) {
    // Keep the item comfortably inside its scroll area (scroll-padding gives the margin).
    var drum = el.parentElement && el.parentElement.classList && el.parentElement.classList.contains("lyrics-sync");
    try { el.scrollIntoView({ block: drum ? "center" : "nearest", inline: "nearest" }); } catch (e) { try { el.scrollIntoView(false); } catch (e2) {} }
  }

  function ring() {
    var a = remote() ? current() : null;
    if (ringed && ringed !== a) ringed.classList.remove("tv-focus");
    if (a) a.classList.add("tv-focus");
    ringed = a;
  }

  // ---------- typing on a remote ----------
  function startEditing(el) {
    editing = el;
    releaseText(el);
    el.classList.add("tv-typing");
    try { el.blur(); } catch (e) {}
    try { el.focus({ preventScroll: true }); } catch (e) { el.focus(); }
    try { var n = el.value.length; el.setSelectionRange(n, n); } catch (e) {}
    ring();
  }
  function stopEditing(keepFocus) {
    var el = editing;
    if (!el) return;
    editing = null;
    el.classList.remove("tv-typing");
    if (keepFocus && el.isConnected) {
      try { el.blur(); } catch (e) {}
      guardText(el);
      try { el.focus({ preventScroll: true }); } catch (e) { el.focus(); }
      ring();
    }
  }

  // ---------- Back ----------
  function back() {
    var d = openDialog();
    if (d) {
      if (editing && d.contains(editing)) { stopEditing(true); return "handled"; }
      var target = current() && d.contains(current()) ? current() : d;
      target.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", code: "Escape", bubbles: true, cancelable: true }));
      if (d.open) { var c = d.querySelector(".sheet-cancel:not([hidden])"); if (c && shown(c)) c.click(); else d.close(); }
      setTimeout(ensureFocus, 80);
      return "handled";
    }
    if (editing) { stopEditing(true); return "handled"; }
    var filters = document.getElementById("library-filters");
    if (filters && !filters.hidden) {
      if (typeof setFiltersOpen === "function") setFiltersOpen(false);
      else { var ft = document.getElementById("filters-toggle"); if (ft) ft.click(); }
      setTimeout(ensureFocus, 80);
      return "handled";
    }
    if (isTv() && zoneOf(current()) !== "rail") {
      var r = remembered("rail") || document.querySelector('.tv-item[aria-current="page"]') || document.querySelector(".tv-item");
      if (r) { focusEl(r); return "handled"; }
    }
    return "none";
  }

  // ---------- media keys ----------
  function media(kind) {
    var a = typeof audio !== "undefined" ? audio : document.querySelector("audio");
    var click = function (id) { var b = document.getElementById(id); if (b) { b.click(); return true; } return false; };
    if (kind === "playpause") return click("play");
    if (kind === "play") return a && !a.paused ? true : click("play");
    if (kind === "pause" || kind === "stop") return a && a.paused ? true : click("play");
    if (kind === "next") return click("skip");
    if (kind === "prev") return click("prev");
    return false;
  }

  function keyName(e) {
    var map = { 37: "ArrowLeft", 38: "ArrowUp", 39: "ArrowRight", 40: "ArrowDown", 13: "Enter", 27: "Escape",
      461: "Back", 10009: "Back", 8: "Backspace", 415: "MediaPlay", 19: "MediaPause", 413: "MediaStop", 417: "MediaFastForward",
      412: "MediaRewind", 10252: "MediaPlayPause", 425: "MediaTrackNext", 424: "MediaTrackPrevious",
      179: "MediaPlayPause", 176: "MediaTrackNext", 177: "MediaTrackPrevious", 166: "BrowserBack" };
    if (map[e.keyCode] && (e.keyCode === 461 || e.keyCode === 10009)) return "Back";
    var k = e.key;
    if (k && k !== "Unidentified") return k;
    return map[e.keyCode] || k;
  }

  function seekBar(delta) {
    if (typeof audio === "undefined" || !isFinite(audio.duration)) return;
    audio.currentTime = Math.max(0, Math.min(audio.duration - 0.5, audio.currentTime + delta));
  }

  function onKey(e) {
    if (!remote() || e.altKey || e.ctrlKey || e.metaKey) return;
    var k = keyName(e), cur = current(), handled = false;
    var drop = document.querySelector(".lang-drop.open");
    if (drop) {
      if (k === "Escape" || k === "Back" || k === "GoBack" || k === "BrowserBack") { if (drop._close) drop._close(); handled = true; }
      else if (k === "ArrowDown" || k === "ArrowUp") { if (drop._move) drop._move(k === "ArrowDown" ? "down" : "up"); handled = true; }
      else if (k === "Enter") { if (drop._choose) drop._choose(); handled = true; }
      else if (k === "ArrowLeft" || k === "ArrowRight") { handled = true; }
      if (handled) { e.preventDefault(); e.stopPropagation(); }
      return;
    }
    var dir = { ArrowLeft: "left", ArrowRight: "right", ArrowUp: "up", ArrowDown: "down" }[k];
    if (dir) {
      if (editing && cur === editing) {
        if (dir === "left" || dir === "right") return;   // the caret moves inside the text
        stopEditing(false);
      }
      if (cur && cur.id === "bar" && (dir === "left" || dir === "right")) { seekBar(dir === "left" ? -10 : 10); handled = true; }
      else if (cur && cur.closest && cur.closest(".range") && cur.getAttribute("role") === "slider" && (dir === "left" || dir === "right")) return;
      else handled = move(dir);
    } else if (k === "Enter") {
      if (!cur) { focusEl(home()); handled = true; }
      else if (isText(cur) && cur !== editing && cur.dataset.tvRo) { startEditing(cur); handled = true; }
      else if (isText(cur) && cur === editing) { setTimeout(function () { stopEditing(true); }, 0); return; }
      else if (cur.tagName === "SELECT") {
        cur.selectedIndex = (cur.selectedIndex + 1) % cur.options.length;
        cur.dispatchEvent(new Event("change", { bubbles: true }));
        handled = true;
      } else if (cur.id === "bar") { if (typeof togglePlay === "function") togglePlay(); handled = true; }
      else return;   // buttons, links and rows activate themselves
    } else if (k === "Back" || k === "GoBack" || k === "BrowserBack") {
      back();
      handled = true;   // Back never falls through to the browser's history
    } else if (k === "Escape") {
      if (openDialog()) return;   // the dialog's own Escape handling (cancel) runs
      handled = back() === "handled";
    } else if (k === "Backspace" && !(isText(cur) && cur === editing)) {
      handled = back() === "handled";
    } else {
      var m = { MediaPlayPause: "playpause", MediaPlay: "play", MediaPause: "pause", MediaStop: "stop",
        MediaTrackNext: "next", MediaFastForward: "next", MediaTrackPrevious: "prev", MediaRewind: "prev" }[k];
      if (m) handled = media(m);
    }
    if (handled) { e.preventDefault(); e.stopPropagation(); }
  }

  // ---------- focus is never lost ----------
  function ensureFocus() {
    if (!remote() || document.hidden) return;
    var a = current();
    if (a && shown(a) && scope().contains(a)) { ring(); return; }
    var list = items();
    if (!list.length) return;
    var pick = null;
    if (lastLost) {
      // Its replacement (same label in the same zone), else the nearest item in that zone, else anywhere.
      var zoneItems = list.filter(function (el) { return zoneOf(el) === lastLost.zone; });
      for (var i = 0; i < zoneItems.length && !pick; i++) if (lastLost.text && label(zoneItems[i]) === lastLost.text) pick = zoneItems[i];
      if (!pick) pick = nearest(zoneItems.length ? zoneItems : list, lastLost.rect);
    }
    focusEl(pick || home(list));
  }
  function label(el) { return ((el.getAttribute("aria-label") || el.textContent || "") + "|" + (el.dataset.tab || el.dataset.tvTab || "")).trim().slice(0, 80); }
  function nearest(list, r) {
    var cx = (r.left + r.right) / 2, cy = (r.top + r.bottom) / 2, pick = null, d = Infinity;
    list.forEach(function (el) { var e = rect(el); var dd = Math.hypot((e.left + e.right) / 2 - cx, (e.top + e.bottom) / 2 - cy); if (dd < d) { d = dd; pick = el; } });
    return pick;
  }

  document.addEventListener("focusin", function (e) {
    if (!remote()) return;
    var t = e.target;
    if (t && t.nodeType === 1 && t !== document.body) {
      if (t !== editing && Date.now() - pointerAt > 600) guardText(t);
      var z = zoneOf(t);
      if (z !== "dialog" && z !== "page") mem[z] = t;
    }
    ring();
    syncRail();
  }, true);
  document.addEventListener("focusout", function (e) {
    if (!remote()) return;
    var t = e.target;
    if (t === editing && !(e.relatedTarget === t)) { /* typing ends when focus really moves on */ setTimeout(function () { if (current() !== t) stopEditing(false); }, 0); }
    if (t && t.getBoundingClientRect) lastLost = { rect: t.getBoundingClientRect(), zone: zoneOf(t), text: label(t) };
    setTimeout(function () { if (current() !== t && t.dataset && t.dataset.tvRo && current() !== t) releaseText(t); ensureFocus(); syncRail(); }, 60);
  }, true);
  window.addEventListener("keydown", onKey, true);
  document.addEventListener("pointerdown", function (e) {
    pointerAt = Date.now();
    var t = e.target;
    if (remote() && isText(t) && t.dataset.tvRo) setTimeout(function () { if (current() === t) startEditing(t); }, 0);
  }, true);

  // ---------- scaling ----------
  function fit() {
    var w = window.innerWidth, h = window.innerHeight;
    if (!w || !h) return;
    var z = 1;
    if (isTv()) z = Math.min(w / CANVAS_W, h / CANVAS_H);
    else if (tvDevice()) z = Math.min(1, w / CANVAS_W, h / CANVAS_H);
    z = Math.round(z * 1000) / 1000;
    if (Math.abs(z - 1) < 0.01) { root.style.removeProperty("zoom"); z = 1; }
    else root.style.setProperty("zoom", String(z));
    root.style.setProperty("--tvw", Math.floor(w / z) + "px");
    root.style.setProperty("--tvh", Math.floor(h / z) + "px");
  }

  // ---------- the menu rail ----------
  function syncRailItems() {
    var sel = document.querySelector('.tabs [data-tab][aria-selected="true"]');
    var tab = sel ? sel.dataset.tab : "lyrics";
    Array.prototype.forEach.call(document.querySelectorAll("[data-tv-tab]"), function (b) {
      if (b.dataset.tvTab === tab) b.setAttribute("aria-current", "page"); else b.removeAttribute("aria-current");
    });
    var st = document.getElementById("station"), out = document.getElementById("tv-station");
    if (st && out) out.textContent = st.textContent;
    var pref = root.dataset.themePref || "system";
    var name = { system: "System", light: "Light", dark: "Dark" }[pref] || "System";
    var tn = document.getElementById("tv-theme-name");
    if (tn) tn.textContent = name;
    var icon = document.getElementById("tv-theme-icon");
    var icons = {
      system: '<path d="M12 2.5a9.5 9.5 0 1 1 0 19 9.5 9.5 0 0 1 0-19zm0 2v15a7.5 7.5 0 0 0 0-15z"/>',
      light: '<circle cx="12" cy="12" r="4.5"/><path d="M11 2.5h2v3h-2zM11 18.5h2v3h-2zM2.5 11h3v2h-3zM18.5 11h3v2h-3zM4.6 6l1.4-1.4 2.1 2.1-1.4 1.4zM15.9 17.3l1.4-1.4 2.1 2.1-1.4 1.4zM4.6 18l2.1-2.1 1.4 1.4L6 19.4zM15.9 6.7 18 4.6l1.4 1.4-2.1 2.1z"/>',
      dark: '<path d="M20.3 14.6A8.5 8.5 0 0 1 9.4 3.7a.75.75 0 0 0-1-.9 9.75 9.75 0 1 0 12.8 12.8.75.75 0 0 0-.9-1z"/>'
    };
    if (icon) icon.innerHTML = icons[pref] || icons.system;
  }
  function wireRail() {
    Array.prototype.forEach.call(document.querySelectorAll("[data-tv-tab]"), function (b) {
      b.addEventListener("click", function () {
        var t = document.querySelector('.tabs [data-tab][data-tab="' + b.dataset.tvTab + '"]');
        if (t) t.click();
        var panel = document.getElementById("p-" + b.dataset.tvTab);
        if (panel) panel.scrollTop = 0;
        delete mem.panel;
        syncRailItems();
      });
    });
    var act = function (name, fn) { var b = document.querySelector('[data-tv-act="' + name + '"]'); if (b) b.addEventListener("click", fn); };
    act("theme", function () {
      var nxt = { system: "light", light: "dark", dark: "system" }[root.dataset.themePref || "system"] || "system";
      var pick = document.querySelector('[data-theme-pick="' + nxt + '"]');
      if (pick) pick.click();
      syncRailItems();
    });
    act("desktop", function () { setMode("desktop"); });
    // Log out asks first. The remote starts on Cancel, Back cancels, and the dialog keeps focus inside it.
    // Confirming takes the app's own sign-out path (/auth/logout ends the Authelia session too) back to the QR sign-in.
    act("logout", function () {
      if (typeof window.openModal !== "function") { location.href = "/auth/logout"; return; }
      window.openModal("delete", { title: "Log out of radio?", body: "You'll be back on the sign-in screen with its QR code.",
        go: "Log out", cancel: "Cancel", danger: true, onYes: function () { location.href = "/auth/logout"; } });
      var c = document.getElementById("sheet-cancel");
      if (c) setTimeout(function () { focusEl(c); }, 0);
    });
    var open = document.getElementById("tv-open");
    if (open) open.addEventListener("click", function () { setMode("tv"); });
    var tabs = document.querySelector(".tabs"), st = document.getElementById("station");
    if (window.MutationObserver) {
      var mo = new MutationObserver(syncRailItems);
      if (tabs) mo.observe(tabs, { subtree: true, attributes: true, attributeFilter: ["aria-selected"] });
      if (st) mo.observe(st, { childList: true, characterData: true, subtree: true });
      mo.observe(root, { attributes: true, attributeFilter: ["data-theme-pref"] });
    }
    syncRailItems();
    var rail = document.querySelector(".tv-rail");
    if (rail) {
      rail.addEventListener("mouseenter", syncRail);
      rail.addEventListener("mouseleave", function () { setTimeout(syncRail, 0); });
      rail.addEventListener("focusin", syncRail);
      rail.addEventListener("focusout", function () { setTimeout(syncRail, 0); });
    }
  }

  // ---------- switching experiences ----------
  var api = { back: back, media: media, move: move, setMode: setMode, version: 2, app: true };
  function railOpen() {
    var rail = document.querySelector(".tv-rail");
    if (!rail || !isTv()) return false;
    if (rail.matches(":hover") || rail.matches(":focus-within")) return true;
    var a = current();
    return !!(a && rail.contains(a));
  }
  function syncRail() {
    if (!isTv()) { delete root.dataset.rail; return; }
    root.dataset.rail = railOpen() ? "open" : "collapsed";
  }
  function apply() {
    if (remote()) { root.dataset.remote = "1"; window.__radioTv = api; }
    else {
      delete root.dataset.remote;
      if (ringed) { ringed.classList.remove("tv-focus"); ringed = null; }
      Array.prototype.forEach.call(document.querySelectorAll("[data-tv-ro]"), releaseText);
    }
    var details = document.getElementById("song-details");
    if (details) {
      if (isTv()) { details.hidden = true; details.open = false; details.setAttribute("inert", ""); }
      else details.removeAttribute("inert");
    }
    syncRail();
    // On a TV the job status is plain text: its details are noise from the couch, so it is out of the focus order.
    // Lyric lines are plain text on a TV, even when they were drawn before switching to the TV experience.
    Array.prototype.forEach.call(document.querySelectorAll(".lyrics-sync p"), function (p) {
      if (isTv()) { if (p.tabIndex >= 0) { p.setAttribute("data-tv-tabbed", "1"); p.removeAttribute("tabindex"); p.removeAttribute("role"); } }
      else if (p.getAttribute("data-tv-tabbed")) { p.removeAttribute("data-tv-tabbed"); p.tabIndex = 0; p.setAttribute("role", "button"); }
    });
    var status = document.getElementById("status");
    if (status) { if (isTv()) { status.tabIndex = -1; status.setAttribute("aria-disabled", "true"); } else status.removeAttribute("tabindex"); }
    var bar = document.getElementById("bar");
    if (bar) { bar.tabIndex = 0; if (isTv()) bar.setAttribute("aria-valuetext", "Seek, left and right"); }
    fit();
  }
  function setMode(mode) {
    try { localStorage.setItem(KEY, mode); } catch (e) {}
    root.dataset.ui = mode;
    mem = {};
    apply();
    window.scrollTo(0, 0);
    setTimeout(function () {
      if (mode === "tv") focusEl(document.getElementById("play") || home());
      else if (tvDevice()) focusEl(document.getElementById("tv-open") || home());
      else { var b = document.getElementById("tv-open"); if (b) b.focus(); }
      if (mode !== "tv" && typeof loadSongDetails === "function" && typeof S !== "undefined") loadSongDetails(S.track);
      syncRail();
    }, 30);
  }

  wireRail();
  apply();
  window.addEventListener("resize", function () { setTimeout(fit, 50); });
  // Start with something focused so the first press of the remote has an anchor.
  if (remote()) setTimeout(function () { if (!current()) focusEl(home()); }, 500);
  setInterval(function () { if (remote() && !current()) ensureFocus(); }, 1500);
})();
