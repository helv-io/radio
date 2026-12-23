// helv.io Radio service worker: offline app shell + a small cache of recent tracks.
const VERSION = "radio-v44";
// index.html loads app.css, app.js and tv.js with ?v=<release>, so a page and its scripts always come from one release.
const ASSET_V = "?v=0.39.2";
const SHELL = "shell-" + VERSION;
const TRACKS = "tracks-v1";
const KEEP_TRACKS = 12;
const SHELL_FILES = ["/", "/static/app.css" + ASSET_V, "/static/app.js" + ASSET_V, "/static/tv.js" + ASSET_V, "/manifest.webmanifest",
  "/static/fonts/fraunces.woff2", "/static/fonts/jakarta.woff2",
  "/static/icons/icon-192.png", "/static/icons/icon-512.png", "/static/icons/radio-icon.svg", "/static/icons/placeholder.png"];

self.addEventListener("install", e => {
  e.waitUntil(caches.open(SHELL).then(c => c.addAll(SHELL_FILES.map(u => new Request(u, { credentials: "same-origin", cache: "reload" })))).catch(() => {}));
  self.skipWaiting();
});

self.addEventListener("activate", e => {
  e.waitUntil((async () => {
    for (const k of await caches.keys()) if (k !== SHELL && k !== TRACKS) await caches.delete(k);
    await self.clients.claim();
  })());
});

const okToCache = r => r && r.ok && r.type === "basic" && !r.redirected;

async function shellFirstNetwork(req) {
  // Network first so a fresh deploy (and an Authelia redirect when signed out) always wins.
  try {
    const r = await fetch(req);
    // A navigation can't use a redirected response (the Authelia sign-in bounce), so re-issue it as a
    // redirect the browser will follow to the login portal instead of failing with a network error.
    if (r.redirected && req.mode === "navigate") return Response.redirect(r.url, 302);
    if (okToCache(r)) (await caches.open(SHELL)).put(req.mode === "navigate" ? "/" : req, r.clone());
    return r;
  } catch {
    return (await caches.match(req.mode === "navigate" ? "/" : req, { ignoreSearch: true })) || Response.error();
  }
}

async function staleWhileRevalidate(req) {
  const cache = await caches.open(SHELL);
  const hit = await cache.match(req);
  const net = fetch(req).then(r => { if (okToCache(r)) cache.put(req, r.clone()); return r; }).catch(() => hit);
  return hit || net;
}

async function rangeFromCache(req) {
  const cache = await caches.open(TRACKS);
  const hit = await cache.match(req.url, { ignoreSearch: true });
  if (!hit) return fetch(req);
  const range = req.headers.get("range");
  if (!range) return hit;
  const buf = await hit.arrayBuffer();
  const m = /bytes=(\d*)-(\d*)/.exec(range) || [];
  const start = m[1] ? +m[1] : 0, end = m[2] ? Math.min(+m[2], buf.byteLength - 1) : buf.byteLength - 1;
  return new Response(buf.slice(start, end + 1), { status: 206, headers: {
    "Content-Type": hit.headers.get("Content-Type") || "audio/mpeg",
    "Content-Range": "bytes " + start + "-" + end + "/" + buf.byteLength,
    "Content-Length": String(end - start + 1), "Accept-Ranges": "bytes" } });
}

self.addEventListener("fetch", e => {
  const url = new URL(e.request.url);
  if (url.origin !== location.origin || e.request.method !== "GET") return;
  if (url.pathname.startsWith("/api/")) return;              // always live
  if (url.pathname.startsWith("/s/")) return;               // public share links: never touch the app shell
  if (url.pathname.startsWith("/t/")) return;               // public ticket pages: same
  if (/^\/stations\/[A-Za-z0-9_-]+/.test(url.pathname)) return;   // shared station pages: never cache them as the app shell
  if (url.pathname.startsWith("/auth/")) return;            // sign-in and invites: always the network
  if (url.pathname === "/dev") return;                       // owner's bench: never cache it as the app shell
  if (/^\/media\/.+\.(mp3|flac)$/.test(url.pathname)) return e.respondWith(rangeFromCache(e.request));
  if (/^\/media\/.+\.png$/.test(url.pathname)) return e.respondWith(staleWhileRevalidate(e.request));
  if (e.request.mode === "navigate" || url.pathname === "/") return e.respondWith(shellFirstNetwork(e.request));
  // App code is network first, so new HTML never runs with a stale stylesheet or script.
  if (/^\/static\/(app\.css|app\.js|dev\.js)$/.test(url.pathname) || url.pathname === "/manifest.webmanifest") return e.respondWith(shellFirstNetwork(e.request));
  if (url.pathname.startsWith("/static/")) return e.respondWith(staleWhileRevalidate(e.request));
});

// The page asks us to keep a copy of each track it plays, so a flaky connection doesn't stop the music.
self.addEventListener("message", e => {
  const d = e.data || {};
  if (d.type === "drop-track" && d.url) { e.waitUntil(caches.open(TRACKS).then(c => c.delete(d.url, { ignoreSearch: true })).catch(() => {})); return; }
  if (d.type !== "cache-track" || !d.url) return;
  e.waitUntil((async () => {
    const cache = await caches.open(TRACKS);
    if (!(await cache.match(d.url))) {
      const r = await fetch(d.url, { credentials: "same-origin" });
      if (okToCache(r) && r.status === 200) await cache.put(d.url, r);
    }
    const keys = await cache.keys();
    for (const k of keys.slice(0, Math.max(0, keys.length - KEEP_TRACKS))) await cache.delete(k);
  })().catch(() => {}));
});
