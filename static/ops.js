/* Operations dashboard. Data: /ops/api/* (ops.py). Design rules: ../DESIGN.md.

   INVARIANT: every string that comes from the server (labels, log lines,
   alert text, plist text) is third-party data. It reaches the page only as a
   text node, through h() and textContent. Nothing here builds HTML from it. */
(() => {
"use strict";

const API = "/ops/api";
const NS = "http://www.w3.org/2000/svg";
const $ = (s, r = document) => r.querySelector(s);

const S = {
  view: "jobs", lane: "attention", kind: "", q: "", win: "24h",
  sort: { key: "health", asc: false },
  data: null, discord: null,
  sel: null, detail: null, tab: "overview", dirty: false,
  loadedAt: 0, charts: [], discordShown: false,
};

const LEVEL = { off: -1, good: 0, warning: 1, serious: 2, critical: 3 };
const H_ICON = { good: "check_circle", warning: "warning", serious: "error", critical: "dangerous", off: "power_settings_new" };
const H_WORD = { good: "Good", warning: "Warning", serious: "Serious", critical: "Critical", off: "Off" };
const CELL = { O: ["ok", 6], T: ["term", 6], R: ["run", 9], D: ["defer", 10], K: ["kill", 15], F: ["fail", 15], ".": ["none", 1.5], "?": ["blank", 1] };
const CELL_WORD = { O: "ran, exit 0", T: "stopped by a signal", R: "running", D: "deferred (exit 75)",
  K: "a run was killed", F: "a run failed", ".": "no run", "?": "no data: the recorder started later" };
const RUN_WORD = { ok: "ok", fail: "failed", kill: "killed", defer: "deferred", term: "stopped", run: "running", gone: "ended" };

/* ---- DOM helpers ---- */
function add(el, kids) {
  for (const k of kids.flat(Infinity)) {
    if (k == null || k === false) continue;
    el.append(k.nodeType ? k : document.createTextNode(String(k)));
  }
  return el;
}
function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v == null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "value") el.value = v;
    else if (k === "checked") el.checked = true;
    else el.setAttribute(k, v === true ? "" : v);
  }
  return add(el, kids);
}
function sv(tag, attrs, ...kids) {
  const el = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs || {})) el.setAttribute(k, v);
  return add(el, kids);
}
/* Replace an element's children. A null child is left out (replaceChildren would print "null"). */
function fill(el, ...kids) { el.replaceChildren(); return add(el, kids); }
const icon = (name, props) => h("i", props, name);
const cap = (text) => h("div", { class: "cap" }, text);
/* Beer CSS buttons: "small border" is the outlined one, "solid" keeps the fill. */
const btn = (label, ico, cls, onclick, title) =>
  h("button", { class: "hb small" + (cls === "solid" ? " solid" : " border" + (cls ? " " + cls : "")), onclick, title },
    ico ? icon(ico) : null, h("span", null, label));
/* Beer CSS "field small border". A select gets the drop-down arrow. Beer hides a
   date or a time input that is not in a field, so each input goes through here. */
function field(el, style) {
  const sel = el.tagName === "SELECT", area = el.tagName === "TEXTAREA";
  return h("div", { class: "field small border hf" + (sel ? " suffix" : "") + (area ? " textarea" : ""), style }, el, sel ? icon("arrow_drop_down") : null);
}
const iconBtn = (ico, title, onclick, data) =>
  h("button", Object.assign({ class: "icb circle small transparent", title, onclick }, data || {}), icon(ico));

/* ---- a MIST chat about an item ----
   The page sends identifiers only (a label, a row time, a finding index). The
   server reads the item again and writes the first message (opschat.py), then
   the Console closes the dashboard and shows the chat. */
let chatBusy = false;
async function openChat(body) {
  if (chatBusy) return;
  chatBusy = true;
  toast("Opening a chat ...");
  try {
    const r = await fetch("/ops/chat", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    const j = await r.json().catch(() => ({}));
    if (!r.ok || !j.sid) throw new Error(j.error || "The chat did not open (" + r.status + ").");
    if (window.parent !== window) window.parent.postMessage({ type: "mist-ops-chat", sid: j.sid }, location.origin);
    else { await fetch("/focus?sid=" + encodeURIComponent(j.sid)); location.href = "/"; }   // the dashboard as its own page
  } catch (e) {
    toast(e.message, true);
  } finally {
    chatBusy = false;
  }
}
const jobChat = (label, focus) => openChat({ kind: "job", label, focus: focus || null });
/* The small chat control of one row. It stops the click, so a table row below it does not open. */
const chatBtn = (title, go) =>
  h("button", { class: "icb chat circle small transparent", title, "aria-label": title,
    onclick: (e) => { e.stopPropagation(); go(); } }, icon("chat"));
/* The chat for what is on screen: the selected job, the Discord view, or the jobs that need attention. */
function chatHere() {
  if (S.view === "discord") openChat({ kind: "discord" });
  else if (S.sel) jobChat(S.sel);
  else openChat({ kind: "fleet" });
}

/* ---- formatting ---- */
const pad = (n) => String(n).padStart(2, "0");
const DAY = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
const MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
function clock(ts, secs) {
  const d = new Date(ts * 1000);
  return pad(d.getHours()) + ":" + pad(d.getMinutes()) + (secs ? ":" + pad(d.getSeconds()) : "");
}
function dayClock(ts, secs) {
  const d = new Date(ts * 1000), n = new Date();
  if (d.toDateString() === n.toDateString()) return clock(ts, secs);
  if (Math.abs(n - d) < 6 * 86400e3) return DAY[d.getDay()] + " " + clock(ts, secs);
  return MON[d.getMonth()] + " " + d.getDate() + " " + clock(ts, secs);
}
const fullDate = (ts) => { const d = new Date(ts * 1000); return MON[d.getMonth()] + " " + d.getDate() + ", " + clock(ts); };
function span(sec) {
  sec = Math.max(0, sec);
  if (sec < 90) return Math.round(sec) + " s";
  if (sec < 5400) return Math.round(sec / 60) + " min";
  if (sec < 48 * 3600) return (sec / 3600).toFixed(sec < 36000 ? 1 : 0) + " h";
  return Math.round(sec / 86400) + " d";
}
function dur(ms) {
  if (ms == null) return "";
  if (ms < 1000) return ms + " ms";
  if (ms < 60000) return (ms / 1000).toFixed(1) + " s";
  if (ms < 3600e3) return Math.floor(ms / 60000) + " min " + Math.round((ms % 60000) / 1000) + " s";
  return (ms / 3600e3).toFixed(1) + " h";
}
function bytes(n) {
  if (n < 1024) return n + " B";
  if (n < 1048576) return (n / 1024).toFixed(0) + " KB";
  return (n / 1048576).toFixed(1) + " MB";
}
const now = () => Date.now() / 1000;

/* ---- server ---- */
async function api(path, body) {
  const opt = body === undefined ? {} : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
  let r;
  try { r = await fetch(API + path, opt); } catch (e) { throw new Error("The Console server does not answer."); }
  let j = null;
  try { j = await r.json(); } catch (e) { j = null; }
  if (r.status === 404 && (!j || j.ok === undefined)) {
    const err = new Error("The Console server has no dashboard API yet.");
    err.restart = true;
    throw err;
  }
  if (!r.ok || !j || j.ok === false) throw new Error((j && j.error) || "HTTP " + r.status);
  return j;
}

/* ---- toast, tooltip, confirm ---- */
let toastTimer = 0;
function toast(msg, bad) {
  const t = $("#toast");
  $("#toastText").textContent = msg;
  $("#toastIcon").textContent = bad ? "error" : "check_circle";
  t.classList.toggle("bad", !!bad);
  t.classList.add("active");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.remove("active"), bad ? 7000 : 3200);
}
function tip(text, x, y) {
  const t = $("#tip");
  if (!text) { t.hidden = true; return; }
  t.textContent = text;
  t.hidden = false;
  const w = t.offsetWidth;
  t.style.left = Math.max(4, Math.min(window.innerWidth - w - 4, x - w / 2)) + "px";
  t.style.top = Math.max(4, y - 34) + "px";
}
function confirmBox({ title, lines, yes, danger, check }) {
  return new Promise((resolve) => {
    const dlg = $("#confirm");
    $("#confirmTitle").textContent = title;
    $("#confirmBody").replaceChildren(...lines.map((l) => (l.nodeType ? l : h("div", null, l))));
    $("#confirmCheckWrap").hidden = !check;
    $("#confirmCheck").checked = false;
    $("#confirmCheckText").textContent = check || "";
    const ok = $("#confirmYes"), no = $("#confirmNo");
    ok.textContent = yes || "OK";
    ok.classList.toggle("danger", !!danger);
    const done = (v) => {
      dlg.classList.remove("active");
      if (dlg.open) dlg.close();
      ok.onclick = no.onclick = dlg.oncancel = null;
      resolve(v ? { checked: $("#confirmCheck").checked } : null);
    };
    ok.onclick = () => done(true);
    no.onclick = () => done(false);
    dlg.oncancel = (e) => { e.preventDefault(); done(false); };
    dlg.showModal();
    dlg.classList.add("active");
    no.focus();
  });
}

