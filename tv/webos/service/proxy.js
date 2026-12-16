// Local reverse proxy for the Radio webOS app.
//
// The TV app loads http://127.0.0.1:<port>/ instead of https://radio.helv.io/ so this
// service can add the remote-control script (tv-nav.js) to every HTML page: Radio,
// its login page and the Authelia sign-in page. Requests are forwarded to the real
// hosts, so the app keeps working exactly like the website.
//
// Routes:  /__a/...  -> https://auth.helv.io/...   (Authelia)
//          /__tv/tv-nav.js -> the remote-control script
//          everything else -> https://radio.helv.io/...
"use strict";

var http = require("http");
var https = require("https");
var zlib = require("zlib");
var fs = require("fs");
var path = require("path");

var RADIO_HOST = "radio.helv.io";
var AUTH_HOST = "auth.helv.io";
var AUTH_PREFIX = "/__a";
var TV_PREFIX = "/__tv/";
var PORT = 47831;

function log(msg) {
  try { fs.appendFileSync(path.join(__dirname, "proxy.log"), new Date().toISOString() + " " + msg + "\n"); } catch (e) {}
}

function localOrigin(req) {
  return "http://" + (req.headers.host || "127.0.0.1:" + PORT);
}

// Rewrite absolute URLs that point at Radio or Authelia so the browser stays on the proxy.
function rewriteUrls(text, origin) {
  return text
    .split("https://" + RADIO_HOST).join(origin)
    .split("https://" + AUTH_HOST).join(origin + AUTH_PREFIX);
}

function rewriteLocation(loc, origin) {
  if (!loc) return loc;
  if (loc.indexOf("https://" + RADIO_HOST) === 0) return origin + loc.slice(("https://" + RADIO_HOST).length);
  if (loc.indexOf("https://" + AUTH_HOST) === 0) return origin + AUTH_PREFIX + loc.slice(("https://" + AUTH_HOST).length);
  return loc;
}

// Cookies: the proxy is plain http on loopback, so drop Secure; SameSite=None needs Secure, so relax it.
function rewriteCookie(c) {
  return c.split(";").map(function (p) { return p.trim(); }).filter(function (p) {
    var l = p.toLowerCase();
    return l !== "secure" && l.indexOf("domain=") !== 0;
  }).map(function (p) {
    return p.toLowerCase() === "samesite=none" ? "SameSite=Lax" : p;
  }).join("; ");
}

function injectScript(html) {
  var tag = '<script src="' + TV_PREFIX + 'tv-nav.js"><\/script>';
  var i = html.search(/<\/head>/i);
  if (i < 0) i = html.search(/<\/body>/i);
  if (i < 0) return html + tag;
  return html.slice(0, i) + tag + html.slice(i);
}

function decode(buf, enc) {
  enc = (enc || "").toLowerCase();
  if (enc === "gzip") return zlib.gunzipSync(buf);
  if (enc === "deflate") return zlib.inflateSync(buf);
  if (enc === "br") return zlib.brotliDecompressSync(buf);
  return buf;
}

function serveTvAsset(req, res, name) {
  var file = path.join(__dirname, path.basename(name));
  fs.readFile(file, function (err, data) {
    if (err) { res.writeHead(404); res.end("not found"); return; }
    res.writeHead(200, { "Content-Type": "application/javascript; charset=utf-8", "Cache-Control": "no-cache" });
    res.end(data);
  });
}

