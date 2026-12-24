/* sketch.js: the Sketch pane. A page beside the chat that Alex draws on, and
   sends to MIST as a picture with its strokes.

   Three ways to put ink on the page:
   - The Supernote's pen. The server relays the pen from the supernote-pen
     engine (GET /sketch/stream, see sketch.py): position, pressure and hover
     at the digitizer's own rate. What he draws on the device shows here at
     the same place on the page.
   - A mouse, a trackpad or a finger, drawn on the page itself. This is the
     whole pane on a phone, and it works with no Supernote at all.
   - "Device page": the Supernote's screen as it is now, as the background
     (GET /sketch/page). That is how a page he wrote on the device, with the
     device's own ink, eraser and template, goes to MIST unchanged.

   Attach puts the page into the composer like a pasted image. Its strokes
   ride along in the send (`sketches` in POST /send), and the server stores
   the picture and a strokes file in data/sketches/, so the sketch is a
   durable artifact: the artifacts drawer lists it, and MIST gets both paths.

   Tablet mode hands the Mac's pointer to the pen (POST /sketch/tablet), for
   drawing apps outside the Console. While it is on, the page takes no pen ink.

   app.js calls in: SKETCH.sendExtra(images) from sendActive, SKETCH.open()
   from the phone's chat sheet. Nothing here opens a stream until the pane is
   open, and a Console server without the /sketch routes leaves a pane that
   still draws by pointer. */