/* ---- live indicator ---- */
function live(state, text) {
  const el = $("#live");
  el.className = state === "ok" ? "ping" : state;
  $("#liveText").textContent = text || "read " + clock(now(), true);
  if (state === "ok") setTimeout(() => el.classList.remove("ping"), 950);
}

/* ---- status marks ---- */
function mark(health, word) {
  return h("span", { class: "st", "data-h": health }, icon(H_ICON[health], { class: "fill" }), word || H_WORD[health]);
}

/* =====================================================================
   JOBS VIEW
   ===================================================================== */

let K = null;   // the summary row is built one time, then only its values change

function buildKpis() {
  const root = $("#kpis");
  const C = 2 * Math.PI * 50;
  const val = sv("circle", { class: "val", cx: 64, cy: 64, r: 50, transform: "rotate(-90 64 64)",
    "stroke-dasharray": C.toFixed(2), "stroke-dashoffset": C.toFixed(2) });
  const ringNum = sv("text", { x: 64, y: 68 });
  const ringUnit = sv("text", { class: "unit", x: 64, y: 82 });
  const ring = sv("svg", { class: "ring", viewBox: "0 0 128 128", role: "img" },
    sv("circle", { class: "track", cx: 64, cy: 64, r: 50 }), val,
    sv("circle", { class: "inner", cx: 64, cy: 64, r: 41 }), ringNum, ringUnit);
  // The tick ring is an element of its own: the compositor turns one cached
  // layer. As a circle inside the ring it made WebKit paint the whole ring
  // again for each frame (7% CPU and 5% GPU, measured with bin/webview-cost).
  const ticks = sv("svg", { class: "ringticks", viewBox: "0 0 128 128", "aria-hidden": "true" },
    sv("circle", { cx: 64, cy: 64, r: 61 }));
  const tile = (key, label, lane, extra) => {
    const num = h("div", { class: "num" });
    const sub = h("div", { class: "sub" });
    const el = h("button", { class: "tile panel rise" + (extra || ""), onclick: () => lane() }, cap(label), num, sub);
    K[key] = { num, sub, el };
    return el;
  };
  K = { C, val, ringNum, ringUnit, ring };
  const heroNum = h("div", { class: "num" });
  const heroSub = h("div", { class: "sub" });
  K.hero = { num: heroNum, sub: heroSub };
  root.replaceChildren(
    h("button", { class: "tile panel hero rise", onclick: () => setLane("attention") }, h("div", { class: "ringbox" }, ticks, ring),
      h("div", null, cap("Needs attention"), heroNum, heroSub)),
    tile("loaded", "Loaded in launchd", () => setLane("all")),
    tile("off", "Off", () => setLane("off")),
    tile("alerts", "Alerts, 7 days", () => setLane("loud")),
    tile("lint", "House rules", () => setLane("lint"), " wide-only"),
    tile("dm", "Discord", () => setView("discord"), " wide-only"));
  [...root.children].forEach((el, i) => { el.style.animationDelay = i * 45 + "ms"; });
}

function setNum(el, value, small) {
  fill(el, String(value), small ? h("small", null, small) : null);
}

function renderKpis(d) {
  if (!K) buildKpis();
  const s = d.summary;
  const share = s.loaded ? s.good / s.loaded : 0;
  K.val.setAttribute("stroke-dashoffset", (K.C * (1 - share)).toFixed(2));
  K.ringNum.textContent = String(s.good);
  K.ringUnit.textContent = "OF " + s.loaded + " HEALTHY";
  K.ring.setAttribute("aria-label", s.good + " of " + s.loaded + " loaded jobs are healthy");
  setNum(K.hero.num, s.attention);
  const parts = [];
  for (const lv of ["critical", "serious", "warning"]) {
    if (s[lv]) parts.push(h("span", { "data-h": lv }, icon(H_ICON[lv], { class: "fill" }), s[lv] + " " + lv));
  }
  fill(K.hero.sub, parts.length ? parts : h("span", { "data-h": "good" }, icon("check_circle", { class: "fill" }), "every loaded job is healthy"));
  setNum(K.loaded.num, s.loaded, "/ " + s.installed + " installed");
  fill(K.loaded.sub, s.running + " with a live process");
  const offJobs = d.jobs.filter((j) => inLane(j, "off"));          // the same rule as the Off lane
  const offBad = offJobs.filter((j) => LEVEL[j.health] > 0).length;
  setNum(K.off.num, offJobs.length);
  fill(K.off.sub, "disabled, parked, expired, or not installed",
    offBad ? h("span", null, offBad + " of them need" + (offBad === 1 ? "s" : "") + " attention") : null);
  const total = d.jobs.reduce((a, j) => a + j.alerts7, 0);
  setNum(K.alerts.num, total);
  fill(K.alerts.sub, s.loud + " loud job" + (s.loud === 1 ? "" : "s") + " (" + d.loud_per_week + "+ in 7 d)",
    s.unattributed_alerts ? h("span", null, s.unattributed_alerts + " more with no job on record") : null);
  setNum(K.lint.num, s.lint);
  fill(K.lint.sub, "jobs that break a house rule");
  const dm = d.discord;
  setNum(K.dm.num, dm.enabled ? "ON" : "OFF");
  fill(K.dm.sub, dm.quiet.enabled ? "quiet " + dm.quiet.start + " to " + dm.quiet.end : "no quiet hours",
    dm.held ? h("span", null, dm.held + " held") : null);
}

function inKind(j) {
  if (S.kind === "third") return j.owner === "third";
  return !S.kind || j.kind === S.kind;
}
function inLane(j, lane) {
  switch (lane) {
    case "attention": return LEVEL[j.health] > 0;
    case "loud": return j.loud;
    case "lint": return j.lint.length > 0;
    case "good": return j.health === "good";
    case "off": return j.state === "off";
    default: return true;
  }
}
function matches(j) {
  const q = S.q.toLowerCase();
  return j.label.toLowerCase().includes(q) || (j.desc || "").toLowerCase().includes(q) ||
    j.sched.text.toLowerCase().includes(q) || j.kind.includes(q);
}

function renderLanes(d) {
  const pool = d.jobs.filter(inKind);
  const lanes = [["attention", "Attention"], ["loud", "Loud"], ["lint", "Rules"], ["good", "Healthy"], ["off", "Off"], ["all", "All"]];
  $("#lanes").replaceChildren(...lanes.map(([id, label]) =>
    h("button", { class: "lane chip small" + (S.lane === id && !S.q ? " on" : ""), "aria-pressed": S.lane === id ? "true" : "false",
      onclick: () => setLane(id) }, label, h("b", null, pool.filter((j) => inLane(j, id)).length))));
}

function strip(cells) {
  const n = cells.length, W = 240, H = 16, cw = W / n, bw = Math.max(1.5, cw - 1);
  const paths = {};
  for (let i = 0; i < n; i++) {
    const c = CELL[cells[i]];
    if (!c || (c[0] === "blank" && i % 2)) continue;   // no record: a dotted line, every second cell
    paths[c[0]] = (paths[c[0]] || "") + "M" + (i * cw).toFixed(2) + " " + (H - c[1]) + "h" + bw.toFixed(2) + "v" + c[1] + "h-" + bw.toFixed(2) + "z";
  }
  const svg = sv("svg", { class: "strip", viewBox: "0 0 " + W + " " + H, preserveAspectRatio: "none", "data-cells": cells });
  for (const k of ["blank", "none", "ok", "term", "run", "defer", "kill", "fail"]) {
    if (paths[k]) svg.append(sv("path", { class: "p-" + k, d: paths[k] }));
  }
  return svg;
}