// Waiting page that retries Radio by itself with backoff (2 s, 4 s, 8 s, 16 s, then every 30 s),
// so a 404 or 5xx while the server restarts on a deploy, or a network error, never sticks on screen.
function retryPage(res, status, why, attempt) {
  var delay = Math.min(30, 2 * Math.pow(2, Math.min(attempt, 4)));
  var next = "/?__retry=" + (attempt + 1);
  res.writeHead(status, { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" });
  res.end("<!doctype html><html><head><meta charset='utf-8'><meta http-equiv='refresh' content='" + delay + ";url=" + next + "'></head>" +
    "<body style='background:#0A0E1A;color:#F7EFE6;font-family:sans-serif;display:flex;" +
    "align-items:center;justify-content:center;height:100vh;margin:0;text-align:center'><div><h1 style='font-weight:500'>Radio isn't reachable right now</h1><p>" +
    String(why).replace(/</g, "&lt;") + "</p><p>Trying again in " + delay + " s.</p><p><a href='" + next + "' style='color:#FFC24B'>Try now</a></p>" +
    '<script>setTimeout(function(){location.replace(' + JSON.stringify(next) + ')},' + (delay * 1000) + ');<\/script>' +
    '<script src="' + TV_PREFIX + 'tv-nav.js"><\/script></div></body></html>');
}

function retryAttempt(p) {
  var m = /[?&]__retry=(\d+)/.exec(p);
  return m ? Math.min(20, parseInt(m[1], 10) || 0) : 0;
}

function offlinePage(res, why) {
  res.writeHead(502, { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" });
  res.end("<!doctype html><html><body style='background:#0A0E1A;color:#F7EFE6;font-family:sans-serif;display:flex;" +
    "align-items:center;justify-content:center;height:100vh;margin:0;text-align:center'><div><h1>Radio isn't reachable</h1><p>" +
    String(why).replace(/</g, "&lt;") + "</p><p><a href='/' style='color:#FFC24B'>Try again</a></p>" +
    '<script src="' + TV_PREFIX + 'tv-nav.js"><\/script></div></body></html>');
}

function rewriteBack(ref, origin) {
  // Referer from the proxy origin -> the upstream's own origin.
  if (ref.indexOf(origin + AUTH_PREFIX) === 0) return "https://" + AUTH_HOST + ref.slice((origin + AUTH_PREFIX).length);
  if (ref.indexOf(origin) === 0) return "https://" + RADIO_HOST + ref.slice(origin.length);
  return ref;
}

function handle(req, res) {
  var origin = localOrigin(req);
  var p = req.url || "/";
  if (p.indexOf(TV_PREFIX) === 0) return serveTvAsset(req, res, p.slice(TV_PREFIX.length).split("?")[0]);

  var host = RADIO_HOST, upPath = p;
  if (p === AUTH_PREFIX || p.indexOf(AUTH_PREFIX + "/") === 0 || p.indexOf(AUTH_PREFIX + "?") === 0) {
    host = AUTH_HOST;
    upPath = p.slice(AUTH_PREFIX.length) || "/";
  }

  var headers = {};
  Object.keys(req.headers).forEach(function (k) { headers[k] = req.headers[k]; });
  headers.host = host;
  headers["accept-encoding"] = "gzip";
  if (headers.origin) headers.origin = "https://" + host;
  if (headers.referer) headers.referer = rewriteBack(headers.referer, origin);
  delete headers["x-forwarded-for"];

  var pageLoad = (req.method === "GET" || req.method === "HEAD") && /text\/html/i.test(String(req.headers.accept || "")) && host === RADIO_HOST;
  var attempt = retryAttempt(p);
  if (pageLoad && attempt) upPath = upPath.replace(/([?&])__retry=\d+&?/, "$1").replace(/[?&]$/, "");

  var upstream = https.request({ host: host, port: 443, method: req.method, path: upPath, headers: headers }, function (up) {
    if (pageLoad && (up.statusCode === 404 || up.statusCode >= 500)) {
      up.resume();
      log("page error " + up.statusCode + " " + upPath + ", retry " + attempt);
      return retryPage(res, up.statusCode, "HTTP " + up.statusCode, attempt);
    }
    var out = {};
    Object.keys(up.headers).forEach(function (k) { out[k] = up.headers[k]; });
    if (out.location) out.location = rewriteLocation(out.location, origin);
    if (out["set-cookie"]) out["set-cookie"] = out["set-cookie"].map(rewriteCookie);
    delete out["strict-transport-security"];

    var type = String(out["content-type"] || "");
    var rewrite = /text\/html|javascript|text\/css|application\/json|manifest|text\/plain/i.test(type);
    if (!rewrite) {
      res.writeHead(up.statusCode, out);
      up.pipe(res);
      return;
    }
    var chunks = [];
    up.on("data", function (c) { chunks.push(c); });
    up.on("end", function () {
      var body;
      try { body = decode(Buffer.concat(chunks), out["content-encoding"]); }
      catch (e) { body = Buffer.concat(chunks); }
      var text = rewriteUrls(body.toString("utf8"), origin);
      if (/text\/html/i.test(type) && req.method !== "HEAD") text = injectScript(text);
      var buf = Buffer.from(text, "utf8");
      delete out["content-encoding"];
      delete out["transfer-encoding"];
      out["content-length"] = buf.length;
      res.writeHead(up.statusCode, out);
      res.end(req.method === "HEAD" ? undefined : buf);
    });
  });
  upstream.on("error", function (e) {
    log("upstream error " + host + upPath + " " + e.message);
    if (!res.headersSent) { if (pageLoad) retryPage(res, 502, e.message, attempt); else offlinePage(res, e.message); } else res.end();
  });
  upstream.setTimeout(60000, function () { upstream.destroy(new Error("timeout")); });
  req.pipe(upstream);
}

var server = null;
function start(cb) {
  if (server) { if (cb) cb(null, PORT); return; }
  var s = http.createServer(handle);
  s.on("error", function (e) {
    log("listen error " + e.message);
    server = null;
    if (cb) cb(e);
  });
  s.listen(PORT, "127.0.0.1", function () {
    server = s;
    log("listening on " + PORT);
    if (cb) cb(null, PORT);
  });
}

exports.start = start;
exports.PORT = PORT;
exports._handle = handle;
exports.log = log;
