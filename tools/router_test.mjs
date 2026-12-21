// Headless Chrome checks for the slash router. Usage: node tools/router_test.mjs http://localhost:8822 [station_id]
import { spawn } from "node:child_process";
const base = (process.argv[2] || "http://localhost:8822").replace(/\/$/, "");
const stationId = process.argv[3] || "";
const port = 9800 + Math.floor(Math.random() * 150);
const chrome = spawn("google-chrome", ["--headless=new", "--no-sandbox", "--disable-gpu", "--remote-debugging-port=" + port, "--user-data-dir=/tmp/radio-router-" + port, "about:blank"], { stdio: "ignore" });
const sleep = ms => new Promise(r => setTimeout(r, ms));
let target;
for (let i = 0; i < 50 && !target; i++) { await sleep(200); try { target = (await (await fetch("http://127.0.0.1:" + port + "/json/list")).json()).find(t => t.type === "page"); } catch {} }
const ws = new WebSocket(target.webSocketDebuggerUrl);
await new Promise(r => ws.onopen = r);
let id = 0; const pend = {}; const errors = [];
ws.onmessage = m => {
  const d = JSON.parse(m.data);
  if (d.id && pend[d.id]) { pend[d.id](d); delete pend[d.id]; }
  if (d.method === "Runtime.exceptionThrown") errors.push(JSON.stringify(d.params.exceptionDetails.exception?.description || d.params.exceptionDetails.text).slice(0, 200));
  if (d.method === "Runtime.consoleAPICalled" && d.params.type === "error") errors.push(JSON.stringify(d.params.args).slice(0, 200));
  if (d.method === "Network.responseReceived" && d.params.response.status >= 400 && !/lyrics|\/media\//.test(d.params.response.url)) errors.push(d.params.response.status + " " + d.params.response.url);
};
const send = (method, params = {}) => new Promise(r => { const i = ++id; pend[i] = r; ws.send(JSON.stringify({ id: i, method, params })); });
const ev = async expr => { const r = await send("Runtime.evaluate", { expression: expr, awaitPromise: true, returnByValue: true }); if (r.result.exceptionDetails) throw new Error(JSON.stringify(r.result.exceptionDetails)); return r.result.result.value; };
const go = async path => { await send("Page.navigate", { url: base + path }); await sleep(1800); };
const where = () => ev("location.pathname + location.search + location.hash");
const tab = () => ev("(document.querySelector('.tabs [aria-selected=true]')||{}).dataset?.tab");
let fails = 0;
const check = (name, ok, info) => { console.log((ok ? "ok   " : "FAIL ") + name + (ok ? "" : "  -> " + JSON.stringify(info))); if (!ok) fails++; };
await send("Page.enable"); await send("Runtime.enable"); await send("Network.enable");
await send("Emulation.setDeviceMetricsOverride", { width: 390, height: 844, deviceScaleFactor: 2, mobile: true });

// Direct loads
for (const [path, want] of [["/", "lyrics"], ["/lyrics", "lyrics"], ["/vibe", "vibe"], ["/stations", "stations"], ["/singles", "singles"], ["/library", "library"], ["/history", "history"]]) {
  errors.length = 0;
  await go(path);
  const t = await tab(); const w = await where();
  check("direct " + path, t === want && !w.includes("#") && errors.length === 0, { t, w, errors });
}
if (stationId) {
  await go("/stations/" + stationId);
  const r = await ev("(()=>{const c=document.querySelector('.station-card[data-station=\"" + stationId + "\"]'); const b=c&&c.querySelector('.station-tracks'); return {card:!!c, open: !!(b && !b.hidden), tab: document.querySelector('.tabs [aria-selected=true]').dataset.tab}})()");
  check("direct /stations/<id> opens that station", r.card && r.open && r.tab === "stations", r);
}

// Legacy hash upgrade
await go("/#library");
let w = await where();
check("/#library upgrades to /library", w === "/library" && (await tab()) === "library", w);
await go("/#tune");
w = await where();
check("/#tune upgrades to /vibe", w === "/vibe" && (await tab()) === "vibe", w);

// Tab clicks update the path, no hashes
await go("/");
for (const t of ["vibe", "stations", "singles", "library", "history", "lyrics"]) {
  await ev("document.querySelector('.tabs [data-tab=" + t + "]').click()"); await sleep(400);
  w = await where();
  check("click " + t + " -> " + (t === "lyrics" ? "/" : "/" + t), w === (t === "lyrics" ? "/" : "/" + t) && (await tab()) === t, w);
}
const hrefs = await ev("[...document.querySelectorAll('.tabs [data-tab]')].map(a => a.tagName + ':' + a.getAttribute('href')).join(' ')");
check("tabs are links", hrefs === "A:/ A:/vibe A:/stations A:/singles A:/library A:/history", hrefs);

// Back / Forward across tabs
await ev("history.back()"); await sleep(500);
w = await where(); check("Back -> /history", w === "/history" && (await tab()) === "history", w);
await ev("history.back()"); await sleep(500);
w = await where(); check("Back -> /library", w === "/library" && (await tab()) === "library", w);
await ev("history.forward()"); await sleep(500);
w = await where(); check("Forward -> /history", w === "/history" && (await tab()) === "history", w);

// Library search in the URL
await go("/library");
const len0 = await ev("history.length");
for (const ch of ["t", "te", "tea"]) { await ev("(()=>{const q=document.querySelector('#library-q'); q.value=" + JSON.stringify(ch) + "; q.dispatchEvent(new Event('input'))})()"); await sleep(120); }
await sleep(700);
w = await where();
const len1 = await ev("history.length");
check("typing tea -> /library?q=tea", w === "/library?q=tea", w);
check("typing uses replaceState (no history growth)", len1 === len0, { len0, len1 });
const titles = () => ev("[...document.querySelectorAll('#library li b')].map(b => b.textContent)");
let rows = await titles();
check("search filters results", rows.length === 1 && /Tea/.test(rows[0]), rows);

await go("/library?q=tea");
rows = await titles();
check("reload /library?q=tea restores query and results", (await ev("document.querySelector('#library-q').value")) === "tea" && rows.length === 1 && /Tea/.test(rows[0]) && (await where()) === "/library?q=tea", { rows, w: await where() });

// Sort and filters push history entries and survive reload
await ev("(()=>{const s=document.querySelector('#library-sort'); s.value='oldest'; s.dispatchEvent(new Event('change'))})()"); await sleep(500);
w = await where(); check("sort -> /library?q=tea&sort=oldest", w === "/library?q=tea&sort=oldest", w);
await go("/library?q=tea&sort=oldest&rating=liked");
const ui = await ev("({sort: document.querySelector('#library-sort').value, liked: document.querySelector('#p-library [data-rate=liked]').getAttribute('aria-pressed')})");
check("reload keeps sort and rating", ui.sort === "oldest" && ui.liked === "true", ui);
await go("/library?liked=1");
check("liked=1 selects Liked", (await ev("document.querySelector('#p-library [data-rate=liked]').getAttribute('aria-pressed')")) === "true");
await go("/library?sort=oldest");
await ev("history.back()"); await sleep(600);
// previous entry is liked=1
w = await where(); check("Back returns to previous filter URL", w === "/library?liked=1" && (await ev("document.querySelector('#p-library [data-rate=liked]').getAttribute('aria-pressed')")) === "true", w);
await ev("document.querySelector('#filters-clear').click()"); await sleep(500);
w = await where(); check("Clear -> /library", w === "/library", w);

// Unknown path is a 404 from the server
const st404 = await fetch(base + "/nope").then(r => r.status);
const api404 = await fetch(base + "/api/nonexistent").then(r => r.status);
check("/nope 404 and /api/nonexistent 404", st404 === 404 && api404 === 404, { st404, api404 });

console.log(fails ? fails + " failed" : "router ok");
ws.close(); chrome.kill();
process.exit(fails ? 1 : 0);