function lastCell(j, t) {
  const l = j.last;
  if (!l || !l.start) return "none on record";
  const when = l.end || l.start;
  const word = l.cls === "fail" ? "exit " + l.code : RUN_WORD[l.cls] || l.cls;
  return [h("b", null, l.cls === "run" ? "since " + dayClock(l.start) : span(t - when) + " ago"), l.cls === "run" ? "" : " · " + word];
}
function nextCell(j, t) {
  if (j.sched.next) return (j.sched.approx ? "~" : "") + "in " + span(j.sched.next - t);
  if (j.state === "running" && j.sched.kind === "keepalive") return "always on";
  return "";
}
function dmIcon(dm) {
  if (dm.exempt) return icon("notifications_off", { class: "off", title: dm.exempt });
  if (!dm.send) return icon("notifications_off", { class: "off", title: "Discord is off for this job" });
  if (dm.mute_until) return icon("notifications_paused", { class: "off", title: "Muted until " + dayClock(dm.mute_until) });
  return icon("notifications", { title: "Alerts go to Discord" + (dm.sent7 ? " (" + dm.sent7 + " in 7 d)" : "") });
}

const SORTS = {
  health: (a, b) => LEVEL[b.health] - LEVEL[a.health] || a.name.localeCompare(b.name),
  name: (a, b) => a.name.localeCompare(b.name),
  sched: (a, b) => (a.sched.seconds || 9e9) - (b.sched.seconds || 9e9) || a.sched.text.localeCompare(b.sched.text),
  last: (a, b) => ((b.last && (b.last.end || b.last.start)) || 0) - ((a.last && (a.last.end || a.last.start)) || 0),
  next: (a, b) => (a.sched.next || 9e12) - (b.sched.next || 9e12),
  alerts: (a, b) => b.alerts7 - a.alerts7 || a.name.localeCompare(b.name),
};

function renderTable(d) {
  const t = d.now;
  let rows = d.jobs.filter(inKind).filter((j) => (S.q ? matches(j) : inLane(j, S.lane)));
  rows = rows.slice().sort(SORTS[S.sort.key]);
  if (S.sort.asc) rows.reverse();
  for (const th of document.querySelectorAll("#jobs th[data-sort]")) {
    th.classList.toggle("sorted", th.dataset.sort === S.sort.key);
    th.classList.toggle("asc", th.dataset.sort === S.sort.key && S.sort.asc);
  }
  $("#stripHead").textContent = S.win === "7d" ? "Runs, last 7 d" : "Runs, last 24 h";
  const frag = document.createDocumentFragment();
  for (const j of rows) {
    const attention = LEVEL[j.health] > 0;
    const why = attention ? j.reasons[0].text + (j.reasons.length > 1 ? "  (+" + (j.reasons.length - 1) + " more)" : "")
      : j.state === "off" ? j.why : "";
    frag.append(h("tr", { tabindex: 0, "data-label": j.label, class: j.label === S.sel ? "sel" : "" },
      h("td", { class: "c-st" }, mark(j.health)),
      h("td", { class: "c-job" }, h("div", { class: "jrow" }, h("span", { class: "jname" }, j.name),
        h("span", { class: "tag" }, j.owner === "third" ? "not ours" : j.kind),
        j.state === "running" ? h("span", { class: "tag" }, "running") : null),
        why ? h("div", { class: "why" }, why) : null),
      h("td", { class: "c-sched", title: j.sched.text }, j.sched.text),
      h("td", { class: "c-last" }, lastCell(j, t)),
      h("td", { class: "c-next" }, nextCell(j, t)),
      h("td", { class: "c-strip" }, strip(j.cells)),
      h("td", { class: "c-alerts", title: j.alerts7 ? j.alerts7 + " banners in 7 days. You opened " + j.taps7 + " of them on the Mac." : null },
        j.loud ? icon("campaign", { title: "Loud: " + d.loud_per_week + " or more banners in 7 days" }) : null, j.alerts7 || "",
        j.alerts7 ? h("span", { class: "opened" }, j.taps7 + " opened") : null),
      h("td", { class: "c-dm" }, dmIcon(j.dm)),
      h("td", { class: "c-act" }, j.can.includes("run")
        ? iconBtn("play_arrow", "Run now", null, { "data-run": j.label }) : null,
        iconBtn("chat", "Chat with MIST about this job", null, { "data-chat": j.label, class: "icb chat circle small transparent" }))));
  }
  $("#rows").replaceChildren(frag);
  const empty = $("#empty");
  empty.hidden = rows.length > 0;
  if (!rows.length) {
    const calm = S.lane === "attention" && !S.q && !S.kind;
    fill(empty, icon(calm ? "task_alt" : "search", calm ? { "data-h": "good" } : null),
      h("b", null, calm ? "Nothing needs attention" : "No job matches"),
      calm ? "Every loaded job ran on time and its last run ended well." : S.q ? "The search looks in every lane." : "Try another lane or kind.");
  }
  const hist = d.history;
  const keys = [["ok", 6, "ran, exit 0"], ["fail", 15, "failed"], ["kill", 15, "killed"], ["defer", 10, "deferred (exit 75)"],
    ["term", 6, "stopped by a signal"], ["run", 9, "running"], ["none", 1.5, "no run"], ["blank", 1, "no record yet"]];
  $("#legend").replaceChildren(
    ...keys.map(([k, ht, word]) => h("span", { class: "key" },
      sv("svg", { class: "strip", viewBox: "0 0 5 15" }, sv("path", { class: "p-" + k, d: "M0 " + (15 - ht) + "h5v" + ht + "h-5z" })), word)),
    h("span", { class: "note" }, hist.error ? "run recorder: " + hist.error
      : "run record starts " + dayClock(hist.coverage_start) + " · " + rows.length + " of " + d.jobs.length + " jobs shown"));
}

function renderJobs() {
  const d = S.data;
  if (!d) return;
  renderKpis(d);
  renderLanes(d);
  renderTable(d);
  $("#deck").classList.toggle("solo", !S.sel);
}

function setLane(id) {
  S.lane = id;
  S.q = "";
  $("#q").value = "";
  if (S.view !== "jobs") setView("jobs");
  renderJobs();
}

async function load(asked) {
  if (asked) $("#jobsView").classList.add("dim");
  try {
    S.data = await api("/overview" + (S.win === "7d" ? "?window=7d" : ""));
    S.loadedAt = Date.now();
    renderJobs();
    live("ok");
    if (S.sel) {
      if (!S.data.jobs.some((j) => j.label === S.sel)) closeDetail();
      else if (!S.dirty && !$("#detail").contains(document.activeElement)) loadDetail(S.sel, true);
    }
  } catch (e) {
    if (e.restart) { showRestart(); return; }
    live("down", "no answer");
    if (asked) toast(e.message, true);
  } finally {
    $("#jobsView").classList.remove("dim");
  }
}

function showRestart() {
  live("stale", "restart needed");
  $("#jobsView").replaceChildren(h("div", { class: "panel" }, h("div", { class: "d-none" }, h("div", null,
    icon("restart_alt"), h("b", null, "One restart to go"),
    h("div", null, "The page is installed, but the running Console server started before its API existed. " +
      "The dashboard loads after the next Console restart.")))));
}

/* =====================================================================
   DETAIL PANE
   ===================================================================== */

async function loadDetail(label, quiet) {
  if (S.sel !== label && S.dirty) {
    const ok = await confirmBox({ title: "Discard the edit?", lines: ["The text you changed for " + S.sel + " is not saved."], yes: "Discard", danger: true });
    if (!ok) return;
  }
  if (S.sel !== label) { S.tab = "overview"; S.dirty = false; }
  S.sel = label;
  document.body.classList.add("sheet");
  for (const tr of document.querySelectorAll("#rows tr")) tr.classList.toggle("sel", tr.dataset.label === label);
  $("#deck").classList.remove("solo");
  if (!quiet) { S.detail = null; renderDetail(); }
  try {
    const x = await api("/job/" + encodeURIComponent(label));
    if (S.sel !== label) return;
    S.detail = x;
  } catch (e) {
    if (S.sel !== label) return;
    S.detail = { failed: e.message, label };
  }
  renderDetail();
}

