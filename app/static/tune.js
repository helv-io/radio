// Maestro's control panel (/dev). Every dial on the station, with a plain note on what it does.
// Dials save as you change them (PUT /api/dev/tuning) and apply to the next plan or song, with no restart.
// Shares $, $$, api, toast, path, svg, chip, copyText and the B state with dev.js, which loads first.
const T = { data: null, rows: {}, sys: { dirty: false, timer: 0 } };

const ICON = {
  undo: "M12.5 8c-2.65 0-5.05.99-6.9 2.6L2 7v9h9l-3.62-3.62c1.39-1.16 3.16-1.88 5.12-1.88 3.54 0 6.55 2.31 7.6 5.5l2.37-.78C21.08 11.03 17.15 8 12.5 8z",
  warn: "M1 21h22L12 2 1 21zm12-3h-2v-2h2v2zm0-4h-2v-4h2v4z",
  restart: "M12 5V1L7 6l5 5V7c3.31 0 6 2.69 6 6s-2.69 6-6 6-6-2.69-6-6H4c0 4.42 3.58 8 8 8s8-3.58 8-8-3.58-8-8-8z",
  save: "M17 3H5a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V7l-4-4zm-5 16a3 3 0 1 1 0-6 3 3 0 0 1 0 6zm3-10H5V5h10v4z",
};

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}

function same2(a, b) { return JSON.stringify(a) === JSON.stringify(b); }

function seconds(v) { return Math.floor(v / 60) + ":" + String(v % 60).padStart(2, "0"); }

function num(v) { return String(Math.round(v * 1000) / 1000); }

// How a value reads aloud. Numbers carry their unit; special values say what they mean.
function show(k, v) {
  if (k.kind === "toggle") return v ? "On" : "Off";
  if (k.kind === "key") return v || "Any key";
  if (k.kind === "range") return v[0] === k.min && v[1] === k.max ? "Any tempo" : v[0] + " to " + v[1] + " BPM";
  if (k.kind === "affinity") {
    const bits = Object.entries(v || {}).map(([c, n]) => (jobLabel(k, c)) + ": " + n.join(", "));
    return bits.length ? bits.join("; ") : "No preference";
  }
  if (k.off != null && v === k.off) return k.off_label;
  if (k.fmt === "seconds") return seconds(v);
  if (k.fmt === "signed") return v > 0 ? "+" + v : v < 0 ? "\u2212" + Math.abs(v) : "0";
  if (k.fmt === "hue") return "Hue " + v;
  return num(v) + (k.unit ? (k.unit.length > 2 ? " " : "") + k.unit : "");
}

function jobLabel(k, cap) { return ((k.jobs || []).find(j => j.cap === cap) || {}).label || cap; }

async function save(values) {
  try {
    T.data = await api("/api/dev/tuning", { values }, "PUT");
    return true;
  } catch (e) {
    toast(e.message);
    try { T.data = await api("/api/dev/tuning"); } catch (e2) { /* keep what we have */ }
    return false;
  }
}

function knobOf(key) {
  for (const g of T.data.groups) for (const k of g.knobs) if (k.key === key) return k;
  return null;
}

// Push the fresh state into every row without rebuilding them, so focus and touch drags are not interrupted.
function refreshAll(except) {
  for (const [key, row] of Object.entries(T.rows)) if (key !== except) row.update(knobOf(key));
  paintBar();
  syncTry();
}

// The Try-it form follows the dials that shape it: how many songs it plans, and how many genres can blend.
function syncTry() {
  const cb = knobOf("compose_batch"), gl = knobOf("genre_limit");
  if (cb) { B.batchDefault = cb.value; setBatch(cb.value, Math.max(6, cb.value)); }
  if (gl) B.limits.genres = gl.value;
}

async function commit(k, value) {
  const ok = await save({ [k.key]: value });
  refreshAll();
  if (ok) {
    const now = knobOf(k.key);
    toast("Saved. " + k.label + ": " + show(now, now.value) + ".");
  }
}

