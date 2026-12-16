// helv.io Radio login page (QR sign-in with another device) and the phone's approve screen.
(function () {
  "use strict";
  function $(id) { return document.getElementById(id); }
  function data() {
    try { return JSON.parse(($("share-data") || {}).textContent || "{}"); } catch (e) { return {}; }
  }
  function post(url, body) {
    return fetch(url, { method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}) });
  }

  if (document.readyState === "loading") { document.addEventListener("DOMContentLoaded", boot); } else { boot(); }
  function boot() {
  // ---------- waiting screen ----------
  var qr = $("qr");
  if (qr) {
    var code = $("qr-code"), entry = $("qr-entry"), msg = $("qr-msg"), again = $("qr-new");
    var timer = null, deadline = 0, next = data().next || "/";
    var reviveProxy = function () {
      if (!/^(127\.0\.0\.1|localhost)$/.test(location.hostname) || typeof PalmServiceBridge !== "function") return;
      try {
        var b = new PalmServiceBridge();
        b.onservicecallback = function () {};
        b.call("luna://io.helv.radio.service/start", "{}");
      } catch (e) {}
    };
    var stop = function () { if (timer) { clearTimeout(timer); timer = null; } };
    var ended = function (text) {
      stop();
      qr.classList.add("is-off");
      msg.textContent = text;
      again.hidden = false;
    };
    var poll = function () {
      if (Date.now() > deadline + 15000) return ended("That code expired.");
      fetch("/auth/pair/status", { credentials: "same-origin", cache: "no-store" }).then(function (r) {
        if (r.status === 429) return { status: "pending", slow: true };
        return r.json();
      }).then(function (d) {
        if (d.status === "approved") { stop(); msg.textContent = ""; location.replace(next); return; }
        if (d.status === "denied") return ended("Sign-in was denied.");
        if (d.status === "expired") return ended("That code expired.");
        timer = setTimeout(poll, d.slow ? 6000 : 2000);
      }).catch(function () {
        // On the LG app the page is served by a local proxy. If that proxy is gone,
        // ask the app's local service to start it again before the next poll.
        reviveProxy();
        timer = setTimeout(poll, 4000);
      });
    };
    var start = function () {
      stop();
      again.hidden = true;
      msg.textContent = "";
      qr.classList.remove("is-off");
      post("/auth/pair/start").then(function (r) {
        if (r.status === 429) throw new Error("Too many tries. Wait a few minutes.");
        if (!r.ok) throw new Error("Couldn't get a QR code.");
        return r.json();
      }).then(function (d) {
        qr.innerHTML = d.qr;
        code.textContent = d.code;
        entry.textContent = d.entry;
        deadline = Date.now() + (d.expires_in || 300) * 1000;
        timer = setTimeout(poll, 2000);
      }).catch(function (e) { ended(e.message || "Couldn't get a QR code."); });
    };
    again.addEventListener("click", function () { start(); $("login-oidc").focus(); });
    document.addEventListener("visibilitychange", function () {
      if (!document.hidden && timer) { stop(); poll(); }
    });
    start();
    var oidc = $("login-oidc");
    if (oidc) oidc.focus();
  }

  // ---------- approve screen ----------
  var card = document.querySelector(".approve[data-pair]");
  if (card) {
    var key = card.dataset.pair, ok = $("pair-approve"), no = $("pair-deny"), out = $("pair-msg");
    var busy = false;
    var decide = function (approve) {
      if (busy) return;
      busy = true;
      ok.disabled = no.disabled = true;
      post("/auth/pair/decide", { pair: key, approve: approve }).then(function (r) {
        return r.json().catch(function () { return {}; }).then(function (d) { return { ok: r.ok, d: d }; });
      }).then(function (res) {
        card.classList.add("is-done");
        if (!res.ok) { out.textContent = res.d.detail || "That code isn't waiting anymore."; return; }
        var dev = res.d.device || "device";
        card.querySelector("h1").textContent = approve ? "Signed in" : "Denied";
        card.querySelector(".lead").textContent = approve ? "The " + dev + " is signing in now." : "The " + dev + " wasn't signed in.";
      }).catch(function () {
        busy = false;
        ok.disabled = no.disabled = false;
        out.textContent = "No connection. Try again.";
      });
    };
    ok.addEventListener("click", function () { decide(true); });
    no.addEventListener("click", function () { decide(false); });
    document.addEventListener("keydown", function (e) {
      if (card.classList.contains("is-done")) return;
      if (e.key === "Enter") { e.preventDefault(); decide(true); }
      if (e.key === "Escape") { e.preventDefault(); decide(false); }
    });
    ok.focus();
  }

  // ---------- type the code ----------
  var input = $("pair-code");
  if (input) {
    var go = function () {
      var c = input.value.replace(/[^A-Za-z0-9]/g, "").toUpperCase();
      if (c.length === 8) location.href = "/auth/pair?code=" + c.slice(0, 4) + "-" + c.slice(4);
    };
    $("pair-code-go").addEventListener("click", go);
    input.addEventListener("keydown", function (e) { if (e.key === "Enter") { e.preventDefault(); go(); } });
    input.addEventListener("input", function () {
      var c = input.value.replace(/[^A-Za-z0-9]/g, "").toUpperCase().slice(0, 8);
      input.value = c.length > 4 ? c.slice(0, 4) + "-" + c.slice(4) : c;
    });
  }
  }
})();
