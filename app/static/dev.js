// Maestro's bench. Talks only to /api/dev, which runs the station's own compose path.
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];

const VIBE = {
  energy: ["Soft and easy", "A gentle lift", "Bright and moving", "Let's dance"],
  scene: ["Sunday kitchen", "Late at night", "Out on a drive", "Rain on the windows", "Getting ready"],
  era: ["Right now", "The 60s", "The 70s", "The 80s", "The 90s", "Timeless"],
};
const INSTRUMENTS = ["Piano", "Acoustic guitar", "Warm bass", "Soft drums", "Strings", "Synths", "Horns"];

const B = {
  genres: [], moods: [], limits: { genres: 4, instruments: 4 },
  picked: { genres: [], mood: "", vocals: true, energy: "", scene: "", era: "", instruments: [] },
  plan: null, poll: null, confirmed: false, pending: null,
};

// Toasts must always be on top. As a manual popover the toast sits in the top layer; re-showing it moves it above any
// modal dialog (Settings, delete confirm, record confirm) that was opened after it.
function raiseToast(t) {
  if (!t || !t.showPopover) return;
  try { if (t.matches(":popover-open")) t.hidePopover(); t.showPopover(); } catch (e) { /* not connected yet */ }
}

function toast(msg) {
  const t = $("#toast");
  t.textContent = msg;
  raiseToast(t);
  t.classList.add("show");
  clearTimeout(toast.t);
  toast.t = setTimeout(() => t.classList.remove("show"), 2800);
}

async function api(path, body, method) {
  const opt = { method: method || (body === undefined ? "GET" : "POST"), credentials: "same-origin" };
  if (body !== undefined) {
    opt.headers = { "Content-Type": "application/json" };
    opt.body = JSON.stringify(body);
  }
  const r = await fetch(path, opt);
  if (r.status === 401) { location.reload(); throw new Error("signed out"); }
  const text = await r.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch { data = { detail: text }; }
  if (!r.ok) {
    const msg = data && (data.detail || data.error);
    const err = new Error(typeof msg === "string" ? msg : "Something went wrong");
    err.status = r.status;
    throw err;
  }
  return data;
}

function svg(child) {
  const el = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  el.setAttribute("viewBox", "0 0 24 24");
  el.setAttribute("aria-hidden", "true");
  el.append(child);
  return el;
}
function path(d) {
  const p = document.createElementNS("http://www.w3.org/2000/svg", "path");
  p.setAttribute("d", d);
  return svg(p);
}
const ICON_COPY = "M9 3.2h8.2A2.6 2.6 0 0 1 19.8 5.8v9.2a2.6 2.6 0 0 1-2.6 2.6H9a2.6 2.6 0 0 1-2.6-2.6V5.8A2.6 2.6 0 0 1 9 3.2zM5.4 7.2A2.4 2.4 0 0 0 3 9.6v8.8A2.6 2.6 0 0 0 5.6 21H15a2.4 2.4 0 0 0 2.4-2.4v-.2H9A3.6 3.6 0 0 1 5.4 14.8z";

function copyButton(text, label) {
  const b = document.createElement("button");
  b.type = "button";
  b.className = "btn";
  b.append(path(ICON_COPY), document.createTextNode(label || "Copy"));
  b.onclick = () => copyText(text);
  return b;
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    const ta = document.createElement("textarea");
    ta.value = text;
    document.body.append(ta);
    ta.select();
    document.execCommand("copy");
    ta.remove();
  }
  toast("Copied");
}

function cap(list, n, noun) {
  if (!n || list.length <= n) return list;
  toast("The station keeps " + n + " " + noun + ". The oldest choice stepped aside.");
  return list.slice(list.length - n);
}

function same(a, b) { return (a || "").toLowerCase() === (b || "").toLowerCase(); }

function chip(label, on, onclick) {
  const b = document.createElement("button");
  b.type = "button";
  b.className = "chip";
  b.textContent = label;
  b.setAttribute("aria-pressed", on ? "true" : "false");
  b.onclick = onclick;
  return b;
}

function renderGenres() {
  const box = $("#genres");
  box.replaceChildren();
  const cur = B.picked.genres;
  const presets = B.genres;
  const custom = cur.filter(c => !presets.some(p => same(p, c)));
  box.append(chip("Surprise me", !cur.length, () => { B.picked.genres = []; renderGenres(); }));
  for (const g of [...custom, ...presets]) {
    box.append(chip(g, cur.some(x => same(x, g)), () => {
      const has = cur.some(x => same(x, g));
      const next = has ? cur.filter(x => !same(x, g)) : [...cur, g];
      B.picked.genres = cap(next, B.limits.genres, "genres");
      renderGenres();
    }));
  }
}

function renderMoods() {
  const box = $("#moods");
  box.replaceChildren();
  const cur = B.picked.mood || "";
  const all = B.moods.slice();
  if (cur && !all.some(m => same(m, cur))) all.unshift(cur);
  box.append(chip("Read my mood", !cur, () => { B.picked.mood = ""; renderMoods(); }));
  for (const m of all) {
    box.append(chip(m, same(m, cur), () => { B.picked.mood = same(m, cur) ? "" : m; renderMoods(); }));
  }
}

function renderChoice(boxId, key, options) {
  const box = $(boxId);
  box.replaceChildren();
  const cur = B.picked[key] || "";
  const all = options.slice();
  if (cur && !all.some(x => same(x, cur))) all.unshift(cur);
  for (const label of all) {
    box.append(chip(label, same(label, cur), () => {
      B.picked[key] = same(label, cur) ? "" : label;
      renderChoice(boxId, key, options);
    }));
  }
}

function renderInstruments() {
  const box = $("#vibe-instruments");
  box.replaceChildren();
  const cur = B.picked.instruments;
  const custom = cur.filter(c => !INSTRUMENTS.some(p => same(p, c)));
  for (const label of [...custom, ...INSTRUMENTS]) {
    const on = cur.some(x => same(x, label));
    box.append(chip(label, on, () => {
      const next = on ? cur.filter(x => !same(x, label)) : [...cur, label];
      B.picked.instruments = cap(next, B.limits.instruments, "instruments");
      renderInstruments();
    }));
  }
}

function renderVoice() {
  $$("[data-vocals]").forEach(b => b.setAttribute("aria-pressed", String((b.dataset.vocals === "1") === !!B.picked.vocals)));
}

function renderChoices() {
  renderGenres();
  renderMoods();
  renderChoice("#vibe-energy", "energy", VIBE.energy);
  renderChoice("#vibe-scene", "scene", VIBE.scene);
  renderChoice("#vibe-era", "era", VIBE.era);
  renderInstruments();
  renderVoice();
}

function addGenres(text) {
  const typed = text.split(/[,+&]|\s+and\s+/i).map(x => x.trim()).filter(Boolean);
  let list = B.picked.genres.slice();
  for (const t of typed) if (!list.some(c => same(c, t))) list.push(t.slice(0, 40));
  B.picked.genres = cap(list, B.limits.genres, "genres");
  renderGenres();
}