// ---------- controls ----------
function fillOf(input) {
  const lo = Number(input.min), hi = Number(input.max);
  input.style.setProperty("--fill", ((Number(input.value) - lo) / ((hi - lo) || 1)) * 100 + "%");
}

function numberControl(k, readout) {
  const wrap = el("div", "knob-ctl");
  const rng = el("div", "range");
  const slider = document.createElement("input");
  slider.type = "range";
  slider.min = k.min; slider.max = k.max; slider.step = k.step;
  slider.setAttribute("aria-label", k.label);
  rng.append(slider);
  const box = el("input", "num-in");
  box.type = "text";
  box.inputMode = k.min < 0 || k.step < 1 ? "text" : "numeric";
  box.autocomplete = "off"; box.spellcheck = false; box.enterKeyHint = "done";
  box.setAttribute("aria-label", k.label + ", type a value");
  wrap.append(rng, box);
  const paint = v => {
    slider.value = String(v);
    fillOf(slider);
    box.value = k.fmt === "seconds" ? seconds(v) : k.fmt === "signed" ? show(k, v) : num(v);
    readout(v);
  };
  slider.addEventListener("input", () => {
    const v = Number(slider.value);
    fillOf(slider);
    box.value = k.fmt === "seconds" ? seconds(v) : k.fmt === "signed" ? show(k, v) : num(v);
    readout(v);
  });
  slider.addEventListener("change", () => commit(T.cur(k.key), Number(slider.value)));
  const typed = () => {
    const raw = box.value.trim();
    if (!raw) { paint(T.cur(k.key).value); return; }
    commit(T.cur(k.key), raw);
  };
  box.addEventListener("keydown", e => { if (e.key === "Enter") { e.preventDefault(); box.blur(); } });
  box.addEventListener("change", typed);
  box.addEventListener("focus", () => box.select());
  return { el: wrap, set: paint, setActive: on => { wrap.hidden = !on; } };
}

function toggleControl(k) {
  const seg = el("div", "seg");
  seg.setAttribute("role", "group");
  seg.setAttribute("aria-label", k.label);
  const on = el("button", null, k.on_label || "On"), off = el("button", null, k.off_label || "Off");
  on.type = off.type = "button";
  seg.append(on, off);
  on.onclick = () => commit(T.cur(k.key), true);
  off.onclick = () => commit(T.cur(k.key), false);
  return { el: seg, set: v => { on.setAttribute("aria-pressed", String(!!v)); off.setAttribute("aria-pressed", String(!v)); } };
}

// A dial with an "automatic" setting (song length, seed, hue): a switch, and the slider only when it has a value.
function autoNumberControl(k, readout) {
  const wrap = el("div", "knob-auto");
  const seg = el("div", "seg");
  seg.setAttribute("role", "group");
  seg.setAttribute("aria-label", k.label);
  const auto = el("button", null, k.off_label), mine = el("button", null, k.on_label);
  auto.type = mine.type = "button";
  seg.append(auto, mine);
  const inner = numberControl(k, readout);
  const swatch = k.fmt === "hue" ? el("span", "hue-dot") : null;
  if (swatch) { swatch.setAttribute("role", "img"); inner.el.prepend(swatch); }
  wrap.append(seg, inner.el);
  auto.onclick = () => commit(T.cur(k.key), k.off);
  mine.onclick = () => commit(T.cur(k.key), k.fmt === "seed" ? Math.floor(100000 + Math.random() * 900000) : k.start);
  return {
    el: wrap,
    set: v => {
      const isAuto = v === k.off;
      auto.setAttribute("aria-pressed", String(isAuto));
      mine.setAttribute("aria-pressed", String(!isAuto));
      inner.setActive(!isAuto);
      if (!isAuto) inner.set(v);
      if (swatch) { swatch.style.background = "hsl(" + (isAuto ? 24 : v) + " 62% 58%)"; swatch.setAttribute("aria-label", "Hue " + v); }
    },
  };
}

