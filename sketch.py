"""sketch.py: the server side of the Sketch pane.

Two parts.

1. The store. A sketch that goes out with a message becomes two files in
   data/sketches/: `sk-<stamp>-<rand>.png`, the picture MIST gets, and
   `sk-<stamp>-<rand>.strokes.json`, its strokes with pressure and time. The
   send route (app.py) names both files in MIST's copy of the message, so MIST
   can open them again in a later turn. The chat shows only what Alex typed.

2. The pen link. The Supernote's pen arrives through the supernote-pen engine
   (`python -m snpen stream`, its own repo): one child process shared by every
   open pane. It starts when the first pane subscribes and stops a short time
   after the last one leaves. Tablet mode (the pen moves the Mac's pointer)
   keeps the child alive on its own account, and the engine ends that mode
   itself when the pen stays away.

INVARIANTS
- A sketch id matches ID_RE. No other text from a request reaches a file name.
- Store files are written under a temp name and renamed. A stored sketch is
  never rewritten.
- The engine is started with an argument list, never through a shell.
- No line that goes to a page carries a network address (see `_scrub`).
- A pen line is never queued without a bound: a slow page loses hover lines
  first, and then gets one "lag" line in place of its backlog.
"""

import collections
import json
import logging
import os
import queue
import random
import re
import subprocess
import sys
import tempfile
import threading
import time

import embeds

log = logging.getLogger("mist.sketch")

SKETCH_DIR = embeds.SKETCH_DIR
ID_RE = re.compile(r"^sk-\d{8}-\d{6}-[0-9a-f]{6}$")

# What one strokes file may hold. A page of dense handwriting is about 2000
# strokes and 150 000 points; these caps are far above that and far below
# what would hurt an 8 GB machine.
MAX_STROKES = 6000
MAX_POINTS = 600_000
MAX_SKETCHES_PER_SEND = 20


# ---- the store -----------------------------------------------------------------

_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")


def _num(v, lo, hi, nd):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return round(min(hi, max(lo, f)), nd)


def clean_strokes(raw):
    """The strokes of a request as plain bounded data, or [].

    A stroke is {"src": "pen" | "pointer", "pts": [[u, v, pressure, t_ms], ...]}
    with u, v as fractions of the page, and "color" when the ink is not black.
    """
    out, points = [], 0
    for st in raw if isinstance(raw, list) else ():
        if len(out) >= MAX_STROKES or not isinstance(st, dict):
            break
        pts = []
        raw_pts = st.get("pts")
        for p in raw_pts if isinstance(raw_pts, list) else ():
            if not isinstance(p, (list, tuple)) or len(p) < 2:
                continue
            u, v = _num(p[0], -0.5, 1.5, 5), _num(p[1], -0.5, 1.5, 5)
            if u is None or v is None:
                continue
            pr = _num(p[2], 0.0, 1.0, 4) if len(p) > 2 else 0.5
            t = _num(p[3], 0.0, 8.64e7, 0) if len(p) > 3 else 0
            pts.append([u, v, 0.5 if pr is None else pr, int(t or 0)])
            points += 1
            if points >= MAX_POINTS:
                break
        if pts:
            stroke = {"src": "pen" if st.get("src") == "pen" else "pointer", "pts": pts}
            color = st.get("color")
            if isinstance(color, str) and _COLOR.match(color) and color.lower() != "#111111":
                stroke["color"] = color.lower()          # black is the default and is left out
            out.append(stroke)
        if points >= MAX_POINTS:
            break
    return out