function commitOne(input) {
  const kind = input.dataset.add;
  const v = input.value.trim();
  if (!v) return;
  if (kind === "genre") addGenres(v);
  else if (kind === "mood") { B.picked.mood = v.slice(0, 40); renderMoods(); }
  else if (kind === "instrument") {
    if (!B.picked.instruments.some(x => same(x, v))) {
      B.picked.instruments = cap([...B.picked.instruments, v.slice(0, 40)], B.limits.instruments, "instruments");
    }
    renderInstruments();
  } else if (VIBE[kind]) {
    B.picked[kind] = v.slice(0, 120);
    renderChoice("#vibe-" + kind, kind, VIBE[kind]);
  }
  input.value = "";
}

function commitCustoms() {
  $$("[data-add]").forEach(input => { if (input.value.trim()) commitOne(input); });
}

function setBatch(value, max) {
  const el = $("#batch");
  if (max) {
    el.max = String(max);
    el.setAttribute("aria-valuemax", String(max));
    const ticks = $("#batch-ticks");
    ticks.replaceChildren();
    for (let i = 1; i <= max; i++) {
      const s = document.createElement("span");
      s.textContent = String(i);
      ticks.append(s);
    }
    const hint = $("#batch-hint");
    if (hint && B.batchDefault) hint.textContent = "the station plans " + B.batchDefault + " at a time";
  }
  const n = Math.max(Number(el.min) || 1, Math.min(Number(el.max) || 6, Number(value) || 1));
  el.value = String(n);
  const pct = ((n - 1) / ((Number(el.max) || 6) - 1)) * 100;
  el.style.setProperty("--fill", pct + "%");
  el.setAttribute("aria-valuenow", String(n));
  $("#batch-n").textContent = n + (n === 1 ? " song" : " songs");
}

function paintStudio(comp) {
  const el = $("#studio");
  el.replaceChildren();
  const say = (name, rest) => {
    const strong = document.createElement("strong");
    strong.textContent = name;
    el.append(strong, document.createTextNode(rest));
  };
  if (!comp) {
    el.textContent = "The studio is offline. You can still read the brief. Nothing will be sent.";
    return;
  }
  if (!comp.healthy) say(comp.name, " is offline. You can still read the brief. Nothing will be sent.");
  else if (!comp.available) say(comp.name, " is up, so a plan can run. Recording waits until a studio is free.");
  else say(comp.name, " is free. A plan only thinks. Recording is a separate ask.");
}

function applySettings(s) {
  B.picked.genres = (s.genres || []).slice();
  B.picked.mood = s.mood || "";
  B.picked.vocals = s.vocals !== false;
  B.picked.energy = s.energy || "";
  B.picked.scene = s.scene || "";
  B.picked.era = s.era || "";
  B.picked.instruments = (s.instruments || []).slice();
  renderChoices();
}

function takeCatalog(data) {
  B.genres = data.genres || [];
  B.moods = data.moods || [];
  B.limits = data.limits || B.limits;
  B.batchDefault = data.batch;
}

// Listener dropdown: every listener the station knows (guest included once a ticket made it).
// The listener picker: a themed listbox (no native select popup), arrows / Home / End / Enter / Esc, tap on mobile.
const PICK = { names: [], at: 0 };

function setListener(name) {
  $("#user").value = name;
  $("#user-cur").textContent = name;
  for (const li of $$("#user-list li")) li.setAttribute("aria-selected", String(li.dataset.name === name));
}

function fillListeners(names, pick) {
  const list = (names && names.length ? names : [pick || "helvio"]).slice();
  if (pick && !list.includes(pick)) list.push(pick);
  PICK.names = list;
  $("#user-list").replaceChildren(...list.map((n, i) => {
    const li = document.createElement("li");
    li.id = "user-opt-" + i; li.role = "option"; li.dataset.name = n; li.textContent = n;
    li.onpointerdown = e => e.preventDefault();
    li.onclick = () => { setListener(n); closePick(true); };
    return li;
  }));
  setListener(pick || "helvio");
}

function markPick(i) {
  const items = $$("#user-list li");
  if (!items.length) return;
  PICK.at = (i + items.length) % items.length;
  items.forEach((li, k) => li.classList.toggle("on", k === PICK.at));
  $("#user-list").setAttribute("aria-activedescendant", items[PICK.at].id);
  items[PICK.at].scrollIntoView({ block: "nearest" });
}

function openPick() {
  const ul = $("#user-list");
  ul.hidden = false; $("#user-btn").setAttribute("aria-expanded", "true");
  markPick(Math.max(0, PICK.names.indexOf($("#user").value)));
  ul.focus();
}

function closePick(refocus) {
  $("#user-list").hidden = true; $("#user-btn").setAttribute("aria-expanded", "false");
  if (refocus) $("#user-btn").focus();
}

function wirePick() {
  const btn = $("#user-btn"), ul = $("#user-list");
  btn.onclick = () => (ul.hidden ? openPick() : closePick(true));
  btn.addEventListener("keydown", e => {
    if (["ArrowDown", "ArrowUp", "Enter", " "].includes(e.key)) { e.preventDefault(); openPick(); }
  });
  ul.addEventListener("keydown", e => {
    const k = e.key;
    if (k === "ArrowDown") markPick(PICK.at + 1);
    else if (k === "ArrowUp") markPick(PICK.at - 1);
    else if (k === "Home") markPick(0);
    else if (k === "End") markPick(PICK.names.length - 1);
    else if (k === "Enter" || k === " ") { setListener(PICK.names[PICK.at]); closePick(true); }
    else if (k === "Escape") closePick(true);
    else if (k === "Tab") { closePick(false); return; }
    else return;
    e.preventDefault(); e.stopPropagation();
  });
  ul.addEventListener("focusout", e => { if (!$("#user-pick").contains(e.relatedTarget)) closePick(false); });
  document.addEventListener("pointerdown", e => { if (!ul.hidden && !$("#user-pick").contains(e.target)) closePick(false); });
}

async function boot() {
  const data = await api("/api/dev/bench");
  takeCatalog(data);
  fillListeners(data.listeners, data.user || "helvio");
  setBatch(data.batch, data.batch_max);
  applySettings(data.settings || {});
  paintStudio(data.composer);
}

async function loadSaved() {
  const user = $("#user").value.trim() || "helvio";
  try {
    const data = await api("/api/dev/bench?user=" + encodeURIComponent(user));
    takeCatalog(data);
    fillListeners(data.listeners, data.user);
    applySettings(data.settings || {});
    paintStudio(data.composer);
    toast("Loaded " + data.user + "'s saved station.");
  } catch (e) { toast(e.message); }
}

function block(title, text) {
  const wrap = document.createElement("div");
  wrap.className = "block";
  const head = document.createElement("div");
  head.className = "block-head";
  const h = document.createElement("h3");
  h.textContent = title;
  head.append(h, copyButton(text, "Copy"));
  const pre = document.createElement("pre");
  pre.textContent = text;
  wrap.append(head, pre);
  return wrap;
}

