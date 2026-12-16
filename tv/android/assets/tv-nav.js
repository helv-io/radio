// Radio TV: D-pad navigation, visible focus, media keys. Injected by the TV wrappers
// (Android WebView, and the webOS local proxy). Lives in tv/shared/tv-nav.js.
(function () {
  if (window.__radioTv) return;
  var SEL = 'a[href],button,input:not([type=hidden]),select,textarea,summary,audio[controls],video[controls],[tabindex],[contenteditable=true]';

  function visible(el) {
    if (el.disabled || el.getAttribute('aria-hidden') === 'true') return false;
    var r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    for (var n = el; n && n.nodeType === 1; n = n.parentElement) {
      if (n.hidden || n.hasAttribute('inert')) return false;
      var s = getComputedStyle(n);
      if (s.display === 'none' || s.visibility === 'hidden') return false;
    }
    return true;
  }
  function scope() {
    var dl = document.querySelectorAll('dialog[open]');
    if (dl.length) return dl[dl.length - 1];
    var pops = document.querySelectorAll('[popover]');
    for (var i = pops.length - 1; i >= 0; i--) {
      try { if (pops[i].matches(':popover-open') && pops[i].querySelector(SEL)) return pops[i]; } catch (e) {}
    }
    return document;
  }
  function items() {
    return Array.prototype.filter.call(scope().querySelectorAll(SEL), function (el) {
      return el.tabIndex >= 0 && visible(el);
    });
  }
  function center(el) {
    var r = el.getBoundingClientRect();
    return { x: (r.left + r.right) / 2, y: (r.top + r.bottom) / 2, r: r };
  }
  function current() {
    var a = document.activeElement;
    if (!a || a === document.body || a === document.documentElement) return null;
    return a;
  }
  function firstItem(list) {
    var pref = document.querySelector('[autofocus]');
    if (pref && list.indexOf(pref) >= 0) return pref;
    var best = list[0], bc = best && center(best);
    list.forEach(function (el) {
      var c = center(el);
      if (c.y < bc.y - 8 || (Math.abs(c.y - bc.y) <= 8 && c.x < bc.x)) { best = el; bc = c; }
    });
    return best;
  }
  function focusEl(el) {
    if (!el) return;
    try { el.focus({ preventScroll: true }); } catch (e) { el.focus(); }
    mark();
    try { el.scrollIntoView({ block: 'nearest', inline: 'nearest' }); } catch (e) {}
  }

  // Visible focus ring on the element the remote is on. Drawn with inline styles
  // (allowed by the page CSP, unlike an injected <style>) and restored afterwards.
  var marked = null, saved = null;
  function unmark() {
    if (marked && saved) {
      marked.style.setProperty("outline", saved.outline, saved.outlineP);
      marked.style.setProperty("outline-offset", saved.offset, saved.offsetP);
      if (!saved.outline && !saved.offset && marked.getAttribute("style") === "") marked.removeAttribute("style");
    }
    marked = null; saved = null;
  }
  function mark() {
    var a = current();
    if (a && a.matches && a.matches(SEL)) {
      if (a === marked) return;
      unmark();
      saved = {
        outline: a.style.getPropertyValue("outline"), outlineP: a.style.getPropertyPriority("outline"),
        offset: a.style.getPropertyValue("outline-offset"), offsetP: a.style.getPropertyPriority("outline-offset")
      };
      a.style.setProperty("outline", "4px solid #f5920b", "important");
      a.style.setProperty("outline-offset", "3px", "important");
      marked = a;
    } else unmark();
  }

  function move(dir) {
    var list = items();
    if (!list.length) return false;
    var cur = current();
    if (cur && list.indexOf(cur) < 0) {
      // focus sits on a child (e.g. inside a contenteditable); climb
      for (var p = cur.parentElement; p; p = p.parentElement) if (list.indexOf(p) >= 0) { cur = p; break; }
    }
    if (!cur || list.indexOf(cur) < 0) { focusEl(firstItem(list)); return true; }
    // Range inputs: left/right adjust the value natively.
    if (cur.tagName === 'INPUT' && cur.type === 'range' && (dir === 'left' || dir === 'right')) return false;
    var c = center(cur), best = null, bestScore = Infinity;
    list.forEach(function (el) {
      if (el === cur) return;
      var e = center(el);
      var dx = e.x - c.x, dy = e.y - c.y;
      var primary, secondary;
      if (dir === 'left') { if (dx >= -2) return; primary = -dx; secondary = Math.abs(dy); }
      else if (dir === 'right') { if (dx <= 2) return; primary = dx; secondary = Math.abs(dy); }
      else if (dir === 'up') { if (dy >= -2) return; primary = -dy; secondary = Math.abs(dx); }
      else { if (dy <= 2) return; primary = dy; secondary = Math.abs(dx); }
      // Overlap on the cross axis is preferred (same row / same column).
      var overlap;
      if (dir === 'left' || dir === 'right') overlap = Math.min(c.r.bottom, e.r.bottom) - Math.max(c.r.top, e.r.top);
      else overlap = Math.min(c.r.right, e.r.right) - Math.max(c.r.left, e.r.left);
      var score = primary + secondary * (overlap > 0 ? 0.5 : 3);
      if (score < bestScore) { bestScore = score; best = el; }
    });
    if (!best) return true;
    focusEl(best);
    return true;
  }

  function activate() {
    var cur = current();
    if (!cur) { var l = items(); if (l.length) focusEl(firstItem(l)); return true; }
    var tag = cur.tagName;
    if (tag === 'TEXTAREA' || cur.isContentEditable) return false;
    if (tag === 'INPUT') {
      var t = (cur.type || 'text').toLowerCase();
      if (['checkbox', 'radio', 'button', 'submit', 'reset', 'range', 'color'].indexOf(t) >= 0) { cur.click(); return true; }
      return false; // text-like: let the keyboard / page handle Enter
    }
    if (tag === 'SELECT') return false;
    cur.click();
    return true;
  }

  function keyName(e) {
    var k = e.key;
    if (k && k !== 'Unidentified') return k;
    var m = { 37: 'ArrowLeft', 38: 'ArrowUp', 39: 'ArrowRight', 40: 'ArrowDown', 13: 'Enter', 461: 'Back', 27: 'Escape',
      415: 'MediaPlay', 19: 'MediaPause', 413: 'MediaStop', 417: 'MediaFastForward', 412: 'MediaRewind',
      10252: 'MediaPlayPause', 425: 'MediaTrackNext', 424: 'MediaTrackPrevious', 179: 'MediaPlayPause', 176: 'MediaTrackNext', 177: 'MediaTrackPrevious' };
    return m[e.keyCode] || k;
  }

  function clickId(id) { var b = document.getElementById(id); if (b) { b.click(); return true; } return false; }
  function media(kind) {
    var a = document.querySelector('audio');
    if (kind === 'playpause') {
      if (clickId('play')) return true;
      if (a) { if (a.paused) a.play(); else a.pause(); return true; }
    } else if (kind === 'play') {
      if (a && !a.paused) return true;
      if (clickId('play')) return true;
      if (a) { a.play(); return true; }
    } else if (kind === 'pause' || kind === 'stop') {
      if (a && a.paused) return true;
      if (clickId('play')) return true;
      if (a) { a.pause(); return true; }
    } else if (kind === 'next') {
      if (clickId('skip')) return true;
    } else if (kind === 'prev') {
      if (clickId('prev')) return true;
    }
    return false;
  }

  // Back: returns 'handled' if a modal/menu was closed or an input left, else 'none'.
  function back() {
    var d = document.querySelectorAll('dialog[open]');
    if (d.length) {
      var top = d[d.length - 1];
      var ev = new KeyboardEvent('keydown', { key: 'Escape', code: 'Escape', bubbles: true, cancelable: true });
      (current() && top.contains(current()) ? current() : top).dispatchEvent(ev);
      if (top.open) {
        var cancel = top.querySelector('#sheet-cancel,#ask-cancel,[data-cancel]');
        if (cancel) cancel.click(); else top.close();
      }
      setTimeout(mark, 50);
      return 'handled';
    }
    var filters = document.getElementById('library-filters');
    if (filters && !filters.hidden) {
      document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', code: 'Escape', bubbles: true, cancelable: true }));
      var ft = document.getElementById('filters-toggle');
      if (!filters.hidden && ft) ft.click();
      return 'handled';
    }
    var expanded = document.querySelector('[aria-expanded=true][aria-controls]');
    if (expanded) { expanded.click(); return 'handled'; }
    var a = current();
    if (a && (a.tagName === 'INPUT' || a.tagName === 'TEXTAREA')) { a.blur(); return 'handled'; }
    return 'none';
  }

  document.addEventListener('keydown', function (e) {
    var k = keyName(e), handled = false;
    if (e.altKey || e.ctrlKey || e.metaKey) return;
    switch (k) {
      case 'ArrowLeft': handled = !e.shiftKey && move('left'); break;
      case 'ArrowRight': handled = !e.shiftKey && move('right'); break;
      case 'ArrowUp': handled = move('up'); break;
      case 'ArrowDown': handled = move('down'); break;
      case 'Enter': handled = activate(); break;
      case 'MediaPlayPause': handled = media('playpause'); break;
      case 'MediaPlay': handled = media('play'); break;
      case 'MediaPause': handled = media('pause'); break;
      case 'MediaStop': handled = media('stop'); break;
      case 'MediaTrackNext': case 'MediaFastForward': handled = media('next'); break;
      case 'MediaTrackPrevious': case 'MediaRewind': handled = media('prev'); break;
      case 'GoBack': case 'BrowserBack': handled = back() === 'handled'; break;
    }
    if (handled) { e.preventDefault(); e.stopPropagation(); }
  }, true);

  document.addEventListener('focusin', mark, true);
  document.addEventListener('focusout', function () { setTimeout(mark, 0); }, true);

  // TV scaling: some TV WebViews lay pages out in a small CSS viewport (the TCL
  // uses 960x540), so pages sized for a desktop get clipped. Zoom out just enough
  // that the layout viewport is at least 1280x720 CSS px, which leaves an
  // overscan margin. Screens already that big (or bigger) are left alone.
  var TARGET_W = 1280, TARGET_H = 720;
  var baseW = 0, baseH = 0, appliedZoom = 1;
  function fitViewport() {
    var root = document.documentElement;
    if (!root) return;
    var w = window.innerWidth, h = window.innerHeight;
    if (!w || !h) return;
    // Measure the unzoomed viewport once per size change.
    if (!baseW) { baseW = w * appliedZoom; baseH = h * appliedZoom; }
    var z = Math.min(1, baseW / TARGET_W, baseH / TARGET_H);
    z = Math.round(z * 1000) / 1000;
    if (Math.abs(z - appliedZoom) < 0.005) return;
    appliedZoom = z;
    if (z < 1) root.style.setProperty("zoom", String(z));
    else root.style.removeProperty("zoom");
  }

  function boot() {
    fitViewport();
    window.addEventListener("resize", function () { setTimeout(fitViewport, 50); });
    // Start with something focused so the first arrow press has an anchor.
    setTimeout(function () {
      if (!current()) { var l = items(); if (l.length) focusEl(firstItem(l)); }
      mark();
    }, 400);
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot); else boot();

  window.__radioTv = { back: back, media: media, move: move, activate: activate, version: 1 };
})();