def clean_doc(raw):
    """A request's sketch description, reduced to the fields the store keeps."""
    raw = raw if isinstance(raw, dict) else {}
    raw_page = raw.get("page")
    page = raw_page if isinstance(raw_page, dict) else {}
    aspect = _num(page.get("aspect"), 0.1, 10.0, 5) or 0.75
    doc = {"page": {"aspect": aspect}, "strokes": clean_strokes(raw.get("strokes"))}
    for key in ("w_mm", "h_mm"):
        v = _num(page.get(key), 1.0, 5000.0, 2)
        if v:
            doc["page"][key] = v
    bg = raw.get("background")
    doc["background"] = bg if bg in ("device-page", "image") else "none"
    dev = raw.get("device")
    if isinstance(dev, str) and dev:
        doc["device"] = re.sub(r"[^A-Za-z0-9 ._-]", "", dev)[:40]
    return doc


def new_id(now=None):
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
    return f"sk-{stamp}-{random.randrange(1 << 24):06x}"


def _write_atomic(path, data):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".part-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def store(image, ext, doc, now=None):
    """Write one sketch. `image` is the encoded picture, `ext` its type
    ("png", "jpeg", ...), `doc` the request's description of it.
    Returns {"id", "path", "strokes_path", "strokes"}."""
    os.makedirs(SKETCH_DIR, exist_ok=True)
    for _ in range(8):
        sid = new_id(now)
        path = os.path.join(SKETCH_DIR, f"{sid}.{ext}")
        if not os.path.exists(path):
            break
    else:
        raise OSError("could not make a free sketch name")
    clean = clean_doc(doc)
    record = {"format": "mist-sketch/1", "id": sid,
              "created": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now)),
              "image": os.path.basename(path),
              "units": "u, v are fractions of the page from its top left corner. "
                       "pressure is 0 to 1. t is milliseconds from the first point of the sketch.",
              "point": ["u", "v", "pressure", "t"], **clean}
    strokes_path = os.path.join(SKETCH_DIR, f"{sid}.strokes.json")
    _write_atomic(strokes_path, json.dumps(record, separators=(",", ":")).encode())
    _write_atomic(path, image)
    return {"id": sid, "path": path, "strokes_path": strokes_path, "strokes": len(clean["strokes"])}


def send_field(raw, n_images, offset=0):
    """The `sketches` field of a send, as {image index: description}.

    Each entry is {"i": index into the `images` list, ...description}. Entries
    that name no image of this send are dropped."""
    out = {}
    for item in raw if isinstance(raw, list) else ():
        if not isinstance(item, dict) or isinstance(item.get("i"), bool) or not isinstance(item.get("i"), int):
            continue
        i = item["i"] + offset
        if offset <= i < n_images and i not in out and len(out) < MAX_SKETCHES_PER_SEND:
            out[i] = item
    return out


def note(saved):
    """The lines MIST's copy of the message gets for the sketches in it."""
    lines = []
    for s in saved:
        line = f"[Sketch from the Console's Sketch pane. Picture: {s['path']}"
        if s.get("strokes"):
            line += f" . Strokes with pressure and time ({s['strokes']}): {s['strokes_path']}"
        lines.append(line + "]")
    return "\n".join(lines)


# ---- the engine ------------------------------------------------------------------

_ADDR = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d{1,5})?\b")
_SERIALISH = re.compile(r"\bSN[0-9A-Z]{8,}\b")


def _scrub(text):
    """A device message with no network address and no serial number in it."""
    return _SERIALISH.sub("the device", _ADDR.sub("the device", str(text)))[:300]


def engine_dir():
    """The supernote-pen checkout, or None.

    MIST_SNPEN_DIR names it. When that variable is set, it is the only place
    looked at, and an empty value means "no engine": the test suite sets it
    empty, so that no test run starts the real engine and reaches the device.
    """
    named = os.environ.get("MIST_SNPEN_DIR")
    for c in ([named] if named is not None else ["~/Documents/supernote-pen"]):
        if c:
            d = os.path.expanduser(c)
            if os.path.isfile(os.path.join(d, "snpen", "cli.py")):
                return d
    return None


