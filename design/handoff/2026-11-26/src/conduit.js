/* Direction A, Conduit. The Console's own hairlines carry current. Light leaves
   the crystal, runs the frame, and arrives where the work is: your message goes
   up the wire to MIST, a tool call lights its card, the reply comes down a feed
   line into the words. At rest only a slow heartbeat moves. */
(() => {
  'use strict';
  const S = STAGE, T = S.T;
  const cv = S.canvas(document.body, '', 'aliveTop');
  const C = { halo: '#5AB8FF', edge: '#D2F0FF', deep: '#1257CF', user: '#CFE8FF' };
  let ctx, g;

  // a soft round light, stamped along a comet and at its head
  const sprite = (hex) => {
    const c = document.createElement('canvas'); c.width = c.height = 64;
    const x = c.getContext('2d'), gr = x.createRadialGradient(32, 32, 0, 32, 32, 32);
    gr.addColorStop(0, rgba(hex, .9)); gr.addColorStop(.25, rgba(hex, .32)); gr.addColorStop(1, rgba(hex, 0));
    x.fillStyle = gr; x.fillRect(0, 0, 64, 64); return c;
  };
  const GLOW = sprite(C.halo), GLOW_W = sprite(C.edge);

  /* ---------- paths ---------- */
  function path(pts, closed) {
    if (closed) pts = pts.concat([pts[0]]);
    const d = [0];
    for (let i = 1; i < pts.length; i++) d.push(d[i - 1] + Math.hypot(pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1]));
    return { pts, d, len: d[d.length - 1], closed: !!closed };
  }
  function at(p, s) {
    if (p.closed) s = ((s % p.len) + p.len) % p.len; else s = clamp(s, 0, p.len);
    let i = 1; while (i < p.d.length - 1 && p.d[i] < s) i++;
    const k = (s - p.d[i - 1]) / ((p.d[i] - p.d[i - 1]) || 1);
    return [lerp(p.pts[i - 1][0], p.pts[i][0], k), lerp(p.pts[i - 1][1], p.pts[i][1], k)];
  }
  const rectPath = (r, inset = 0) => path([[r.x + inset, r.y + inset], [r.r - inset, r.y + inset], [r.r - inset, r.b - inset], [r.x + inset, r.b - inset]], true);

  /* ---------- marks ---------- */
  function seg(a, b, w, style) { ctx.strokeStyle = style; ctx.lineWidth = w; ctx.beginPath(); ctx.moveTo(a[0], a[1]); ctx.lineTo(b[0], b[1]); ctx.stroke(); }
  // a comet: a bright head at distance `head` along the path, a tail of `len` behind it
  function comet(p, head, len, a, col = C.halo, hot = C.edge) {
    if (a <= 0.004) return;
    const lo = p.closed ? head - len : Math.max(0, head - len), hi = p.closed ? head : Math.min(p.len, head);
    if (hi <= lo) return;
    const step = 4; let prev = at(p, lo);
    ctx.globalCompositeOperation = 'lighter';
    for (let s = lo + step; s < hi + step; s += step) {
      const ss = Math.min(s, hi), q = at(p, ss), k = clamp((ss - (head - len)) / len), al = a * k ** 1.35;
      if (Math.abs(q[0] - prev[0]) + Math.abs(q[1] - prev[1]) < step * 1.5) {   // skip the jump where a closed path wraps
        seg(prev, q, 7, rgba(col, al * .13)); seg(prev, q, 3.5, rgba(col, al * .22)); seg(prev, q, 1.6, rgba(mixC(col, hot, k * k), al));
      }
      prev = q;
    }
    if (p.closed || (head >= 0 && head <= p.len)) {
      const [x, y] = at(p, head); ctx.globalAlpha = Math.min(1, a * 1.1);
      ctx.drawImage(GLOW, x - 17, y - 17, 34, 34); ctx.drawImage(GLOW_W, x - 6, y - 6, 12, 12); ctx.globalAlpha = 1;
    }
    ctx.globalCompositeOperation = 'source-over';
  }
  // a wire that holds a steady charge
  function wire(p, a, col = C.halo) {
    if (a <= 0.004) return;
    ctx.globalCompositeOperation = 'lighter'; ctx.beginPath();
    p.pts.forEach((q, i) => (i ? ctx.lineTo(q[0], q[1]) : ctx.moveTo(q[0], q[1])));
    ctx.strokeStyle = rgba(col, a * .07); ctx.lineWidth = 15; ctx.stroke();
    ctx.strokeStyle = rgba(col, a * .2); ctx.lineWidth = 5; ctx.stroke();
    ctx.strokeStyle = rgba(col, a); ctx.lineWidth = 1; ctx.stroke();
    ctx.globalCompositeOperation = 'source-over';
  }
  function bloom(x, y, r, a, img = GLOW) { if (a <= 0.004) return; ctx.globalCompositeOperation = 'lighter'; ctx.globalAlpha = Math.min(1, a); ctx.drawImage(img, x - r, y - r, 2 * r, 2 * r); ctx.globalAlpha = 1; ctx.globalCompositeOperation = 'source-over'; }
  // MIST's rhombus, as the point where the reply is written
  function nib(x, y, a) {
    ctx.globalCompositeOperation = 'lighter'; ctx.fillStyle = rgba(C.edge, a);
    ctx.beginPath(); ctx.moveTo(x, y - 6); ctx.lineTo(x + 3.2, y); ctx.lineTo(x, y + 6); ctx.lineTo(x - 3.2, y); ctx.closePath(); ctx.fill();
    ctx.globalCompositeOperation = 'source-over';
  }
  const ramp = (t, a, b) => ease(clamp((t - a) / (b - a)));          // 0 -> 1 between a and b
  const one = (age, dur) => (age >= 0 && age < dur ? age / dur : -1);   // progress of a one-shot, or -1

  S.register({ frame(s, geom) {
    g = geom; ctx = S.begin(cv);
    const t = s.t, top = g.top - .5, railX = g.railX - .5, compY = g.compY + .5, W = g.W, cx = g.crystal.x, cy = g.crystal.y;
    const arrive = T.send + 0.8;                                   // your message reaches the crystal
    const charged = ramp(t, arrive - .1, arrive + .5) * (1 - ramp(t, T.done, T.done + 1.4));

    /* the frame holds a charge while MIST works */
    const frame = path([[railX, top], [W - .5, top], [W - .5, compY], [railX, compY]], true);
    const drawn = ramp(t, arrive, arrive + .7), flash = one(t - T.done, .8);
    if (drawn < 1 && drawn > 0) { const part = []; for (let d = 0; d <= frame.len * drawn; d += 12) part.push(at(frame, d)); part.push(at(frame, frame.len * drawn)); wire(path(part), .34); }
    else wire(frame, .34 * charged + (flash >= 0 ? .9 * (1 - flash) ** 2 : 0));
    wire(path([[cx, cy + 9], [cx, top], [railX, top]]), .34 * charged);

    /* heartbeat at rest: one slow pulse out of the crystal, splitting at the rail */
    for (const te of [0.35, 14.3]) {
      const k = one(S.age(t, te), 2.3); if (k < 0) continue;
      const a = .62 * Math.sin(Math.PI * Math.min(1, k * 1.15)) ** .6 * (1 - k * .55);
      const along = path([[cx, cy + 9], [cx, top], [W, top]]), down = path([[cx, cy + 9], [cx, top], [railX, top], [railX, compY]]);
      comet(along, along.len * .92 * easeOut(k), 200, a);
      comet(down, down.len * easeOut(k), 170, a * .8);
    }

    /* typing: the input's own border starts to carry current */
    if (s.phase === 'typing' || (t >= T.send && t < T.send + .25)) {
      const box = rectPath(g.input, .5), a = ramp(t, T.type, T.type + .3) * (1 - ramp(t, T.send, T.send + .25));
      wire(box, .22 * a);
      comet(box, (t - T.type) * 520, 120, .8 * a, C.user, '#FFFFFF');
    }

    /* send: the message runs the wire, composer -> rail -> top bar -> crystal */
    { const k = one(t - T.send, 0.8);
      if (k >= 0) {
        const p = path([[g.send.x, compY], [railX, compY], [railX, top], [cx, top], [cx, cy + 6]]);
        comet(p, p.len * ease(k), 560, 1, C.user, '#FFFFFF');
      }
      const f = one(t - arrive, 0.55); if (f >= 0) { bloom(cx, cy, 46 + 30 * f, (1 - f) ** 1.5, GLOW_W); bloom(cx, cy, 80, .7 * (1 - f)); }
    }

    /* thinking: current circulates the frame of the chat */
    { const a = ramp(t, arrive, arrive + .4) * (1 - ramp(t, T.first - .2, T.first + .9));
      if (a > 0) for (let i = 0; i < 3; i++) comet(frame, (t - arrive) * 900 + i * frame.len / 3, 360, .95 * a);
      // and the crystal feeds it, one beat at a time
      if (a > 0) { const feed = path([[cx, cy + 9], [cx, top], [railX, top]]), b = ((t - arrive) % .8) / .8; comet(feed, feed.len * b, 70, .8 * a * (1 - b * .3)); }
    }

    /* tool call: a branch off the rail lights the card and runs its border */
    if (g.tool && t >= T.tool && t < T.first) {
      const r = g.tool, mid = r.y + r.h / 2, box = rectPath(r, .5);
      const k = one(t - T.tool, .35), run = clamp((t - T.tool - .3) / .2) * (1 - ramp(t, T.toolEnd, T.toolEnd + .25));
      const branch = path([[railX, mid], [r.x, mid]]);
      if (k >= 0) comet(branch, branch.len * ease(k) + 40 * k, 60, 1);
      wire(branch, .5 * run); wire(box, .45 * run);
      if (run > 0) { comet(box, (t - T.tool) * 760, 150, run); comet(box, (t - T.tool) * 760 + box.len / 2, 150, run * .7); }
      const f = one(t - T.toolEnd, .5);
      if (f >= 0) {                                                  // done: the card flashes, the result goes back up the wire
        wire(box, 1.1 * (1 - f) ** 1.3);
        const back = path([[r.x, mid], [railX, mid], [railX, top], [cx, top], [cx, cy + 6]]);
        comet(back, back.len * ease(f), 170, 1 - f * .4);
      }
    }

    /* the reply: a feed line in the gutter, pulses running down to the newest word */
    if (g.who && t >= T.first - .25 && s.out < 1) {
      const x = g.logs.x + 8.5, y0 = g.who.y + g.who.h / 2, live = t < T.done;
      const y1 = g.lastWord ? g.lastWord.y + g.lastWord.h / 2 : y0 + 26;
      const a = ramp(t, T.first - .25, T.first + .15) * (1 - ramp(t, T.done + .5, T.done + 1.6)) * (1 - s.out);
      const line = path([[railX, y0], [x, y0], [x, y1]]);
      wire(line, .5 * a);
      if (live) for (let i = 0; i < 3; i++) { const k = ((t - T.first) * 1.9 + i / 3) % 1; comet(line, line.len * k, 46, .95 * a * Math.sin(Math.PI * k) ** .5); }
      // the nib: the point of light at the line being written
      const pulse = live ? .75 + .25 * Math.sin((t - T.first) * 18) : 1;
      bloom(x, y1, 15, .9 * a * pulse); nib(x, y1, .95 * a);
      if (g.lastWord && live) { ctx.globalCompositeOperation = 'lighter'; seg([x + 5, y1], [g.lastWord.x - 14, y1], 1, rgba(C.halo, .35 * a)); ctx.globalCompositeOperation = 'source-over'; }
    }
    // words arrive hot and cool to the body color
    for (const w of S.words) {
      const ag = t - w.t;
      if (ag >= 0 && ag < .6 && t < T.out) { const k = (1 - ag / .6) ** 1.4; w.el.style.color = mixC('#D9E3F4', '#A9E1FF', k); w.el.style.textShadow = '0 0 ' + (5 * k).toFixed(1) + 'px ' + rgba(C.halo, .6 * k); w.hot = true; }
      else if (w.hot) { w.el.style.color = ''; w.el.style.textShadow = ''; w.hot = false; }
    }

    /* done: one pass along the composer, and the send button is live again */
    { const k = one(t - T.done, .7);
      if (k >= 0) {
        const p = path([[railX, compY], [g.send.x + g.send.w / 2, compY]]);
        comet(p, p.len * ease(k), 240, 1 - k * .3);
        if (k > .75) wire(rectPath(g.send, .5), 1.4 * (1 - k) * 4);
      }
      const f = one(t - T.done - .7, .6); if (f >= 0) wire(rectPath(g.send, .5), 1.2 * (1 - f) ** 1.2);
    }

    /* the rail: a chat at work in the background keeps a pulse on its row */
    { const r = g.bgRow, p = path([[2, r.b - .5], [g.railX - 1, r.b - .5]]), k = (t % 2) / 2;
      comet(p, (p.len + 70) * k, 70, .7 * Math.sin(Math.PI * k) ** .4);
      if (s.busy) { const r2 = g.activeRow, p2 = path([[1, r2.y], [1, r2.b]]), k2 = ((t - T.send) % 1.2) / 1.2; comet(p2, (p2.len + 20) * k2, 22, .9, C.edge); }
    }

    /* the status badge carries the same current while a turn runs */
    if (charged > 0) { const box = rectPath(g.status, .5); comet(box, t * 150, 46, .85 * charged); }
  } });
})();
