/* Direction C, Signal. Every line is an instrument. A trace under the top bar
   records the turn as it happens (a heartbeat at rest, a slow wave while MIST
   thinks, square pulses for a tool, one burst per word of the reply). A spine in
   the gutter joins the messages, the composer's edge rings when you type, and
   the crystal pings when a message lands. */
(() => {
  'use strict';
  const S = STAGE, T = S.T, LOOP = S.LOOP;
  const $ = (s, r = document) => r.querySelector(s);
  const C = { ice: '#86E0F2', halo: '#5AB8FF', edge: '#D2F0FF', think: '#9B8CFF', user: '#CFE8FF', deep: '#3D92EC' };
  const MONO = 'ui-monospace, "SF Mono", Menlo, monospace';

  const logs = $('#logs'), comp = $('#composer'), topbar = $('#topbar');
  const scrim = document.createElement('div');   // the transcript fades out under the trace
  scrim.style.cssText = 'position:absolute;left:0;right:0;top:0;height:56px;z-index:4;pointer-events:none;background:linear-gradient(#000 0,#000 58%,transparent)';
  logs.appendChild(scrim);
  const trace = S.canvas(logs, 'left:0;top:0;width:100%;height:44px;z-index:5');
  const spine = S.canvas(logs, 'left:0;top:0;width:26px;height:100%;z-index:3');
  const carrier = S.canvas(comp, 'left:0;top:-14px;width:100%;height:28px;z-index:3');
  const sonar = S.canvas(topbar, 'left:0;top:0;width:100%;height:100%;z-index:0');
  const sparks = [S.dom.bgRow, S.dom.activeRow].map((row) => { row.style.position = 'relative'; return S.canvas(row, 'right:8px;top:50%;width:54px;height:16px;margin-top:-8px'); });

  const gauss = (x, m, w) => Math.exp(-(((x - m) / w) ** 2));
  const wrap = (tau) => ((tau % LOOP) + LOOP) % LOOP;
  const phaseAt = (tau) => (tau < T.type ? 'idle' : tau < T.send ? 'typing' : tau < T.tool ? 'thinking' : tau < T.toolEnd ? 'tool'
    : tau < T.first ? 'thinking' : tau < T.done ? 'streaming' : 'idle');
  const COLOR = { idle: C.ice, typing: C.user, thinking: C.think, tool: C.halo, streaming: C.halo };

  /* the signal: what the trace records at time tau, from -1 to 1 */
  function sig(tau) {
    tau = wrap(tau);
    const ph = phaseAt(tau);
    if (ph === 'idle') {                                   // a slow heartbeat: the Console is on
      const u = (tau % 2) / 2, quiet = tau >= T.done ? clamp((tau - T.done - .5) / .6) : 1;
      return quiet * (.10 * gauss(u, .16, .03) - .15 * gauss(u, .262, .009) + .95 * gauss(u, .285, .011) - .26 * gauss(u, .312, .011) + .2 * gauss(u, .46, .045));
    }
    if (ph === 'typing') {                                 // one tick per keystroke
      let v = 0; for (let i = 0; i < S.USER_TEXT.length; i += 2) { const d = tau - S.keyTime(i); if (d > -.05 && d < .12) v += .5 * gauss(d, .012, .012) - .16 * gauss(d, .04, .016); }
      return v;
    }
    if (ph === 'thinking') {
      const from = tau < T.tool ? T.send : T.toolEnd, a = clamp((tau - from) / .5);
      return a * (.36 * Math.sin(TAU * .9 * tau) + .24 * Math.sin(TAU * 2.3 * tau + 1.3) + .12 * Math.sin(TAU * 5.1 * tau + .4));
    }
    if (ph === 'tool') {                                   // a machine talks in square pulses
      const n = Math.floor(tau * 11), bit = hash(n * 1.7 + 3) > .45, edge = (tau * 11) % 1;
      const prevBit = hash((n - 1) * 1.7 + 3) > .45, lvl = (b) => (b ? .58 : -.2);
      return lerp(lvl(prevBit), lvl(bit), clamp(edge / .12));
    }
    let env = 0; for (const w of S.words) { const d = tau - w.t; if (d > -.2 && d < .3) env += gauss(d, .04, .075); }   // one burst per word
    return Math.min(1, env) * .9 * Math.sin(TAU * 12.5 * tau);
  }

  function drawTrace(s) {
    const x = S.begin(trace), W = trace.clientWidth, base = 23, amp = 13, pps = 96, xNow = W - 96, t = s.t;
    // zero line and second ticks
    x.strokeStyle = rgba(C.deep, .22); x.lineWidth = 1; x.setLineDash([2, 5]); x.beginPath(); x.moveTo(0, base + .5); x.lineTo(xNow, base + .5); x.stroke(); x.setLineDash([]);
    for (let n = Math.ceil(t - xNow / pps); n <= t; n++) {
      const tx = Math.round(xNow - (t - n) * pps) + .5, five = ((n % 5) + 5) % 5 === 0, a = .5 * clamp(tx / 160);
      x.strokeStyle = rgba(C.deep, five ? a : a * .6); x.beginPath(); x.moveTo(tx, 43.5); x.lineTo(tx, five ? 37 : 40); x.stroke();
    }
    // the recording, newest at the right, fading as it ages
    x.globalCompositeOperation = 'lighter'; x.lineJoin = 'round';
    const span = xNow / pps, run = 8;
    for (let x0 = 0; x0 < xNow; x0 += run) {
      const tau0 = t - (xNow - x0) / pps, a = (1 - (t - tau0) / span) ** 1.15, col = COLOR[phaseAt(wrap(tau0))];
      x.beginPath();
      for (let px = x0; px <= Math.min(x0 + run, xNow); px += 1) { const v = sig(t - (xNow - px) / pps); px === x0 ? x.moveTo(px, base - v * amp) : x.lineTo(px, base - v * amp); }
      x.strokeStyle = rgba(col, a * .2); x.lineWidth = 4.5; x.stroke();
      x.strokeStyle = rgba(col, a * .95); x.lineWidth = 1.3; x.stroke();
    }
    // the pen
    const v = sig(t), py = base - v * amp, col = COLOR[s.phase === 'thinking2' ? 'thinking' : s.phase === 'settle' ? 'idle' : s.phase];
    x.strokeStyle = rgba(col, .3); x.lineWidth = 1; x.beginPath(); x.moveTo(xNow + .5, 5); x.lineTo(xNow + .5, 41); x.stroke();
    const gr = x.createRadialGradient(xNow, py, 0, xNow, py, 12); gr.addColorStop(0, rgba(col, .9)); gr.addColorStop(.3, rgba(col, .3)); gr.addColorStop(1, rgba(col, 0));
    x.fillStyle = gr; x.fillRect(xNow - 12, py - 12, 24, 24);
    x.fillStyle = rgba(C.edge, 1); x.beginPath(); x.arc(xNow, py, 2, 0, TAU); x.fill();
    x.globalCompositeOperation = 'source-over';
    // the readout
    const el = (a) => (t - a).toFixed(1) + ' s';
    const [lab, val] = s.phase === 'idle' ? ['ready', ''] : s.phase === 'typing' ? ['input', s.typed + ' ch'] : s.phase === 'thinking' ? ['thinking', el(T.send)]
      : s.phase === 'tool' ? ['bash', el(T.tool)] : s.phase === 'thinking2' ? ['thinking', el(T.send)] : s.phase === 'streaming' ? ['tok/s', String(s.tps)]
      : t < T.done + 1.6 ? ['done', (T.done - T.send).toFixed(1) + ' s'] : ['ready', ''];
    x.textBaseline = 'alphabetic'; x.textAlign = 'left';
    x.font = '600 8.5px ' + MONO; x.fillStyle = rgba(col, .85); if ('letterSpacing' in x) x.letterSpacing = '1.4px'; x.fillText(lab.toUpperCase(), xNow + 12, 16); if ('letterSpacing' in x) x.letterSpacing = '0px';
    x.font = '500 15px ' + MONO; x.fillStyle = rgba(C.edge, .95); x.fillText(val, xNow + 11, 34);
  }

  function drawSpine(s, g) {
    const x = S.begin(spine), oy = g.logs.y, cx = 9.5, nodes = g.nodes.map((n) => ({ y: n.y + n.h / 2 - oy, mist: n.mist, fresh: n.fresh }));
    if (!nodes.length) return;
    x.save(); x.beginPath(); x.rect(0, 50, 26, spine.clientHeight - 50); x.clip();
    const fade = 1 - s.out, streaming = s.phase === 'streaming' && g.lastWord, endY = streaming || (s.t >= T.first && g.lastWord) ? g.lastWord.y + g.lastWord.h / 2 - oy : nodes[nodes.length - 1].y;
    x.strokeStyle = rgba(C.deep, .5); x.lineWidth = 1; x.beginPath(); x.moveTo(cx, nodes[0].y); x.lineTo(cx, Math.max(endY, nodes[nodes.length - 1].y)); x.stroke();
    x.globalCompositeOperation = 'lighter';
    nodes.forEach((n, i) => {
      const a = n.fresh ? fade : 1, newest = i === nodes.length - 1;
      if (n.mist) { x.fillStyle = rgba(C.halo, .95 * a); x.beginPath(); x.moveTo(cx, n.y - 6.5); x.lineTo(cx + 3.6, n.y); x.lineTo(cx, n.y + 6.5); x.lineTo(cx - 3.6, n.y); x.closePath(); x.fill(); }
      else { x.strokeStyle = rgba(C.user, .85 * a); x.lineWidth = 1.2; x.beginPath(); x.arc(cx, n.y, 2.8, 0, TAU); x.stroke(); }
      if (newest && s.busy && n.mist) {                      // the live node pings
        const k = ((s.t - T.send) % 1.1) / 1.1; x.strokeStyle = rgba(C.halo, .8 * (1 - k) ** 1.4); x.lineWidth = 1.1; x.beginPath(); x.arc(cx, n.y, 3 + 7 * k, 0, TAU); x.stroke();
      }
    });
    if (streaming) {                                         // the signal runs down the spine to the line being written
      const y0 = nodes[nodes.length - 1].y, k = ((s.t - T.first) * 2.2) % 1, hy = lerp(y0, endY, k), a = Math.sin(Math.PI * k) ** .5;
      const gr = x.createLinearGradient(0, hy - 26, 0, hy); gr.addColorStop(0, rgba(C.halo, 0)); gr.addColorStop(1, rgba(C.edge, a));
      x.strokeStyle = gr; x.lineWidth = 1.6; x.beginPath(); x.moveTo(cx, Math.max(y0, hy - 26)); x.lineTo(cx, hy); x.stroke();
      x.strokeStyle = rgba(C.halo, .7); x.lineWidth = 1; x.beginPath(); x.moveTo(cx, endY); x.lineTo(cx + 9, endY); x.stroke();
      x.fillStyle = rgba(C.edge, 1); x.beginPath(); x.arc(cx, endY, 1.8, 0, TAU); x.fill();
    }
    x.restore();
  }

  function drawCarrier(s, g) {
    const x = S.begin(carrier), W = carrier.clientWidth, base = 14.5, t = s.t;
    const caretX = (i) => g.input.x + 12 + i * 6.6, sendX = g.send.x + g.send.w / 2;
    const keys = []; for (let i = 0; i < S.USER_TEXT.length; i++) { const a = S.age(t, S.keyTime(i)); if (a < 1.1 && t >= T.type - .01 && t < T.send + 1.2 && t >= S.keyTime(i)) keys.push([caretX(i), a]); }
    const sendAge = t - T.send, doneAge = t - T.done;
    const open = ease(clamp((t - T.send - .5) / .5)) * (1 - ease(clamp((t - T.done) / .6)));
    let act = 0; const pts = [];
    for (let px = 0; px <= W; px += 2) {
      let v = 0;
      for (const [kx, a] of keys) { const d = Math.abs(px - kx) - 520 * a; v += 6 * Math.exp(-2.6 * a) * gauss(d, 0, 36) * Math.cos(d / 7); }
      if (sendAge >= 0 && sendAge < .7) { const hx = lerp(caretX(S.USER_TEXT.length), sendX, easeOut(clamp(sendAge / .42))); v -= 11 * (1 - sendAge / .7) * gauss(px, hx, 30); }
      if (open > 0) v += 1.7 * open * Math.sin(px / 34 - 5.2 * t) * (.6 + .4 * Math.sin(px / 190 + t));
      if (doneAge >= 0 && doneAge < .9) { const hx = lerp(g.railX, sendX, ease(clamp(doneAge / .75))); v -= 8 * (1 - doneAge / .9) * gauss(px, hx, 40); }
      act = Math.max(act, Math.abs(v)); pts.push([px, base + v]);
    }
    if (act < .12) return;
    const a = clamp(act / 2.2);
    x.globalCompositeOperation = 'lighter'; x.lineJoin = 'round'; x.beginPath(); pts.forEach((p, i) => (i ? x.lineTo(p[0], p[1]) : x.moveTo(p[0], p[1])));
    x.strokeStyle = rgba(C.halo, .2 * a); x.lineWidth = 4.5; x.stroke();
    x.strokeStyle = rgba(C.ice, .95 * a); x.lineWidth = 1.3; x.stroke();
  }

  function drawSonar(s, g) {
    const x = S.begin(sonar), cx = g.crystal.x, cy = g.crystal.y;
    x.globalCompositeOperation = 'lighter';
    for (const [te, strength] of [[T.send + .3, 1], [T.toolEnd, .6], [T.done, 1]]) for (let i = 0; i < 2; i++) {
      const a = s.t - te - i * .17; if (a < 0 || a > 1.2) continue;
      const k = a / 1.2; x.strokeStyle = rgba(C.halo, .7 * strength * (1 - k) ** 1.7 * (i ? .6 : 1)); x.lineWidth = 1.2;
      x.beginPath(); x.arc(cx, cy, 8 + 210 * easeOut(k), 0, TAU); x.stroke();
    }
  }

  function drawSpark(cv, fn, col, on) {
    const x = S.begin(cv); if (!on) return;
    const W = cv.clientWidth, base = 8;
    x.globalCompositeOperation = 'lighter'; x.beginPath();
    for (let px = 0; px <= W - 4; px += 1) { const v = fn(px); px ? x.lineTo(px, base - v * 6) : x.moveTo(px, base - v * 6); }
    const gr = x.createLinearGradient(0, 0, W, 0); gr.addColorStop(0, rgba(col, 0)); gr.addColorStop(1, rgba(col, .95));
    x.strokeStyle = gr; x.lineWidth = 1.2; x.stroke();
    x.fillStyle = rgba(C.edge, 1); x.beginPath(); x.arc(W - 4, base - fn(W - 4) * 6, 1.6, 0, TAU); x.fill();
  }

  S.register({ frame(s, g) {
    drawTrace(s); drawSpine(s, g); drawCarrier(s, g); drawSonar(s, g);
    const t = s.t;
    drawSpark(sparks[0], (px) => Math.sin(TAU * 7 * (t - (50 - px) / 40)) * (.5 + .5 * Math.sin(TAU * .875 * (t - (50 - px) / 40) + 1)) * .9, C.halo, true);
    drawSpark(sparks[1], (px) => { const tau = wrap(t - (50 - px) / 26); if (phaseAt(tau) !== 'streaming') return sig(tau); let e = 0; for (const w of S.words) { const d = tau - w.t; if (d > -.2 && d < .3) e += gauss(d, .04, .075); } return Math.min(1, e) * .9 - .3; }, COLOR[s.phase === 'thinking2' ? 'thinking' : s.phase === 'settle' ? 'idle' : s.phase] || C.halo, s.busy);
  } });
})();