function weightCol(title, rows, empty) {
  const box = document.createElement("div");
  const h = document.createElement("h3");
  h.textContent = title;
  box.append(h);
  if (!rows.length) {
    const p = document.createElement("p");
    p.className = "bench-note";
    p.textContent = empty;
    box.append(p);
    return box;
  }
  const ul = document.createElement("ol");
  ul.className = "weight-list";
  rows.forEach((row, i) => {
    const li = document.createElement("li");
    const name = document.createElement("span");
    name.className = "weight-name";
    const b = document.createElement("b");
    b.textContent = row.name;
    const kind = document.createElement("span");
    kind.className = "kind";
    kind.textContent = (i + 1) + ". " + (row.kind === "mood" ? "Mood" : "Genre");
    name.append(b, kind);
    const score = document.createElement("span");
    score.className = "score " + (row.score < 0 ? "down" : "up");
    score.textContent = (row.score > 0 ? "+" : "") + row.score;
    li.append(name, score);
    ul.append(li);
  });
  box.append(ul);
  return box;
}

function songCard(sp, index, data) {
  const card = document.createElement("article");
  card.className = "song";
  const top = document.createElement("div");
  top.className = "song-top";
  const sw = document.createElement("span");
  sw.className = "swatch";
  const hue = Number.isFinite(sp.hue) ? sp.hue : 24;
  sw.style.background = "hsl(" + hue + " 62% 58%)";
  sw.setAttribute("role", "img");
  sw.setAttribute("aria-label", "Hue " + hue);
  const titles = document.createElement("div");
  const h = document.createElement("h3");
  h.textContent = sp.title || "Untitled";
  const meta = document.createElement("p");
  meta.className = "meta";
  const bits = [sp.genre, sp.mood, sp.instrumental ? "Instrumental" : "With vocals"];
  if (sp.bpm) bits.push(sp.bpm + " BPM");
  if (sp.keyscale) bits.push(sp.keyscale);
  meta.textContent = bits.filter(Boolean).join(" · ");
  titles.append(h, meta);
  top.append(sw, titles);
  card.append(top);
  const add = (label, text, pre) => {
    if (!text) return;
    const p = document.createElement(pre ? "div" : "p");
    const lab = document.createElement("span");
    lab.className = "label";
    lab.textContent = label;
    p.append(lab);
    if (pre) {
      const box = document.createElement("pre");
      box.textContent = text;
      p.append(box);
    } else p.append(document.createTextNode(text));
    card.append(p);
  };
  add("Caption", sp.caption, false);
  add("Lyrics", sp.lyrics, true);
  add("Cover idea", sp.art, false);
  if (data.plan && index != null && !sp.fallback) {
    const actions = document.createElement("div");
    actions.className = "song-actions";
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn";
    const dot = document.createElementNS("http://www.w3.org/2000/svg", "circle");
    dot.setAttribute("cx", "12");
    dot.setAttribute("cy", "12");
    dot.setAttribute("r", "6");
    btn.append(svg(dot), document.createTextNode("Record this song"));
    btn.onclick = () => askRecord(index, sp.title || "This song", data.user);
    actions.append(btn);
    card.append(actions);
  }
  return card;
}

function paint(data) {
  const prev = $("#live audio");
  if (prev) prev.pause();
  const out = $("#out");
  out.replaceChildren();
  B.plan = data;
  if (data.tracks && data.tracks[0] && Number.isFinite(data.tracks[0].hue)) {
    document.documentElement.style.setProperty("--hue", data.tracks[0].hue);
  }

  const clock = section("The read");
  const line = document.createElement("p");
  line.textContent = (data.clock && data.clock.line) || "";
  clock.append(line);
  const mood = document.createElement("p");
  mood.className = "bench-note";
  mood.textContent = data.clock && data.clock.mood
    ? "Mood they set: " + data.clock.mood + "."
    : "No mood is set, so Maestro infers one.";
  clock.append(mood);
  if (data.clock && data.clock.last_read) {
    const last = document.createElement("p");
    last.className = "bench-note";
    last.textContent = "Last saved read: " + data.clock.last_read + (data.clock.last_reason ? ". " + data.clock.last_reason : "");
    clock.append(last);
  }
  const heard = document.createElement("p");
  if (data.read && data.read.mood_read) {
    heard.textContent = "This run: " + data.read.mood_read + (data.read.mood_reason ? ". " + data.read.mood_reason : "") + " Not saved.";
  } else if (data.raw) {
    heard.className = "bench-note";
    heard.textContent = "Maestro didn't send a mood read this time.";
  } else heard.remove();
  if (heard.textContent) clock.append(heard);
  const req = data.request || {};
  const how = document.createElement("p");
  how.className = "bench-note";
  const verb = data.raw ? "Sent as" : (data.composer && data.composer.healthy ? "Tried to send as" : "Would send as");
  how.textContent = verb + " temperature " + req.temperature + ", " + req.max_tokens + " tokens, JSON only.";
  clock.append(how);
  if (data.error) {
    const err = document.createElement("p");
    err.textContent = data.error;
    clock.append(err);
  }
  out.append(clock);

  const dials = section("Dials in effect", "The plan above was built with these. Anything not listed is on its default.");
  const changed = (data.tuning && data.tuning.changed) || [];
  const say = (v, key) => {
    const k = key && typeof knobOf === "function" ? knobOf(key) : null;   // tune.js words each value the way its dial does
    if (k) return show(k, v);
    return typeof v === "object" && v !== null ? JSON.stringify(v) : String(v);
  };
  if (!changed.length) {
    const p = document.createElement("p");
    p.textContent = "Every dial is on its default.";
    dials.append(p);
  } else {
    const ul = document.createElement("ul");
    ul.className = "dials-used";
    for (const c of changed) {
      const li = document.createElement("li");
      const b = document.createElement("b");
      b.textContent = c.label;
      li.append(b, document.createTextNode(": " + say(c.value, c.key) + " (default " + say(c.default, c.key) + ")"));
      ul.append(li);
    }
    dials.append(ul);
  }
  out.append(dials);

  const weights = section("Taste weights", "The same ranking the brief gives Maestro. A bigger number pulls harder.");
  const grid = document.createElement("div");
  grid.className = "weight-grid";
  const landing = (data.weights && data.weights.landing) || [];
  const avoid = (data.weights && data.weights.avoid) || [];
  grid.append(
    weightCol("Landing well", landing, "Nothing is landing yet."),
    weightCol("Not landing", avoid, "Nothing is being pushed away."),
  );
  weights.append(grid);
  const weightText = [...landing, ...avoid].map(r => r.line).join("\n");
  if (weightText) weights.append(copyButton(weightText, "Copy the weights"));
  out.append(weights);

  const served = section("Just served, back to back", "Newest first. The brief tells Maestro not to repeat these right now.");
  const bits = data.served || [];
  if (!bits.length) {
    const p = document.createElement("p");
    p.className = "bench-note";
    p.textContent = "Nothing has been served yet.";
    served.append(p);
  } else {
    const ol = document.createElement("ol");
    ol.className = "served";
    bits.forEach((bit, i) => {
      const li = document.createElement("li");
      const n = document.createElement("span");
      n.className = "n";
      n.textContent = String(i + 1);
      const t = document.createElement("span");
      t.textContent = bit;
      li.append(n, t);
      ol.append(li);
    });
    served.append(ol, copyButton(bits.join("; "), "Copy the list"));
  }
  out.append(served);

  const prompts = section("The prompt", data.raw ? "The exact system and user text sent to the studio." : "The exact system and user text the station would send.");
  const msgs = data.messages || [];
  const sys = (msgs.find(m => m.role === "system") || {}).content || "";
  const user = (msgs.find(m => m.role === "user") || {}).content || "";
  prompts.append(block("System", sys), block("Listener", user), copyButton(sys + "\n\n" + user, "Copy both"));
  out.append(prompts);

  const rawCard = section("Raw reply");
  if (data.raw) rawCard.append(block("What came back", data.raw));
  else {
    const p = document.createElement("p");
    p.className = "bench-note";
    p.textContent = "No reply. Nothing was added to the library.";
    rawCard.append(p);
  }
  out.append(rawCard);

  const songs = section("Songs", data.plan
    ? "Plans only. Recording is separate, and it stays off until you ask. A recording uses the studio, files the song in this listener's library, and leaves the one that's playing alone."
    : "Nothing parsed into a song.");
  (data.tracks || []).forEach((sp, i) => songs.append(songCard(sp, i, data)));
  if (!(data.tracks || []).length) {
    const p = document.createElement("p");
    p.className = "bench-note";
    p.textContent = "No song made it through the parser.";
    songs.append(p);
  }
  out.append(songs);

  if ((data.stand_in || []).length) {
    const stand = section("If the studio is dark", "This is the stand-in the station would play. It was not saved, and it can't be recorded from here.");
    data.stand_in.forEach(sp => stand.append(songCard(sp, null, data)));
    out.append(stand);
  }

  const reduce = matchMedia("(prefers-reduced-motion: reduce)").matches;
  out.scrollIntoView({ behavior: reduce ? "auto" : "smooth", block: "start" });
}