// Two-handle range for the tempo window. Pointer events cover mouse, pen and touch; arrow keys, Home and End work too.
function rangeControl(k, readout) {
  const wrap = el("div", "knob-ctl range-wrap");
  const track = el("div", "range-track");
  track.innerHTML = '<div class="range-rail"></div><div class="range-fill"></div>';
  const mk = end => { const b = el("button", "range-thumb"); b.type = "button"; b.dataset.end = end; return b; };
  const loBtn = mk("lo"), hiBtn = mk("hi");
  track.append(loBtn, hiBtn);
  wrap.append(track);
  let lo = k.min, hi = k.max, drag = null, timer = 0;
  const snap = v => Math.min(k.max, Math.max(k.min, Math.round(v)));
  const span = () => (k.max - k.min) || 1;
  function paint() {
    track.style.setProperty("--a", String((lo - k.min) / span()));
    track.style.setProperty("--b", String((hi - k.min) / span()));
    for (const [btn, val, name] of [[loBtn, lo, "Slowest"], [hiBtn, hi, "Fastest"]]) {
      btn.setAttribute("role", "slider");
      btn.setAttribute("aria-label", name + " tempo");
      btn.setAttribute("aria-valuemin", String(k.min));
      btn.setAttribute("aria-valuemax", String(k.max));
      btn.setAttribute("aria-valuenow", String(val));
      btn.setAttribute("aria-valuetext", val + " BPM");
    }
    loBtn.style.zIndex = drag === "lo" || lo === hi ? "3" : "1";
    hiBtn.style.zIndex = drag === "hi" ? "3" : "2";
    readout([lo, hi]);
  }
  const from = e => {
    const r = track.getBoundingClientRect();
    const x = Math.min(Math.max(e.clientX - r.left - 16, 0), Math.max(r.width - 32, 1));
    return snap(k.min + (x / Math.max(r.width - 32, 1)) * span());
  };
  const setEnd = (end, v) => { if (end === "lo") lo = Math.min(snap(v), hi); else hi = Math.max(snap(v), lo); paint(); };
  const done = () => commit(T.cur(k.key), [lo, hi]);
  for (const b of [loBtn, hiBtn]) {
    const end = b.dataset.end;
    b.addEventListener("pointerdown", e => { drag = end; e.preventDefault(); b.focus(); b.setPointerCapture(e.pointerId); setEnd(end, from(e)); });
    b.addEventListener("pointermove", e => { if (drag === end) setEnd(end, from(e)); });
    const up = () => { if (drag !== end) return; drag = null; paint(); done(); };
    b.addEventListener("pointerup", up);
    b.addEventListener("pointercancel", up);
    b.addEventListener("keydown", e => {
      const step = e.shiftKey ? 10 : 1, cur = end === "lo" ? lo : hi;
      if (e.key === "ArrowLeft" || e.key === "ArrowDown") setEnd(end, cur - step);
      else if (e.key === "ArrowRight" || e.key === "ArrowUp") setEnd(end, cur + step);
      else if (e.key === "Home") setEnd(end, k.min);
      else if (e.key === "End") setEnd(end, k.max);
      else return;
      e.preventDefault();
      clearTimeout(timer);
      timer = setTimeout(done, 350);
    });
  }
  track.addEventListener("pointerdown", e => {
    if (e.target.closest(".range-thumb")) return;
    const v = from(e);
    setEnd(Math.abs(v - lo) <= Math.abs(v - hi) ? "lo" : "hi", v);
    done();
  });
  return { el: wrap, set: v => { [lo, hi] = v; paint(); } };
}