function closeDetail() {
  S.sel = null; S.detail = null; S.dirty = false;
  document.body.classList.remove("sheet");
  killCharts();
  $("#detail").replaceChildren();
  $("#deck").classList.add("solo");
  for (const tr of document.querySelectorAll("#rows tr.sel")) tr.classList.remove("sel");
}

function killCharts() {
  for (const c of S.charts) { try { c.destroy(); } catch (e) { /* already gone */ } }
  S.charts = [];
}

function renderDetail() {
  const root = $("#detail"), x = S.detail;
  const keep = root.querySelector(".d-body") ? root.querySelector(".d-body").scrollTop : 0;
  killCharts();
  const closeBtn = iconBtn("close", "Close (Esc)", closeDetail);
  if (!x) {
    root.replaceChildren(h("div", { class: "d-none" }, h("div", null, icon("hourglass_empty"), "Reading " + (S.sel || "") + " ...")));
    return;
  }
  if (x.failed) {
    root.replaceChildren(h("div", { class: "d-head" }, h("div", { class: "d-title" }, h("h2", null, x.label),
      btn("Chat", "chat", "", () => jobChat(x.label), "Open a MIST chat about this job (c)"), closeBtn)),
      h("div", null), h("div", { class: "d-body" }, h("div", { class: "banner", "data-h": "critical" }, icon("error", { class: "fill" }), x.failed)));
    return;
  }
  const row = S.data && S.data.jobs.find((j) => j.label === x.label);
  const health = row ? row.health : "off";
  const can = (a) => x.can.includes(a);
  const state = x.state === "running" ? "running, pid " + x.pid : x.state === "off" ? "off: " + x.why : x.state === "broken" ? "broken plist" : "loaded, idle";
  const acts = h("div", { class: "d-acts" },
    can("run") ? btn("Run now", "play_arrow", "solid", () => act("run")) : null,
    can("restart") ? btn("Restart", "restart_alt", "", () => act("restart")) : null,
    can("stop") ? btn("Stop", "stop", "", () => act("stop")) : null,
    can("enable") ? btn(x.installed ? "Enable" : "Install and enable", "power_settings_new", "solid", () => act("enable")) : null,
    can("disable") ? btn("Disable", "power_settings_new", "quiet", () => act("disable"), "Stop it and keep it off across logins. The plist stays.") : null,
    can("uninstall") ? btn("Uninstall", "eject", "quiet", () => act("uninstall"), "Remove it from launchd and move the installed plist to the Trash.") : null,
    can("delete") ? btn("Delete", "delete", "danger", () => act("delete")) : null);
  const head = h("div", { class: "d-head" },
    h("div", { class: "d-title" }, h("h2", null, x.name),
      btn("Chat", "chat", "", () => jobChat(x.label), "Open a MIST chat about this job (c)"), closeBtn),
    h("div", { class: "d-meta" }, mark(health), h("span", { class: "mono" }, x.label),
      h("span", { class: "tag" }, x.owner === "third" ? "not ours" : x.kind), h("span", null, state)),
    x.desc ? h("div", { class: "d-desc" }, x.desc) : null,
    acts,
    x.managed ? h("div", { class: "hint" }, "Settings > routines owns the schedule and the plist of this job.") : null,
    x.owner === "third" ? h("div", { class: "hint" }, "Another vendor owns this job. The dashboard can start, stop, enable and disable it, and it does not edit it.") : null);
  const tabs = [["overview", "Overview"], ["runs", "Runs" + (x.runs.length ? " " + x.runs.length : "")], ["log", "Log"],
    ["plist", "Plist"], ["alerts", "Alerts" + (alertCount(x) ? " " + alertCount(x) : "")]];
  const bar = h("div", { class: "tabs d-tabs", role: "tablist" }, tabs.map(([id, label]) =>
    h("a", { class: S.tab === id ? "active" : "", role: "tab", tabindex: 0, onclick: () => switchTab(id),
      onkeydown: (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); switchTab(id); } } }, label)));
  const body = h("div", { class: "d-body" });
  root.replaceChildren(head, bar, body);
  ({ overview: tabOverview, runs: tabRuns, log: tabLog, plist: tabPlist, alerts: tabAlerts })[S.tab](body, x, row);
  body.scrollTop = keep;
}

async function switchTab(id) {
  if (S.dirty && id !== S.tab) {
    const ok = await confirmBox({ title: "Discard the edit?", lines: ["The text you changed is not saved."], yes: "Discard", danger: true });
    if (!ok) return;
    S.dirty = false;
  }
  S.tab = id;
  renderDetail();
  const b = $("#detail .d-body");
  if (b) b.scrollTop = 0;
}

function sec(title, ...kids) { return h("div", { class: "sec" }, cap(title), kids); }
function kv(pairs) {
  return h("dl", { class: "kv" }, pairs.filter((p) => p && p[1] != null && p[1] !== "").map(([k, v]) => [h("dt", null, k), h("dd", null, v)]));
}

function tabOverview(body, x, row) {
  const reasons = row ? row.reasons : [];
  const l = x.launchd || {};
  const last = x.runs[0];
  const lastOk = row && row.last_ok;
  body.append(sec("Status",
    reasons.length ? h("div", { class: "reasons" }, reasons.map((r, i) =>
      h("div", { class: "reason" }, icon(H_ICON[r.level], { class: "fill", "data-h": r.level }), h("div", null, r.text),
        chatBtn("Chat with MIST about this finding", () => jobChat(x.label, { what: "reason", i })))))
      : h("div", { class: "reason" }, icon(x.state === "off" ? "power_settings_new" : "check_circle", { class: "fill", "data-h": x.state === "off" ? "off" : "good" }),
        h("div", null, x.state === "off" ? "Off (" + x.why + "). Nothing to check." : "No problem found: the last run ended well and the job is on schedule.")),
    kv([
      ["Last run", last ? dayClock(last.start, true) + (last.duration_ms != null ? ", took " + dur(last.duration_ms) : "") + ", " + (RUN_WORD[last.cls] || last.cls) + (last.cls === "fail" ? " (exit " + last.code + ")" : "") : "none on record"],
      ["Last success", lastOk ? dayClock(lastOk, true) + " (" + span(now() - lastOk) + " ago)" : null],
      ["Runs in 24 h", row ? row.runs + (row.bad ? ", " + row.bad + " failed" : "") : null],
      ["launchd", l.state ? l.state + ", " + (l.runs || 0) + " runs since it loaded, last exit " + (l.last_exit_code != null ? l.last_exit_code : "none") : null],
      ["Program", x.argv.join("  ")],
    ])));

  // schedule
  const sc = x.sched;
  const upcoming = (sc.upcoming || []).map((t) => dayClock(t)).join(", ");
  const schedSec = sec("Schedule", kv([
    ["Starts", sc.text + (sc.run_at_load && sc.kind !== "login" ? " (and at load)" : "")],
    ["Next", upcoming || (row && row.sched.next ? "about " + dayClock(row.sched.next) : null)],
  ]));
  if (x.can.includes("schedule")) schedSec.append(scheduleEditor(x));
  body.append(schedSec);

  // Discord
  const dm = x.dm;
  const sw = h("input", { type: "checkbox", checked: dm.send && !dm.exempt, disabled: dm.exempt ? true : null,
    onchange: (e) => setSource(x.label, { send: e.target.checked }) });
  body.append(sec("Discord",
    h("div", { class: "switchrow" }, h("div", null, h("div", null, "Send this job's alerts to Discord"),
      h("div", { class: "hint" }, dm.exempt || "The banner on the Mac is not affected.")), h("label", { class: "switch" }, sw, h("span", null))),
    dm.exempt ? null : h("div", { class: "row" }, h("span", { class: "hint" }, "Mute"), muteSelect(x.label, dm)),
    row ? h("div", { class: "hint mono" }, row.alerts7 + " banners (" + row.taps7 + " opened on the Mac), " + row.dm.sent7 + " DMs sent, " + row.dm.blocked7 + " held or dropped in 7 days") : null));

  // house rules
  if (x.owner === "ours") {
    body.append(sec("House rules", x.lint.length
      ? h("div", { class: "reasons" }, x.lint.map((r) => h("div", { class: "reason" }, icon("rule", { "data-h": "warning" }), h("div", null, r.text))))
      : h("div", { class: "reason" }, icon("check_circle", { class: "fill", "data-h": "good" }), h("div", null, "Follows the house rules that a plist can show."))));
  }

  // watcher
  if (x.watcher) {
    const date = h("input", { type: "date", value: x.watcher.expires || "" });
    body.append(sec("Watcher", kv([["Watches", x.watcher.subject], ["Folder", "watchers/" + x.watcher.name]]),
      h("div", { class: "row" }, h("span", { class: "hint" }, "Stops itself on"), field(date),
        btn("Save date", "save", "", () => post("/job/" + encodeURIComponent(x.label) + "/expiry", { expires: date.value })),
        btn("Never", null, "quiet", () => post("/job/" + encodeURIComponent(x.label) + "/expiry", { expires: "" })))));
  }

  // notes
  if (x.can.includes("notes")) {
    const n = x.note || {}, fr = n.freshness || {};
    const reason = h("input", { placeholder: "Why this job must stay alive", value: n.keepalive_reason || "" });
    const path = h("input", { placeholder: "~/path/to/the/file/this/job/writes", spellcheck: "false", value: fr.path || "" });
    const hours = h("input", { type: "number", min: "1", placeholder: "24", value: fr.max_age_h || "" });
    const note = h("textarea", { rows: 3, placeholder: "Notes for the next session" });
    note.value = n.note || "";
    body.append(sec("Checks and notes",
      sc.keep_alive ? h("div", { class: "row" }, h("span", { class: "hint" }, "KeepAlive reason"), field(reason, "flex:1 1 220px")) : null,
      h("div", { class: "row" }, h("span", { class: "hint" }, "Output file"), field(path, "flex:1 1 220px"),
        h("span", { class: "hint" }, "max age, h"), field(hours, "width:72px")),
      h("div", { class: "hint" }, "A green job can write a stale file. With a path here, the job shows a warning when the file is older than the limit."),
      field(note),
      h("div", { class: "row" }, btn("Save", "save", "", () => post("/job/" + encodeURIComponent(x.label) + "/note", {
        note: note.value, keepalive_reason: reason.value,
        freshness: path.value.trim() ? { path: path.value.trim(), max_age_h: Number(hours.value) || 24 } : null })))));
  }

  // files
  body.append(sec("Files", kv([
    ["Installed", x.installed], ["Source", x.source], ["Parked", x.parked],
    ["Other sources", x.alt_sources.length ? x.alt_sources.join("  ") : null],
    ["Backups", x.backups.length ? x.backups.length + " in the Console data folder (newest " + x.backups[0] + ")" : null],
  ]), x.drift ? h("div", { class: "banner", "data-h": "warning" }, icon("warning", { class: "fill", "data-h": "warning" }),
    "The installed copy differs from the source. Open the Plist tab to see the two.") : null));

  if (x.actions.length) {
    body.append(sec("Done from this dashboard", h("table", { class: "mini" }, h("tbody", null, x.actions.map((a) =>
      h("tr", null, h("td", { class: "when" }, dayClock(a.ts, true)), h("td", null, a.action + (a.ok ? "" : " (failed)")), h("td", { class: "wrap" }, a.detail)))))));
  }
}

