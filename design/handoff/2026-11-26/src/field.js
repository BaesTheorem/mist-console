/* Direction B, Field. The crystal behind the transcript has a field. Lines of
   force leave its upper tip, arc around it and return to the lower tip, drawn in
   3D and turning slowly about the crystal's axis. Light travels along them. The
   field tightens and spins up while MIST thinks, a ring forms at the equator for
   a tool call, each word of the reply sends a pulse out, and the field relaxes
   when the turn ends. The chrome does not move. */
(() => {
  'use strict';
  const S = STAGE, T = S.T, LOOP = S.LOOP;
  const logs = document.querySelector('#logs');
  const cv = S.canvas(logs, 'left:0;top:0;width:100%;height:100%;z-index:0');
  logs.insertBefore(cv, logs.querySelector('.session-log'));
  const C = { halo: '#5AB8FF', edge: '#D2F0FF', deep: '#3D92EC', dark: '#1257CF' };
  // Transcript text carries a thin dark edge, so a line of light behind a letter never touches it.
  document.head.appendChild(document.createElement('style')).textContent = '.session-log .msg.mist .body, .session-log .msg .who, .session-log .spinner { text-shadow: 0 0 2px #000, 0 0 4px #000, 0 0 7px #000; }';

  /* ---------- the lines: an electric dipole, poles at the crystal's two tips ---------- */
  // Integrate one line of force from the upper pole (0, 1) to the lower pole (0, -1), leaving at angle th from "up".
  function fieldLine(th) {
    const E = (x, y) => {
      const ax = x, ay = y - 1, bx = x, by = y + 1, a3 = Math.hypot(ax, ay) ** 3, b3 = Math.hypot(bx, by) ** 3;
      const ex = ax / a3 - bx / b3, ey = ay / a3 - by / b3, n = Math.hypot(ex, ey) || 1; return [ex / n, ey / n];
    };
    let x = .04 * Math.sin(th), y = 1 + .04 * Math.cos(th); const raw = [[0, 1], [x, y]];
    for (let i = 0; i < 9000; i++) {
      const h = .012 * Math.max(.5, Math.min(4, Math.hypot(x, y)));
      const [k1x, k1y] = E(x, y), [k2x, k2y] = E(x + k1x * h / 2, y + k1y * h / 2);
      x += k2x * h; y += k2y * h; raw.push([x, y]);
      if (Math.hypot(x, y + 1) < .05) break;
    }
    raw.push([0, -1]);
    // resample to an even spacing along the line
    const d = [0]; for (let i = 1; i < raw.length; i++) d.push(d[i - 1] + Math.hypot(raw[i][0] - raw[i - 1][0], raw[i][1] - raw[i - 1][1]));
    const N = 150, out = []; let j = 1;
    for (let i = 0; i <= N; i++) { const s = d[d.length - 1] * i / N; while (j < d.length - 1 && d[j] < s) j++; const k = (s - d[j - 1]) / ((d[j] - d[j - 1]) || 1); out.push([lerp(raw[j - 1][0], raw[j][0], k), lerp(raw[j - 1][1], raw[j][1], k)]); }
    return out;
  }
  const SHELLS = [.80, .66, .54, .44, .36, .29].map((f) => fieldLine(Math.PI * f));
  const K = 5, TURNS = 3;   // K half-planes around the axis; the loop turns the cage by TURNS of them

  /* ---------- how the field behaves through the turn ---------- */
  const sm = (t, a, b) => ease(clamp((t - a) / (b - a)));
  const busy = (t) => sm(t, T.send + .2, T.send + .9) * (1 - sm(t, T.done, T.done + 1.6));
  const think = (t) => sm(t, T.send + .2, T.send + .9) * (1 - sm(t, T.first - .2, T.first + .8));
  const speed = (t) => 1 + 4.6 * think(t) + 1.8 * (busy(t) - think(t));
  const PHI = (() => { const n = Math.round(LOOP * 120), acc = [0]; for (let i = 1; i <= n; i++) acc.push(acc[i - 1] + speed(i / 120)); return (t) => { const f = clamp(t / LOOP) * n, i = Math.floor(f); return (TURNS * TAU / K) * lerp(acc[i], acc[Math.min(n, i + 1)], f - i) / acc[n]; }; })();

  S.register({ frame(s, g) {
    const x = S.begin(cv), t = s.t, W = cv.clientWidth, H = cv.clientHeight;
    const k = .7 * H / 512, X0 = W / 2, Yc = H / 2 + 6 * k, a0 = 158.4 * k, tilt = .30;
    const th = think(t), by = busy(t);
    // size: a slow breath, a hit when your message lands, tighter while MIST thinks
    const hit = Math.exp(-(((t - T.send - .32) / .16) ** 2)), settle = Math.exp(-(((t - T.done - .25) / .3) ** 2));
    const a = a0 * (1 + .028 * Math.sin(TAU * t / 4)) * (1 - .12 * hit - .10 * th + .06 * settle);
    const phi0 = PHI(t), turn = phi0 / (TURNS * TAU / K), lineA = .16 + .11 * th + .05 * (by - th) + .10 * hit, pulseA = .28 + .22 * th + .12 * (by - th);
    const fade = 1;
    x.lineCap = 'round'; x.lineJoin = 'round'; x.globalCompositeOperation = 'lighter';

    const proj = (p, phi) => { const cp = Math.cos(phi), sp = Math.sin(phi); return [X0 + a * p[0] * cp, Yc - a * p[1] * Math.cos(tilt) + a * p[0] * sp * Math.sin(tilt)]; };
    for (let kq = 0; kq < K; kq++) {
      const phi = phi0 + kq * TAU / K, depth = .5 + .5 * Math.sin(phi), da = .32 + .68 * depth;
      SHELLS.forEach((line, si) => {
        const pts = line.map((p) => proj(p, phi));
        // the line itself
        const n0 = line.length - 1, ends = 16;
        for (let i0 = 0; i0 < n0; i0 += 4) {
          const i1 = Math.min(n0, i0 + 4), mid = (i0 + i1) / 2, near = clamp(Math.min(mid, n0 - mid) / ends);
          x.beginPath(); x.moveTo(pts[i0][0], pts[i0][1]); for (let i = i0 + 1; i <= i1; i++) x.lineTo(pts[i][0], pts[i][1]);
          x.strokeStyle = rgba(C.deep, lineA * da * fade * (.12 + .88 * near * near)); x.lineWidth = .8 + .5 * depth; x.stroke();
        }
        // light running pole to pole along it
        const n = line.length - 1, laps = 3 + ((si * 7 + kq * 3) % 4);   // whole passes per loop, so the loop closes
        for (let m = 0; m < 2; m++) {
          const u = (turn * laps + m / 2 + hash(si * 9.1 + kq * 4.7)) % 1, head = u * (n + 26), tail = 20 + 10 * th;
          for (let i = Math.max(1, Math.floor(head - tail)); i <= Math.min(n, Math.floor(head)); i++) {
            const f = (1 - (head - i) / tail) * clamp(Math.min(i, n - i) / 12); x.beginPath(); x.moveTo(pts[i - 1][0], pts[i - 1][1]); x.lineTo(pts[i][0], pts[i][1]);
            x.strokeStyle = rgba(mixC(C.halo, C.edge, f * f), pulseA * da * f * f * fade); x.lineWidth = 1.2 + .7 * depth; x.stroke();
          }
        }
        // each word of the reply sends one pulse out along the near lines
        if (s.phase === 'streaming' || (t > T.first && t < T.done + .8)) for (let wi = 0; wi < S.words.length; wi += 2) {
          const ag = t - S.words[wi].t; if (ag < 0 || ag > .85 || (wi / 2 + si + kq) % 3) continue;
          const head = (ag / .85) * n * .62, f0 = 1 - ag / .85;
          for (let i = Math.max(1, Math.floor(head - 14)); i <= Math.min(n, Math.floor(head)); i++) {
            const f = (1 - (head - i) / 14) * f0; x.beginPath(); x.moveTo(pts[i - 1][0], pts[i - 1][1]); x.lineTo(pts[i][0], pts[i][1]);
            x.strokeStyle = rgba(C.edge, .5 * da * f); x.lineWidth = 1.6; x.stroke();
          }
        }
      });
    }

    /* tool call: a ring forms at the crystal's equator, and a light orbits it */
    const ring = sm(t, T.tool, T.tool + .45) * (1 - sm(t, T.toolEnd, T.toolEnd + .5));
    if (ring > 0) {
      const rr = a * 1.5 * (.7 + .3 * ring), ry = rr * Math.sin(tilt);
      x.beginPath(); x.ellipse(X0, Yc, rr, ry, 0, 0, TAU); x.strokeStyle = rgba(C.halo, .34 * ring); x.lineWidth = 1.2; x.stroke();
      for (let m = 0; m < 2; m++) { const ang = (t - T.tool) * 4.4 + m * Math.PI;
        for (let i = 0; i < 22; i++) { const a1 = ang - i * .035, f = 1 - i / 22; x.beginPath(); x.moveTo(X0 + rr * Math.cos(a1), Yc + ry * Math.sin(a1)); x.lineTo(X0 + rr * Math.cos(a1 - .04), Yc + ry * Math.sin(a1 - .04)); x.strokeStyle = rgba(C.edge, .7 * ring * f * f); x.lineWidth = 1.8; x.stroke(); } }
    }
    /* the turn ends: one ring leaves the crystal */
    { const ag = t - T.done; if (ag >= 0 && ag < 1.6) { const q = ag / 1.6, rr = a * (.6 + 3.4 * easeOut(q)); x.beginPath(); x.ellipse(X0, Yc, rr, rr * Math.sin(tilt), 0, 0, TAU); x.strokeStyle = rgba(C.halo, .5 * (1 - q) ** 1.6); x.lineWidth = 1.4; x.stroke(); } }
    /* the poles: a point of light at each tip */
    for (const sy of [1, -1]) { const py = Yc - a * sy * Math.cos(tilt), r = 9 + 4 * th + 8 * hit, al = .10 + .06 * th + .16 * hit;
      const gr = x.createRadialGradient(X0, py, 0, X0, py, r); gr.addColorStop(0, rgba(C.edge, al)); gr.addColorStop(.35, rgba(C.halo, al * .4)); gr.addColorStop(1, rgba(C.halo, 0)); x.fillStyle = gr; x.fillRect(X0 - r, py - r, 2 * r, 2 * r); }
  } });
})();