(function () {
  "use strict";
  const pane = document.querySelector("#sketchPane");
  const btn = document.querySelector("#sketchBtn");
  if (!pane) return;

  const W = 1404;                      // the page bitmap's width: the A5 X's own
  const INK = ["#111111", "#d32f2f", "#1a56c4"];
  const MIN_MM = 0.28, MAX_MM = 0.85;  // stroke width at no pressure and at full pressure
  const DRAWING_HINT = "The pen also acts on what the Supernote shows. Open a blank note there first.";
  const LS_ORIENT = "sketchTabletOrient";
  const ORIENTS = [["landscape-left", "landscape, top edge left"], ["landscape-right", "landscape, top edge right"],
                   ["portrait", "portrait"]];

  const st = {
    open: false, built: false,
    aspect: 0.75, wmm: 157.25,
    strokes: [], ops: [],              // ops: what Undo takes back, newest last
    bg: null,                          // { kind: "device-page" | "image" }
    color: INK[0],
    pen: null, ptr: null,              // strokes in progress
    es: null, streamDead: false,
    status: null, hello: null, link: "off", linkDetail: "",
    device: null, tablet: { on: false }, lagged: false,
    busy: "", note: "",
  };
  const meta = new Map();              // data URL of an attached sketch -> its description for the send
  let ui = null;

  /* ---------- geometry ---------- */
  const H = () => Math.round(W / st.aspect);
  const pxPerMm = () => W / st.wmm;
  function widthFor(p) {
    return (MIN_MM + (MAX_MM - MIN_MM) * Math.pow(Math.min(1, Math.max(0, p)), 0.7)) * pxPerMm();
  }
  // Mouse positions are painted pixels. Rects are CSS pixels in the shipped
  // WKWebView and painted pixels elsewhere (see anchorCard in app.js), so take
  // both to painted pixels before dividing.
  function pageRect() {
    const r = ui.page.getBoundingClientRect();
    const zr = (ui.page.offsetWidth && r.width / ui.page.offsetWidth) || 1;
    const k = (parseFloat(document.documentElement.style.zoom) || 1) / zr;
    return { left: r.left * k, top: r.top * k, width: r.width * k, height: r.height * k };
  }

  /* ---------- drawing ----------
     A stroke is drawn as a chain of short curves through the midpoints of its
     samples, each with the width its pressure gives. The same routine draws a
     stroke while it grows and when the page is drawn again, so a finished
     stroke does not change its look. */
  function px(s, i) {
    const p = s.pts[i];
    return { x: p[0] * W, y: p[1] * H(), w: widthFor(p[2]) };
  }
  function drawPart(ctx, s, i) {
    ctx.strokeStyle = ctx.fillStyle = s.color || INK[0];
    ctx.lineCap = ctx.lineJoin = "round";
    const b = px(s, i);
    if (i === 0) {
      ctx.beginPath(); ctx.arc(b.x, b.y, b.w / 2, 0, Math.PI * 2); ctx.fill();
      return;
    }
    const a = px(s, i - 1);
    const m1 = { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 };
    ctx.beginPath();
    if (i === 1) { ctx.moveTo(a.x, a.y); ctx.lineTo(m1.x, m1.y); }
    else {
      const z = px(s, i - 2);
      ctx.moveTo((z.x + a.x) / 2, (z.y + a.y) / 2);
      ctx.quadraticCurveTo(a.x, a.y, m1.x, m1.y);
    }
    ctx.lineWidth = a.w;
    ctx.stroke();
  }
  function drawEnd(ctx, s) {
    const n = s.pts.length - 1;
    if (n < 1) return;
    const a = px(s, n - 1), b = px(s, n);
    ctx.strokeStyle = s.color || INK[0];
    ctx.lineCap = "round";
    ctx.lineWidth = b.w;
    ctx.beginPath(); ctx.moveTo((a.x + b.x) / 2, (a.y + b.y) / 2); ctx.lineTo(b.x, b.y); ctx.stroke();
  }
  function drawStroke(ctx, s) {
    for (let i = 0; i < s.pts.length; i++) drawPart(ctx, s, i);
    drawEnd(ctx, s);
  }
  function redraw() {
    const ctx = ui.ink.getContext("2d");
    ctx.clearRect(0, 0, ui.ink.width, ui.ink.height);
    for (const s of st.strokes) drawStroke(ctx, s);
    for (const s of [st.pen, st.ptr]) if (s) for (let i = 0; i < s.pts.length; i++) drawPart(ctx, s, i);
  }
  function sizeCanvases() {
    const h = H();
    for (const c of [ui.bg, ui.ink]) {
      if (c.width !== W || c.height !== h) { c.width = W; c.height = h; }
    }
    ui.page.style.aspectRatio = W + " / " + h;
    ui.page.style.setProperty("--sk-ar", String(W / h));     // the stage sizes the page from it (style.css)
    redraw();
  }

  /* ---------- strokes ---------- */
  function begin(src, u, v, p, t) {
    return { src, color: st.color, pts: [[u, v, p, t]] };
  }
  function extend(s, u, v, p, t) {
    const last = s.pts[s.pts.length - 1];
    if (last[0] === u && last[1] === v) { if (p > last[2]) last[2] = p; return; }
    s.pts.push([u, v, p, t]);
    drawPart(ui.ink.getContext("2d"), s, s.pts.length - 1);
  }
  function commit(s) {
    drawEnd(ui.ink.getContext("2d"), s);
    st.strokes.push(s);
    st.ops.push({ k: "stroke" });
    reflect();
  }
  function snapshot() {
    const keep = document.createElement("canvas");
    keep.width = ui.bg.width; keep.height = ui.bg.height;
    if (st.bg) keep.getContext("2d").drawImage(ui.bg, 0, 0);
    return { k: "state", strokes: st.strokes.slice(), bg: st.bg, bgPixels: st.bg ? keep : null };
  }
  function setBackground(kind, source) {
    const ctx = ui.bg.getContext("2d");
    ctx.clearRect(0, 0, ui.bg.width, ui.bg.height);
    st.bg = null;
    if (!source) return;
    const sw = source.width || source.naturalWidth, sh = source.height || source.naturalHeight;
    if (!sw || !sh) return;
    // The device page fills the page (same shape). Any other picture sits
    // inside it, whole and centered.
    const k = Math.min(ui.bg.width / sw, ui.bg.height / sh);
    const w = sw * k, h = sh * k;
    ctx.drawImage(source, (ui.bg.width - w) / 2, (ui.bg.height - h) / 2, w, h);
    st.bg = { kind };
  }
  function undo() {
    const op = st.ops.pop();
    if (!op) return;
    if (op.k === "stroke") st.strokes.pop();
    else {
      st.strokes = op.strokes;
      setBackground(op.bg && op.bg.kind, op.bgPixels);
    }
    redraw(); reflect();
  }
  function clearPage() {
    if (!st.strokes.length && !st.bg) return;
    st.ops.push(snapshot());
    st.strokes = [];
    setBackground(null, null);
    redraw(); reflect();
  }
  const isEmpty = () => !st.strokes.length && !st.bg;

  /* ---------- the pen (server stream) ---------- */
  let penClock = 0;                    // page time minus pen time, set at each pen-down
  function onLine(o) {
    switch (o.k) {
      case "engine":
        if (o.state === "missing") { st.link = "missing"; st.linkDetail = "The pen engine (supernote-pen) is not installed on this Mac."; }
        break;
      case "hello":
        st.hello = o; st.link = o.transport === "wifi" ? "wifi" : "usb"; st.linkDetail = o.model || "";
        if (o.page && o.page.aspect && Math.abs(o.page.aspect - st.aspect) > 0.001 && isEmpty()) {
          st.aspect = o.page.aspect; st.wmm = o.page.w_mm || st.wmm; sizeCanvases();
        }
        st.lagged = false;
        loadDevice();
        break;
      case "status":
        st.hello = null; endPen();
        st.link = o.state === "stopped" ? "off" : "waiting";
        st.linkDetail = o.detail || "";
        break;
      case "tablet":
        st.tablet = o;
        if (o.on) endPen();
        if (!o.on && o.reason === "idle") flash("Tablet mode stopped: no pen for 10 minutes.");
        if (!o.on && o.error) flash(o.error);
        break;
      case "lag": endPen(); st.lagged = true; break;
      case "h": hover(o.u, o.v); return;
      case "l": hover(null); endPen(); return;
      case "d":
        if (st.tablet.on) return;
        endPen();
        // A contact that starts on a control of the Supernote's app (its toolbar)
        // is a command for that app. The engine marks it, and it is not ink.
        if (o.ui) { hover(o.u, o.v, true); return; }
        penClock = performance.now() - (o.t || 0);
        st.pen = begin("pen", o.u, o.v, o.p, Math.round(penClock + (o.t || 0)));
        drawPart(ui.ink.getContext("2d"), st.pen, 0);
        hover(o.u, o.v, true);
        return;
      case "m":
        if (!st.pen) { hover(o.u, o.v, true); return; }
        extend(st.pen, o.u, o.v, o.p, Math.round(penClock + (o.t || 0)));
        hover(o.u, o.v, true);
        return;
      case "u": endPen(); return;
      default: return;
    }
    reflect();
  }
  function endPen() {
    if (!st.pen) return;
    const s = st.pen; st.pen = null;
    commit(s);
  }
  let hoverTimer = 0;
  function hover(u, v, down) {
    clearTimeout(hoverTimer);
    if (u == null || st.tablet.on) { ui.cursor.hidden = true; return; }
    ui.cursor.hidden = false;
    ui.cursor.classList.toggle("down", !!down);
    ui.cursor.style.left = (u * 100) + "%";
    ui.cursor.style.top = (v * 100) + "%";
    hoverTimer = setTimeout(() => { ui.cursor.hidden = true; }, 1500);
  }
  function connect() {
    if (st.es || st.streamDead || typeof EventSource === "undefined") return;
    const es = new EventSource("/sketch/stream");
    st.es = es;
    es.onmessage = (e) => {
      let batch;
      try { batch = JSON.parse(e.data); } catch (_) { return; }
      for (const o of Array.isArray(batch) ? batch : [batch]) if (o && typeof o === "object") onLine(o);
    };
    es.onerror = () => {
      endPen(); hover(null);
      // CLOSED means the server refused the stream for good (an older server
      // with no /sketch routes answers 404). CONNECTING is a retry in progress.
      if (es.readyState === 2) { st.es = null; st.streamDead = true; st.link = "off"; st.linkDetail = "This Console server has no pen link. Restart the Console."; }
      else { st.hello = null; st.link = "waiting"; st.linkDetail = "The Console server does not answer."; }
      reflect();
    };
  }
  function disconnect() {
    if (st.es) { st.es.close(); st.es = null; }
    endPen(); hover(null);
    st.hello = null;
    if (st.link !== "missing") st.link = "off";
  }
  async function loadStatus() {
    try {
      const r = await fetch("/sketch/status");
      if (!r.ok) throw new Error(String(r.status));
      st.status = await r.json();
      st.tablet = Object.assign({ on: false }, st.status.tablet || {});
      if (!st.status.engine) { st.link = "missing"; st.linkDetail = "The pen engine (supernote-pen) is not installed on this Mac."; }
    } catch (_) {
      st.status = null; st.streamDead = true; st.link = "off";
      st.linkDetail = "This Console server has no pen link. Restart the Console.";
    }
    reflect();
    return st.status;
  }
  async function loadDevice() {
    try {
      const r = await fetch("/sketch/status?device=1");
      if (r.ok) { st.device = (await r.json()).device || null; reflect(); }
    } catch (_) { /* the chip then shows the link alone */ }
  }

  /* ---------- pointer drawing (mouse, trackpad, finger) ---------- */
  function pointerUV(e) {
    const r = pageRect();
    return [(e.clientX - r.left) / r.width, (e.clientY - r.top) / r.height];
  }
  function pointerPressure(e) {
    // A real stylus reports its pressure. A mouse reports 0.5 while pressed,
    // and a finger 0 or 1 depending on the platform: both get a steady 0.5.
    return e.pointerType === "pen" && e.pressure > 0 ? e.pressure : 0.5;
  }
  function bindPointer() {
    const page = ui.page;
    page.addEventListener("pointerdown", (e) => {
      if (e.button !== 0 || st.ptr || st.busy) return;
      e.preventDefault();
      try { page.setPointerCapture(e.pointerId); } catch (_) { /* a synthetic event has no pointer to capture */ }
      const [u, v] = pointerUV(e);
      st.ptr = begin("pointer", u, v, pointerPressure(e), Math.round(performance.now()));
      st.ptr.id = e.pointerId;
      drawPart(ui.ink.getContext("2d"), st.ptr, 0);
    });
    page.addEventListener("pointermove", (e) => {
      if (!st.ptr || e.pointerId !== st.ptr.id) return;
      const list = e.getCoalescedEvents ? e.getCoalescedEvents() : [];
      for (const c of list.length ? list : [e]) {
        const [u, v] = pointerUV(c);
        extend(st.ptr, u, v, pointerPressure(c), Math.round(performance.now()));
      }
    });
    const up = (e) => {
      if (!st.ptr || e.pointerId !== st.ptr.id) return;
      const s = st.ptr; st.ptr = null;
      delete s.id;
      commit(s);
    };
    page.addEventListener("pointerup", up);
    page.addEventListener("pointercancel", up);
  }

  /* ---------- the device page, and pictures to draw on ---------- */
  async function grabPage() {
    if (st.busy) return;
    st.busy = "grab"; reflect();
    try {
      const r = await fetch("/sketch/page", { cache: "no-store" });
      if (!r.ok) {
        let why = "The Supernote did not send its screen.";
        try { why = (await r.json()).error || why; } catch (_) { /* not JSON: keep the default */ }
        throw new Error(why);
      }
      const img = await blobImage(await r.blob());
      st.ops.push(snapshot());
      // The device's page already holds the ink that was drawn on it.
      st.strokes = [];
      if (Math.abs(img.width / img.height - st.aspect) > 0.001) { st.aspect = img.width / img.height; sizeCanvases(); }
      setBackground("device-page", img);
      redraw();
      loadDevice();
    } catch (e) { flash(String(e.message || e)); }
    st.busy = ""; reflect();
  }
  function blobImage(blob) {
    return new Promise((res, rej) => {
      const url = URL.createObjectURL(blob);
      const img = new Image();
      img.onload = () => { URL.revokeObjectURL(url); res(img); };
      img.onerror = () => { URL.revokeObjectURL(url); rej(new Error("That picture could not be read.")); };
      img.src = url;
    });
  }
  async function usePicture(blob) {
    try {
      const img = await blobImage(blob);
      st.ops.push(snapshot());
      setBackground("image", img);
      reflect();
    } catch (e) { flash(String(e.message || e)); }
  }
  function bindPictures() {
    const files = (dt) => Array.from((dt && dt.files) || []).filter((f) => /^image\//.test(f.type || ""));
    pane.addEventListener("dragover", (e) => {
      if (e.dataTransfer && Array.from(e.dataTransfer.types || []).includes("Files")) { e.preventDefault(); pane.classList.add("drop"); }
    });
    pane.addEventListener("dragleave", () => pane.classList.remove("drop"));
    pane.addEventListener("drop", (e) => {
      pane.classList.remove("drop");
      const f = files(e.dataTransfer)[0];
      if (f) { e.preventDefault(); e.stopPropagation(); usePicture(f); }
    });
  }

  /* ---------- out: attach and send ---------- */
  function compose() {
    const c = document.createElement("canvas");
    c.width = W; c.height = H();
    const ctx = c.getContext("2d");
    ctx.fillStyle = "#ffffff";
    ctx.fillRect(0, 0, c.width, c.height);
    if (st.bg) ctx.drawImage(ui.bg, 0, 0);
    ctx.drawImage(ui.ink, 0, 0);
    // A photograph under the ink is far smaller as JPEG. Line art stays PNG.
    return st.bg && st.bg.kind === "image" ? c.toDataURL("image/jpeg", 0.92) : c.toDataURL("image/png");
  }
  function describe() {
    let t0 = Infinity;
    for (const s of st.strokes) for (const p of s.pts) if (p[3] < t0) t0 = p[3];
    return {
      page: { aspect: +st.aspect.toFixed(5), w_mm: st.wmm, h_mm: +(st.wmm / st.aspect).toFixed(2) },
      background: st.bg ? st.bg.kind : "none",
      device: st.hello ? st.hello.model : undefined,
      strokes: st.strokes.map((s) => ({
        src: s.src, color: s.color,
        pts: s.pts.map((p) => [+p[0].toFixed(5), +p[1].toFixed(5), +p[2].toFixed(4), Math.max(0, p[3] - t0)]),
      })),
    };
  }
  function attach() {
    endPen();
    if (isEmpty()) return null;
    if (typeof setPendingImages !== "function") { flash("The composer is not ready."); return null; }
    const url = compose();
    meta.set(url, describe());
    while (meta.size > 24) meta.delete(meta.keys().next().value);
    setPendingImages(pendingImages.concat([url]));
    flash("Attached to your message.", true);
    // On a phone the pane covers the composer: step aside so the attachment
    // and the field show. The page keeps its ink for the next open.
    if (isPhone()) close();
    return url;
  }
  function sendNow() {
    if (!attach()) return;
    if (typeof sendActive === "function") sendActive();
  }
  /* What sendActive adds to the request for the images that are sketches. */
  function sendExtra(images) {
    const out = [];
    (images || []).forEach((src, i) => { const d = meta.get(src); if (d) out.push(Object.assign({ i }, d)); });
    return out.length ? { sketches: out } : null;
  }

  /* ---------- tablet mode ---------- */
  async function setTablet(on) {
    if (st.busy) return;
    st.busy = "tablet"; reflect();
    try {
      const r = await fetch("/sketch/tablet", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ on, orient: ui.orient.value, fit: "display" }),
      });
      const j = await r.json();
      if (!j.ok) throw new Error(j.error || "Tablet mode did not change.");
      // The engine confirms with a "tablet" line on the stream.
    } catch (e) { flash(String(e.message || e)); }
    st.busy = ""; reflect();
  }

  /* ---------- the pane ---------- */
  let flashTimer = 0;
  function flash(text, good) {
    st.note = text;
    ui.note.textContent = text;
    ui.note.classList.toggle("good", !!good);
    ui.note.hidden = false;
    clearTimeout(flashTimer);
    flashTimer = setTimeout(() => { ui.note.hidden = true; st.note = ""; }, good ? 1800 : 6000);
  }
  function linkText() {
    if (isPhone()) return "";                       // a phone draws by finger: no link to report
    const d = st.device || {};
    const batt = typeof d.battery === "number" ? " · " + d.battery + "%" : "";
    if (st.link === "usb") return "Supernote · USB" + batt;
    if (st.link === "wifi") return "Supernote · Wi-Fi" + batt;
    if (st.link === "waiting") return "looking for the Supernote";
    if (st.link === "missing") return "no pen engine";
    return "pointer only";
  }
  function hintText() {
    if (st.tablet.on) return "Tablet mode is on: the pen moves this Mac's pointer in every app. It stops after 10 minutes with no pen.";
    const linked = st.link === "usb" || st.link === "wifi";
    if (!isEmpty() || st.pen || st.ptr) return "";
    if (!linked) return isPhone() ? "Draw with a finger." : "Draw here with the mouse. Connect the Supernote to use its pen.";
    const d = st.device || {};
    if (d.awake === false) return "The Supernote is asleep. Wake it to use the pen.";
    if (d.drawing_app === false) return DRAWING_HINT;
    return "Draw on the Supernote, or here with the mouse.";
  }
  function reflect() {
    if (!ui) return;
    pane.dataset.link = st.link;
    ui.link.textContent = linkText();
    ui.link.hidden = !ui.link.textContent;
    ui.link.title = st.linkDetail || "";
    const hint = hintText();
    ui.hint.textContent = hint;
    ui.hint.hidden = !hint;
    ui.hint.classList.toggle("tablet", !!st.tablet.on);
    const empty = isEmpty() && !st.pen && !st.ptr;
    ui.attach.disabled = ui.send.disabled = empty;
    ui.undo.disabled = !st.ops.length;
    ui.clear.disabled = empty;
    const linked = st.link === "usb" || st.link === "wifi";
    ui.grab.disabled = !linked || !!st.busy;
    ui.grab.classList.toggle("busy", st.busy === "grab");
    const local = !!(st.status && st.status.local && st.status.engine);
    ui.tabletRow.hidden = !local || isPhone();
    ui.tablet.setAttribute("aria-pressed", st.tablet.on ? "true" : "false");
    ui.tablet.classList.toggle("on", !!st.tablet.on);
    ui.tablet.disabled = st.busy === "tablet" || (!linked && !st.tablet.on);
    ui.tabletLabel.textContent = st.tablet.on ? "Tablet mode is on" : "Tablet mode";
    if (btn) btn.classList.toggle("tablet", !!st.tablet.on);
    for (const b of ui.swatches) b.classList.toggle("on", b.dataset.ink === st.color);
  }
  function build() {
    if (st.built) return;
    st.built = true;
    const icon = (name) => '<span class="msi">' + name + "</span>";
    pane.innerHTML =
      '<div class="capHead sk-head">sketch <span class="sk-link" id="skLink"></span>' +
        '<button id="skClose" class="xclose" type="button" aria-label="Close the sketch pane">' + icon("close") + "</button></div>" +
      '<div class="sk-stage"><div class="sk-page" id="skPage">' +
        '<canvas id="skBg" aria-hidden="true"></canvas><canvas id="skInk" aria-label="Sketch page"></canvas>' +
        '<div class="sk-cursor" id="skCursor" hidden></div>' +
        '<div class="sk-hint" id="skHint" hidden></div>' +
      "</div></div>" +
      '<div class="sk-note" id="skNote" role="status" hidden></div>' +
      '<div class="sk-tools">' +
        '<button id="skUndo" type="button" class="sk-ib" title="Undo" aria-label="Undo">' + icon("undo") + "</button>" +
        '<button id="skClear" type="button" class="sk-ib" title="Clear the page" aria-label="Clear the page">' + icon("delete") + "</button>" +
        '<span class="sk-inks" role="group" aria-label="Ink color">' +
          INK.map((c, i) => '<button type="button" class="sk-ink" data-ink="' + c + '" style="--ink:' + c + '" aria-label="' +
            ["Black ink", "Red ink", "Blue ink"][i] + '" title="' + ["Black ink", "Red ink", "Blue ink"][i] + '"></button>').join("") +
        "</span>" +
        '<span class="sk-spacer"></span>' +
        '<button id="skGrab" type="button" class="sk-tb" title="Show the Supernote\'s screen as it is now, to send or to draw on">' +
          icon("tablet_android") + "<span>Device page</span></button>" +
      "</div>" +
      '<div class="sk-tablet" id="skTabletRow" hidden>' +
        '<button id="skTablet" type="button" class="sk-tb" aria-pressed="false" title="The pen moves this Mac\'s pointer, with pressure, in every app">' +
          icon("mouse") + '<span id="skTabletLabel">Tablet mode</span></button>' +
        '<select id="skOrient" aria-label="How the Supernote is turned in tablet mode">' +
          ORIENTS.map(([v, label]) => '<option value="' + v + '">' + label + "</option>").join("") + "</select>" +
      "</div>" +
      '<div class="sk-actions">' +
        '<button id="skAttach" type="button" class="sk-tb" title="Add this page to your message">' + icon("attach_file") + "<span>Attach</span></button>" +
        '<button id="skSend" type="button" class="sk-tb primary" title="Send this page to MIST now, with what is in the composer">' + icon("send") + "<span>Send</span></button>" +
      "</div>";
    const q = (id) => pane.querySelector(id);
    ui = {
      link: q("#skLink"), page: q("#skPage"), bg: q("#skBg"), ink: q("#skInk"), cursor: q("#skCursor"),
      hint: q("#skHint"), note: q("#skNote"), undo: q("#skUndo"), clear: q("#skClear"), grab: q("#skGrab"),
      tabletRow: q("#skTabletRow"), tablet: q("#skTablet"), tabletLabel: q("#skTabletLabel"), orient: q("#skOrient"),
      attach: q("#skAttach"), send: q("#skSend"), swatches: Array.from(pane.querySelectorAll(".sk-ink")),
    };
    const saved = localStorage.getItem(LS_ORIENT);
    if (ORIENTS.some(([v]) => v === saved)) ui.orient.value = saved;
    q("#skClose").addEventListener("click", close);
    ui.undo.addEventListener("click", undo);
    ui.clear.addEventListener("click", clearPage);
    ui.grab.addEventListener("click", grabPage);
    ui.attach.addEventListener("click", attach);
    ui.send.addEventListener("click", sendNow);
    ui.tablet.addEventListener("click", () => setTablet(!st.tablet.on));
    ui.orient.addEventListener("change", () => {
      localStorage.setItem(LS_ORIENT, ui.orient.value);
      if (st.tablet.on) setTablet(true);          // apply the new direction now
    });
    for (const b of ui.swatches) b.addEventListener("click", () => { st.color = b.dataset.ink; reflect(); });
    bindPointer();
    bindPictures();
    sizeCanvases();
  }
  async function open() {
    build();
    if (st.open) return;
    st.open = true;
    pane.hidden = false;
    document.body.classList.add("sketch-open");
    if (btn) btn.setAttribute("aria-pressed", "true");
    reflect();
    st.streamDead = false;
    const status = await loadStatus();
    // The pen stream is for this Mac's own window. A phone draws by finger.
    if (st.open && status && status.engine && status.local && !isPhone()) connect();
  }
  function close() {
    if (!st.open) return;
    st.open = false;
    pane.hidden = true;
    document.body.classList.remove("sketch-open");
    if (btn) btn.setAttribute("aria-pressed", "false");
    disconnect();
    reflect();
  }
  function toggle() { if (st.open) close(); else open(); }

  if (btn) btn.addEventListener("click", toggle);
  // Tablet mode outlives the pane. Show it on the composer button from the
  // start, so a mode that is still on is never out of sight.
  fetch("/sketch/status").then((r) => (r.ok ? r.json() : null)).then((j) => {
    if (j && j.tablet && j.tablet.on && btn) btn.classList.add("tablet");
  }).catch(() => {});

  window.SKETCH = {
    open, close, toggle, sendExtra,
    get isOpen() { return st.open; },
    // For tests and the console: the page's state, and a line as the stream would deliver it.
    _state: st, _line: (o) => { build(); onLine(o); }, _compose: () => { build(); return compose(); },
    _describe: () => describe(), _attach: attach,
  };
})();