function muteSelect(id, dm) {
  const sel = h("select", { "aria-label": "Mute" },
    h("option", { value: "" }, dm.mute_until ? "muted until " + dayClock(dm.mute_until) : "not muted"),
    dm.mute_until ? h("option", { value: "0" }, "unmute now") : null,
    [["3600", "for 1 hour"], ["28800", "for 8 hours"], ["86400", "for 24 hours"], ["604800", "for 7 days"]].map(([v, t]) => h("option", { value: v }, t)));
  sel.addEventListener("change", () => {
    if (sel.value === "") return;
    const s = Number(sel.value);
    setSource(id, { mute_until: s ? Math.floor(now() + s) : null });
  });
  return field(sel);
}

function scheduleEditor(x) {
  const sc = x.sched;
  const kind = h("select", { "aria-label": "Kind of schedule" }, h("option", { value: "interval" }, "Every N"), h("option", { value: "calendar" }, "At clock times"), h("option", { value: "none" }, "No timer"));
  kind.value = sc.slots ? "calendar" : sc.seconds ? "interval" : "none";
  const secs = sc.seconds || 1800;
  const unit = h("select", { "aria-label": "Unit" }, h("option", { value: "60" }, "minutes"), h("option", { value: "3600" }, "hours"), h("option", { value: "1" }, "seconds"));
  unit.value = secs % 3600 === 0 ? "3600" : secs % 60 === 0 ? "60" : "1";
  const num = h("input", { type: "number", min: "1", value: secs / Number(unit.value) });
  const cal = h("input", { spellcheck: "false",
    placeholder: "cron: minute hour day month weekday", value: sc.cron || (sc.slots ? JSON.stringify(sc.slots) : "0 9 * * *") });
  const out = h("div", { class: "hint mono" });
  const a = h("div", { class: "row" }, field(num, "width:84px"), field(unit)), b = h("div", { class: "row" }, field(cal, "flex:1 1 240px"));
  const value = () => (kind.value === "interval" ? Math.round(Number(num.value) * Number(unit.value)) : kind.value === "calendar" ? cal.value : null);
  let timer = 0;
  const preview = () => {
    a.hidden = kind.value !== "interval";
    b.hidden = kind.value !== "calendar";
    clearTimeout(timer);
    timer = setTimeout(async () => {
      try {
        const p = await api("/schedule/preview", { kind: kind.value, value: value() });
        out.textContent = p.text + (p.upcoming.length ? "  ·  next: " + p.upcoming.map((t) => dayClock(t)).join(", ") : "");
        out.style.color = "";
      } catch (e) { out.textContent = e.message; out.style.color = "#ff9c9c"; }
    }, 250);
  };
  for (const el of [kind, unit]) el.addEventListener("change", preview);
  for (const el of [num, cal]) el.addEventListener("input", preview);
  preview();
  return h("div", { class: "sec" }, h("div", { class: "row" }, h("span", { class: "hint" }, "Change to"), field(kind)), a, b, out,
    h("div", { class: "hint" }, "A cron line or JSON slots, for example [{\"Hour\": 7, \"Minute\": 30}]. A save writes the plist and reloads the job."),
    h("div", { class: "row" }, btn("Save schedule", "save", "", async () => {
      const ok = await confirmBox({ title: "Change the schedule?", lines: [x.label, "New schedule: " + out.textContent.split("  ·  ")[0],
        "The dashboard writes the plist" + (x.source ? " (installed copy and source)" : "") + ", keeps a backup, and reloads the job."], yes: "Save and reload" });
      if (ok) post("/job/" + encodeURIComponent(x.label) + "/schedule", { kind: kind.value, value: value() });
    })));
}

function tabRuns(body, x) {
  const runs = x.runs;
  if (!runs.length) {
    body.append(h("div", { class: "hint" }, "No run on record. The recorder reads launchd's own log, which holds approximately 9 hours, and keeps what it reads for 35 days."));
    return;
  }
  const timed = runs.filter((r) => r.duration_ms != null).slice().reverse();
  if (timed.length >= 2 && window.uPlot) {
    const holder = h("div", { class: "chart" });
    body.append(sec("Run duration", h("div", { class: "chart-title" }, "Seconds each run took, last " + timed.length + " finished runs"), holder));
    const xs = timed.map((r) => r.start);
    const pick = (f) => timed.map((r) => (f(r) ? r.duration_ms / 1000 : null));
    const data = [xs, pick((r) => r.cls === "ok" || r.cls === "term" || r.cls === "gone"), pick((r) => r.cls === "fail" || r.cls === "kill"), pick((r) => r.cls === "defer")];
    requestAnimationFrame(() => chart(holder, data, [
      { label: "ended well", color: css("--data-1"), size: 5 },
      { label: "failed or killed", color: css("--st-critical"), size: 9 },
      { label: "deferred", color: css("--st-warning"), size: 7 }], { points: true, unit: " s" }));
  }
  body.append(sec("Runs", h("table", { class: "mini" },
    h("thead", null, h("tr", null, h("th", null, "Start"), h("th", { class: "num" }, "Took"), h("th", null, "Result"), h("th", null, "Started by"))),
    h("tbody", null, runs.map((r) => {
      const lv = r.cls === "fail" ? "critical" : r.cls === "kill" ? "serious" : r.cls === "defer" ? "warning" : r.cls === "ok" ? "good" : "off";
      return h("tr", null, h("td", { class: "when" }, dayClock(r.start, true)), h("td", { class: "num" }, dur(r.duration_ms)),
        h("td", null, h("span", { class: "st", "data-h": lv }, icon(H_ICON[lv], { class: "fill" }),
          (RUN_WORD[r.cls] || r.cls) + (r.cls === "fail" ? ", exit " + r.code : ""))),
        h("td", { class: "wrap" }, [r.reason, r.detail].filter(Boolean).join(" · "),
          lv === "critical" || lv === "serious" ? chatBtn("Chat with MIST about this run", () => jobChat(x.label, { what: "run", ts: r.start })) : null));
    })))));
}