function keyControl(k) {
  const wrap = el("div", "knob-key");
  const chips = el("div", "chips");
  const seg = el("div", "seg");
  seg.setAttribute("role", "group");
  seg.setAttribute("aria-label", "Major or minor");
  const major = el("button", null, "Major"), minor = el("button", null, "Minor");
  major.type = minor.type = "button";
  seg.append(major, minor);
  wrap.append(chips, seg);
  let cur = "";
  const parts = () => { const m = /^(\S+) (major|minor)$/.exec(cur); return m ? { root: m[1], mode: m[2] } : { root: "", mode: "major" }; };
  const go = (root, mode) => commit(T.cur(k.key), root ? root + " " + mode : "");
  return {
    el: wrap,
    set: v => {
      cur = v || "";
      const p = parts();
      chips.replaceChildren(
        chip("Any key", !p.root, () => go("", "")),
        ...(k.roots || []).map(r => chip(r, p.root === r, () => go(r, parts().mode))));
      major.setAttribute("aria-pressed", String(p.mode === "major"));
      minor.setAttribute("aria-pressed", String(p.mode === "minor"));
      seg.hidden = !p.root;
      major.onclick = () => go(p.root, "major");
      minor.onclick = () => go(p.root, "minor");
    },
  };
}

function affinityControl(k) {
  const wrap = el("div", "knob-jobs");
  return {
    el: wrap,
    set: v => {
      wrap.replaceChildren();
      const workers = (T.data.workers || []);
      for (const job of k.jobs) {
        const row = el("div", "job");
        row.append(el("p", "job-name", job.label));
        const chips = el("div", "chips");
        const chosen = (v && v[job.cap]) || [];
        const able = workers.filter(w => !w.online || w.capabilities.includes(job.cap));
        const names = [...able.map(w => w.name), ...chosen.filter(n => !workers.some(w => w.name === n))];
        const push = list => {
          const next = { ...(T.cur(k.key).value || {}) };
          if (list.length) next[job.cap] = list; else delete next[job.cap];
          commit(T.cur(k.key), next);
        };
        chips.append(chip("No preference", !chosen.length, () => push([])));
        for (const n of names) {
          const w = workers.find(x => x.name === n);
          const label = ((w && w.label) || n) + (w && !w.online ? " (offline)" : "");
          chips.append(chip(label, chosen.includes(n), () => push(chosen.includes(n) ? chosen.filter(x => x !== n) : [...chosen, n])));
        }
        row.append(chips);
        wrap.append(row);
      }
    },
  };
}

// ---------- one dial ----------
T.cur = key => knobOf(key);

function makeRow(k) {
  const row = el("div", "knob");
  row.dataset.key = k.key;
  const head = el("div", "knob-head");
  const label = el("h3", "knob-label", k.label);
  const read = el("span", "knob-read");
  const reset = el("button", "knob-reset");
  reset.type = "button";
  reset.append(path(ICON.undo));
  head.append(label, read, reset);
  const help = el("p", "knob-help", k.help);
  let ctl;
  const say = v => { read.textContent = k.kind === "affinity" ? "" : show(k, v); };
  if (k.kind === "toggle") ctl = toggleControl(k);
  else if (k.kind === "range") ctl = rangeControl(k, say);
  else if (k.kind === "key") ctl = keyControl(k);
  else if (k.kind === "affinity") ctl = affinityControl(k);
  else if (k.off != null) ctl = autoNumberControl(k, say);
  else ctl = numberControl(k, say);
  row.append(head, help, ctl.el);
  let effect = null, def = el("p", "knob-default");
  if (k.up || k.down) {
    effect = el("p", "knob-effect");
    const prefixed = k.kind === "number";
    if (k.up) { const b = el("b", null, prefixed ? "Higher: " : ""); effect.append(b, document.createTextNode(k.up)); }
    if (k.up && k.down) effect.append(document.createElement("br"));
    if (k.down) { const b = el("b", null, prefixed ? "Lower: " : ""); effect.append(b, document.createTextNode(k.down)); }
    row.append(effect);
  }
  row.append(def);
  reset.onclick = () => commit(T.cur(k.key), k.default);
  const update = nk => {
    k = nk;
    ctl.set(k.value);
    if (k.kind !== "range" && k.kind !== "affinity") say(k.value);
    reset.hidden = !k.changed;
    reset.setAttribute("aria-label", "Put " + k.label + " back to " + show(k, k.default));
    reset.title = "Back to " + show(k, k.default);
    def.textContent = "Default: " + show(k, k.default);
    row.classList.toggle("is-changed", !!k.changed);
  };
  update(k);
  return { el: row, update };
}