function section(title, note) {
  const card = document.createElement("section");
  card.className = "bench-card";
  const h = document.createElement("h2");
  h.textContent = title;
  card.append(h);
  if (note) {
    const p = document.createElement("p");
    p.className = "bench-note";
    p.textContent = note;
    card.append(p);
  }
  return card;
}

function paintLive(rec) {
  let live = $("#live");
  if (!live) {
    live = document.createElement("section");
    live.id = "live";
    live.className = "bench-card";
    $("#out").prepend(live);
  }
  live.className = "bench-card";
  live.replaceChildren();
  const h = document.createElement("h2");
  h.textContent = rec.status === "done" ? "Recorded" : rec.status === "error" ? "Not recorded" : "Recording";
  live.append(h);
  const p = document.createElement("p");
  if (rec.status === "recording") p.textContent = "Recording " + (rec.title ? "“" + rec.title + "”" : "the song") + (rec.node ? " on " + rec.node : "") + ". This can take a few minutes.";
  else if (rec.status === "error") p.textContent = rec.error || "The recording didn't finish. Nothing new was kept.";
  else p.textContent = (rec.title || "The song") + " is in " + ((B.plan && B.plan.user) || "the listener") + "'s library.";
  live.append(p);
  if (rec.status === "done" && rec.preview) {
    const box = document.createElement("div");
    box.className = "preview";
    if (rec.cover) {
      const img = document.createElement("img");
      img.alt = "Cover art for " + (rec.title || "the song");
      img.src = rec.cover;
      box.append(img);
    }
    const audio = document.createElement("audio");
    audio.controls = true;
    audio.preload = "none";
    audio.src = rec.preview;
    box.append(audio);
    const hint = document.createElement("p");
    hint.className = "bench-note";
    hint.textContent = "Press play when you want to hear it. Space does the same, when you aren't typing.";
    live.append(box, hint);
  }
}

function askRecord(index, title, user) {
  B.pending = index;
  $("#confirm-copy").textContent = "“" + title + "” will be recorded for real and filed in " + user + "'s library. The studio is busy with it until it finishes, and the song that's playing stays on.";
  B.confirmed = false;
  const dialog = $("#confirm");
  if (!dialog.open) dialog.showModal();
  $("#confirm-go").focus();
}

async function startRender() {
  if (B.pending == null || !B.plan || !B.plan.plan) { toast("Run a plan first."); return; }
  try {
    const started = await api("/api/dev/render", { plan: B.plan.plan, index: B.pending });
    toast("Recording. This one is real.");
    watch(started.id);
  } catch (e) { toast(e.message); }
}

function stopPoll() {
  if (B.poll) clearInterval(B.poll);
  B.poll = null;
}

function watch(id) {
  stopPoll();
  const tick = async () => {
    let rec;
    try { rec = await api("/api/dev/render/" + id); }
    catch (e) { stopPoll(); toast(e.message); return; }
    paintLive(rec);
    if (rec.status !== "recording") stopPoll();
  };
  tick();
  B.poll = setInterval(tick, 2000);
}

async function run() {
  if (B.busy) return;
  commitCustoms();
  B.busy = true;
  const btn = $("#run");
  btn.disabled = true;
  $("#run-label").textContent = "Asking Maestro…";
  stopPoll();
  try {
    const data = await api("/api/dev/compose", {
      user: $("#user").value.trim() || "helvio",
      genres: B.picked.genres,
      mood: B.picked.mood,
      steer: $("#steer").value,
      vocals: !!B.picked.vocals,
      energy: B.picked.energy,
      scene: B.picked.scene,
      era: B.picked.era,
      instruments: B.picked.instruments,
      n: Number($("#batch").value),
    });
    if (data.state) {
      applySettings(data.state);
      $("#steer").value = data.state.steer || "";
      setListener(data.user || $("#user").value);
    }
    if (data.n) setBatch(data.n);
    paintStudio(data.composer);
    paint(data);
  } catch (e) {
    toast(e.message);
  } finally {
    B.busy = false;
    btn.disabled = false;
    $("#run-label").textContent = "Run the plan";
  }
}

function initMaestro() {
  $("#bench-form").addEventListener("submit", e => { e.preventDefault(); run(); });
  $("#bench-form").addEventListener("keydown", e => {
    if (e.key !== "Enter" || !e.target.matches || !e.target.matches("[data-add]")) return;
    e.preventDefault();
    commitOne(e.target);
  });
  $("#load-saved").onclick = () => loadSaved();
  wirePick();
  $("#batch").addEventListener("input", () => setBatch($("#batch").value));
  $$("[data-vocals]").forEach(b => b.onclick = () => { B.picked.vocals = b.dataset.vocals === "1"; renderVoice(); });
  const dialog = $("#confirm");
  $("#confirm-go").onclick = () => { B.confirmed = true; dialog.close(); };
  $("#confirm-cancel").onclick = () => { B.confirmed = false; dialog.close(); };
  dialog.addEventListener("cancel", () => { B.confirmed = false; });
  dialog.addEventListener("click", e => { if (e.target === dialog) { B.confirmed = false; dialog.close(); } });
  dialog.addEventListener("close", () => {
    const yes = B.confirmed;
    B.confirmed = false;
    if (yes) startRender();
  });
  document.addEventListener("keydown", e => {
    if (dialog.open) {
      if (e.key === "Enter" && !(e.target && e.target.closest && e.target.closest("button"))) {
        e.preventDefault();
        B.confirmed = true;
        dialog.close();
      }
      return;
    }
    if (e.key === " " && e.target === document.body) {
      const audio = $("#live audio");
      if (!audio) return;
      e.preventDefault();
      if (audio.paused) audio.play(); else audio.pause();
    }
  });
  boot().catch(e => { $("#studio").textContent = e.message || "The bench didn't open."; });
  if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});
}
async function init() {
  if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});
  try {
    const studio = await api("/api/dev/loras");
    window.LORA_STUDIO = studio;
    if (studio.owner) {
      const box = $("#maestro");
      if (box) box.hidden = false;
      initMaestro();
      if (typeof bootTune === "function") bootTune();
    }
  } catch (e) {
    const lead = document.querySelector(".bench-lead");
    if (lead) lead.textContent = e.message || "Sign in to open LoRA Studio.";
  }
  wireStudio();
}
init();