function css(name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); }

function chart(holder, data, series, opt) {
  const w = holder.clientWidth;
  if (!w) return;
  const axis = { stroke: css("--hud-dim"), font: "11px JetBrains Mono, monospace",
    grid: { stroke: "rgba(28,58,79,.7)", width: 1 }, ticks: { stroke: css("--hud-line"), width: 1 } };
  // 24-hour clock times, or a date when the axis holds more than two days
  const tick = (u, splits) => {
    const days = u.scales.x.max - u.scales.x.min > 2 * 86400;
    return splits.map((t) => { const d = new Date(t * 1000); return days ? MON[d.getMonth()] + " " + d.getDate() : pad(d.getHours()) + ":" + pad(d.getMinutes()); });
  };
  const yAxis = Object.assign({ size: 52, values: (_u, v) => v.map((n) => n + (opt.unit || "")) }, axis);
  if (opt.ints) yAxis.incrs = [1, 2, 5, 10, 20, 50, 100, 200, 500, 1000];
  const u = new window.uPlot({
    width: w, height: 190, padding: [8, 20, 0, 0],
    cursor: { points: { size: 9 }, drag: { x: false, y: false } },
    legend: { markers: { width: 0, fill: (_u, i) => (i ? series[i - 1].color : "transparent") } },
    scales: { x: { time: true }, y: { range: (_u, _lo, hi) => [0, Math.max(1, hi) * 1.12] } },
    axes: [Object.assign({ values: tick }, axis), yAxis],
    series: [{ label: "at", value: (_u, v) => (v == null ? "" : dayClock(v)) }].concat(series.map((s) => ({
      label: s.label, stroke: s.color, width: opt.points ? 0 : 2,
      paths: opt.points ? () => null : undefined,
      points: { show: true, size: s.size || 6, fill: s.color, stroke: css("--hud-panel"), width: 1 },
      value: (_u, v) => (v == null ? "" : (Math.round(v * 10) / 10) + (opt.unit || "")),
    }))),
  }, data, holder);
  S.charts.push(u);
}

function tabLog(body, x) {
  if (!x.logs.length) {
    body.append(h("div", { class: "hint" }, "This job declares no StandardOutPath and no StandardErrorPath, so launchd keeps none of its output."));
    return;
  }
  for (const lg of x.logs) {
    const pre = h("pre", { class: "log" }, lg.exists ? lg.text || "(the file is empty)" : "(the file does not exist yet)");
    body.append(sec("Log", h("div", { class: "row spread" },
      h("div", { class: "hint mono" }, lg.path + (lg.exists ? "  ·  " + bytes(lg.size) + "  ·  written " + span(now() - lg.mtime) + " ago" : "")),
      btn("Read again", "refresh", "quiet", () => loadDetail(x.label, true))), pre));
    requestAnimationFrame(() => { pre.scrollTop = pre.scrollHeight; });
  }
}

function tabPlist(body, x) {
  if (x.binary) {
    body.append(h("div", { class: "hint" }, "This plist is in the binary format. The dashboard shows only text plists."));
    return;
  }
  const editable = x.can.includes("edit");
  const ta = h("textarea", { class: "ta plist", spellcheck: "false", readonly: editable ? null : true });
  ta.value = x.text || "";
  const original = ta.value;
  ta.addEventListener("input", () => { S.dirty = ta.value !== original; });
  const top = [];
  if (x.error) top.push(h("div", { class: "banner", "data-h": "critical" }, icon("dangerous", { class: "fill", "data-h": "critical" }), "launchd cannot read this file: " + x.error));
  if (x.drift) {
    top.push(h("div", { class: "banner", "data-h": "warning" }, icon("warning", { class: "fill", "data-h": "warning" }),
      h("div", null, "The text below is the installed copy. The source at " + x.source + " differs. A save writes the same text to the two files.",
        h("div", { class: "row", style: "margin-top:8px" }, btn("Show the source text", "code", "quiet", () => { ta.value = x.source_text; S.dirty = true; }),
          btn("Show the installed text", "undo", "quiet", () => { ta.value = original; S.dirty = false; })))));
  }
  body.append(sec("Plist", top, ta,
    editable ? h("div", { class: "row" },
      btn("Save and reload", "save", "solid", async () => {
        const ok = await confirmBox({ title: "Save this plist?", lines: [x.label,
          "plutil checks the text first. The dashboard then writes " + [x.source ? "the source" : null, x.installed ? "the installed copy" : null].filter(Boolean).join(" and ") +
          ", keeps a backup, and reloads the job. If launchd refuses the new file, the previous version goes back."], yes: "Save and reload" });
        if (ok) { S.dirty = false; post("/job/" + encodeURIComponent(x.label) + "/plist", { text: ta.value }); }
      }),
      btn("Revert", "undo", "quiet", () => { ta.value = original; S.dirty = false; }))
      : h("div", { class: "hint" }, x.managed ? "Read only: Settings > routines writes this file." : "Read only: the dashboard does not write this file."),
    editable && x.source ? h("div", { class: "hint" }, "The source is in a git repo: commit the change there.") : null));
}

// The engine sends the newest rows of each list and the count of all of them.
function alertCount(x) {
  return Math.max(x.banners_total || 0, x.banners.length) + Math.max(x.sends_total || 0, x.sends.length);
}
function lastOf(shown, total, word) {
  return total > shown ? h("div", { class: "hint" }, "The last " + shown + " of " + total + " " + word + " on record.") : null;
}

function tabAlerts(body, x) {
  body.append(sec("Banners from this job", lastOf(x.banners.length, x.banners_total || 0, "banners"),
    x.banners.length ? h("table", { class: "mini" }, h("thead", null, h("tr", null, h("th", null, "When"), h("th", null, "Alert"))),
      h("tbody", null, x.banners.map((b) => h("tr", null, h("td", { class: "when" }, dayClock(b.ts)),
        h("td", { class: "wrap" }, h("b", { style: "color:var(--hud-text);font-weight:500" }, b.title), b.body ? " " + b.body : "",
          b.tapped ? h("span", { class: "tag", title: "You clicked this banner on the Mac." }, "opened") : null,
          chatBtn("Chat with MIST about this banner", () => jobChat(x.label, { what: "banner", ts: b.ts })))))))
      : h("div", { class: "hint" }, "None on record for this job. A banner from before 2026-12-10 carries no job name, so most older banners count for no job.")));
  body.append(sec("Discord sends", lastOf(x.sends.length, x.sends_total || 0, "sends"),
    x.sends.length ? h("table", { class: "mini" }, h("thead", null, h("tr", null, h("th", null, "When"), h("th", null, "Result"), h("th", null, "Text"))),
      h("tbody", null, x.sends.map((s) => h("tr", null, h("td", { class: "when" }, dayClock(s.ts)), h("td", null, sendMark(s.action)),
        h("td", { class: "wrap" }, s.text + (s.reason ? " (" + s.reason + ")" : ""),
          chatBtn("Chat with MIST about this send", () => jobChat(x.label, { what: "send", ts: s.ts })))))))
      : h("div", { class: "hint" }, "None on record. The send ledger started on 2026-12-10.")));
}

const SEND = { sent: ["good", "sent"], passed: ["good", "sent by the job"], digest: ["good", "digest sent"], failed: ["critical", "failed"],
  off: ["off", "dropped: switch off"], muted: ["off", "dropped: muted"], held: ["warning", "held: quiet hours"], discarded: ["off", "discarded"] };
function sendMark(action) {
  const m = SEND[action] || ["off", action];
  return h("span", { class: "st", "data-h": m[0] }, icon(m[0] === "good" ? "send" : m[0] === "warning" ? "hourglass_empty" : m[0] === "critical" ? "error" : "block"), m[1]);
}

