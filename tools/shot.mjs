// node shot.mjs URL out.png width height dpr mobile(0/1) [scrollY]
import { spawn } from "node:child_process";
const [url, out, w, h, dpr, mobile, scrollY, fullPage] = process.argv.slice(2);
const port = 9333 + Math.floor(Math.random() * 500);
const chrome = spawn("google-chrome", ["--headless=new", "--no-sandbox", "--disable-gpu", "--hide-scrollbars", "--autoplay-policy=no-user-gesture-required", "--remote-debugging-port=" + port, "--user-data-dir=/tmp/radio-chrome-" + port, "about:blank"], { stdio: "ignore" });
const sleep = ms => new Promise(r => setTimeout(r, ms));
let target;
for (let i = 0; i < 50 && !target; i++) { await sleep(200); try { target = (await (await fetch("http://127.0.0.1:" + port + "/json/list")).json()).find(t => t.type === "page"); } catch {} }
const ws = new WebSocket(target.webSocketDebuggerUrl);
await new Promise(r => ws.onopen = r);
let id = 0; const pend = {};
ws.onmessage = m => { const d = JSON.parse(m.data); if (process.env.DEBUG && d.method) console.log("EV", d.method, JSON.stringify(d.params).slice(0,300)); if (d.id && pend[d.id]) { pend[d.id](d); delete pend[d.id]; }
  if (d.method === "Runtime.exceptionThrown") console.log("EXC", JSON.stringify(d.params.exceptionDetails).slice(0, 600));
  if (d.method === "Runtime.consoleAPICalled" && ["error","warning"].includes(d.params.type)) console.log("CONSOLE", JSON.stringify(d.params.args).slice(0, 300)); };
const send = (method, params = {}) => new Promise(r => { const i = ++id; pend[i] = r; ws.send(JSON.stringify({ id: i, method, params })); });
await send("Page.enable"); await send("Runtime.enable");
await send("Emulation.setDeviceMetricsOverride", { width: +w, height: +h, deviceScaleFactor: +dpr, mobile: mobile === "1" });
if (mobile === "1") await send("Emulation.setUserAgentOverride", { userAgent: "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1" });
if (process.env.SCHEME) await send("Emulation.setEmulatedMedia", { features: [{ name: "prefers-color-scheme", value: process.env.SCHEME }] });
await send("Page.navigate", { url });
await sleep(2500);
if (scrollY && +scrollY) { await send("Runtime.evaluate", { expression: "window.scrollTo(0," + scrollY + ")" }); await sleep(500); }
if (process.env.EVAL) { const ev = await send("Runtime.evaluate", { expression: process.env.EVAL, awaitPromise: true, returnByValue: true }); console.log("EVAL", JSON.stringify(ev.result).slice(0, 800)); }
let clip;
if (fullPage === "1") {
  const m = await send("Page.getLayoutMetrics");
  const ch = Math.ceil(m.result.cssContentSize.height);
  await send("Emulation.setDeviceMetricsOverride", { width: +w, height: ch, deviceScaleFactor: +dpr, mobile: mobile === "1" });
  await sleep(600);
}
const r = await send("Page.captureScreenshot", { format: "png" });
(await import("node:fs")).writeFileSync(out, Buffer.from(r.result.data, "base64"));
ws.close(); chrome.kill();
console.log("saved", out);
process.exit(0);