def _engine_env():
    env = dict(os.environ)
    # The .app starts under launchd with a bare PATH; the engine finds adb on
    # its own, and this covers what adb itself starts.
    env["PATH"] = env.get("PATH", "/usr/bin:/bin") + ":/opt/homebrew/bin:/usr/local/bin"
    env["PYTHONUNBUFFERED"] = "1"
    return env


class PenHub:
    """One `snpen stream` child, fanned out to every subscribed page."""

    IDLE_STOP = 20.0          # seconds the child outlives its last subscriber
    QUEUE_MAX = 3000          # lines one page may have waiting
    HOVER_SHED = 300          # above this backlog a page gets no hover lines
    RESTART_MIN, RESTART_MAX = 2.0, 30.0

    def __init__(self, argv=None, cwd=None):
        self._argv_override, self._cwd_override = argv, cwd
        self._lock = threading.RLock()
        self._subs = []
        self._proc = None
        self._started_at = 0.0
        self._restart_wait = self.RESTART_MIN
        self._stop_timer = None
        self._hello = None
        self._status = None
        self._tablet = {"k": "tablet", "on": False}
        self._waiters = {}
        self._next_id = 0
        self._stderr = collections.deque(maxlen=30)
        self._closing = False

    # -- what to run ---------------------------------------------------------
    def _command_line(self):
        if self._argv_override:
            return list(self._argv_override), self._cwd_override
        d = engine_dir()
        if not d:
            return None, None
        return [sys.executable, "-m", "snpen", "stream"], d

    def available(self):
        return self._command_line()[0] is not None

    # -- subscribers ---------------------------------------------------------
    def subscribe(self):
        q = queue.Queue(maxsize=self.QUEUE_MAX)
        with self._lock:
            self._subs.append(q)
            if self._stop_timer is not None:
                self._stop_timer.cancel()
                self._stop_timer = None
            if not self.available():
                q.put({"k": "engine", "state": "missing"})
                return q
            self._ensure_running()
            q.put({"k": "engine", "state": "running"})
            for line in (self._hello, self._status, self._tablet):
                if line:
                    q.put(line)
        return q

    def unsubscribe(self, q):
        with self._lock:
            if q in self._subs:
                self._subs.remove(q)
            self._plan_stop()

    def _plan_stop(self):
        """Call under the lock. The child goes when nobody needs it."""
        if self._subs or self._tablet.get("on") or self._proc is None or self._stop_timer is not None:
            return
        self._stop_timer = threading.Timer(self.IDLE_STOP, self._stop_if_idle)
        self._stop_timer.daemon = True
        self._stop_timer.start()

    def _stop_if_idle(self):
        with self._lock:
            self._stop_timer = None
            if self._subs or self._tablet.get("on"):
                return
        self.stop()

    # -- the child -----------------------------------------------------------
    def _ensure_running(self):
        """Call under the lock."""
        if self._proc is not None and self._proc.poll() is None:
            return True
        argv, cwd = self._command_line()
        if not argv:
            return False
        try:
            proc = subprocess.Popen(argv, cwd=cwd, env=_engine_env(), stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, bufsize=1)
        except OSError as e:
            log.warning("sketch engine did not start: %s", e)
            self._status = {"k": "status", "state": "stopped", "detail": _scrub(e)}
            return False
        self._proc = proc
        self._started_at = time.monotonic()
        self._hello = self._status = None
        self._tablet = {"k": "tablet", "on": False}
        self._closing = False
        threading.Thread(target=self._read, args=(proc,), daemon=True).start()
        threading.Thread(target=self._read_err, args=(proc,), daemon=True).start()
        return True

    def _read_err(self, proc):
        try:
            for line in proc.stderr or ():
                self._stderr.append(line.rstrip()[:300])
        except (OSError, ValueError):
            pass

    def _read(self, proc):
        try:
            for raw in proc.stdout or ():
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    self._handle(obj)
        except (OSError, ValueError):
            pass
        self._ended(proc)

    def _handle(self, obj):
        k = obj.get("k")
        if "detail" in obj:
            obj["detail"] = _scrub(obj["detail"])
        if "error" in obj:
            obj["error"] = _scrub(obj["error"])
        rid = obj.get("id")
        if rid is not None and k in ("grabbed", "saved", "error"):
            with self._lock:
                w = self._waiters.pop(rid, None)
            if w:
                w[1].append(obj)
                w[0].set()
            return                      # an answer to one request, not news for every page
        with self._lock:
            if k == "hello":
                self._hello, self._status = obj, None
            elif k == "status":
                self._status = obj
            elif k == "tablet":
                self._tablet = obj
                if not obj.get("on"):
                    self._plan_stop()
            subs = list(self._subs)
        for q in subs:
            self._offer(q, obj)

    def _offer(self, q, obj):
        if obj.get("k") == "h" and q.qsize() > self.HOVER_SHED:
            return
        try:
            q.put_nowait(obj)
        except queue.Full:
            # The page fell far behind. Its backlog is worth less than the
            # present: drop it and tell the page that lines are missing.
            try:
                while True:
                    q.get_nowait()
            except queue.Empty:
                pass
            for line in ({"k": "lag"}, self._hello, self._tablet):
                if line:
                    try:
                        q.put_nowait(line)
                    except queue.Full:
                        break

    def _ended(self, proc):
        code = proc.wait()
        with self._lock:
            if self._proc is not proc:
                return
            self._proc = None
            ran = time.monotonic() - self._started_at
            closing = self._closing
            waiters, self._waiters = self._waiters, {}
            self._hello = None
            self._tablet = {"k": "tablet", "on": False}
            tail = self._stderr[-1] if self._stderr else ""
            self._status = {"k": "status", "state": "stopped",
                            "detail": "" if closing else _scrub(tail or f"the pen engine ended (code {code})")}
            subs = list(self._subs)
            line, tablet = self._status, self._tablet
        for w in waiters.values():
            w[1].append({"k": "error", "detail": "the pen engine ended"})
            w[0].set()
        for q in subs:
            self._offer(q, line)
            self._offer(q, tablet)
        if closing or not subs:
            return
        # Pages still want the pen: start again, with a wait that grows when
        # the child keeps falling over at once.
        self._restart_wait = self.RESTART_MIN if ran > 30 else min(self.RESTART_MAX, self._restart_wait * 2)
        t = threading.Timer(self._restart_wait, self._restart)
        t.daemon = True
        t.start()

    def _restart(self):
        with self._lock:
            if self._subs and not self._closing:
                self._ensure_running()

    def stop(self):
        with self._lock:
            proc, self._closing = self._proc, True
            if self._stop_timer is not None:
                self._stop_timer.cancel()
                self._stop_timer = None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()        # the engine ends its stream on end of input
        except (OSError, ValueError):
            pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()

    # -- commands ------------------------------------------------------------
    def command(self, obj):
        """Send one command line to the engine. False when it is not running."""
        with self._lock:
            proc = self._proc
            if proc is None or proc.poll() is not None or proc.stdin is None:
                return False
            try:
                proc.stdin.write(json.dumps(obj, separators=(",", ":")) + "\n")
                proc.stdin.flush()
                return True
            except (OSError, ValueError):
                return False

    def request(self, obj, timeout=12.0):
        """A command that gets one answer line. Returns that line, or an
        {"k": "error"} line when the engine is down or stays silent."""
        done, box = threading.Event(), []
        with self._lock:
            self._next_id += 1
            rid = self._next_id
            self._waiters[rid] = (done, box)
        if not self.command({**obj, "id": rid}):
            with self._lock:
                self._waiters.pop(rid, None)
            return {"k": "error", "detail": "the pen engine is not running"}
        if not done.wait(timeout):
            with self._lock:
                self._waiters.pop(rid, None)
            return {"k": "error", "detail": "the device did not answer in time"}
        return box[0]

    def set_tablet(self, on, orient=None, fit=None):
        cmd = {"tablet": bool(on)}
        if orient:
            cmd["orient"] = orient
        if fit:
            cmd["fit"] = fit
        with self._lock:
            if on and not self._ensure_running():
                return False
            ok = self.command(cmd)
            if ok and not on:
                # The engine confirms with a line; this covers a child that
                # died between the two.
                self._tablet = {"k": "tablet", "on": False}
                self._plan_stop()
            return ok

    def grab(self, timeout=12.0):
        """The device's screen as PNG bytes. Raises RuntimeError with a
        message for the pane when there is no picture."""
        with self._lock:
            if not self._ensure_running():
                raise RuntimeError("The pen engine is not installed.")
            linked = self._hello is not None
        if not linked:
            # A grab right after the pane opened: give the link a moment.
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline and self._hello is None:
                time.sleep(0.1)
            if self._hello is None:
                raise RuntimeError((self._status or {}).get("detail") or "The Supernote does not answer.")
        os.makedirs(SKETCH_DIR, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=SKETCH_DIR, prefix=".grab-", suffix=".png")
        os.close(fd)
        try:
            res = self.request({"grab": tmp}, timeout=timeout)
            if res.get("k") != "grabbed":
                raise RuntimeError(res.get("detail") or "The screen grab did not work.")
            with open(tmp, "rb") as f:
                data = f.read()
        finally:
            for p in (tmp, tmp + ".part"):
                try:
                    os.remove(p)
                except OSError:
                    pass
        if not data.startswith(b"\x89PNG"):
            raise RuntimeError("The screen grab came back empty.")
        return data, res

    def snapshot(self):
        with self._lock:
            running = self._proc is not None and self._proc.poll() is None
            hello = self._hello or {}
            status = self._status or {}
            return {"engine": self.available(), "running": running,
                    "linked": bool(self._hello), "link": hello.get("transport"),
                    "model": hello.get("model"), "page": hello.get("page"),
                    "state": "linked" if self._hello else status.get("state", "idle" if not running else "starting"),
                    "detail": status.get("detail", ""),
                    "tablet": {k: v for k, v in self._tablet.items() if k != "k"},
                    "subscribers": len(self._subs)}