/* ---- actions ---- */
async function post(path, body) {
  try {
    const r = await api(path, body);
    toast(r.message || "Done.");
  } catch (e) {
    toast(e.message, true);
  }
  await load();
  if (S.view === "discord") loadDiscord();
}

async function act(action, label) {
  label = label || S.sel;
  const x = S.detail && S.detail.label === label ? S.detail : null;
  const body = { action };
  if (action === "uninstall") {
    const ok = await confirmBox({ title: "Uninstall this job?", lines: [label, "launchd stops it and forgets it. The installed plist moves to the Trash." +
      (x && x.source ? " The source stays in the repo, so the job shows as not installed and you can install it again." : " It has no source in a repo: the Trash holds the only copy.")],
      yes: "Uninstall", danger: true });
    if (!ok) return;
  }
  if (action === "delete") {
    const what = x && x.watcher ? "the watcher's folder (watchers/" + x.watcher.name + ")" : x && x.source ? "the source plist (" + x.source + ")" : null;
    const ok = await confirmBox({ title: "Delete this job?", lines: [label, "launchd stops it and forgets it. Its plist moves to the Trash, where you can get it back."],
      check: what ? "Also move " + what + " to the Trash" : null, yes: "Delete", danger: true });
    if (!ok) return;
    body.also_source = ok.checked;
  }
  await post("/job/" + encodeURIComponent(label) + "/action", body);
}

async function setSource(id, patch) {
  try {
    await api("/discord/policy", { source: Object.assign({ id }, patch) });
    toast("Discord rule saved.");
  } catch (e) { toast(e.message, true); }
  await load();
  if (S.view === "discord") loadDiscord();
}

/* =====================================================================
   DISCORD VIEW
   ===================================================================== */

async function loadDiscord(asked) {
  const root = $("#discordView");
  if (asked) root.classList.add("dim");
  try {
    S.discord = await api("/discord");
    renderDiscord();
    live("ok");
  } catch (e) {
    if (e.restart) { root.replaceChildren(h("div", { class: "hint" }, "The dashboard loads after the next Console restart.")); return; }
    live("down", "no answer");
    if (asked) toast(e.message, true);
  } finally { root.classList.remove("dim"); }
}

async function policy(patch, msg) {
  try { await api("/discord/policy", patch); toast(msg || "Saved."); } catch (e) { toast(e.message, true); }
  await loadDiscord();
  load();
}

function renderDiscord() {
  const d = S.discord, root = $("#discordView");
  if (!d) return;
  if (root.contains(document.activeElement) && /INPUT|SELECT/.test(document.activeElement.tagName) && document.activeElement.type !== "checkbox") return;
  const keep = root.scrollTop;
  killCharts();
  const sw = (checked, onchange, disabled) => h("label", { class: "switch" }, h("input", { type: "checkbox", checked, disabled: disabled ? true : null, onchange }), h("span", null));

  const start = h("input", { type: "time", "aria-label": "Quiet hours start", value: d.quiet.start });
  const end = h("input", { type: "time", "aria-label": "Quiet hours end", value: d.quiet.end });
  const saveQuiet = () => policy({ quiet: { start: start.value, end: end.value } }, "Quiet hours saved.");
  start.addEventListener("change", saveQuiet);
  end.addEventListener("change", saveQuiet);

  const tiles = h("div", { class: "dgrid" },
    h("div", { class: "tile panel rise" }, cap("Discord alerts"),
      h("div", { class: "switchrow" }, h("div", { class: "num" }, d.enabled ? "ON" : "OFF"), sw(d.enabled, (e) => policy({ enabled: e.target.checked }, e.target.checked ? "Discord alerts are on." : "Discord alerts are off."))),
      h("div", { class: "sub" }, d.enabled ? "Each alert a job sends also goes to your DMs." : "No job reaches Discord. Banners on the Mac still show.")),
    h("div", { class: "tile panel rise" }, cap("Quiet hours"),
      h("div", { class: "switchrow" }, h("div", { class: "times" }, field(start), "to", field(end)), sw(d.quiet.enabled, (e) => policy({ quiet: { enabled: e.target.checked } }, e.target.checked ? "Quiet hours are on." : "Quiet hours are off."))),
      h("div", { class: "sub" }, "In quiet hours an alert waits, and the batch goes out as one DM at the end. A time-sensitive alert does not wait.")),
    h("div", { class: "tile panel rise" }, cap("Held now"),
      h("div", { class: "num" }, String(d.held.length)),
      d.held.length ? h("div", { class: "row" }, btn("Send now", "send", "", () => heldAction("send")), btn("Discard", "delete", "quiet", () => heldAction("discard")))
        : h("div", { class: "sub" }, "Nothing waits for quiet hours to end.")),
    h("div", { class: "tile panel rise" }, cap("Bot"),
      h("div", { class: "row" }, mark(d.check.configured ? "good" : "critical", d.check.configured ? "Token and channel set" : "Not configured")),
      h("div", { class: "row" }, btn("Send a test DM", "send", "", testDm)),
      h("div", { class: "sub" }, "The test obeys the switch and quiet hours, so it shows what a job gets.")));
  if (S.discordShown) for (const el of tiles.children) el.classList.remove("rise");
  else [...tiles.children].forEach((el, i) => { el.style.animationDelay = i * 45 + "ms"; });
  S.discordShown = true;

  // sources
  const body = h("tbody", null, d.sources.map((s) => h("tr", null,
    h("td", { class: "c-name" }, h("div", { class: "jrow" }, h("span", { class: "jname" }, s.name), h("span", { class: "tag" }, s.is_job ? s.kind : "not a job"),
      chatBtn("Chat with MIST about this sender", () => openChat({ kind: "discord", focus: { what: "source", id: s.id } })))),
    h("td", { class: "num c-n", "data-l": "banners" }, s.banners7 || ""), h("td", { class: "num c-n", "data-l": "opened" }, s.banners7 ? s.taps7 : ""),
    h("td", { class: "num c-n", "data-l": "DMs" }, s.sent7 || ""), h("td", { class: "num c-n", "data-l": "stopped" }, s.blocked7 || ""),
    h("td", { class: "when c-n", "data-l": "last DM" }, s.last ? dayClock(s.last) : ""),
    h("td", { class: "c-send" }, s.exempt ? h("span", { class: "hint", title: s.exempt }, "banner only") : sw(s.send, (e) => setSource(s.id, { send: e.target.checked }))),
    h("td", { class: "c-mute" }, s.exempt ? "" : muteSelect(s.id, s)))));
  const addSel = h("select", { "aria-label": "Job to silence" }, h("option", { value: "" }, "another job ..."), d.jobs.map((j) => h("option", { value: j.id }, j.name)));
  const sources = h("div", { class: "panel" }, h("div", { class: "pad" }, cap("Who sends"),
    h("div", { class: "hint" }, "One row for each job or sender with an alert in the last 7 days, or with a rule. The counts are for 7 days. " +
      "A switch here stops the DM and keeps the banner. Stopped: held for quiet hours, muted, or switched off. " +
      "Opened: banners you clicked on the Mac. A banner you read and did not click is not in that count."),
    h("div", { class: "scroll" }, h("table", { class: "mini cards" },
      h("thead", null, h("tr", null, h("th", null, "Source"), h("th", { class: "num" }, "Banners"), h("th", { class: "num" }, "Opened"), h("th", { class: "num" }, "DMs"),
        h("th", { class: "num" }, "Stopped"), h("th", null, "Last DM"), h("th", null, "Send"), h("th", null, "Mute"))), body)),
    h("div", { class: "row" }, h("span", { class: "hint" }, "Silence"), field(addSel, "max-width:260px"),
      btn("Turn its DMs off", "notifications_off", "quiet", () => { if (addSel.value) setSource(addSel.value, { send: false }); }))));

  // chart + notes
  const holder = h("div", { class: "chart" });
  const side = h("div", { class: "panel" }, h("div", { class: "pad" }, cap("DMs each day"),
    h("div", { class: "chart-title" }, "Discord DMs sent, and alerts held or dropped, each day for 14 days"), holder,
    h("div", { class: "hint" }, d.ledger_start ? "The send ledger starts at " + fullDate(d.ledger_start) + ". Days before it show zero." : "No send on record yet. The ledger started on 2026-12-10."),
    cap("Banners with no job on record, 7 days"),
    d.unattributed.length ? kv(d.unattributed.map(([g, n]) => [g, String(n)])) : h("div", { class: "hint" }, "None."),
    h("div", { class: "hint" }, "A banner names its job only from 2026-12-10. Older lines carry a group at most."),
    cap("Outside this policy"),
    h("div", { class: "hint" }, "Cloud Workers (the fantasy alerts, the flag canary) post to Discord from Cloudflare, and discord-send.py posts to server channels. These switches do not reach them.")));
  const xs = d.per_day.sent.map((_, i) => d.per_day.start + i * 86400 + 43200);
  requestAnimationFrame(() => chart(holder, [xs, d.per_day.sent, d.per_day.blocked], [
    { label: "sent", color: css("--data-1"), size: 6 }, { label: "held or dropped", color: css("--data-2"), size: 6 }], { unit: "", ints: true }));

  const hist = h("div", { class: "panel" }, h("div", { class: "pad" }, cap("Send history"),
    d.history.length ? h("div", { class: "scroll" }, h("table", { class: "mini cards" },
      h("thead", null, h("tr", null, h("th", null, "When"), h("th", null, "Source"), h("th", null, "Result"), h("th", null, "Text"))),
      h("tbody", null, d.history.map((r) => h("tr", null, h("td", { class: "when c-n" }, dayClock(r.ts, true)), h("td", { class: "c-name c-src" }, r.source), h("td", { class: "c-send" }, sendMark(r.action)),
        h("td", { class: "wrap c-text" }, (r.count ? r.count + " alerts: " : "") + r.text + (r.reason ? " (" + r.reason + ")" : ""),
          chatBtn("Chat with MIST about this send", () => openChat({ kind: "discord", focus: { what: "send", ts: r.ts } }))))))))
      : h("div", { class: "hint" }, "Nothing sent since the ledger started.")));

  const held = d.held.length ? h("div", { class: "panel" }, h("div", { class: "pad" }, cap("Waiting for quiet hours to end"),
    h("table", { class: "mini cards" }, h("tbody", null, d.held.map((r) => h("tr", null, h("td", { class: "when c-n" }, dayClock(r.ts)), h("td", { class: "c-name c-src" }, r.source), h("td", { class: "wrap c-text" }, r.text,
      chatBtn("Chat with MIST about this held alert", () => openChat({ kind: "discord", focus: { what: "held", ts: r.ts } }))))))))) : null;

  fill(root, tiles, held, h("div", { class: "dcols" }, sources, side), hist);
  root.scrollTop = keep;
}