// LoRA Studio: teach the radio a style from example songs. Any signed-in listener can use this.
const LORA_LIMITS = {
  minTracks: 5, maxTracks: 60, minSeconds: 20, maxSeconds: 600,
  maxBytes: 1024 * 1024 * 1024, multipartMax: 32 * 1024 * 1024,
};
const AUDIO_EXT = /\.(flac|wav|mp3|m4a|ogg|aac)$/i;
const L = {
  target: "lm", apply: "all", stations: [], owner: false, poll: null, busy: false, seenDone: {},
  tracks: [], nextTrack: 1, checking: false,
};

function friendlyLoraError(msg) {
  const raw = String(msg || "").replace(/\s+/g, " ").trim();
  const low = raw.toLowerCase();
  if (!raw || low.includes("traceback") || low.includes("exception") || low.includes("file \"")) {
    return "Something went wrong. Try again in a minute.";
  }
  if (low.includes("not an audio") || (low.includes("zip") && low.includes("tar")) || low.includes("archive") || low.includes("not supported")) {
    if (low.includes("not") || low.includes("invalid") || low.includes("unsupported")) {
      return "Those files are not songs the studio can read. Use FLAC, WAV, MP3, M4A, OGG, or AAC.";
    }
  }
  if (low.includes("too few") || low.includes("not enough") || low.includes("few tracks") || low.includes("at least 5")) {
    return "Need at least 5 tracks. Add more songs before training.";
  }
  if (low.includes("too many track") || low.includes("too many song") || low.includes("at most 60")) {
    return "Too many tracks. Use at most 60 songs.";
  }
  if (low.includes("too short") || low.includes("at least 20")) {
    return "Too short, tracks must be at least 20 seconds";
  }
  if (low.includes("no audio") || low.includes("no songs")) {
    return "Those files are not songs the studio can read. Use FLAC, WAV, MP3, M4A, OGG, or AAC.";
  }
  return raw;
}

function showFormError(msg) {
  const el = $("#lora-form-error");
  if (!el) { loraToast(msg); return; }
  if (!msg) { el.hidden = true; el.textContent = ""; return; }
  el.hidden = false;
  el.textContent = msg;
  loraToast(msg);
}

function loraToast(msg) {
  if (typeof toast === "function") toast(msg);
}

function fillBar(pct) {
  const fill = $("#lora-progress-fill");
  if (fill) fill.style.width = Math.max(0, Math.min(100, pct)) + "%";
}

function setProgress(label, pct, show) {
  const box = $("#lora-progress");
  if (!box) return;
  box.hidden = !show;
  const lab = $("#lora-progress-label");
  if (lab) lab.textContent = label;
  fillBar(pct);
}

function strengthWords(v) {
  const n = Number(v);
  if (n < 0.7) return "subtle";
  if (n > 1.3) return "strong";
  return "usual";
}

function stationTitle(id) {
  const st = (L.stations || []).find(s => s.id === id);
  return (st && (st.title || st.id)) || id;
}

function attachedNames(row) {
  const ids = row.stations || [];
  if (!ids.length) return "";
  return ids.map(stationTitle).join(", ");
}

function paintStudioStatus(studio, items) {
  const el = $("#lora-studio-status");
  if (!el || !studio) return;
  const pending = (items || []).find(r => r.status === "queued" || r.status === "running");
  if (!studio.online) {
    el.textContent = "The studio is offline right now. You can still manage styles that already finished.";
    return;
  }
  if (pending && pending.status === "running") {
    el.textContent = "Training, this takes a few minutes.";
    return;
  }
  if (pending && pending.status === "queued") {
    el.textContent = studio.training || studio.queued > 1
      ? "Queued (another job is training)."
      : "Queued. Training will start in a moment.";
    return;
  }
  if (studio.training) {
    el.textContent = "Queued (another job is training).";
    return;
  }
  el.textContent = "The studio is ready. Upload songs when you want to teach it a style.";
}

function paintStations(stations) {
  L.stations = stations || [];
  const box = $("#lora-stations");
  if (!box) return;
  box.replaceChildren();
  if (!L.stations.length) {
    const p = document.createElement("p");
    p.className = "bench-note";
    p.textContent = "You have no named stations yet. Choose New private station, or create a station first.";
    box.append(p);
    return;
  }
  for (const st of L.stations) {
    const lab = document.createElement("label");
    lab.className = "lora-pick";
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.value = st.id;
    cb.checked = true;
    lab.append(cb, document.createTextNode(st.title || st.id));
    box.append(lab);
  }
}

function statusLabel(row) {
  if (row.status === "queued") return "Queued (another job is training)";
  if (row.status === "running") return "Training, this takes a few minutes";
  if (row.status === "done") {
    const names = attachedNames(row);
    return names ? "Done, attached to " + names : "Done";
  }
  if (row.status === "error") return "Could not train";
  return row.status;
}

function maybeDoneBanner(items) {
  const banner = $("#lora-done-banner");
  if (!banner) return;
  for (const row of items || []) {
    if (row.status !== "done" || L.seenDone[row.id]) continue;
    L.seenDone[row.id] = true;
    const names = attachedNames(row);
    banner.hidden = false;
    banner.textContent = names
      ? "Done, attached to " + names + ". Play that station to hear new songs in this style."
      : "Done. Attach this style to a station when you want to hear it.";
    setProgress("", 0, false);
  }
}

