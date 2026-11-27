/* Shared stage for the motion mockups: one scripted turn on a frozen copy of the
   Console, driven by one clock. Live, the clock follows requestAnimationFrame.
   The renderer calls STAGE.seek(t) for each frame, so every frame is a function
   of t and a loop closes exactly. Helpers from crystal.js (clamp, lerp, ease,
   rgba, hash, TAU, mixC) are in scope. */
const STAGE = (() => {
  'use strict';
  const LOOP = 16;
  // the turn, in seconds
  const T = { type: 2.0, send: 3.4, tool: 6.4, toolEnd: 8.6, first: 9.0, done: 13.4, out: 15.5 };
  const USER_TEXT = 'How did the backups go this week?';
  const $ = (s, r = document) => r.querySelector(s);
  const h = (tag, cls, html) => { const e = document.createElement(tag); if (cls) e.className = cls; if (html != null) e.innerHTML = html; return e; };
  const PIN = '<svg class="pin-ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M16 9V4h1c.55 0 1-.45 1-1s-.45-1-1-1H7c-.55 0-1 .45-1 1s.45 1 1 1h1v5c0 1.66-1.34 3-3 3v2h5.97v7l1 1 1-1v-7H19v-2c-1.66 0-3-1.34-3-3z"></path></svg>';

  /* ---------- the frozen Console: rail, transcript, badges ---------- */
  const RAIL = [
    ['pinned', [['Weekly review'], ['Reading list'], ['Home network']]],
    ['today', [['Backup check', 'active'], ['Fantasy lineup check', 'bg'], ['Dinner ideas for Friday'], ['Trail options near Eminence'], ['Fix the calendar sync']]],
    ['yesterday', [['Draft the meetup recap'], ['Compare two standing desks'], ['Summarize the board minutes'], ['Photo backup plan'], ['Renew the library pass']]],
    ['this week', [['Garden bed layout'], ['Remote captures'], ['Budget envelope check'], ['Chess opening review'], ['Recipe for Sunday'], ['Router firmware']]],
  ];
  const dom = {};
  function buildRail() {
    const tabs = $('#tabs');
    for (const [name, rows] of RAIL) {
      const pinned = name === 'pinned';
      tabs.appendChild(h('div', 'tabsection collapsible' + (pinned ? ' pinned' : ''),
        '<span class="msi sec-chev">expand_more</span>' + (pinned ? PIN : '') + ' ' + name));
      for (const [title, flag] of rows) {
        const row = h('div', 'tab' + (pinned ? ' pinned' : '') + (flag === 'active' ? ' active' : ''),
          '<span class="dot idle"></span><span class="ttitle"></span>' +
          '<span class="tpin' + (pinned ? ' on' : '') + '">' + PIN + '</span>' +
          '<span class="tarch"><span class="msi">archive</span></span><span class="tclose"><span class="msi">close</span></span>');
        $('.ttitle', row).textContent = title;
        tabs.appendChild(row);
        if (flag === 'active') dom.activeRow = row;
        if (flag === 'bg') dom.bgRow = row;
      }
    }
    for (const key of ['activeRow', 'bgRow']) {       // a live marker: the crystal in place of the flat rhombus
      const dot = $('.dot', dom[key]); dot.appendChild(h('canvas'));
      dom[key + 'Dot'] = dot;
    }
    dom.bgRowDot.classList.add('live');   // this chat is at work in the background for the whole loop
  }
  function msg(kind, who, ts, bodyHTML) {
    const m = h('div', 'msg ' + kind + ' prime',
      '<div class="who"><span class="whoname">' + who + '</span><span class="ts">' + ts + '</span></div><div class="body"></div>');
    $('.body', m).innerHTML = bodyHTML;
    return m;
  }
  const steps = (label, open, inner) => '<details class="steps"' + (open ? ' open' : '') + '><summary><span class="steps-label">' + label + '</span></summary>' + (inner ? '<div class="steps-body">' + inner + '</div>' : '') + '</details>';
  const REPLY = [
    ['p', '(◠▽◠) All seven nightly backups finished without an error.'],
    ['p', '<strong>The week in numbers:</strong>'],
    ['li', 'Files copied: 8,412 (21.6 GB)'],
    ['li', 'Longest run: Tuesday, 11 minutes'],
    ['li', 'Shortest run: Sunday, 4 minutes'],
    ['p', 'The external disk has 412 GB free. That is enough for approximately 19 more weeks at this rate.'],
  ];
  const words = [];   // {el, t}: each streamed word and the time it shows
  function buildLog() {
    const logs = $('#logs');
    const wall = h('div'); wall.id = 'wallSlot'; wall.appendChild(Object.assign(h('canvas'), { id: 'wallCanvas' }));
    logs.insertBefore(wall, logs.firstChild);
    const log = dom.log = h('div', 'session-log');
    log.appendChild(msg('user', 'Alex', '11:02 PM', 'Is the nightly backup still running?'));
    log.appendChild(msg('mist', 'MIST', '11:02 PM', steps('2 steps · thinking, Bash') +
      '<div class="md"><p>(◠‿O) Yes. The backup ran at 2:00 AM and finished in 6 minutes.</p>' +
      '<p>It copied 1,204 changed files (3.1 GB) to the external disk. The next run starts tonight at 2:00 AM.</p></div>'));
    dom.userMsg = msg('user', 'Alex', '11:04 PM', USER_TEXT); dom.userMsg.classList.add('new');
    dom.mistMsg = msg('mist', 'MIST', '11:04 PM', ''); dom.mistMsg.classList.add('new');
    const body = $('.body', dom.mistMsg);
    dom.steps = h('div'); body.appendChild(dom.steps);
    dom.md = h('div', 'md'); body.appendChild(dom.md);
    let ul = null;
    for (const [tag, html] of REPLY) {
      let blk;
      if (tag === 'li') { if (!ul) { ul = h('ul', 'blk off'); dom.md.appendChild(ul); } blk = h('li', 'blk off'); ul.appendChild(blk); }
      else { ul = null; blk = h('p', 'blk off'); dom.md.appendChild(blk); }
      const tmp = h('div', null, html);
      const walk = (node, into) => {
        for (const c of [...node.childNodes]) {
          if (c.nodeType === 3) {
            c.textContent.split(/(\s+)/).forEach((part) => {
              if (!part) return;
              if (/^\s+$/.test(part)) { into.appendChild(document.createTextNode(' ')); return; }
              const w = h('span', 'w off'); w.textContent = part; into.appendChild(w);
              words.push({ el: w, blk, ul: tag === 'li' ? ul : null, t: 0 });
            });
          } else { const e = c.cloneNode(false); into.appendChild(e); walk(c, e); }
        }
      };
      walk(tmp, blk);
    }
    dom.cursor = h('span', 'cursor hide', '&nbsp;');
    // word times: an even pace with a breath at each new block
    let t = 0, prev = null; const gaps = [];
    for (const w of words) { const g = (prev && w.blk !== prev.blk) ? 3.4 : 0.75 + 0.5 * hash(gaps.length * 3.1); gaps.push(g); t += g; prev = w; }
    let acc = 0; const span = T.done - 0.25 - T.first;
    words.forEach((w, i) => { acc += gaps[i]; w.t = T.first + span * acc / t; });
    dom.spinner = h('div', 'spinner', '<span class="sv-glyph"><canvas></canvas></span> <span class="sv">Pondering…</span>');
    log.append(dom.userMsg, dom.mistMsg, dom.spinner);
    logs.appendChild(log);
  }
  function buildBadges() {
    const set = (id, text, attrs) => { const e = $(id); e.textContent = text; for (const k in (attrs || {})) e.setAttribute(k, attrs[k]); return e; };
    set('#repo', 'BaesTheorem/exobrain-harness@main', { 'data-state': 'ok' });
    set('#model', 'claude-fable-5-2[1m]'); set('#perm', 'perm: bypassPermissions'); set('#think', 'think: default');
    set('#ctx', 'ctx 11.2%').classList.add('lvl-ok'); set('#r7d', '7d 7% · resets Wed 5:00 PM').classList.add('lvl-ok');
    dom.status = $('#status'); dom.input = $('#input'); dom.sendIcon = $('#sendIcon');
    document.querySelectorAll('.phone-only, .shell-only').forEach((e) => { e.hidden = true; });
    dom.caption = $('#mockCaption .mc-phase');
  }

  /* ---------- the script: what the Console shows at time t ---------- */
  function stateAt(t) {
    const s = { t, T, LOOP };
    s.phase = t < T.type ? 'idle' : t < T.send ? 'typing' : t < T.tool ? 'thinking' : t < T.toolEnd ? 'tool'
      : t < T.first ? 'thinking2' : t < T.done ? 'streaming' : 'settle';
    s.busy = t >= T.send && t < T.done;
    s.typed = Math.round(USER_TEXT.length * clamp((t - T.type) / (T.send - 0.3 - T.type)));
    s.shown = 0; for (const w of words) if (w.t <= t) s.shown++;
    // tokens per second: counted from the words that showed in the last half second
    let recent = 0; for (const w of words) if (w.t <= t && w.t > t - 0.5) recent++;
    s.tps = s.phase === 'streaming' ? Math.round(recent * 2 * 2.6) : 0;
    s.out = clamp((t - T.out) / (LOOP - T.out - 0.05));   // the new exchange leaves before the loop restarts
    s.label = { idle: 'idle', typing: 'you type', thinking: t < T.send + 0.9 ? 'send' : 'thinking', tool: 'tool call',
      thinking2: 'thinking', streaming: 'reply streams', settle: 'done' }[s.phase];
    return s;
  }
  // age of an event that happened at te, with the loop wrapped
  const age = (t, te) => { let a = t - te; if (a < 0) a += LOOP; return a; };
  const keyTime = (i) => T.type + (T.send - 0.3 - T.type) * (i + 0.5) / USER_TEXT.length;

  const last = {};
  const put = (key, val, fn) => { if (last[key] !== val) { last[key] = val; fn(val); } };
  function apply(s) {
    put('typed', s.phase === 'typing' ? s.typed : 0, (n) => { dom.input.value = USER_TEXT.slice(0, n); });
    put('sent', s.t >= T.send && s.out < 1, (on) => { dom.userMsg.classList.toggle('gone', !on); dom.mistMsg.classList.toggle('gone', !on); });
    put('fade', s.out > 0 ? Math.round((1 - s.out) * 20) / 20 : 1, (o) => { dom.userMsg.style.opacity = dom.mistMsg.style.opacity = o; });
    const st = s.phase === 'thinking' || s.phase === 'thinking2' ? 'thinking' : (s.phase === 'tool' || s.phase === 'streaming') ? 'working' : 'idle';
    put('status', st, (v) => { dom.status.dataset.state = v; dom.status.textContent = v === 'working' ? 'responding' : v; });
    put('send', s.busy, (b) => { dom.sendIcon.textContent = b ? 'stop' : 'send'; });
    put('spin', s.busy && s.phase !== 'streaming', (on) => { dom.spinner.style.display = on ? '' : 'none'; });
    const stepState = s.t < T.tool ? 'none' : s.t < T.toolEnd ? 'run' : s.t < T.first ? 'done' : 'folded';
    put('steps', stepState, (v) => {
      const tool = (state) => '<details class="tool"><summary class="tool-head"><span class="tname">Bash</span><span class="tsummary">backup-log --days 7</span><span class="tstate">' + state + '</span></summary></details>';
      dom.steps.innerHTML = v === 'none' ? '' : v === 'folded' ? steps('2 steps · thinking, Bash') : steps('1 step · Bash', true, tool(v === 'run' ? 'running' : 'done'));
    });
    put('shown', s.shown, (n) => {
      words.forEach((w, i) => { const on = i < n; w.el.classList.toggle('off', !on); if (on) { w.blk.classList.remove('off'); if (w.ul) w.ul.classList.remove('off'); } });
      if (!n) dom.md.querySelectorAll('.blk').forEach((b) => b.classList.add('off'));
      if (n && n <= words.length) words[n - 1].el.after(dom.cursor);
    });
    put('cursor', s.phase === 'streaming' && (s.t * 2 % 2) < 1.3, (on) => { dom.cursor.classList.toggle('hide', !on); });
    put('activeDot', s.busy, (b) => { dom.activeRowDot.classList.toggle('live', b); $('canvas', dom.activeRowDot).style.display = b ? '' : 'none'; });
    dom.log.scrollTop = dom.log.scrollHeight;
    put('cap', s.label, (v) => { dom.caption.textContent = v; });
  }

  /* ---------- the crystal: header, wallpaper, rail markers, spinner ---------- */
  const offs = {};
  function crystalFrame(anim, tl) {
    const c = offs[anim] || (offs[anim] = Object.assign(document.createElement('canvas'), { width: 512, height: 512 }));
    const x = c.getContext('2d');
    x.setTransform(1, 0, 0, 1, 0, 0); x.globalAlpha = 1; x.globalCompositeOperation = 'source-over'; x.clearRect(0, 0, 512, 512);
    ANIMS[anim].draw(x, tl % ANIMS[anim].len, SKINS.classic);
    return c;
  }
  function fit(cv) {   // backing store = CSS box x device pixel ratio
    const dpr = window.devicePixelRatio || 1, w = Math.round(cv.clientWidth * dpr), hh = Math.round(cv.clientHeight * dpr);
    if (w && hh && (cv.width !== w || cv.height !== hh)) { cv.width = w; cv.height = hh; }
    return dpr;
  }
  function blit(cv, src) {
    if (!cv || !cv.clientWidth) return;
    fit(cv); const x = cv.getContext('2d');
    x.clearRect(0, 0, cv.width, cv.height); x.imageSmoothingQuality = 'high'; x.drawImage(src, 0, 0, cv.width, cv.height);
  }
  // The header follows the chat's state the way app.js crystalResolve does: a
  // thinking<->working flip shows only after it holds 2.5 s, and the kaomoji that
  // opens the reply sets the mood for a while after the turn.
  function headerAnim(t) {
    if (t < T.type) return ['idle', t];
    if (t < T.send) return ['listening', t - T.type];
    if (t < T.tool + 2.5) return ['thinking', t - T.send];
    if (t < T.done) return ['loading', t - (T.tool + 2.5)];
    if (t < T.done + 2) return ['happy', t - T.done];   // one pass of the 2 s clip
    return ['idle', t - LOOP + 8];                        // back at rest, in step with the start of the loop
  }
  function drawCrystals(s) {
    const [anim, tl] = headerAnim(s.t);
    const head = crystalFrame(anim, tl);
    blit($('#hdrCrystal'), head); blit($('#wallCanvas'), head);
    const busy = crystalFrame('thinking', s.t * 16.8 / LOOP);   // seven passes of the 2.4 s clip in one loop
    blit($('canvas', dom.bgRowDot), busy);
    if (s.busy) { blit($('canvas', dom.activeRowDot), busy); blit($('canvas', dom.spinner), busy); }
  }

  /* ---------- geometry the layers draw against (CSS px, viewport) ---------- */
  const rect = (e) => { const r = e.getBoundingClientRect(); return { x: r.left, y: r.top, w: r.width, h: r.height, r: r.right, b: r.bottom }; };
  function geom() {
    const top = rect($('#topbar')), rail = rect($('#tabrail')), logs = rect($('#logs')), comp = rect($('#composer'));
    const cr = rect($('#hdrCrystal')), tool = $('.tool', dom.steps), stp = $('details.steps', dom.steps);
    const lastW = last.shown ? rect(words[Math.min(last.shown, words.length) - 1].el) : null;
    return {
      W: window.innerWidth, H: comp.b, top: top.b, railX: rail.r, compY: comp.y, logs, comp,
      crystal: { x: cr.x + cr.w / 2, y: cr.y + cr.h / 2 }, send: rect($('#sendBtn')), input: rect(dom.input),
      status: rect(dom.status), tool: tool ? rect(tool) : null, steps: stp ? rect(stp) : null,
      userMsg: last.sent ? rect($('.body', dom.userMsg)) : null, mistMsg: last.sent ? rect(dom.mistMsg) : null,
      who: last.sent ? rect($('.who', dom.mistMsg)) : null, md: rect(dom.md), lastWord: lastW,
      bgRow: rect(dom.bgRow), activeRow: rect(dom.activeRow),
      nodes: [...dom.log.querySelectorAll('.msg:not(.gone) > .who')].map((w) => ({ ...rect(w), mist: w.parentNode.classList.contains('mist'), fresh: w.parentNode.classList.contains('new') })),
    };
  }
  // a canvas for a layer: sized in CSS, fitted to the device pixel ratio each frame
  function canvas(parent, css, id) {
    const cv = h('canvas', 'alive-cv'); if (id) cv.id = id; cv.style.cssText += ';' + css; parent.appendChild(cv); return cv;
  }
  function begin(cv) {   // fit, clear, and scale so the layer draws in CSS px
    const dpr = fit(cv), x = cv.getContext('2d');
    x.setTransform(dpr, 0, 0, dpr, 0, 0); x.clearRect(0, 0, cv.clientWidth, cv.clientHeight);
    x.globalAlpha = 1; x.globalCompositeOperation = 'source-over';
    return x;
  }

  /* ---------- clock ---------- */
  const layers = [];
  let live = true, t0 = 0;
  function frame(t) {
    const s = stateAt(t); apply(s); drawCrystals(s);
    const g = geom();
    for (const L of layers) L.frame(s, g);
  }
  function tick(now) {
    if (live) { if (!t0) t0 = now; frame(((now - t0) / 1000) % LOOP); }
    requestAnimationFrame(tick);
  }
  const api = { LOOP, T, words, dom, age, keyTime, canvas, begin, geom, state: stateAt, USER_TEXT, ready: false,
    register(L) { layers.push(L); },
    seek(t) { live = false; frame(t); } };
  buildRail(); buildLog(); buildBadges();
  const start = () => { api.ready = true; requestAnimationFrame(tick); };
  Promise.all([document.fonts.ready, customElements.whenDefined('md-icon-button')]).then(() => setTimeout(start, 60));
  setTimeout(() => { if (!api.ready) start(); }, 2500);
  return api;
})();