async function heldAction(action) {
  if (action === "discard") {
    const ok = await confirmBox({ title: "Discard the held alerts?", lines: ["They never reach Discord. The ledger keeps the count."], yes: "Discard", danger: true });
    if (!ok) return;
  }
  try { await api("/discord/held", { action }); toast(action === "send" ? "Sent as one DM." : "Discarded."); } catch (e) { toast(e.message, true); }
  loadDiscord();
}

async function testDm() {
  try {
    const r = await api("/discord/test", {});
    toast(r.result === "sent" ? "Test DM sent. Check Discord." : "The policy took the test: " + r.result + ".", r.result !== "sent" && r.result !== "held");
  } catch (e) { toast(e.message, true); }
  loadDiscord();
}

/* =====================================================================
   WIRING
   ===================================================================== */

function setView(v) {
  S.view = v;
  for (const a of document.querySelectorAll("#views a")) a.classList.toggle("active", a.dataset.view === v);
  $("#jobsView").hidden = v !== "jobs";
  $("#discordView").hidden = v !== "discord";
  killCharts();
  if (v === "discord") loadDiscord(true);
  else if (S.sel && S.detail) renderDetail();
}

function closeDashboard() {
  if (window.parent !== window) window.parent.postMessage({ type: "mist-ops-close" }, location.origin);
  else location.href = "/";
}

for (const a of document.querySelectorAll("#views a")) {
  a.addEventListener("click", () => setView(a.dataset.view));
  a.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); setView(a.dataset.view); } });
}
$("#refresh").addEventListener("click", () => (S.view === "jobs" ? load(true) : loadDiscord(true)));
$("#close").addEventListener("click", closeDashboard);
$("#ask").addEventListener("click", chatHere);
$("#kind").addEventListener("change", (e) => { S.kind = e.target.value; renderJobs(); });
let qTimer = 0;
$("#q").addEventListener("input", (e) => { clearTimeout(qTimer); qTimer = setTimeout(() => { S.q = e.target.value.trim(); renderJobs(); }, 120); });
for (const b of document.querySelectorAll("#window button")) {
  b.addEventListener("click", () => {
    S.win = b.dataset.w;
    for (const o of document.querySelectorAll("#window button")) o.classList.toggle("on", o === b);
    load(true);
  });
}
for (const th of document.querySelectorAll("#jobs th[data-sort]")) {
  th.addEventListener("click", () => {
    S.sort = { key: th.dataset.sort, asc: S.sort.key === th.dataset.sort ? !S.sort.asc : false };
    renderJobs();
  });
}
$("#rows").addEventListener("click", (e) => {
  const run = e.target.closest("[data-run]");
  if (run) { e.stopPropagation(); act("run", run.dataset.run); return; }
  const chat = e.target.closest("[data-chat]");
  if (chat) { e.stopPropagation(); jobChat(chat.dataset.chat); return; }
  const tr = e.target.closest("tr");
  if (tr) loadDetail(tr.dataset.label);
});
$("#rows").addEventListener("keydown", (e) => {
  const tr = e.target.closest("tr");
  if (!tr) return;
  if (e.key === "Enter") loadDetail(tr.dataset.label);
  const to = e.key === "ArrowDown" || e.key === "j" ? tr.nextElementSibling : e.key === "ArrowUp" || e.key === "k" ? tr.previousElementSibling : null;
  if (to) { e.preventDefault(); to.focus(); if (S.sel) loadDetail(to.dataset.label); }
});
$("#rows").addEventListener("mousemove", (e) => {
  const s = e.target.closest(".strip");
  if (!s || !S.data) { tip(null); return; }
  const cells = s.dataset.cells, r = s.getBoundingClientRect();
  const i = Math.max(0, Math.min(cells.length - 1, Math.floor(((e.clientX - r.left) / r.width) * cells.length)));
  const hist = S.data.history, a = hist.start + i * hist.bin_s;
  tip(dayClock(a) + " to " + clock(a + hist.bin_s) + ": " + (CELL_WORD[cells[i]] || ""), e.clientX, r.top);
});
$("#rows").addEventListener("mouseleave", () => tip(null));
document.addEventListener("keydown", (e) => {
  if ($("#confirm").open) return;
  const typing = /INPUT|TEXTAREA|SELECT/.test(document.activeElement.tagName);
  if (e.key === "Escape") {
    if (typing) { document.activeElement.blur(); return; }
    if (S.sel && S.view === "jobs") { if (!S.dirty) closeDetail(); else switchTab(S.tab === "plist" ? "overview" : S.tab); return; }
    closeDashboard();
  } else if (e.key === "/" && !typing && S.view === "jobs") {
    e.preventDefault();
    $("#q").focus();
  } else if (e.key === "c" && !typing && !e.metaKey && !e.ctrlKey && !e.altKey) {
    e.preventDefault();
    chatHere();
  }
});
let rz = 0;
window.addEventListener("resize", () => {
  clearTimeout(rz);
  rz = setTimeout(() => { if (S.view === "discord") renderDiscord(); else if (S.sel && S.detail && S.tab === "runs") renderDetail(); }, 200);
});
setInterval(() => {
  if (document.hidden) return;
  if (S.loadedAt && Date.now() - S.loadedAt > 90000) $("#live").className = "stale";
  if (S.view === "jobs") load(); else loadDiscord();
}, 30000);

const want = new URLSearchParams(location.search);
if (want.get("lane")) S.lane = want.get("lane");
if (want.get("win") === "7d") {
  S.win = "7d";
  for (const o of document.querySelectorAll("#window button")) o.classList.toggle("on", o.dataset.w === "7d");
}
if (want.get("view") === "discord") setView("discord");
load(true).then(async () => {
  if (!want.get("job")) return;
  await loadDetail(want.get("job"));
  if (["runs", "log", "plist", "alerts"].includes(want.get("tab"))) switchTab(want.get("tab"));
});
})();