function paintList(data) {
  const list = $("#lora-list");
  const quota = $("#lora-quota");
  if (!list) return;
  L.owner = !!data.owner;
  if (quota) quota.textContent = (data.quota.used || 0) + " of " + (data.quota.max || 5) + " styles used.";
  paintStations(data.stations);
  paintStudioStatus(data.studio, data.items);
  maybeDoneBanner(data.items);
  list.replaceChildren();
  const items = data.items || [];
  if (!items.length) {
    const p = document.createElement("p");
    p.className = "bench-note";
    p.textContent = "No styles yet. Upload songs above to teach the radio your first one.";
    list.append(p);
    return;
  }
  for (const row of items) {
    const card = document.createElement("article");
    card.className = "lora-item";
    const h = document.createElement("h3");
    h.textContent = row.name;
    const meta = document.createElement("p");
    meta.className = "bench-note";
    const bits = [statusLabel(row), "strength " + Number(row.lm_scale || row.dit_scale || 0).toFixed(2)];
    if (row.is_personal) bits.push("private to your stations");
    if (row.track_count) bits.push(row.track_count + " songs");
    meta.textContent = bits.join(". ");
    card.append(h, meta);
    if (row.style_hint) {
      const s = document.createElement("p");
      s.className = "bench-note";
      s.textContent = row.style_hint;
      card.append(s);
    }
    if (row.error) {
      const e = document.createElement("p");
      e.className = "lora-error";
      e.textContent = friendlyLoraError(row.error);
      card.append(e);
    }
    const actions = document.createElement("div");
    actions.className = "bench-actions";
    if (row.status === "done") {
      const apply = document.createElement("button");
      apply.type = "button";
      apply.className = "btn";
      apply.textContent = "Attach to all my stations";
      apply.onclick = () => applyLora(row.id, { apply: "all" });
      const detach = document.createElement("button");
      detach.type = "button";
      detach.className = "btn";
      detach.textContent = "Detach";
      detach.onclick = () => applyLora(row.id, { detach: true });
      actions.append(apply, detach);
    }
    if (L.owner && row.is_personal) {
      const clean = document.createElement("button");
      clean.type = "button";
      clean.className = "btn";
      clean.textContent = "Mark rights-clean";
      clean.onclick = () => markClean(row.id);
      actions.append(clean);
    }
    const del = document.createElement("button");
    del.type = "button";
    del.className = "btn";
    del.textContent = "Delete";
    del.onclick = () => deleteLora(row.id, row.name);
    actions.append(del);
    card.append(actions);
    list.append(card);
  }
  const pending = items.some(r => r.status === "queued" || r.status === "running");
  if (pending) startPoll();
  else stopPoll();
}

async function refreshLoras() {
  const data = await api("/api/dev/loras");
  paintList(data);
  return data;
}

function startPoll() {
  if (L.poll) return;
  L.poll = setInterval(() => { refreshLoras().catch(() => {}); }, 3000);
}

function stopPoll() {
  if (!L.poll) return;
  clearInterval(L.poll);
  L.poll = null;
}

async function applyLora(id, body) {
  try {
    const data = await api("/api/dev/loras/" + encodeURIComponent(id) + "/apply", body);
    await refreshLoras();
    if (body.detach) loraToast("Detached. Those stations will use the usual radio sound again.");
    else {
      const names = ((data.stations || []).map(stationTitle)).join(", ");
      loraToast(names ? "Done, attached to " + names + "." : "Attached to your stations.");
    }
  } catch (e) { showFormError(friendlyLoraError(e.message)); }
}

async function markClean(id) {
  try {
    await api("/api/dev/loras/" + encodeURIComponent(id) + "/rights", { is_personal: false });
    await refreshLoras();
    loraToast("Marked rights-clean. Those stations can be made public.");
  } catch (e) { showFormError(friendlyLoraError(e.message)); }
}

async function deleteLora(id, name) {
  const go = typeof ask === "function" ? await ask({
    title: "Delete this style?",
    copy: (name || "This style") + " will be removed from your stations. New songs will stop using it.",
    go: "Delete", cancel: "Keep it",
  }) : confirm("Delete this style?");
  if (!go) return;
  try {
    await api("/api/dev/loras/" + encodeURIComponent(id), undefined, "DELETE");
    await refreshLoras();
    loraToast("Deleted.");
  } catch (e) { showFormError(friendlyLoraError(e.message)); }
}

function selectedStationIds() {
  return $$("#lora-stations input[type=checkbox]:checked").map(cb => cb.value);
}

function formatBytes(n) {
  const v = Number(n) || 0;
  if (v < 1024) return v + " B";
  if (v < 1024 * 1024) return (v / 1024).toFixed(1) + " KB";
  return (v / (1024 * 1024)).toFixed(1) + " MB";
}

function formatDuration(sec) {
  if (!Number.isFinite(sec)) return "—";
  const s = Math.max(0, Math.round(sec));
  const m = Math.floor(s / 60);
  const r = s % 60;
  return m + ":" + String(r).padStart(2, "0");
}

function typeOk(file) {
  return AUDIO_EXT.test(file && file.name || "");
}

function durationFromAudioElement(file) {
  return new Promise((resolve, reject) => {
    const url = URL.createObjectURL(file);
    const audio = new Audio();
    let done = false;
    const finish = (err, value) => {
      if (done) return;
      done = true;
      URL.revokeObjectURL(url);
      if (err) reject(err);
      else resolve(value);
    };
    audio.preload = "metadata";
    audio.onloadedmetadata = () => {
      const d = audio.duration;
      if (!Number.isFinite(d) || d === Infinity) finish(new Error("Could not read how long this song is."));
      else finish(null, d);
    };
    audio.onerror = () => finish(new Error("This file could not be read as a song."));
    audio.src = url;
  });
}

async function readDuration(file) {
  const buf = await file.arrayBuffer();
  const Ctx = window.AudioContext || window.webkitAudioContext;
  if (Ctx) {
    const ctx = new Ctx();
    try {
      const decoded = await ctx.decodeAudioData(buf.slice(0));
      if (decoded && Number.isFinite(decoded.duration)) return decoded.duration;
    } catch (e) {
      /* Some M4A and AAC files decode more reliably in an audio element. */
    } finally {
      try { await ctx.close(); } catch (e) {}
    }
  }
  return durationFromAudioElement(file);
}

function trackProblem(track) {
  if (track.error) return track.error;
  if (!track.ok) return "Checking this song…";
  return "";
}

function setSummary() {
  const valid = L.tracks.filter(t => t.ok).length;
  const total = L.tracks.length;
  const bytes = L.tracks.reduce((n, t) => n + (t.file.size || 0), 0);
  const el = $("#lora-track-summary");
  const go = $("#lora-go");
  let msg = "No songs yet. Add at least 5 tracks, each 20 seconds or longer.";
  let bad = true;
  if (L.checking) {
    msg = "Checking songs in the browser…";
  } else if (!total) {
    msg = "No songs yet. Add at least 5 tracks, each 20 seconds or longer.";
  } else if (total < LORA_LIMITS.minTracks) {
    msg = valid + " of " + total + " tracks valid. Need at least 5 tracks.";
  } else if (total > LORA_LIMITS.maxTracks) {
    msg = valid + " of " + total + " tracks valid. Use at most 60 songs.";
  } else if (bytes > LORA_LIMITS.maxBytes) {
    msg = valid + " of " + total + " tracks valid. These songs add up to more than 1024 MB.";
  } else if (valid !== total) {
    msg = valid + " of " + total + " tracks valid. Remove or replace the songs that did not pass.";
  } else {
    msg = valid + " of " + total + " tracks valid. Ready to train.";
    bad = false;
  }
  if (el) {
    el.textContent = msg;
    el.classList.toggle("bad", bad);
  }
  const name = ($("#lora-name") && $("#lora-name").value.trim()) || "";
  const style = ($("#lora-style") && $("#lora-style").value.trim()) || "";
  const rights = $("#lora-rights") && $("#lora-rights").checked;
  const stationsOk = L.apply !== "selected" || selectedStationIds().length;
  if (go && !L.busy) go.disabled = bad || L.checking || !name || !style || !rights || !stationsOk;
}