function paintBar() {
  const n = T.data.changed.length;
  $("#tune-count").textContent = n ? n + (n === 1 ? " dial is" : " dials are") + " off its default." : "Every dial is on its default.";
  $("#reset-all").disabled = !n;
  const sys = T.data.system;
  const sysReset = $("#sys-reset");
  if (sysReset) sysReset.disabled = !sys.changed && !T.sys.dirty;
}

// ---------- the raw prompt ----------
function paintWarn(problems) {
  const box = $("#sys-warn");
  box.replaceChildren();
  box.hidden = !problems.length;
  if (!problems.length) return;
  const head = el("p", "warn-head");
  head.append(path(ICON.warn), document.createTextNode("These rules are missing"));
  const ul = el("ul");
  for (const p of problems) ul.append(el("li", null, p));
  box.append(head, ul, el("p", "warn-foot", "The station reads every song through the bracketed section format and the JSON reply. You can still save it, and I will ask first."));
}

function checkSoon() {
  clearTimeout(T.sys.timer);
  T.sys.timer = setTimeout(async () => {
    try { paintWarn((await api("/api/dev/tuning/prompt/check", { text: $("#sys").value })).problems); } catch (e) { /* the save will say */ }
  }, 300);
}

function markDirty() {
  const area = $("#sys");
  T.sys.dirty = area.value.replace(/\r\n/g, "\n").trim() !== T.data.system.value.trim();
  $("#sys-save").disabled = !T.sys.dirty;
  paintBar();
  checkSoon();
}

function loadSystem() {
  const area = $("#sys");
  area.value = T.data.system.value;
  T.sys.dirty = false;
  $("#sys-save").disabled = true;
  paintWarn(T.data.system.problems);
  $("#sys-state").textContent = T.data.system.changed ? "Edited. Maestro is using your version." : "Built in. Maestro is using the original.";
  paintBar();
}

async function saveSystem(force) {
  const text = $("#sys").value;
  let r;
  try {
    r = await fetch("/api/dev/tuning/prompt", { method: "PUT", credentials: "same-origin", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ text, force: !!force }) });
  } catch (e) { toast("Couldn't reach the station."); return; }
  const data = await r.json().catch(() => ({}));
  if (r.status === 409) {
    const go = await ask({
      title: "Save these instructions anyway?",
      copy: "Maestro's instructions are missing rules the station depends on, so songs may stop parsing or lose their [Section] tags.",
      list: data.problems, go: "Save anyway", cancel: "Keep editing",
    });
    if (go) saveSystem(true);
    return;
  }
  if (!r.ok) { toast(data.detail || "That didn't save."); return; }
  T.data = await api("/api/dev/tuning");
  loadSystem();
  refreshAll();
  toast(text.trim() ? "Saved. Maestro uses these instructions from the next plan." : "Back to the built-in instructions.");
}

function systemSection() {
  const card = el("section", "bench-card");
  card.id = "sec-raw";
  card.append(el("h2", null, "Maestro's raw instructions"));
  card.append(el("p", "bench-note", "Everything Maestro is told before each plan. Edit with care: two things have to stay in, the bracketed [Section] lyric format and the JSON-only reply. If either goes missing I warn you and ask before saving. The hit-recipe dial above trims the HIT CRAFT block from whatever is here."));
  card.append(el("p", "sys-state"));
  card.lastChild.id = "sys-state";
  const area = document.createElement("textarea");
  area.id = "sys"; area.className = "sys"; area.rows = 18; area.spellcheck = false;
  area.setAttribute("aria-label", "Maestro's instructions");
  card.append(area);
  const warn = el("div", "warn");
  warn.id = "sys-warn"; warn.hidden = true; warn.setAttribute("role", "status");
  card.append(warn);
  const acts = el("div", "bench-actions");
  const saveBtn = el("button", "sheet-go");
  saveBtn.type = "button"; saveBtn.id = "sys-save"; saveBtn.disabled = true;
  saveBtn.append(path(ICON.save), document.createTextNode("Save instructions"));
  const resetBtn = el("button", "btn");
  resetBtn.type = "button"; resetBtn.id = "sys-reset";
  resetBtn.append(path(ICON.undo), document.createTextNode("Reset to default"));
  acts.append(saveBtn, resetBtn, copyButton("", "Copy"));
  const copy = acts.lastChild;
  copy.onclick = () => copyText($("#sys").value);
  card.append(acts, el("p", "kbd", "Ctrl or Cmd + Enter saves."));
  area.addEventListener("input", markDirty);
  area.addEventListener("keydown", e => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); if (!saveBtn.disabled) saveSystem(false); } });
  saveBtn.onclick = () => saveSystem(false);
  resetBtn.onclick = async () => {
    const go = await ask({ title: "Put the original instructions back?", copy: "This replaces whatever is in the box with Maestro's built-in instructions. Your other dials stay as they are.", go: "Reset", cancel: "Keep mine" });
    if (!go) return;
    T.data = await api("/api/dev/tuning/reset", { key: "system_prompt" });
    loadSystem();
    refreshAll();
    toast("Back to the built-in instructions.");
  };
  return card;
}