# What the pane may know about the device. The engine's status also holds the
# device's address; that stays on the server.
_DEVICE_KEYS = ("usb", "wifi", "armed", "link", "model", "battery", "awake", "can_post_events")
# The Supernote apps where a pen stroke is ink. In any other app the pen
# presses buttons, and the pane says so before Alex draws.
DRAWING_APPS = ("com.ratta.supernote.note", "com.ratta.supernote.paint")
_device_cache = {"at": 0.0, "value": None}
_device_lock = threading.Lock()


def device_info(max_age=20.0):
    """Battery, link and wake state from `snpen status`, cached briefly.
    {} when the engine is missing or does not answer."""
    with _device_lock:
        if _device_cache["value"] is not None and time.monotonic() - _device_cache["at"] < max_age:
            return _device_cache["value"]
        d = engine_dir()
        value = {}
        if d:
            try:
                out = subprocess.run([sys.executable, "-m", "snpen", "status", "--json", "--no-arm", "--no-scan"],
                                     cwd=d, env=_engine_env(), capture_output=True, text=True, timeout=8)
                raw = json.loads(out.stdout or "{}")
                value = {k: raw[k] for k in _DEVICE_KEYS if k in raw}
                if raw.get("foreground"):
                    value["drawing_app"] = raw["foreground"] in DRAWING_APPS
            except (OSError, ValueError, subprocess.TimeoutExpired) as e:
                log.info("sketch device status failed: %s", _scrub(e))
        _device_cache["at"], _device_cache["value"] = time.monotonic(), value
        return value


HUB = PenHub()