function paintTracks() {
  const list = $("#lora-track-list");
  if (!list) return;
  list.replaceChildren();
  for (const track of L.tracks) {
    const li = document.createElement("li");
    li.className = "lora-track";
    const name = document.createElement("div");
    name.className = "lora-track-name";
    name.textContent = track.file.name;
    name.title = track.file.name;
    const meta = document.createElement("div");
    meta.className = "lora-track-meta";
    meta.textContent = formatDuration(track.duration) + " · " + formatBytes(track.file.size);
    const badge = document.createElement("span");
    badge.className = "lora-badge " + (track.pending ? "wait" : track.ok ? "ok" : "bad");
    badge.textContent = track.pending ? "Checking" : track.ok ? "Pass" : "Fail";
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "btn";
    remove.textContent = "Remove";
    remove.onclick = () => {
      L.tracks = L.tracks.filter(t => t.id !== track.id);
      paintTracks();
    };
    li.append(name, meta, badge, remove);
    const problem = trackProblem(track);
    if (problem && !track.ok) {
      const err = document.createElement("p");
      err.className = "lora-track-error";
      err.textContent = problem;
      li.append(err);
    }
    list.append(li);
  }
  setSummary();
}

async function inspectTrack(track) {
  track.pending = true;
  track.ok = false;
  track.error = "";
  paintTracks();
  if (!typeOk(track.file)) {
    track.pending = false;
    track.error = "This file type is not supported. Use FLAC, WAV, MP3, M4A, OGG, or AAC.";
    paintTracks();
    return;
  }
  try {
    const duration = await readDuration(track.file);
    track.duration = duration;
    if (duration < LORA_LIMITS.minSeconds) track.error = "Too short, tracks must be at least 20 seconds";
    else if (duration > LORA_LIMITS.maxSeconds) track.error = "Too long, tracks must be at most 10 minutes (600 seconds)";
    else track.ok = true;
  } catch (e) {
    track.error = e.message || "This file could not be read as a song.";
  }
  track.pending = false;
  paintTracks();
}

async function addFiles(fileList) {
  const incoming = [...(fileList || [])];
  if (!incoming.length) return;
  const room = LORA_LIMITS.maxTracks - L.tracks.length;
  if (room <= 0) {
    showFormError("Too many tracks. Use at most 60 songs.");
    return;
  }
  const take = incoming.slice(0, room);
  if (incoming.length > room) showFormError("Only 60 songs can train one style. Extra files were left out.");
  else showFormError("");
  L.checking = true;
  setSummary();
  const added = take.map(file => {
    const track = { id: L.nextTrack++, file, duration: null, ok: false, pending: true, error: "" };
    L.tracks.push(track);
    return track;
  });
  paintTracks();
  for (const track of added) await inspectTrack(track);
  L.checking = false;
  paintTracks();
}

function resetTracks() {
  L.tracks = [];
  L.checking = false;
  const input = $("#lora-file");
  if (input) input.value = "";
  paintTracks();
}

async function readError(r, fallback) {
  if (r.status === 401) { location.reload(); throw new Error("signed out"); }
  let msg = fallback;
  try { const d = await r.json(); msg = d.detail || d.error || msg; } catch (e) {}
  throw new Error(friendlyLoraError(typeof msg === "string" ? msg : fallback));
}

async function uploadOneTrack(uploadId, track, chunkSize, onBytes) {
  const file = track.file;
  if (file.size <= LORA_LIMITS.multipartMax) {
    const body = new FormData();
    body.append("files", file, file.name);
    const r = await fetch("/api/dev/loras/upload/" + encodeURIComponent(uploadId) + "/tracks", {
      method: "POST", credentials: "same-origin", body,
    });
    if (!r.ok) await readError(r, "Upload failed. Try that song again.");
    onBytes(file.size);
    return;
  }
  const declared = await api("/api/dev/loras/upload/" + encodeURIComponent(uploadId) + "/file", {
    filename: file.name, size: file.size,
  });
  const total = Math.max(1, Math.ceil(file.size / chunkSize));
  for (let i = 0; i < total; i++) {
    const blob = file.slice(i * chunkSize, Math.min(file.size, (i + 1) * chunkSize));
    const r = await fetch(
      "/api/dev/loras/upload/" + encodeURIComponent(uploadId) + "/file/" + declared.index + "/chunk/" + i,
      { method: "PUT", credentials: "same-origin", headers: { "Content-Type": "application/octet-stream" }, body: blob },
    );
    if (!r.ok) await readError(r, "Upload failed. Try that song again.");
    onBytes(blob.size);
  }
  await api("/api/dev/loras/upload/" + encodeURIComponent(uploadId) + "/file/" + declared.index + "/finish", {});
}

async function uploadSongs(initBody) {
  const started = await api("/api/dev/loras/upload/init", initBody);
  if (started.min_seconds) LORA_LIMITS.minSeconds = Number(started.min_seconds);
  if (started.max_seconds) LORA_LIMITS.maxSeconds = Number(started.max_seconds);
  if (started.min_tracks) LORA_LIMITS.minTracks = Number(started.min_tracks);
  if (started.max_tracks) LORA_LIMITS.maxTracks = Number(started.max_tracks);
  if (started.max_upload) LORA_LIMITS.maxBytes = Number(started.max_upload);
  if (started.multipart_max) LORA_LIMITS.multipartMax = Number(started.multipart_max);
  const chunk = started.chunk_size || (8 * 1024 * 1024);
  const totalBytes = Math.max(1, L.tracks.reduce((n, t) => n + t.file.size, 0));
  let sent = 0;
  for (let i = 0; i < L.tracks.length; i++) {
    const track = L.tracks[i];
    setProgress("Uploading song " + (i + 1) + " of " + L.tracks.length + " (" + track.file.name + ")", Math.round((sent / totalBytes) * 100), true);
    await uploadOneTrack(started.upload_id, track, chunk, n => {
      sent += n;
      setProgress("Uploading song " + (i + 1) + " of " + L.tracks.length + " (" + Math.round((sent / totalBytes) * 100) + "%)", Math.round((sent / totalBytes) * 100), true);
    });
  }
  setProgress("Checking the songs on the server, then starting training.", 100, true);
  return api("/api/dev/loras/upload/" + encodeURIComponent(started.upload_id) + "/commit", {
    apply: L.apply,
    station_ids: L.apply === "selected" ? selectedStationIds() : undefined,
    station_title: $("#lora-name").value.trim(),
  });
}