// ---------- the confirm dialog: Enter says yes, Esc says no ----------
function ask({ title, copy, list, go, cancel }) {
  return new Promise(resolve => {
    const d = $("#ask");
    $("#ask-title").textContent = title;
    $("#ask-copy").textContent = copy || "";
    const ul = $("#ask-list");
    ul.replaceChildren();
    ul.hidden = !(list && list.length);
    for (const x of list || []) ul.append(el("li", null, x));
    $("#ask-go").textContent = go || "Yes";
    $("#ask-cancel").textContent = cancel || "Cancel";
    let yes = false;
    const finish = () => { d.removeEventListener("close", finish); resolve(yes); };
    d.addEventListener("close", finish);
    d.returnValue = "";
    d.showModal();
    $("#ask-go").focus();
    T.askYes = () => { yes = true; d.close(); };
  });
}

function initAsk() {
  const d = $("#ask");
  $("#ask-go").onclick = () => T.askYes();
  $("#ask-cancel").onclick = () => d.close();
  d.addEventListener("click", e => { if (e.target === d) d.close(); });
  d.addEventListener("keydown", e => {
    if (e.key === "Enter" && !(e.target.closest && e.target.closest("#ask-cancel"))) { e.preventDefault(); T.askYes(); }
  });
}

// ---------- the page ----------
function render() {
  const host = $("#tune");
  host.replaceChildren();
  T.rows = {};
  for (const g of T.data.groups) {
    const card = el("section", "bench-card");
    card.id = "sec-" + g.id;
    card.append(el("h2", null, g.title), el("p", "bench-note", g.intro));
    for (const k of g.knobs) {
      const row = makeRow(k);
      T.rows[k.key] = row;
      card.append(row.el);
    }
    host.append(card);
  }
  host.append(systemSection());
  loadSystem();
  paintBar();
}

async function resetAll() {
  const go = await ask({
    title: "Put every dial back to its default?",
    copy: "All the dials above go back to where they started, and Maestro's instructions go back to the built-in ones. Nothing else changes.",
    go: "Reset everything", cancel: "Keep my dials",
  });
  if (!go) return;
  try { T.data = await api("/api/dev/tuning/reset", {}); } catch (e) { toast(e.message); return; }
  for (const [key, row] of Object.entries(T.rows)) row.update(knobOf(key));
  loadSystem();
  refreshAll();
  toast("Every dial is back to its default.");
}

async function bootTune() {
  initAsk();
  $("#reset-all").onclick = resetAll;
  try { T.data = await api("/api/dev/tuning"); } catch (e) { $("#tune-count").textContent = e.message || "The dials didn't load."; return; }
  render();
}
(async function () {
  try {
    const r = await fetch("/api/dev/loras", { credentials: "same-origin" });
    if (!r.ok) return;
    const data = await r.json();
    if (data.owner) bootTune();
  } catch (e) { /* Style Studio still works without the Maestro dials */ }
})();
