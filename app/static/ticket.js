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

  function start() {
    var d = data().ticket;
    if (!d || !$("ticket-form")) return;
    var form = $("ticket-form"), ta = $("ticket-prompt"), go = $("ticket-go");
    ta.addEventListener("input", count);
    ta.addEventListener("keydown", function (e) {
      if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); form.requestSubmit(); }
      if (e.key === "Escape") { ta.value = ""; count(); }
    });
    form.addEventListener("submit", function (e) {
      e.preventDefault();
      var prompt = ta.value.trim();
      if (prompt.length < 3) { say("Tell us a little more about the song you'd like."); ta.focus(); return; }
      go.disabled = true;
      fetch(base + "/go", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ prompt: prompt }) })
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