async function onTrain(e) {
  e.preventDefault();
  if (L.busy) return;
  showFormError("");
  const name = $("#lora-name").value.trim();
  const style = $("#lora-style").value.trim();
  if (!L.tracks.length) { showFormError("Add songs first. Drop audio files here, or choose them from your device."); return; }
  if (L.tracks.some(t => t.pending) || L.checking) { showFormError("Wait until every song has been checked."); return; }
  if (L.tracks.some(t => !t.ok) || L.tracks.length < LORA_LIMITS.minTracks || L.tracks.length > LORA_LIMITS.maxTracks) {
    showFormError($("#lora-track-summary").textContent || "Fix the songs that did not pass, then try again.");
    return;
  }
  if (!name) { showFormError("Give this style a short name."); return; }
  if (!style) { showFormError("Add a short style description, like Warm 70s soul with live drums."); return; }
  if (!$("#lora-rights").checked) { showFormError("Confirm you have the right to train on these songs."); return; }
  if (L.apply === "selected" && !selectedStationIds().length) {
    showFormError("Pick at least one station, or make a new private station.");
    return;
  }
  L.busy = true;
  $("#lora-go").disabled = true;
  setProgress("Uploading (0%)", 0, true);
  try {
    const started = await uploadSongs({
      name, style_hint: style,
      target: L.target, strength: Number($("#lora-strength").value),
      rights: true, apply: L.apply,
      station_ids: L.apply === "selected" ? selectedStationIds() : undefined,
      station_title: name,
    });
    if (started && started.lora && started.lora.id) L.seenDone[started.lora.id] = false;
    $("#lora-form").reset();
    resetTracks();
    $("#lora-strength").value = "1";
    $("#lora-strength-read").textContent = "1.0, usual";
    const studio = (window.LORA_STUDIO && window.LORA_STUDIO.studio) || {};
    setProgress(studio.training ? "Queued (another job is training)." : "Queued. Training will start in a moment.", 100, true);
    await refreshLoras();
    loraToast(studio.training ? "Queued (another job is training)." : "Training, this takes a few minutes.");
  } catch (err) {
    showFormError(friendlyLoraError(err.message) || "Could not start training. Check the songs and try again.");
    setProgress("", 0, false);
  } finally {
    L.busy = false;
    setSummary();
  }
}

function wireDrop() {
  const drop = $("#lora-drop");
  const input = $("#lora-file");
  const pick = $("#lora-pick");
  if (!drop || !input) return;
  const openPicker = () => input.click();
  if (pick) pick.onclick = e => { e.preventDefault(); e.stopPropagation(); openPicker(); };
  drop.onclick = e => { if (e.target === pick) return; openPicker(); };
  drop.addEventListener("keydown", e => {
    if (e.key === "Enter" || e.key === " ") { e.preventDefault(); openPicker(); }
  });
  input.addEventListener("change", () => { addFiles(input.files); input.value = ""; });
  ["dragenter", "dragover"].forEach(ev => drop.addEventListener(ev, e => {
    e.preventDefault();
    drop.classList.add("drag");
  }));
  ["dragleave", "drop"].forEach(ev => drop.addEventListener(ev, e => {
    e.preventDefault();
    drop.classList.remove("drag");
  }));
  drop.addEventListener("drop", e => addFiles(e.dataTransfer && e.dataTransfer.files));
}

function wireStudio() {
  const form = $("#lora-form");
  if (!form) return;
  form.addEventListener("submit", onTrain);
  wireDrop();
  ["lora-name", "lora-style"].forEach(id => {
    const el = $("#" + id);
    if (el) el.addEventListener("input", setSummary);
  });
  const rights = $("#lora-rights");
  if (rights) rights.addEventListener("change", setSummary);
  paintTracks();
  $$("#lora-target [data-target]").forEach(b => {
    b.onclick = () => {
      L.target = b.dataset.target;
      $$("#lora-target [data-target]").forEach(x => x.setAttribute("aria-pressed", String(x === b)));
    };
  });
  $$("#lora-apply [data-apply]").forEach(b => {
    b.onclick = () => {
      L.apply = b.dataset.apply;
      $$("#lora-apply [data-apply]").forEach(x => x.setAttribute("aria-pressed", String(x === b)));
      const box = $("#lora-stations");
      if (box) box.hidden = L.apply !== "selected";
      setSummary();
    };
  });
  const stationBox = $("#lora-stations");
  if (stationBox) stationBox.addEventListener("change", setSummary);
  const strength = $("#lora-strength");
  if (strength) {
    const paint = () => {
      const v = Number(strength.value);
      $("#lora-strength-read").textContent = v.toFixed(2) + ", " + strengthWords(v);
      strength.setAttribute("aria-valuenow", strength.value);
      strength.style.setProperty("--fill", ((v / 2) * 100) + "%");
    };
    strength.addEventListener("input", paint);
    paint();
  }
  refreshLoras().catch(e => {
    const st = $("#lora-studio-status");
    if (st) st.textContent = friendlyLoraError(e.message) || "LoRA Studio didn't load.";
  });
}

const THEME_COLORS = { light: "#f7efe6", dark: "#1d1613" };
const darkQuery = matchMedia("(prefers-color-scheme: dark)");
function applyTheme(pref) {
  if (!["light", "dark", "system"].includes(pref)) pref = "system";
  const dark = pref === "dark" || (pref === "system" && darkQuery.matches);
  document.documentElement.dataset.theme = dark ? "dark" : "light";
  document.documentElement.dataset.themePref = pref;
  document.querySelector('meta[name="theme-color"]').content = dark ? THEME_COLORS.dark : THEME_COLORS.light;
  $$("[data-theme-pick]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.themePick === pref)));
  const cycle = $("#theme-cycle");
  const icons = {
    system: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 2.5a9.5 9.5 0 1 1 0 19 9.5 9.5 0 0 1 0-19zm0 2v15a7.5 7.5 0 0 0 0-15z"/></svg>',
    light: '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="4.5"/><path d="M11 2.5h2v3h-2zM11 18.5h2v3h-2zM2.5 11h3v2h-3zM18.5 11h3v2h-3zM4.6 6l1.4-1.4 2.1 2.1-1.4 1.4zM15.9 17.3l1.4-1.4 2.1 2.1-1.4 1.4zM4.6 18l2.1-2.1 1.4 1.4L6 19.4zM15.9 6.7 18 4.6l1.4 1.4-2.1 2.1z"/></svg>',
    dark: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M20.3 14.6A8.5 8.5 0 0 1 9.4 3.7a.75.75 0 0 0-1-.9 9.75 9.75 0 1 0 12.8 12.8.75.75 0 0 0-.9-1z"/></svg>'
  };
  if (cycle) {
    cycle.innerHTML = icons[pref];
    cycle.setAttribute("aria-label", "Theme: " + pref + ". Change theme");
  }
}
$$("[data-theme-pick]").forEach(b => b.onclick = () => {
  try { localStorage.setItem("radio-theme", b.dataset.themePick); } catch (e) {}
  applyTheme(b.dataset.themePick);
});
(() => {
  const cycle = $("#theme-cycle");
  if (!cycle) return;
  cycle.onclick = () => {
    const order = ["system", "light", "dark"];
    const next = order[(order.indexOf(document.documentElement.dataset.themePref || "system") + 1) % 3];
    try { localStorage.setItem("radio-theme", next); } catch (e) {}
    applyTheme(next);
  };
})();
darkQuery.addEventListener("change", () => { if (document.documentElement.dataset.themePref === "system") applyTheme("system"); });
applyTheme(document.documentElement.dataset.themePref || "system");
