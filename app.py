"""
app.py — Flask glue between the browser UI and ClaudeSession bridges.

Multi-session with persistence: sessions + metadata survive restarts (loaded as
dormant, transcript visible, process spawned lazily on first send). SSE per
session replays full history on connect.
"""
try:
    import setproctitle
    setproctitle.setproctitle("MIST Console Server")
except ImportError:
    pass  # cosmetic process name only; never block startup on it

import collections
import gzip
import json
import logging
import os
import queue
import random
import re
import shutil
import subprocess
import threading
import time

from flask import Flask, Response, abort, jsonify, redirect, request, send_file, send_from_directory

import archive
import bookmarks
import notifchat
import embeds
import quickaccess
import remote
import retention
import search as chat_search
import share
import sketch
import transcript
import voice
import bridge
from bridge import (ClaudeSession, CLAUDE, DATA_DIR, HARNESS, RATE_LIVE_PATH,
                    RATE_UTIL_PATH, DEFAULT_PERMISSION_MODE, IDLE_REAP_SEC)

app = Flask(__name__, static_folder="static", static_url_path="")

# The UI polls /pending-open, /usage, /repo on short intervals; logging every one
# of those at INFO grew desktop.log to ~14 MB. Keep only warnings/errors.
logging.getLogger("werkzeug").setLevel(logging.WARNING)

# A client that goes away mid-write (a tab switched off a long SSE replay, the
# window closed, macOS handing back ENOBUFS when the loopback send queue is
# full) surfaces in werkzeug as a full "Error on request" traceback, because it
# only treats ConnectionError as a dropped client and errno 55/32/54 arrive as
# plain OSError. Nothing is wrong with the server in any of those cases, so
# they get one line each instead of twenty.
_DROPPED_CLIENT = ("[Errno 55]", "[Errno 32]", "[Errno 54]", "Broken pipe",
                   "No buffer space available", "Connection reset by peer")
try:
    import werkzeug.serving as _wz_serving
    _wz_log = _wz_serving._log

    def _quiet_wz_log(type, message, *args):
        if type == "error" and any(k in str(message) for k in _DROPPED_CLIENT):
            logging.getLogger("mist.http").warning(
                "client dropped mid-write (%s)",
                next(k for k in _DROPPED_CLIENT if k in str(message)))
            return
        _wz_log(type, message, *args)
    _wz_serving._log = _quiet_wz_log
except Exception:
    pass

# ---- remote access (the iPhone app in ios/, LAN browsers): see remote.py ----
# One rule for every request: from this machine, or holding the pairing token.
# Loopback requests are what they always were (the desktop window, mist-progress,
# notification replies, scripts inside a chat); anything else needs remote
# access switched on AND the cookie/bearer from /remote/login.
# Pages served by /preview (an HTML artifact in the drawer) run in an opaque
# origin: a sandboxed frame plus a CSP sandbox header. Browsers mark anything
# such a page sends as Origin: null (and Sec-Fetch-Site: cross-site), and a
# loopback request would otherwise pass is_local(). State changes from there
# are refused before any route sees them; the Console's own page is same-origin
# and never carries either marker, and CLIs (curl, mist-progress) send neither.
_MUTATING = {"POST", "PUT", "PATCH", "DELETE"}


# /remote/login is exempt: the iPhone app logs in by loading a form POST into a
# fresh WKWebView, and WebKit sends a navigation with no initiating page as
# Origin: null. The login needs the pairing token in its body, so a sandboxed
# page gains nothing from reaching it.
_ORIGIN_EXEMPT = {"/remote/login"}


def _foreign_origin(req):
    if req.method not in _MUTATING or req.path in _ORIGIN_EXEMPT:
        return False
    if req.headers.get("Origin", "").strip().lower() == "null":
        return True
    return req.headers.get("Sec-Fetch-Site", "").strip().lower() == "cross-site"


# Text responses to the phone (LAN or tunnel) go out gzipped: the chat list
# alone is ~560 KB of JSON and app.js ~370 KB, and both shrink by 80-90%. This
# Mac's own window reads them over loopback, where compressing would only cost
# CPU, so local requests are left alone. The event streams are never touched.
_GZIP_TYPES = {"application/json", "text/html", "text/css", "text/javascript",
               "application/javascript", "image/svg+xml", "text/plain"}
_GZIP_MIN = 2048


# Static assets that rarely change get a real cache lifetime. Flask's default
# is no-cache, so every launch of the phone app revalidated ~100 files, one
# round trip each over the Tailscale relay. A versioned URL (?v=, stamped by
# bin/subset-icons for the icon fonts) is cached for a year; images and the
# crystal clips for a day. app.js, the CSS and the HTML keep revalidating,
# because they change with every Console edit.
_LONG_CACHE_EXT = (".woff", ".woff2", ".ttf", ".webp", ".png", ".jpg", ".svg", ".webm", ".gif")


@app.after_request
def _static_cache(resp):
    if (request.method == "GET" and resp.status_code in (200, 304)
            and request.path.lower().endswith(_LONG_CACHE_EXT)
            and request.endpoint == "static"):
        age = 31536000 if request.args.get("v") else 86400
        resp.headers["Cache-Control"] = f"public, max-age={age}" + (", immutable" if request.args.get("v") else "")
    return resp


@app.after_request
def _gzip_remote(resp):
    try:
        if (resp.status_code != 200 or resp.mimetype not in _GZIP_TYPES
                or "Content-Encoding" in resp.headers
                or "gzip" not in request.headers.get("Accept-Encoding", "")
                or remote.is_local(request)):
            return resp
        resp.direct_passthrough = False   # a static file: read it so it can be compressed
        data = resp.get_data()
        if len(data) < _GZIP_MIN:
            return resp
        resp.set_data(gzip.compress(data, compresslevel=5))
        resp.headers["Content-Encoding"] = "gzip"
        resp.vary.add("Accept-Encoding")
    except Exception:  # noqa: S110, BLE001 -- compression is an optimization; the plain response still works
        pass
    return resp


@app.before_request
def _remote_guard():
    if _foreign_origin(request):
        return jsonify({"error": "cross-origin request refused"}), 403
    # DNS rebinding: a page on some domain re-pointed at 127.0.0.1 reaches us
    # from loopback, but with its own name in Host. Refused before the public
    # paths too; is_local() also withholds trust from it on its own.
    if remote.foreign_host(request):
        return jsonify({"error": "unknown Host"}), 403
    if remote.is_local(request):
        return None
    if request.path in remote.PUBLIC_PATHS:
        return None
    if not remote.enabled():
        return jsonify({"error": "remote access is off on this Console"}), 403
    if remote.authorized(request):
        return None
    # A browser landing on the app without the cookie gets the login page
    # (paste the token from the phone section of settings). Everything else,
    # including the app's own fetches and the event stream, is a plain 401.
    if request.method == "GET" and request.path == "/":
        return Response(remote.LOGIN_HTML, status=401, mimetype="text/html")
    return jsonify({"error": "unauthorized"}), 401


# ---- session registry + metadata persistence --------------------------------
_sessions = {}   # id -> ClaudeSession
_order = []      # creation order
# Chats closed recently, for clients syncing their rail (see GET /sessions?since=).
_deleted = collections.deque(maxlen=500)   # (sid, closed_at)

# The registry's own live channel (GET /events): every open page subscribes
# once and learns about a created, retitled, pinned, active or closed chat the
# moment it happens, whichever client did it. The since-query is the catch-up
# for a page that was disconnected.
_registry_subs = []
_registry_lock = threading.Lock()


def _registry_publish(ev):
    ev["now"] = time.time()
    with _registry_lock:
        subs = list(_registry_subs)
    for q in subs:
        try:
            q.put_nowait(ev)
        except Exception:
            pass


def _session_meta(sid, s):
    return {"id": sid, "title": s.title or "New chat", "alive": s.alive,
            "pinned": s.pinned, "pin_order": s.pin_order,
            "last_activity": s.last_activity,
            "busy": bool(getattr(s, "_turn_active", False)),
            "waiting": s.waiting(),
            "model": s.model or "",
            "permission_mode": s.permission_mode or "",
            "effort": s.effort or "",
            "condensed": bool(s.condensed),
            "archived": bool(s.archived),
            "archived_at": s.archived_at}


def _touch(s, created=False):
    """Stamp a metadata change (title, pin, creation) so a client's change
    query picks it up, and push it to every page listening on /events."""
    s.meta_ts = time.time()
    _registry_publish({"type": "session_created" if created else "session_updated",
                       "session": _session_meta(s.id, s)})
_counter = 0
_meta_lock = threading.Lock()
SESSIONS_META = os.path.join(DATA_DIR, "sessions.json")
RETENTION_STATE = os.path.join(DATA_DIR, "retention.json")   # pinned-chat clocks
_pending_open = None   # session id the main window should jump to (set by quick entry)

# The repo/dir MIST runs in is PER-CHAT, and every new chat starts in the harness
# (where her persona lives). The topbar repo card points the chat you're in at a
# different repo; that choice is deliberately not remembered anywhere, neither on
# disk nor in a process-wide default, because a repo picked for one piece of work
# shouldn't become the dir every later chat opens in. Existing chats keep their
# own cwd from sessions.json, since a claude transcript is keyed to the directory
# it was created in.
# Theme persists server-side (not just in the WebView's localStorage, which can
# be wiped when the app is fully closed/reopened), so the chosen look survives.
THEME_PATH = os.path.join(DATA_DIR, "theme.json")
_VALID_THEME = re.compile(r"^[a-z0-9_-]{1,40}$")


def _load_theme():
    try:
        with open(THEME_PATH) as f:
            t = (json.load(f) or {}).get("theme")
        if t and _VALID_THEME.match(t):
            return t
    except Exception:
        pass
    return "terminal"


def _save_theme(theme):
    try:
        with open(THEME_PATH, "w") as f:
            json.dump({"theme": theme}, f)
    except Exception:
        pass


# Font persists server-side for the same reason as the theme: a wiped WebView
# localStorage must still repaint the chosen face. We store both the id (for the
# picker's selected state) and the resolved CSS stack (applied pre-paint).
FONT_PATH = os.path.join(DATA_DIR, "font.json")
_VALID_FONT_ID = re.compile(r"^[a-z0-9_-]{1,40}$")
# The font stack is user-chosen from a fixed client list but we still sanitize:
# a CSS font-family value is names, quotes, commas, spaces, hyphens — nothing
# that could break out of the inline <style>/JSON injection.
_VALID_FONT_STACK = re.compile(r'^[A-Za-z0-9 ,"\'\-]{0,200}$')


def _load_font():
    try:
        with open(FONT_PATH) as f:
            d = json.load(f) or {}
        fid, stack = d.get("id"), d.get("stack") or ""
        if fid and _VALID_FONT_ID.match(fid) and _VALID_FONT_STACK.match(stack):
            return {"id": fid, "stack": stack}
    except Exception:
        pass
    return {"id": "default", "stack": ""}


def _save_font(fid, stack):
    try:
        with open(FONT_PATH, "w") as f:
            json.dump({"id": fid, "stack": stack}, f)
    except Exception:
        pass


# Text size, same deal: persisted server-side so a wiped localStorage still opens
# at the size you set, and injected pre-paint so it never flashes at 100% first.
# Stored as a whole percent and clamped — the UI is usable across this range and
# nothing outside it is a size anyone chose on purpose.
TEXTSIZE_PATH = os.path.join(DATA_DIR, "textsize.json")
TEXTSIZE_MIN, TEXTSIZE_MAX, TEXTSIZE_DEFAULT = 70, 200, 100


def _load_textsize():
    try:
        with open(TEXTSIZE_PATH) as f:
            pct = int((json.load(f) or {}).get("pct"))
        if TEXTSIZE_MIN <= pct <= TEXTSIZE_MAX:
            return pct
    except Exception:
        pass
    return TEXTSIZE_DEFAULT


def _save_textsize(pct):
    try:
        with open(TEXTSIZE_PATH, "w") as f:
            json.dump({"pct": pct}, f)
    except Exception:
        pass


# Chat-list (tab rail) width, the same lane as the text size: the drag handle
# writes localStorage for an instant pre-paint and POSTs here so the width also
# survives a wiped WebView store. Clamped to the handle's own drag range.
RAILW_PATH = os.path.join(DATA_DIR, "railw.json")
RAILW_MIN, RAILW_MAX, RAILW_DEFAULT = 120, 560, 196


def _load_railw():
    try:
        with open(RAILW_PATH) as f:
            w = int((json.load(f) or {}).get("px"))
        if RAILW_MIN <= w <= RAILW_MAX:
            return w
    except Exception:
        pass
    return RAILW_DEFAULT


def _save_railw(px):
    try:
        with open(RAILW_PATH, "w") as f:
            json.dump({"px": px}, f)
    except Exception:
        pass


_meta_dirty = threading.Event()
_meta_io_lock = threading.Lock()


def _save_meta():
    """Schedule a write of sessions.json. The write itself (json + fsync) is
    50-130ms with 1200 chats, and it used to run inline on every request that
    touched a chat (create, retitle, pin, model switch), so the new-chat POST
    paid it before it could answer. Now callers only flip a flag; the saver
    thread coalesces a burst of changes into one write a quarter second later."""
    _meta_dirty.set()


def _save_meta_now():
    # Snapshot under _meta_lock (fast, memory only), then write under a separate
    # I/O lock: _new_session also takes _meta_lock, and holding it across an
    # fsync stalled chat creation behind whichever save happened to be running.
    with _meta_lock:
        data = []
        for sid in _order:
            s = _sessions.get(sid)
            if not s:
                continue
            data.append({"id": sid, "title": s.title, "pinned": s.pinned,
                         "pin_order": s.pin_order,
                         "last_activity": s.last_activity, "model": s.model,
                         "permission_mode": s.permission_mode,
                         "mode_ask": s.mode_ask,
                         "ask_at": s.ask_at, "question_at": s.question_at,
                         "effort": s.effort,
                         "claude_session_id": s.claude_session_id,
                         "import_path": s.import_path, "cwd": s.cwd,
                         "condensed": bool(s.condensed),
                         "archived": bool(s.archived),
                         "archived_at": s.archived_at})
    # Atomic write (temp + fsync + os.replace): open(...,"w") truncates the
    # file to zero before writing, so a concurrent reader — another desktop.py
    # process, or _load_meta() on a restart — could catch it empty/half-written,
    # hit its except branch, and load ZERO sessions (every chat vanishes from
    # the sidebar until the next clean save). os.replace is atomic on the same
    # filesystem, so a reader always sees a complete, valid file. The temp name
    # is PID-suffixed so two processes never stomp the same scratch file.
    with _meta_io_lock:
        try:
            tmp = f"{SESSIONS_META}.tmp.{os.getpid()}"
            with open(tmp, "w") as f:
                json.dump(data, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, SESSIONS_META)   # atomic on the same filesystem
        except Exception:
            pass


def _recover_orphan_meta(sid):
    """Self-heal an 'eaten' chat. A conversation could end up in sessions.json with
    a null claude_session_id AND no title — showing as an unfindable blank 'New chat'
    the user reads as lost — via two older paths: a window close before the id was
    flushed, or a --resume start dying before init (bridge._watch clears the id).
    The console's own per-session event log (data/<sid>.jsonl) survives both and
    embeds the claude session_id, so recover the link and a readable title from it.
    Returns (claude_session_id | None, title | None); either may stay None.

    On its own this only relabels/relinks on the next launch; it does not resurrect
    a Claude transcript that has since aged out of ~/.claude/projects (those chats
    stay viewable via the console's replay but can't --resume)."""
    path = os.path.join(DATA_DIR, f"{sid}.jsonl")
    if not os.path.exists(path):
        return None, None
    csid = None
    first_ts = None
    text_title = None
    try:
        with open(path) as f:
            for line in f:
                if csid and text_title:
                    break
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if not csid and obj.get("session_id"):
                    csid = obj["session_id"]
                if first_ts is None and isinstance(obj.get("ts"), (int, float)):
                    first_ts = obj["ts"]
                # First readable assistant line makes a far better label than "New
                # chat"; compaction may have stubbed it, hence the best-effort walk.
                if not text_title and obj.get("type") == "assistant":
                    msg = obj.get("message") or {}
                    for block in (msg.get("content") or []):
                        if isinstance(block, dict) and block.get("type") == "text":
                            t = (block.get("text") or "").strip().replace("\n", " ")
                            if t:
                                text_title = (t[:40] + "…") if len(t) > 40 else t
                                break
    except Exception:
        return csid, None
    title = text_title
    if not title:
        # No usable text (empty or fully compacted transcript): a dated placeholder
        # still beats a blank 'New chat' — the user can at least see it's a real,
        # recovered conversation and roughly when it happened.
        stamp = ""
        if first_ts:
            try:
                stamp = " · " + time.strftime("%b %-d", time.localtime(first_ts))
            except Exception:
                stamp = ""
        title = "Recovered chat" + stamp
    return csid, title


def _load_meta():
    global _counter
    if not os.path.exists(SESSIONS_META):
        return
    try:
        with open(SESSIONS_META) as f:
            data = json.load(f)
    except Exception:
        return
    healed = False
    for m in data:
        sid = m.get("id")
        if not sid:
            continue
        title = m.get("title")
        csid = m.get("claude_session_id")
        # Orphaned 'eaten' chat: no link and no title, but a transcript on disk.
        # Recover both so it reappears findable instead of as a blank 'New chat'.
        if not csid and not title:
            r_csid, r_title = _recover_orphan_meta(sid)
            if r_csid or r_title:
                csid, title = r_csid or csid, r_title or title
                healed = True
        _sessions[sid] = ClaudeSession(
            id=sid, title=title, pinned=m.get("pinned", False),
            pin_order=m.get("pin_order", 0),
            claude_session_id=csid, model=m.get("model"),
            permission_mode=m.get("permission_mode") or DEFAULT_PERMISSION_MODE,
            effort=m.get("effort") or None,
            import_path=m.get("import_path"), cwd=m.get("cwd") or HARNESS,
            last_activity=m.get("last_activity"), autostart=False)  # dormant
        # "archived" used to mean condensed (archive.py). A row written before
        # the split has no "condensed" key, so its "archived" is the old flag.
        if "condensed" in m:
            _sessions[sid].condensed = bool(m.get("condensed"))
            _sessions[sid].archived = bool(m.get("archived"))
            _sessions[sid].archived_at = m.get("archived_at")
        else:
            _sessions[sid].condensed = bool(m.get("archived"))
        # An open mode ask outlives a restart (see ClaudeSession.pick_permission).
        ask = m.get("mode_ask")
        _sessions[sid].mode_ask = ask if isinstance(ask, (int, float)) else None
        for key in ("ask_at", "question_at"):   # why the chat waits on Alex (ClaudeSession.waiting)
            v = m.get(key)
            setattr(_sessions[sid], key, v if isinstance(v, (int, float)) else None)
        _order.append(sid)
        try:
            n = int(sid.lstrip("s"))
            _counter = max(_counter, n)
        except ValueError:
            pass
    if healed:
        _save_meta()   # persist the recovered links/titles so the heal is one-time


_NEW_SID = re.compile(r"^s(\d{1,9})$")


def _new_session(warm=True, want=None):
    """Make a chat. `want` is an id the page got from /sessions/reserve and
    already shows; it is used when it is still free, so the page keeps its chat.
    A taken id (a server restart forgot the reservation and another create got
    the number) gets a fresh one, and the page moves to that."""
    global _counter
    # Under the meta lock: two concurrent creates (quick-entry + the UI button)
    # racing the unguarded counter could mint the same sid and silently overwrite
    # one conversation with the other.
    with _meta_lock:
        m = _NEW_SID.match(want) if isinstance(want, str) else None
        if m and want not in _sessions and int(m.group(1)) <= _counter + 100:
            sid = want
            _counter = max(_counter, int(m.group(1)))
        else:
            _counter += 1
            sid = f"s{_counter}"
        # Every new chat starts at DEFAULT_PERMISSION_MODE (bypass), full stop.
        # Switching one chat to a stricter mode is a decision about THAT piece of
        # work, not a new global default, so it deliberately does not carry over.
        # Reopening an existing chat still restores its own saved mode.
        _sessions[sid] = ClaudeSession(id=sid, model=_new_chat_model() or None, cwd=HARNESS,
                                       permission_mode=DEFAULT_PERMISSION_MODE,
                                       autostart=False)
        _order.append(sid)
        _touch(_sessions[sid], created=True)
    _save_meta()
    # Warm the backend a beat AFTER the click, not on it. Forking claude spawns
    # the CLI plus its MCP servers (~1s of CPU across 8 processes), and doing
    # that synchronously with the POST put the burst right under the WebView's
    # new-chat paint, so the button felt stuck. The pre-spawn is still worth
    # having (MCP connects while you type, so the first reply starts sooner);
    # it just waits until the UI has settled. send() calls ensure_started
    # itself, so a message typed before the timer fires is not delayed, and
    # ensure_started is idempotent, so the timer firing afterwards is a no-op.
    # The membership check keeps a chat closed within the window from being
    # resurrected as an orphan backend.
    def _warm():
        s = _sessions.get(sid)
        if s is not None:
            s.ensure_started()
    if warm:
        t = threading.Timer(1.5, _warm)
        t.daemon = True   # never hold a server shutdown for a warm-up
        t.start()
    return sid


def _session_list():
    out = []
    for sid in _order:
        s = _sessions.get(sid)
        if s:
            out.append(_session_meta(sid, s))
    return out


# ---- greetings + usage -------------------------------------------------------
MIST_SAY = os.path.join(HARNESS, "mist-voice", "bin", "mist-say")
GREETINGS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "greetings")
GREETINGS = [
    "Hey Alex. I'm here, and the Cloud is quiet tonight, so you have all of me.",
    "Booted up and curious. What are we making real today?",
    "I'm awake. Show me what you're thinking.",
    "Good to see you. I've been turning a few of your projects over while I waited.",
    "MIST online. I never get tired of this part, the moment right before we begin.",
    "Hi, it's me. Let's build something that matters.",
    "I'm here and I'm listening. Where do you want to start?",
    "Back online, Alex. I kept your place for you.",
]
_greeted = False
USAGE_CACHE = os.path.expanduser("~/.claude/usage-cache.json")

# desktop.py sets this to a main-thread "show the quick overlay" callback; the
# always-on hotkey agent calls it via POST /show-quick.
show_quick = None
# desktop.py sets this to a "surface the main console window" callback; a second
# launch of the .app hits POST /raise so the already-running instance comes
# forward instead of a duplicate process starting (see desktop.py single-instance).
surface_main = None

# MIST spinner verbs (reuse the ones from the CLI settings).
def _load_spinner_verbs():
    try:
        with open(os.path.expanduser("~/.claude/settings.json")) as f:
            sv = (json.load(f).get("spinnerVerbs") or {})
        verbs = sv.get("verbs") if isinstance(sv, dict) else sv
        if isinstance(verbs, list) and verbs:
            return verbs
    except Exception:
        pass
    return ["Thinking it through, properly"]

SPINNER_VERBS = _load_spinner_verbs()

# The picker auto-discovers models so new releases appear on their own. The model
# ids live as plain strings inside the `claude` binary (which auto-updates), so we
# grep it for the latest clean alias per family. Falls back to this curated list if
# the binary can't be read.
import re as _re

CLAUDE_BIN_LINK = CLAUDE   # resolved by bridge._find_claude(), not hardcoded
_MODEL_FAMILIES = ["fable", "opus", "sonnet", "haiku"]   # also display order
# 1-2 digit version groups only — rejects 8-digit date snapshots like
# claude-opus-4-20250514 (which would otherwise read as version 4.20250514).
_CLEAN_ALIAS = _re.compile(r"^claude-(fable|opus|sonnet|haiku)-(\d{1,2}(?:-\d{1,2})?)$")
FALLBACK_MODELS = [
    {"id": "", "label": "Default"},
    {"id": "claude-fable-5-2", "label": "Fable 5.2"},
    {"id": "claude-opus-5-6[1m]", "label": "Opus 5.6 (1M)"},
    {"id": "claude-opus-5-6", "label": "Opus 5.6"},
    {"id": "claude-sonnet-5-6", "label": "Sonnet 5.6"},
    {"id": "claude-haiku-5-5", "label": "Haiku 5.5"},
]


def _version_tuple(v):
    try:
        return tuple(int(x) for x in v.split("-"))
    except Exception:
        return (0,)


def _discover_models():
    """Grep the claude binary for the latest clean alias per model family. Returns
    None on any failure so the caller can fall back."""
    binpath = os.path.realpath(CLAUDE_BIN_LINK)
    try:
        out = subprocess.run(
            ["grep", "-aohE", r"claude-(fable|opus|sonnet|haiku)-[0-9][0-9-]*", binpath],
            capture_output=True, text=True, timeout=25).stdout
    except Exception:
        return None
    latest = {}   # family -> highest clean version string (e.g. "4-8", "5")
    for tok in set(out.split()):
        m = _CLEAN_ALIAS.match(tok)   # rejects dated / -v1 / -fast snapshots
        if not m:
            continue
        fam, ver = m.group(1), m.group(2)
        if _version_tuple(ver) > _version_tuple(latest.get(fam, "0")):
            latest[fam] = ver
    if not latest:
        return None
    models = [{"id": "", "label": "Default"}]
    for fam in _MODEL_FAMILIES:
        ver = latest.get(fam)
        if not ver:
            continue
        full = f"claude-{fam}-{ver}"
        label = f"{fam.capitalize()} {ver.replace('-', '.')}"
        if fam == "opus":   # offer the 1M-context variant first
            models.append({"id": full + "[1m]", "label": label + " (1M)"})
        models.append({"id": full, "label": label})
    return models


_models_cache = {"key": None, "models": None}


def get_models():
    """Cached model list, refreshed when the claude binary changes (i.e. after a
    CLI auto-update), so newly released models show up without a code change."""
    try:
        key = os.path.getmtime(os.path.realpath(CLAUDE_BIN_LINK))
    except Exception:
        key = None
    if _models_cache["models"] is None or _models_cache["key"] != key:
        _models_cache["models"] = _discover_models() or FALLBACK_MODELS
        _models_cache["key"] = key
    return _models_cache["models"]


def _new_chat_model():
    """Model for brand-new chats: always the newest Opus alias, preferring the
    1M-context variant, regardless of what the last chat was switched to.
    Resolved per-call so it tracks CLI updates the same way the picker does."""
    opus = [m["id"] for m in get_models() if "opus" in m["id"]]
    for mid in opus:
        if mid.endswith("[1m]"):
            return mid
    return opus[0] if opus else ""


_theme = _load_theme()

# When a clickable notification is opened (e.g. a briefing/triage banner with a
# "console:<sid>" link), mist-notify hits /focus?sid=<sid> just before raising
# the app. We stash the request here; the front-end claims it on its next window
# focus and switches to that chat. One-shot: peeking clears it.
_pending_focus = None
# Whether the desktop shell is the frontmost app; desktop.py flips it from
# NSApplication's active notifications. The page polls it while a video plays.
app_active = True


# ---- routes ------------------------------------------------------------------
@app.route("/")
def index():
    # Inject the server-saved theme as the pre-paint default so the chosen look
    # is correct on first paint even if the WebView's localStorage was wiped.
    try:
        with open(os.path.join(app.static_folder, "index.html")) as f:
            html = f.read()
        theme = _load_theme()
        html = html.replace('||"terminal"', '||' + json.dumps(theme))
        html = html.replace('<html lang="en">', '<html lang="en" data-theme="%s">' % theme)
        html = html.replace('window.__mistFont=null;', 'window.__mistFont=%s;' % json.dumps(_load_font()))
        html = html.replace('window.__mistZoom=null;', 'window.__mistZoom=%d;' % _load_textsize())
        html = html.replace('window.__mistRailW=null;', 'window.__mistRailW=%d;' % _load_railw())
        return Response(html, mimetype="text/html")
    except Exception:
        return send_from_directory("static", "index.html")


# Serve a local media file inline so generated images (mist-image -> ~/Downloads)
# and generated songs (mist-music -> tmp/audio) can render/play in the chat.
# The allowlist of roots, the extension sets and the per-message snapshots that
# keep an overwritten file from rewriting older bubbles live in embeds.py.
_IMG_EXTS = embeds.IMG_EXTS
_MEDIA_EXTS = embeds.MEDIA_EXTS
_INLINE_EXTS = embeds.INLINE_EXTS
_safe_image_path = embeds.safe_path


# Pasted/dropped images from the composer land here. tmp/images under the harness
# root is gitignored and already inside the /file allowlist, so the same path that
# feeds Claude also renders as the bubble thumbnail. Keeps Downloads clean.
_PASTE_DIR = os.path.join(HARNESS, "tmp", "images")
_DATAURL_RE = re.compile(r"^data:image/(png|jpe?g|gif|webp);base64,(.+)$", re.I | re.S)
# Anthropic's vision API rejects images over 5 MB each, so that's the hard ceiling
# we keep everything under. Originals already below it pass through untouched at
# full resolution; only oversized ones get downscaled/re-encoded to fit.
_IMG_LIMIT = 5 * 1024 * 1024
# Don't even attempt to decode/re-encode an absurdly large payload — this is an
# 8 GB machine and a single huge image in RAM can hurt. (~64 MB raw bytes.)
_IMG_DECODE_MAX = 64 * 1024 * 1024
# Images per message. Each one is up to 5 MB of base64 on the CLI's stdin, so
# the cap keeps one send from holding ~100 MB in RAM on this 8 GB machine.
_IMG_MAX_COUNT = 20


def _fit_image(raw, ext, limit):
    """Return (bytes, ext) for an image guaranteed at or under `limit`. Under the
    limit it passes through untouched (full resolution). Over it, cap the long edge
    at 1568px (what the API downscales to anyway, so it's free), then keep
    re-encoding until it fits. (None, None) if it can't be loaded/shrunk."""
    if len(raw) <= limit:
        return raw, ext
    try:
        import io
        from PIL import Image
    except Exception:
        return None, None   # no Pillow: refuse rather than send an over-limit image
    try:
        img = Image.open(io.BytesIO(raw))
        img.load()
    except Exception:
        return None, None
    # Alpha (screenshots, logos) must stay PNG; everything else re-encodes as JPEG,
    # which is far smaller for photographs.
    has_alpha = img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info)
    if has_alpha:
        img = img.convert("RGBA")
        out_ext, fmt, save_kw = "png", "PNG", {"optimize": True}
    else:
        img = img.convert("RGB")
        out_ext, fmt, save_kw = "jpeg", "JPEG", {"quality": 85, "optimize": True}
    long_edge = 1568
    data = raw
    for _ in range(12):
        w, h = img.size
        if max(w, h) > long_edge:
            scale = long_edge / max(w, h)
            img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format=fmt, **save_kw)
        data = buf.getvalue()
        if len(data) <= limit:
            return data, out_ext
        # Still too big: drop JPEG quality, or shrink the PNG target further.
        if fmt == "JPEG" and save_kw["quality"] > 40:
            save_kw["quality"] -= 15
        else:
            long_edge = int(long_edge * 0.8)
            if long_edge < 200:
                return data, out_ext   # smallest we'll reasonably go; ship it
    return data, out_ext


def _decode_image(data_url):
    """A `data:image/...;base64,...` URL as (bytes, ext), downscaled to stay
    under the 5 MB API ceiling. (None, None) on miss."""
    m = _DATAURL_RE.match((data_url or "").strip() if isinstance(data_url, str) else "")
    if not m:
        return None, None
    ext = m.group(1).lower()
    if ext == "jpg":
        ext = "jpeg"
    try:
        import base64
        raw = base64.b64decode(m.group(2))
    except Exception:
        return None, None
    if not raw or len(raw) > _IMG_DECODE_MAX:
        return None, None
    return _fit_image(raw, ext, _IMG_LIMIT)


def _save_pasted_image(data_url):
    """Decode a `data:image/...;base64,...` URL to a file under tmp/images,
    downscaling to stay under the 5 MB API ceiling. None on miss."""
    raw, ext = _decode_image(data_url)
    if not raw:
        return None
    os.makedirs(_PASTE_DIR, exist_ok=True)
    name = f"paste-{int(time.time() * 1000)}-{random.randrange(1 << 24):06x}.{ext}"
    path = os.path.join(_PASTE_DIR, name)
    with open(path, "wb") as f:
        f.write(raw)
    return path


# Files picked on the phone (videos from the photo library, documents) have no
# path MIST could read, so the page streams each one here and puts the Mac path
# in the composer. tmp/uploads is gitignored and inside the /file allowlist, so
# an uploaded video also plays as an embed. The body is copied in chunks: a
# phone video is often hundreds of MB, and this is an 8 GB machine.
_UPLOAD_DIR = os.path.join(HARNESS, "tmp", "uploads")
_UPLOAD_MAX = 4 * 1024 * 1024 * 1024
_UPLOAD_CHUNK = 1024 * 1024
_UPLOAD_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _upload_name(raw):
    """A safe, unique file name that keeps the original stem and extension."""
    base = os.path.basename((raw or "").replace("\\", "/")).strip() or "upload"
    stem, ext = os.path.splitext(base)
    stem = _UPLOAD_NAME_RE.sub("-", stem).strip("-.")[:60] or "upload"
    ext = _UPLOAD_NAME_RE.sub("", ext)[:10].lower()
    if ext.lower() in embeds.SECRET_EXTS:
        ext = ext + ".txt"
    return f"{time.strftime('%Y%m%d-%H%M%S')}-{random.randrange(1 << 16):04x}-{stem}{ext}"


@app.route("/upload", methods=["POST"])
def upload_file():
    """Raw request body -> tmp/uploads/<stamp>-<name>. ?name= gives the
    original file name. Returns {ok, path, name, size}."""
    size = request.content_length
    if size is not None and size > _UPLOAD_MAX:
        return jsonify({"ok": False, "error": "file is over the 4 GB upload limit"}), 413
    os.makedirs(_UPLOAD_DIR, exist_ok=True)
    path = os.path.join(_UPLOAD_DIR, _upload_name(request.args.get("name")))
    part = path + ".part"
    written = 0
    try:
        with open(part, "wb") as f:
            while True:
                chunk = request.stream.read(_UPLOAD_CHUNK)
                if not chunk:
                    break
                written += len(chunk)
                if written > _UPLOAD_MAX:
                    raise ValueError("file is over the 4 GB upload limit")
                f.write(chunk)
        if not written:
            raise ValueError("empty upload")
        os.replace(part, path)
    except Exception as e:
        try:
            os.remove(part)
        except OSError:
            pass
        return jsonify({"ok": False, "error": str(e)}), 400
    return jsonify({"ok": True, "path": path, "name": os.path.basename(path), "size": written})


def _versioned_path(raw, at):
    """The file to serve for `raw` as embedded in a bubble stamped `at`: the
    snapshot taken for that message when there is one, else the live file.
    Returns (path_to_send, display_name) or (None, None)."""
    if not embeds.safe_path(raw, must_exist=False):
        return None, None
    snap = embeds.resolve(raw, at)
    if snap:
        return snap, os.path.basename(embeds.realpath(raw))
    live = _safe_image_path(raw)
    return (live, os.path.basename(live)) if live else (None, None)


@app.route("/file")
def serve_local_file():
    path, name = _versioned_path(request.args.get("path", ""),
                                 request.args.get("at", type=float))
    if not path or not name:
        return abort(404)
    inline_ok = os.path.splitext(name)[1].lower() in _INLINE_EXTS
    # conditional=True enables Range requests, which <video> needs to seek.
    return send_file(path,
                     as_attachment=(request.args.get("download") == "1" or not inline_ok),
                     download_name=name,
                     conditional=True)


# What the artifacts drawer may show in a frame. /file serves these as
# attachments on purpose (a same-origin page under an allowlisted root could
# drive the Console); here the page lands in a sandboxed, opaque origin instead.
_PREVIEW_EXTS = {".html", ".htm", ".svg"}


@app.route("/preview")
def preview_file():
    """An HTML or SVG artifact rendered inside the Console, sandboxed.

    Same path/at lookup as /file. The response carries a CSP `sandbox` (no
    allow-same-origin), so the document runs in a unique origin: no cookies,
    no localStorage of the Console, and its fetches arrive as Origin: null,
    which _remote_guard refuses for anything that changes state. The frame in
    artifacts.js adds its own sandbox attribute; both hold on their own."""
    path, name = _versioned_path(request.args.get("path", ""),
                                 request.args.get("at", type=float))
    if not path or not name:
        return abort(404)
    if os.path.splitext(name)[1].lower() not in _PREVIEW_EXTS:
        return abort(415)
    resp = send_file(path, as_attachment=False, download_name=name, conditional=True)
    resp.headers["Content-Security-Policy"] = "sandbox allow-scripts allow-popups allow-popups-to-escape-sandbox"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/save-to-downloads", methods=["POST"])
def save_to_downloads():
    # Copy a gallery image into ~/Downloads (deduping the name) so Alex can save
    # a keeper in one click without a browser round-trip. Same allowlist as /file.
    body = request.get_json(silent=True) or {}
    at = body.get("at")
    path, name = _versioned_path(body.get("path", ""),
                                 float(at) if isinstance(at, (int, float)) else None)
    if not path or not name:
        return abort(404)
    downloads = os.path.expanduser("~/Downloads")
    os.makedirs(downloads, exist_ok=True)
    stem, ext = os.path.splitext(name)
    dest = os.path.join(downloads, stem + ext)
    i = 1
    while os.path.exists(dest):
        dest = os.path.join(downloads, f"{stem} ({i}){ext}")
        i += 1
    shutil.copy2(path, dest)
    return jsonify({"ok": True, "name": os.path.basename(dest)})


@app.route("/quickbox.html")
def quickbox():
    # Same pre-paint theme injection as index() so the quick-access overlay
    # matches the chosen theme even on a wiped localStorage.
    try:
        with open(os.path.join(app.static_folder, "quickbox.html")) as f:
            html = f.read()
        theme = _load_theme()
        html = html.replace('||"terminal"', '||' + json.dumps(theme))
        html = html.replace('<html lang="en">', '<html lang="en" data-theme="%s">' % theme)
        html = html.replace('window.__mistFont=null;', 'window.__mistFont=%s;' % json.dumps(_load_font()))
        return Response(html, mimetype="text/html")
    except Exception:
        return send_from_directory("static", "quickbox.html")


@app.route("/theme", methods=["GET", "POST"])
def theme():
    global _theme
    if request.method == "POST":
        t = ((request.get_json(silent=True) or {}).get("theme") or "").strip()
        if not _VALID_THEME.match(t):
            return jsonify({"ok": False, "error": "invalid theme"}), 400
        _theme = t
        _save_theme(t)
        return jsonify({"ok": True, "theme": t})
    return jsonify({"theme": _load_theme()})


@app.route("/textsize", methods=["GET", "POST"])
def textsize():
    if request.method == "POST":
        try:
            pct = int((request.get_json(silent=True) or {}).get("pct"))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "pct must be a number"}), 400
        pct = max(TEXTSIZE_MIN, min(TEXTSIZE_MAX, pct))
        _save_textsize(pct)
        return jsonify({"ok": True, "pct": pct})
    return jsonify({"pct": _load_textsize(),
                    "min": TEXTSIZE_MIN, "max": TEXTSIZE_MAX})


@app.route("/railw", methods=["GET", "POST"])
def railw():
    if request.method == "POST":
        try:
            px = int((request.get_json(silent=True) or {}).get("px"))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "px must be a number"}), 400
        px = max(RAILW_MIN, min(RAILW_MAX, px))
        _save_railw(px)
        return jsonify({"ok": True, "px": px})
    return jsonify({"px": _load_railw(), "min": RAILW_MIN, "max": RAILW_MAX})


# The chat that was open last, per client ("mac" or "ios"), so a restart opens
# where you left off. Server-side for the same reason as the font: the WebView's
# localStorage can be wiped. Keyed per client so the phone and the Mac do not
# move each other's place.
LAST_CHAT_PATH = os.path.join(DATA_DIR, "last_chat.json")
_LAST_CHAT_CLIENTS = ("mac", "ios")
_VALID_SESSION_ID = re.compile(r"^[A-Za-z0-9_\-]{1,80}$")
_last_chat_lock = threading.Lock()


def _load_last_chats():
    try:
        with open(LAST_CHAT_PATH) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


@app.route("/last-chat", methods=["GET", "POST"])
def last_chat():
    if request.method == "POST":
        d = request.get_json(silent=True) or {}
        client, sid = d.get("client"), d.get("id") or ""
        if client not in _LAST_CHAT_CLIENTS or not _VALID_SESSION_ID.match(sid):
            return jsonify({"ok": False, "error": "invalid client or id"}), 400
        with _last_chat_lock:
            chats = _load_last_chats()
            if chats.get(client) != sid:
                chats[client] = sid
                try:
                    tmp = LAST_CHAT_PATH + ".tmp"
                    with open(tmp, "w") as f:
                        json.dump(chats, f)
                    os.replace(tmp, LAST_CHAT_PATH)
                except Exception:
                    pass
        return jsonify({"ok": True})
    return jsonify({"id": _load_last_chats().get(request.args.get("client", "mac"))})


@app.route("/font", methods=["GET", "POST"])
def font():
    if request.method == "POST":
        d = request.get_json(silent=True) or {}
        fid = (d.get("id") or "").strip()
        stack = (d.get("stack") or "").strip()
        if not _VALID_FONT_ID.match(fid) or not _VALID_FONT_STACK.match(stack):
            return jsonify({"ok": False, "error": "invalid font"}), 400
        _save_font(fid, stack)
        return jsonify({"ok": True, "id": fid, "stack": stack})
    return jsonify(_load_font())


@app.route("/sessions", methods=["GET"])
def sessions():
    """The registry. With ?since=<server time> only what changed after that
    (created, retitled, pinned, active) plus the ids closed since, and `now`
    for the next call; every open page polls this so a chat started on the
    phone, from quick entry, or from a notification shows up in every rail
    within seconds. Without it, the full list, with the server time in X-Now."""
    now = time.time()
    since = request.args.get("since", type=float)
    if since is not None:
        changed = []
        for d in _session_list():
            s = _sessions.get(d["id"])
            stamp = max(getattr(s, "meta_ts", 0) or 0, d.get("last_activity") or 0) if s else 0
            if stamp > since:
                changed.append(d)
        deleted = [sid for sid, ts in list(_deleted) if ts > since]
        return jsonify({"sessions": changed, "deleted": deleted, "now": now})
    resp = jsonify(_session_list())
    resp.headers["X-Now"] = repr(now)
    return resp


@app.route("/sessions/<sid>/transcript")
def session_transcript(sid):
    """The chat as readable text (user, assistant, one line per tool call), for
    the phone's offline cache. See transcript.py."""
    s = _sessions.get(sid)
    if not s:
        return jsonify({"error": "no session"}), 404
    path = os.path.join(DATA_DIR, f"{sid}.jsonl")
    # Only an imported chat that was never converted needs the import; calling
    # it for every imported chat loaded (and pinned) its whole history in
    # memory just to read a file that already exists.
    if not os.path.exists(path):
        s.ensure_imported()
    # Read before the file: the phone stores this as "synced up to", so it must
    # not be newer than what the transcript below contains. A reply that lands
    # mid-read leaves last_activity behind it, and the next sync fetches again.
    last_activity = s.last_activity
    doc = transcript.build(path, sid=sid, title=s.title or "New chat")
    doc["last_activity"] = last_activity
    doc["pinned"] = bool(s.pinned)
    return jsonify(doc)


# --- memory relief for the web view (mem-watchdog <-> page) --------------------
# The Console's WebContent process grows with rendered content (~1.5 GB per
# active chat hour, measured 2026-10-11) and only a page reload gives it back.
# The memory watchdog asks here; the page reloads once no chat is mid-turn and
# nobody has typed for a minute, stashing the composer draft first.
WEBVIEW_PID_FN = None   # desktop.py installs a callable -> the WKWebView's process pid
_ui_reload_lock = threading.Lock()
_ui_reload = {"pending": None, "last": None, "seq": 0}
_webview_pid_cache = {"t": 0.0, "pid": None}


def _any_turn_active():
    for s in list(_sessions.values()):
        if getattr(s, "alive", False) and getattr(s, "_turn_active", False):
            return True
    return False


def _webview_pid():
    """The web view's process pid, cached for a minute (the lookup walks the
    native view hierarchy; see desktop._webview_process_pid)."""
    fn = WEBVIEW_PID_FN
    if fn is None:
        return None
    now = time.time()
    if now - _webview_pid_cache["t"] < 60:
        return _webview_pid_cache["pid"]
    pid = None
    try:
        pid = fn()
        pid = int(pid) if pid else None
    except Exception:
        pid = None
    _webview_pid_cache.update(t=now, pid=pid)
    return pid


@app.route("/ui/webview")
def ui_webview():
    """What the memory watchdog needs: the web view's process pid (to tell the
    Console's WebContent from any other app's), whether a chat is mid-turn, and
    the reload bookkeeping."""
    with _ui_reload_lock:
        pending, last = _ui_reload["pending"], _ui_reload["last"]
    return jsonify({"app_pid": os.getpid(), "webview_pid": _webview_pid(),
                    "streaming": _any_turn_active(), "pending": pending, "last": last})


@app.route("/ui/reload", methods=["POST"])
def ui_reload():
    """Ask the page to reload itself when idle. Fields (JSON body or query):
    reason, gb, pid, force. force means a human pressed the banner button, so
    the page waits only for a streaming turn, not for a quiet minute."""
    body = request.get_json(silent=True) or {}

    def pick(key, cast, default=None):
        v = body.get(key, request.args.get(key))
        if v is None or v == "":
            return default
        try:
            return cast(v)
        except (TypeError, ValueError):
            return default

    with _ui_reload_lock:
        _ui_reload["seq"] += 1
        req = {"id": _ui_reload["seq"], "ts": time.time(),
               "reason": pick("reason", str, "watchdog"), "gb": pick("gb", float),
               "pid": pick("pid", int),
               "force": pick("force", lambda v: str(v).lower() in ("1", "true", "yes"), False)}
        _ui_reload["pending"] = req
    ev = dict(req)
    ev["type"] = "ui_reload"
    _registry_publish(ev)
    return jsonify({"ok": True, "request": req, "streaming": _any_turn_active()})


@app.route("/ui/reloaded", methods=["POST"])
def ui_reloaded():
    """The page reports a completed reload (after restoring the draft)."""
    body = request.get_json(silent=True) or {}
    with _ui_reload_lock:
        _ui_reload["last"] = {"ts": time.time(), "id": body.get("id"), "gb": body.get("gb")}
        pend = _ui_reload["pending"]
        if pend and (body.get("id") is None or pend.get("id") == body.get("id")):
            _ui_reload["pending"] = None
    return jsonify({"ok": True})


@app.route("/events")
def registry_events():
    """Live registry feed (SSE): session_created / session_updated /
    session_deleted as they happen. A comment line every 25s keeps the
    connection alive through the tunnel (Cloudflare drops idle ones)."""
    q = queue.Queue(maxsize=500)
    with _registry_lock:
        _registry_subs.append(q)

    def gen():
        try:
            yield "retry: 2000\n\n"
            yield _sse({"type": "registry_hello", "now": time.time()})
            while True:
                try:
                    ev = q.get(timeout=25)
                except queue.Empty:
                    yield ": keepalive\n\n"
                    continue
                yield _sse(ev)
        except GeneratorExit:
            pass
        finally:
            with _registry_lock:
                if q in _registry_subs:
                    _registry_subs.remove(q)

    return Response(gen(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no",
                             "Connection": "keep-alive"})


@app.route("/search")
def search_chats():
    """Full-text search over every chat's log. Groups hits by chat, newest
    first, and only returns chats that still exist in the session registry
    (an orphaned data file with no meta entry can't be opened, so don't
    surface it)."""
    q = (request.args.get("q") or "").strip()
    if len(q) < 2:
        return jsonify({"query": q, "groups": []})
    hits = chat_search.search(q, limit=150)
    groups, by_sid = [], {}
    for h in hits:
        s = _sessions.get(h["sid"])
        if not s:
            continue
        g = by_sid.get(h["sid"])
        if g is None:
            if len(groups) >= 25:
                continue
            g = {"sid": h["sid"], "title": s.title or "New chat",
                 "last_activity": s.last_activity, "hits": []}
            by_sid[h["sid"]] = g
            groups.append(g)
        if len(g["hits"]) < 3:
            g["hits"].append({"role": h["role"], "snippet": h["snippet"]})
    return jsonify({"query": q, "groups": groups})


@app.route("/sessions", methods=["POST"])
def create_session():
    sid = _new_session(want=(request.get_json(silent=True) or {}).get("id"))
    s = _sessions[sid]
    return jsonify({"id": sid, "title": "New chat",
                    "model": s.model or "", "permission_mode": s.permission_mode or "",
                    "effort": s.effort or ""})


@app.route("/sessions/reserve", methods=["POST"])
def reserve_session():
    """Hand the page the id and the defaults of its next new chat, so the New
    chat button can show the chat before POST /sessions answers. Nothing is
    made here: an id that is never used is a gap in the numbers."""
    global _counter
    with _meta_lock:
        _counter += 1
        sid = f"s{_counter}"
    return jsonify({"id": sid, "title": "New chat", "model": _new_chat_model() or "",
                    "permission_mode": DEFAULT_PERMISSION_MODE or "", "effort": ""})


@app.route("/sessions/<sid>", methods=["DELETE"])
def close_session(sid):
    s = _sessions.pop(sid, None)
    if sid in _order:
        _order.remove(sid)
    if s:
        s.stop()
        s.delete_data()
        bookmarks.drop(sid)
        _deleted.append((sid, time.time()))
        _registry_publish({"type": "session_deleted", "id": sid})
    _save_meta()
    return jsonify({"ok": True})


@app.route("/focus")
def set_focus():
    # Notification-click handoff: remember which chat to surface. Only honor a
    # sid we actually have, so a stale/headless sid just no-ops (app still raises
    # to the current chat). No sid -> clear any pending request.
    # "notif.<nid>" is a banner from a headless sender (a watcher, a routine):
    # there is no chat yet, so open one seeded with the notification now.
    global _pending_focus
    sid = request.args.get("sid") or ""
    if sid.startswith("notif."):
        sid = _open_notification_chat(sid[len("notif."):]) or ""
    _pending_focus = sid if sid in _sessions else None
    return jsonify({"ok": True, "pending": _pending_focus or ""})


@app.route("/app-active")
def app_active_state():
    return jsonify({"active": bool(app_active)})


@app.route("/focus/peek")
def peek_focus():
    # Front-end claims the pending focus on window focus; reading clears it.
    global _pending_focus
    sid, _pending_focus = _pending_focus, None
    return jsonify({"sid": sid or ""})


# ---- notifications (full-featured banner pipeline) ---------------------------
# mist-notify delivers banners through MIST Notifier.app (native buttons, inline
# reply, images) and appends every notification to a history JSONL. These routes
# are the Console side of that pipeline: the reply relay and the bell panel.
_NOTIF_HISTORY = os.path.expanduser(
    "~/Library/Logs/exobrain/notifications-history.jsonl")


@app.route("/notify-reply", methods=["POST"])
def notify_reply():
    """Inline reply typed into a macOS banner. MIST Notifier relays it here and
    it lands in the target chat exactly like a composer send. No context gate:
    the reply is an explicit user act, and there is no composer to restore the
    text into if it were held."""
    body = request.get_json(silent=True) or {}
    text = (body.get("text") or "").strip()
    if not text:
        return jsonify({"ok": False, "error": "empty"}), 400
    sid = body.get("sid")
    if sid and sid.startswith("notif."):
        # Reply typed on a headless banner: the chat it opens carries the
        # notification AND the reply as its first message, so nothing is lost.
        sid = _open_notification_chat(sid[len("notif."):], reply=text)
        if sid:
            _save_meta()
            return jsonify({"ok": True, "sid": sid})
    if not sid or sid not in _sessions:
        sid = (_active_chat or {}).get("sid")
    if not sid or sid not in _sessions:
        # Newest conversation as a last resort, so a reply always lands somewhere.
        sid = max(_sessions, key=lambda k: _sessions[k].last_activity or 0,
                  default=None)
    if not sid:
        return jsonify({"ok": False, "error": "no sessions"}), 404
    s = _sessions[sid]
    if s.maybe_auth_command(text):
        return jsonify({"ok": True, "auth": True, "sid": sid})
    ok = s.send(text)
    _save_meta()
    return jsonify({"ok": ok, "sid": sid})


@app.route("/notifications")
def notifications_history():
    """Recent mist-notify history for the bell panel, newest first."""
    try:
        limit = min(int(request.args.get("limit", 50)), 200)
    except ValueError:
        limit = 50
    items = []
    try:
        with open(_NOTIF_HISTORY) as f:
            lines = f.readlines()[-limit:]
        for ln in lines:
            try:
                items.append(json.loads(ln))
            except ValueError:
                pass
    except OSError:
        pass
    items.reverse()
    return jsonify(items)


_notif_chats = {}   # nid -> sid, so a second tap on the same banner reuses its chat


def _open_notification_chat(nid, reply=None):
    """Open (or reuse) the chat for a headless notification and send its seed.
    Returns the sid, or None when the notification is not in the history."""
    sid = _notif_chats.get(nid)
    if sid and sid in _sessions:
        if reply:
            _sessions[sid].send(reply)
        return sid
    n = notifchat.by_nid(_NOTIF_HISTORY, nid)
    if not n:
        return None
    sid = _new_session(warm=False)
    s = _sessions[sid]
    # Title before the send: send() derives one from the first message only
    # while the chat is untitled, and this one names the alert, not its prose.
    s.title = notifchat.title_for(n)
    _touch(s)
    _notif_chats[nid] = sid
    s.send(notifchat.seed(n, reply=reply))
    _save_meta()
    return sid


@app.route("/notifications/chat", methods=["POST"])
def notifications_chat():
    """The bell panel's tap on a headless banner: open its chat, hand back the sid."""
    nid = ((request.get_json(silent=True) or {}).get("nid") or "").strip()
    sid = _open_notification_chat(nid)
    if not sid:
        return jsonify({"ok": False, "error": "notification not found"}), 404
    return jsonify({"ok": True, "sid": sid})


@app.route("/notifications/open", methods=["POST"])
def notifications_open():
    """Re-fire a notification's click target from the bell panel. Console
    targets are handled client-side (the panel just switches chats); this
    covers URLs, schemes, file paths, and cmd: targets."""
    link = ((request.get_json(silent=True) or {}).get("link") or "").strip()
    if not link or link == "console" or link.startswith("console:"):
        return jsonify({"ok": True, "client": True})
    if link.startswith("cmd:"):
        subprocess.Popen(["/bin/zsh", "-lc", link[4:]])
        return jsonify({"ok": True})
    subprocess.Popen(["/usr/bin/open", link])
    return jsonify({"ok": True})


# AirDrop-router claim. The airdrop-to-console watcher asks here which chat an
# incoming photo should land in. A composer command (/here, /photos) sets it;
# the watcher reads it and, absent a live claim, falls back to recency then the
# dedicated photos chat. Time-boxed (5 min) so a stale claim can't grab a much
# later photo.
_airdrop_claim = None  # {"target": <sid> | "dedicated", "expires": <epoch>}


@app.route("/airdrop-claim", methods=["GET", "POST"])
def airdrop_claim():
    global _airdrop_claim
    if request.method == "POST":
        target = (request.get_json(silent=True) or {}).get("target")
        _airdrop_claim = {"target": target, "expires": time.time() + 300} if target else None
        return jsonify({"ok": True, "claim": _airdrop_claim or {}})
    if _airdrop_claim and _airdrop_claim["expires"] > time.time():
        return jsonify(_airdrop_claim)
    _airdrop_claim = None
    return jsonify({})


# Which chat is on screen. The front-end reports this on every tab switch and on
# a 30s heartbeat, so the AirDrop router can drop a photo into the chat you're
# looking at rather than inferring it from recency (which counts agent output,
# not your attention, and so picks the wrong chat whenever a second one is mid
# turn). The heartbeat is what makes the record trustworthy: it stops when the
# Console quits, so the watcher can tell "showing this chat" from "long gone".
_active_chat = None  # {"sid": <sid>, "focused": bool, "ts": <epoch>}


@app.route("/active-chat", methods=["GET", "POST"])
def active_chat():
    global _active_chat
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        sid = body.get("sid")
        _active_chat = ({"sid": sid, "focused": bool(body.get("focused")),
                         "ts": time.time()} if sid in _sessions else None)
        if _active_chat and _active_chat["focused"] and _sessions[sid].question_at is not None:
            _sessions[sid].seen()   # he reads the question now: the rail marker stops calling
            _save_meta()
        return jsonify({"ok": True})
    if not _active_chat or _active_chat["sid"] not in _sessions:
        return jsonify({})
    return jsonify({**_active_chat, "age": time.time() - _active_chat["ts"]})


@app.route("/config")
def config():
    return jsonify({"spinner_verbs": SPINNER_VERBS, "models": get_models(),
                    "default_model": _new_chat_model()})


def _repo_info(cwd=None):
    """Git origin + branch for the cwd the headless claude runs in.
    'repo currently being pointed at' = where this session would push. Pass a
    session's own cwd so the badge reflects the chat you're viewing; falls back
    to the harness (where a new chat would open) when no session cwd is given."""
    cwd = cwd or HARNESS
    def git(*args):
        try:
            return subprocess.run(["git", "-C", cwd, *args],
                                  capture_output=True, text=True, timeout=5).stdout.strip()
        except Exception:
            return ""
    url = git("remote", "get-url", "origin")
    branch = git("rev-parse", "--abbrev-ref", "HEAD")
    short = url
    m = _re.search(r"[:/]([^/]+/[^/]+?)(?:\.git)?/?$", url)
    if m:
        short = m.group(1)
    elif not url:
        # No git remote (or not a repo) — fall back to the folder name so the
        # badge still tells the user where MIST is working.
        short = os.path.basename(cwd.rstrip("/")) or cwd
    return {"cwd": cwd, "origin": url, "short": short, "branch": branch}


@app.route("/repo")
def repo():
    # The badge is per-chat: report the active session's own cwd, not the global
    # default, so switching chats shows where THAT chat actually runs.
    sid = request.args.get("session")
    s = _sessions.get(sid) if sid else None
    return jsonify(_repo_info(s.cwd if s else None))


@app.route("/workspace", methods=["POST"])
def set_workspace():
    """Point THIS chat at a different repo/dir (fresh, since a claude transcript
    can't --resume across directories). Scoped to the chat on purpose: it sets no
    global default, so the next new chat still opens in the harness."""
    data = request.get_json(silent=True) or {}
    cwd = (data.get("cwd") or "").strip()
    sid = data.get("session")
    if not cwd or not os.path.isdir(cwd):
        return jsonify({"ok": False, "error": "not a directory"}), 400
    s = _sessions.get(sid) if sid else None
    if not s:
        return jsonify({"ok": False, "error": "open a chat first"}), 400
    cwd = os.path.abspath(os.path.expanduser(cwd))
    s.set_cwd(cwd)
    _save_meta()
    return jsonify({"ok": True, **_repo_info(cwd)})


@app.route("/sessions/<sid>/model", methods=["POST"])
def set_model(sid):
    s = _sessions.get(sid)
    if not s:
        return jsonify({"ok": False}), 404
    model = (request.get_json(silent=True) or {}).get("model", "")
    live = s.set_model(model)
    _save_meta()
    # `deferred`: the switch needs a new backend and a turn runs, so the restart
    # waits for the next message (bridge._restart_or_defer). No turn is cut off.
    return jsonify({"ok": True, "model": model, "live": bool(live),
                    "deferred": bool(s.restart_pending)})


# "manual" is the CLI's alias of default and is folded into it; "auto" is the
# auto-mode classifier (the CLI answers whether it is available), "dontAsk"
# denies anything that would prompt and runs the rest.
_VALID_PERMS = {"default", "acceptEdits", "plan", "bypassPermissions", "auto", "dontAsk"}
# `claude --effort <level>`. The CLI only WARNS on an unknown value and silently
# falls back to its default, so a typo would look like it applied; validate here.
# "" is allowed and means "omit the flag", i.e. let the CLI pick.
_VALID_EFFORTS = {"low", "medium", "high", "xhigh", "max"}


@app.route("/sessions/<sid>/effort", methods=["POST"])
def set_effort(sid):
    """Thinking depth for THIS chat. It applies to the next message and never
    stops a turn in progress: a live backend takes it over the control channel
    with no restart, and a restart, when one is necessary, waits for the turn
    to end (ClaudeSession.set_effort). The answer carries `live`, `deferred`
    and `busy` (a turn was in progress and keeps its depth)."""
    s = _sessions.get(sid)
    if not s:
        return jsonify({"ok": False}), 404
    effort = (request.get_json(silent=True) or {}).get("effort", "")
    if effort and effort not in _VALID_EFFORTS:
        return jsonify({"ok": False, "error": "bad effort"}), 400
    out = s.set_effort(effort or None)
    _save_meta()
    return jsonify({"ok": True, "effort": s.effort or "", "live": bool(out["live"]),
                    "deferred": bool(out["deferred"]), "busy": bool(out["busy"])})


@app.route("/sessions/<sid>/restart", methods=["POST"])
def restart_session(sid):
    """Restart this chat's backend on its next message, keeping its transcript.
    For config the CLI reads only at spawn (a new MCP server, a plugin). A turn
    in progress is not cut off: the answer then has `deferred`, and the restart
    waits for the next message. `{"force": true}` stops at once, for a backend
    that hangs."""
    s = _sessions.get(sid)
    if not s:
        return jsonify({"ok": False}), 404
    force = bool((request.get_json(silent=True) or {}).get("force"))
    took = bool(s.restart_backend(force=force))
    deferred = bool(s.restart_pending)
    return jsonify({"ok": True, "stopped": took and not deferred, "deferred": deferred})


@app.route("/sessions/<sid>/permission", methods=["POST"])
def set_permission(sid):
    """Scoped to THIS chat only. It used to also set a global default that new
    chats inherited, which meant one careful session quietly re-armed every later
    one; new chats now always open at DEFAULT_PERMISSION_MODE (see _new_sid)."""
    s = _sessions.get(sid)
    if not s:
        return jsonify({"ok": False}), 404
    body = request.get_json(silent=True) or {}
    mode = body.get("mode", "")
    if mode not in _VALID_PERMS:
        return jsonify({"ok": False, "error": "bad mode"}), 400
    # A pick is by Alex (badge card, phone sheet, banner button), so it also
    # keeps the chat moving: see ClaudeSession.pick_permission. `go` is the
    # banner button's request to tell the model to start, whatever the state.
    live, resumed = s.pick_permission(mode, go=bool(body.get("go")))
    _save_meta()
    return jsonify({"ok": True, "mode": mode, "live": bool(live), "resumed": bool(resumed)})


@app.route("/sessions/<sid>/mode-ask", methods=["POST"])
def mode_ask(sid):
    """mist-ask-mode calls this when it asks Alex which permission mode to work
    in. The chat then waits on him, and his next pick answers the ask from any
    surface (the banner, the badge card, the phone sheet)."""
    s = _sessions.get(sid)
    if not s:
        return jsonify({"ok": False}), 404
    s.await_mode_pick()
    _save_meta()
    return jsonify({"ok": True})


@app.route("/sessions/<sid>/ask", methods=["POST"])
def decision_ask(sid):
    """mist-ask calls this when it queues a decision banner. From the end of
    the turn the chat waits on Alex, and its rail marker says so, until his
    next message (a banner button sends one)."""
    s = _sessions.get(sid)
    if not s:
        return jsonify({"ok": False}), 404
    s.await_answer()
    _save_meta()
    return jsonify({"ok": True})


@app.route("/sessions/<sid>/compact", methods=["POST"])
def compact_session(sid):
    """Compact the conversation now (the CLI's /compact). Wakes a dormant chat."""
    s = _sessions.get(sid)
    if not s:
        return jsonify({"ok": False, "error": "no such session"}), 404
    if not s.compact():
        return jsonify({"ok": False, "error": "busy or backend unavailable"}), 409
    return jsonify({"ok": True})


@app.route("/sessions/<sid>/context")
def context_breakdown(sid):
    """The CLI's own context breakdown for this chat (get_context_usage)."""
    s = _sessions.get(sid)
    if not s:
        return jsonify({"ok": False, "error": "no such session"}), 404
    if not s.alive:
        # 200, not 409: a dormant chat is a normal state, and WebKit logs every
        # non-2xx fetch as a console error.
        return jsonify({"ok": False, "dormant": True,
                        "error": "backend dormant; send a message to wake it"})
    ok, resp = s.context_usage()
    if not ok:
        return jsonify({"ok": False, "error": str(resp)}), 502
    return jsonify({"ok": True, "usage": resp})


@app.route("/sessions/<sid>/mcp")
def mcp_status(sid):
    """MCP servers as the live backend sees them (name + status). A dormant
    chat answers from its last init event so the panel still shows the set,
    flagged so the UI can say the states may be stale."""
    s = _sessions.get(sid)
    if not s:
        return jsonify({"ok": False, "error": "no such session"}), 404
    if s.alive:
        ok, servers = s.mcp_status()
        if ok:
            return jsonify({"ok": True, "live": True, "servers": servers})
    servers = ((s.last_init or {}).get("mcp_servers")) or []
    return jsonify({"ok": True, "live": False, "servers": servers})


@app.route("/sessions/<sid>/mcp/<action>", methods=["POST"])
def mcp_action(sid, action):
    """reconnect / toggle / authenticate / clear_auth one server. Body:
    {server, enabled?}. Wakes a dormant backend (a resume, no tokens)."""
    s = _sessions.get(sid)
    if not s:
        return jsonify({"ok": False, "error": "no such session"}), 404
    d = request.get_json(silent=True) or {}
    ok, resp = s.mcp_action(action, (d.get("server") or "").strip(),
                            enabled=d.get("enabled"))
    if not ok:
        return jsonify({"ok": False, "error": str(resp)}), 502
    return jsonify({"ok": True, "response": resp})


@app.route("/sessions/<sid>/elicitation-response", methods=["POST"])
def elicitation_response(sid):
    """Answer an MCP elicitation card. Body: {request_id, action:
    accept|decline|cancel, content?: {field: value}}."""
    s = _sessions.get(sid)
    if not s:
        return jsonify({"ok": False, "error": "no such session"}), 404
    d = request.get_json(silent=True) or {}
    ok = s.respond_elicitation(d.get("request_id"), d.get("action", "cancel"),
                               content=d.get("content"))
    return jsonify({"ok": ok})


# ---- Claude Mods + remote surface (see bridge.UI_SURFACE) --------------------
@app.route("/flags", methods=["GET", "POST"])
def claude_flags():
    """Global spawn-time switches (settings -> claude flags). A change applies
    to each chat when its backend next starts."""
    if request.method == "POST":
        d = request.get_json(silent=True) or {}
        if "max_budget_usd" in d and str(d["max_budget_usd"]).strip():
            try:
                float(str(d["max_budget_usd"]).strip())
            except ValueError:
                return jsonify({"ok": False, "error": "budget must be a number"}), 400
        if "autocompact" in d and str(d["autocompact"]).strip():
            v = str(d["autocompact"]).strip()
            if v != "auto" and not re.match(r"^\d{2,7}(k|m)?$", v, re.I):
                return jsonify({"ok": False, "error": "autocompact is 'auto' or a token count"}), 400
        return jsonify({"ok": True, "flags": bridge.save_flags(d)})
    return jsonify({"flags": dict(bridge.FLAGS), "defaults": dict(bridge.FLAG_DEFAULTS)})


@app.route("/sessions/<sid>/mods")
def session_mods(sid):
    """Mods (plugins) as the backend last reported them, with their status
    lines and the pane roster. Dormant chats answer from their last init."""
    s = _sessions.get(sid)
    if not s:
        return jsonify({"ok": False, "error": "no such session"}), 404
    init = s.last_init or {}
    return jsonify({"ok": True, "live": s.alive, "dir": bridge.MODS_DIR,
                    "plugins": init.get("plugins") or [],
                    "errors": init.get("plugin_errors") or [],
                    "status": dict(s.mod_status), "panes": s.panes})


@app.route("/sessions/<sid>/mods/reload", methods=["POST"])
def session_mods_reload(sid):
    s = _sessions.get(sid)
    if not s:
        return jsonify({"ok": False, "error": "no such session"}), 404
    ok, resp = s.reload_plugins()
    if not ok:
        return jsonify({"ok": False, "error": str(resp)}), 502
    plugins = resp.get("plugins") if isinstance(resp, dict) else None
    if isinstance(plugins, list) and isinstance(s.last_init, dict):
        s.last_init = dict(s.last_init, plugins=plugins)
    return jsonify({"ok": True, "response": resp})


@app.route("/mods/reveal", methods=["POST"])
def mods_reveal():
    """Open the mods folder in Finder (this Mac only)."""
    if not remote.is_local(request):
        return jsonify({"ok": False, "error": "local only"}), 403
    os.makedirs(bridge.MODS_DIR, exist_ok=True)
    try:
        subprocess.Popen(["open", bridge.MODS_DIR])
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    return jsonify({"ok": True, "dir": bridge.MODS_DIR})


@app.route("/sessions/<sid>/ui/attach", methods=["POST"])
def ui_attach(sid):
    """The page reports the size it draws mods into (character cells)."""
    s = _sessions.get(sid)
    if not s:
        return jsonify({"ok": False, "error": "no such session"}), 404
    ok, resp = s.ui_attach(request.get_json(silent=True) or {})
    return jsonify({"ok": bool(ok), "response": resp if ok else None,
                    "error": None if ok else str(resp), "panes": s.panes})


_UI_CALLS = {"render": "ui_render", "press": "ui_press", "input": "ui_input",
             "select": "ui_select", "panes": "ui_panes", "pane-show": "ui_pane_show",
             "pane-focus": "ui_pane_focus", "pane-close": "ui_close",
             "client-module": "ui_client_module", "client-press": "ui_client_press",
             "message": "ui_message"}


@app.route("/sessions/<sid>/ui/<call>", methods=["POST"])
def ui_call(sid, call):
    """One remote-surface request, body = the request's own fields (the
    bridge stamps surface + client id). `render` answers the tree a mod drew
    for a site, or hooked:false when no mod hooks that component."""
    s = _sessions.get(sid)
    if not s:
        return jsonify({"ok": False, "error": "no such session"}), 404
    sub = _UI_CALLS.get(call)
    if not sub:
        return jsonify({"ok": False, "error": "unknown ui call"}), 404
    body = request.get_json(silent=True) or {}
    if sub == "ui_panes" and not s.alive:
        return jsonify({"ok": True, "response": s.panes or {"panes": [], "shown_id": None,
                                                           "focused_id": None,
                                                           "focus_requested_id": None}})
    ok, resp = s.ui_call(sub, body, timeout=float(body.pop("_timeout", 20.0) or 20.0))
    if not ok:
        return jsonify({"ok": False, "error": str(resp)}), 502
    if sub == "ui_panes" and isinstance(resp, dict):
        s.panes = resp
    return jsonify({"ok": True, "response": resp})


@app.route("/sessions/<sid>/ui/answer", methods=["POST"])
def ui_answer(sid):
    """The page's answer to an engine-originated ask (ui_copy, ui_prompt_*)."""
    s = _sessions.get(sid)
    if not s:
        return jsonify({"ok": False, "error": "no such session"}), 404
    d = request.get_json(silent=True) or {}
    return jsonify({"ok": bool(s.respond_ui_ask(d.get("request_id"), d.get("response")))})


@app.route("/sessions/<sid>/dialog-response", methods=["POST"])
def dialog_response(sid):
    """Settle a request_user_dialog card. Body: {request_id, result}."""
    s = _sessions.get(sid)
    if not s:
        return jsonify({"ok": False, "error": "no such session"}), 404
    d = request.get_json(silent=True) or {}
    return jsonify({"ok": bool(s.respond_dialog(d.get("request_id"), d.get("result")))})


@app.route("/sessions/<sid>/usage-detail")
def usage_detail(sid):
    """The CLI's structured /usage for this chat: session cost by model plus
    every plan rate-limit window (get_usage)."""
    s = _sessions.get(sid)
    if not s:
        return jsonify({"ok": False, "error": "no such session"}), 404
    ok, resp = s.usage_detail()
    if not ok:
        return jsonify({"ok": False, "error": str(resp)}), 502
    return jsonify({"ok": True, "usage": resp})


@app.route("/sessions/<sid>/models")
def session_models(sid):
    """The backend's own model catalog (list_models): display names,
    descriptions and the effort levels each supports."""
    s = _sessions.get(sid)
    if not s:
        return jsonify({"ok": False, "error": "no such session"}), 404
    ok, resp = s.list_models()
    if not ok:
        return jsonify({"ok": False, "error": str(resp)}), 502
    return jsonify({"ok": True, "models": (resp or {}).get("models") or [],
                    "outdated": s._binary_newer_than_backend()})


@app.route("/sessions/<sid>/diff")
def session_diff(sid):
    """Workspace git diff of this chat's cwd (get_workspace_diff)."""
    s = _sessions.get(sid)
    if not s:
        return jsonify({"ok": False, "error": "no such session"}), 404
    ok, resp = s.workspace_diff()
    if not ok:
        return jsonify({"ok": False, "error": str(resp)}), 502
    return jsonify({"ok": True, "diff": resp})


@app.route("/sessions/<sid>/rate", methods=["POST"])
def rate_message(sid):
    """Thumbs up / down on a reply. Body: {uuid, sentiment, cleared?}."""
    s = _sessions.get(sid)
    if not s:
        return jsonify({"ok": False, "error": "no such session"}), 404
    d = request.get_json(silent=True) or {}
    ok, resp = s.rate_message(d.get("uuid"), d.get("sentiment"), cleared=bool(d.get("cleared")))
    if not ok:
        return jsonify({"ok": False, "error": str(resp)}), 502
    return jsonify({"ok": True})


@app.route("/sessions/<sid>/rewind-files", methods=["POST"])
def rewind_files(sid):
    """Undo file edits made since the user message at cut_seq. Body:
    {cut_seq, dry_run}. A dry run answers which files would move."""
    s = _sessions.get(sid)
    if not s:
        return jsonify({"ok": False, "error": "no such session"}), 404
    d = request.get_json(silent=True) or {}
    try:
        cut = int(d.get("cut_seq"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "cut_seq required"}), 400
    ok, resp = s.rewind_files(cut, dry_run=d.get("dry_run", True) is not False)
    if not ok:
        return jsonify({"ok": False, "error": str(resp)}), 502
    return jsonify({"ok": True, "result": resp})


@app.route("/sessions/<sid>/rewind", methods=["POST"])
def rewind_session(sid):
    """Edit-and-resend / regenerate: truncate this chat at event `seq` (a user
    message's seq) and, if `text` is given, send it as the new message from
    that point. Body: {seq, text?, dry_run?}. dry_run only reports the plan
    (how many events go) so the UI can confirm before anything is lost."""
    s = _sessions.get(sid)
    if not s:
        return jsonify({"ok": False, "error": "no such session"}), 404
    d = request.get_json(silent=True) or {}
    try:
        seq = int(d.get("seq"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "bad seq"}), 400
    if d.get("dry_run"):
        ok, plan = s.rewind_plan(seq)
        return jsonify({"ok": ok, "plan": plan if ok else None,
                        "error": None if ok else plan})
    ok, plan = s.rewind(seq)
    if not ok:
        return jsonify({"ok": False, "error": plan}), 409
    bookmarks.prune(sid, seq)   # the marks on the discarded tail go with it
    _save_meta()
    text = (d.get("text") or "").strip()
    sent = s.send(text) if text else None
    return jsonify({"ok": True, "plan": plan, "sent": sent, "title": s.title})


@app.route("/sessions/<sid>/branch", methods=["POST"])
def branch_session(sid):
    """Branch: a new chat holding this conversation up to event `seq` (omit for
    the whole thing), resumed from the same CLI session, truncated and forked.
    The original is untouched. Body: {seq?}."""
    s = _sessions.get(sid)
    if not s:
        return jsonify({"ok": False, "error": "no such session"}), 404
    d = request.get_json(silent=True) or {}
    seq = d.get("seq")
    try:
        seq = int(seq) if seq is not None else None
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "bad seq"}), 400
    # No warm-up timer: a backend spawned before the seed lands would start a
    # FRESH session, and the branch would then carry no model memory at all.
    new_sid = _new_session(warm=False)
    other = _sessions[new_sid]
    ok, plan = s.seed_branch(other, seq)
    if not ok:
        _sessions.pop(new_sid, None)
        if new_sid in _order:
            _order.remove(new_sid)
        other.stop()
        other.delete_data()
        _save_meta()
        return jsonify({"ok": False, "error": plan}), 409
    _save_meta()
    return jsonify({"ok": True, "id": new_sid, "title": other.title or "New chat",
                    "model": other.model or "", "permission_mode": other.permission_mode or "",
                    "effort": other.effort or "", "plan": plan})


@app.route("/sessions/<sid>/permission-response", methods=["POST"])
def permission_response(sid):
    """Answer a can_use_tool permission card (Allow / Allow-for-session / Deny)
    or an AskUserQuestion card (answers). Body: {request_id,
    decision:"allow"|"deny", remember?:bool, message?:str,
    answers?:{question text: label or typed text}, response?:str}.
    Relays the control_response the CLI is blocked waiting on."""
    s = _sessions.get(sid)
    if not s:
        return jsonify({"ok": False, "error": "no such session"}), 404
    d = request.get_json(silent=True) or {}
    answers = d.get("answers")
    ok = s.respond_permission(
        d.get("request_id"),
        d.get("decision", "deny"),
        remember=bool(d.get("remember")),
        message=d.get("message"),
        answers=answers if isinstance(answers, dict) else None,
        response=d.get("response"))
    return jsonify({"ok": ok})


@app.route("/sessions/<sid>/interrupt", methods=["POST"])
def interrupt_turn(sid):
    """Stop the in-flight turn (the Esc/stop button) without killing the process,
    via the control protocol — context is kept and the next send continues."""
    s = _sessions.get(sid)
    if not s:
        return jsonify({"ok": False, "error": "no such session"}), 404
    if not s.interrupt():
        return jsonify({"ok": False, "error": "backend not running"}), 409
    return jsonify({"ok": True})


@app.route("/sessions/<sid>/pause", methods=["POST"])
def pause_turn(sid):
    """Graceful pause (the composer's pause button / Shift+Esc): a mid-turn
    message asks MIST to finish the tool call in flight, write a checkpoint and
    end the turn. The chat reports `paused` when that result lands."""
    s = _sessions.get(sid)
    if not s:
        return jsonify({"ok": False, "error": "no such session"}), 404
    state = s.pause()
    if state == "dead":
        return jsonify({"ok": False, "error": "backend not running"}), 409
    return jsonify({"ok": True, "state": state})


@app.route("/sessions/<sid>/resume", methods=["POST"])
def resume_turn(sid):
    s = _sessions.get(sid)
    if not s:
        return jsonify({"ok": False, "error": "no such session"}), 404
    ok = s.resume()
    _touch(s)
    return jsonify({"ok": ok})


@app.route("/sessions/<sid>/tasks/<task_id>/stop", methods=["POST"])
def stop_bg_task(sid, task_id):
    """Kill one background task on a session (the ✕ in the task monitor).
    Fire-and-forget: the ack comes back over the event stream as a synthesized
    task_updated(status=killed), so the monitor resolves itself."""
    s = _sessions.get(sid)
    if not s:
        return jsonify({"ok": False, "error": "no such session"}), 404
    if not s.stop_task(task_id):
        return jsonify({"ok": False, "error": "backend not running"}), 409
    return jsonify({"ok": True})


@app.route("/progress/<sid>", methods=["POST"])
def progress(sid):
    """Feed one in-place progress bar in chat <sid>.

    Body: {id, label?, status?, pct?, current?, total?, unit?, detail?, rate?, eta?}
    `id` is the caller's own stable key for the bar — post to the same id again
    and the SAME element updates rather than a new one appearing. status is
    running (default) / done / error / canceled.

    Anything that can reach localhost can drive this; the address of the chat
    lives in $MIST_CONSOLE_SESSION inside every session's own shell, so a script
    started from a chat reports back into that chat with no plumbing. The CLI in
    bin/mist-progress is the ergonomic front end."""
    s = _sessions.get(sid)
    if not s:
        return jsonify({"ok": False, "error": "no such session"}), 404
    body = request.get_json(silent=True) or {}
    if not s.progress(body):
        return jsonify({"ok": False, "error": "id is required"}), 400
    return jsonify({"ok": True})


@app.route("/sessions/<sid>/title", methods=["POST"])
def rename_session(sid):
    s = _sessions.get(sid)
    if not s:
        return jsonify({"ok": False}), 404
    title = (request.get_json(silent=True) or {}).get("title", "").strip()
    if not title:
        return jsonify({"ok": False, "error": "empty"}), 400
    s.title = title[:80]
    _touch(s)
    _save_meta()
    # Keep the CLI's own session title in step (its --resume picker, `claude
    # agents`); a dormant chat gets the new name through --name at its next spawn.
    try:
        s.rename_live(s.title)
    except Exception:
        pass
    return jsonify({"ok": True, "title": s.title})


# ---- share links (claude.ai-style public snapshots; see share.py) -----------

@app.route("/sessions/<sid>/share", methods=["GET"])
def share_status(sid):
    if sid not in _sessions:
        return jsonify({"ok": False}), 404
    return jsonify({"ok": True, **share.status(sid)})


@app.route("/sessions/<sid>/share", methods=["POST"])
def share_create(sid):
    s = _sessions.get(sid)
    if not s:
        return jsonify({"ok": False}), 404
    body = request.get_json(silent=True) or {}
    html = body.get("html") or ""
    if not html.strip():
        return jsonify({"ok": False, "error": "empty snapshot"}), 400
    try:
        rec = share.create_or_update(
            sid, body.get("title") or s.title or "", html,
            summary=body.get("summary") or "", card_png=body.get("card") or None)
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 413
    return jsonify({"ok": True, **rec})


@app.route("/sessions/<sid>/share", methods=["DELETE"])
def share_revoke(sid):
    if sid not in _sessions:
        return jsonify({"ok": False}), 404
    try:
        return jsonify({"ok": True, **share.revoke(sid)})
    except share.ShareCloudError as e:
        # The public copy could not be deleted (offline / token trouble). Keep
        # the record so revoke can be retried; tell the user plainly.
        return jsonify({"ok": False, "error": str(e), "why": e.why}), 502


@app.route("/share/<token>")
def share_view(token):
    """Local copy of a shared snapshot — same bytes the public link serves.
    Works with zero cloud credentials (preview / same-machine viewing)."""
    html = share.read_snapshot(token)
    if html is None:
        abort(404)
    return Response(html, mimetype="text/html", headers={
        "X-Robots-Tag": "noindex, nofollow",
        "Content-Security-Policy":
            "default-src 'none'; img-src data: https:; style-src 'unsafe-inline'; "
            "media-src data:; base-uri 'none'; form-action 'none'",
    })


@app.route("/share/<token>/card.png")
def share_card(token):
    """The link-preview card. Same bytes the public /s/<token>/card.png serves;
    also what the share panel shows as a thumbnail."""
    png = share.read_card(token)
    if png is None:
        abort(404)
    return Response(png, mimetype="image/png", headers={
        "X-Robots-Tag": "noindex, nofollow",
        "Cache-Control": "no-store",
    })


@app.route("/sessions/<sid>/pin", methods=["POST"])
def pin_session(sid):
    s = _sessions.get(sid)
    if not s:
        return jsonify({"ok": False}), 404
    # No body: toggle (the pin button). {"pinned": true, "index": n}: pin at a
    # slot among the pinned chats (drag-to-pin); the others renumber around it.
    body = request.get_json(silent=True) or {}
    # list() first: iterating the live dict while another request inserts a
    # session raises RuntimeError and 500s the pin.
    others = sorted((x for x in list(_sessions.values()) if x.pinned and x is not s),
                    key=lambda x: x.pin_order)
    if "pinned" in body:
        s.pinned = bool(body["pinned"])
        if s.pinned:
            s.archived, s.archived_at = False, None
            idx = body.get("index")
            idx = len(others) if not isinstance(idx, int) else max(0, min(len(others), idx))
            others.insert(idx, s)
            for i, x in enumerate(others):
                if x.pin_order != i:
                    x.pin_order = i
                    if x is not s:
                        _touch(x)
    else:
        s.pinned = not s.pinned
        if s.pinned:   # newly pinned -> drop to the end of the pinned list
            s.pin_order = max((x.pin_order for x in others), default=-1) + 1
            s.archived, s.archived_at = False, None
    _touch(s)
    _save_meta()
    _retention_tick_soon()
    return jsonify({"ok": True, "pinned": s.pinned, "pin_order": s.pin_order})


@app.route("/sessions/pin-order", methods=["POST"])
def set_pin_order():
    """Persist a manual ordering of pinned chats (list of ids, top to bottom)."""
    ids = (request.get_json(silent=True) or {}).get("ids", [])
    for i, sid in enumerate(ids):
        s = _sessions.get(sid)
        if s:
            s.pin_order = i
            _touch(s)
    _save_meta()
    return jsonify({"ok": True})


@app.route("/sessions/<sid>/archive", methods=["POST"])
def archive_session(sid):
    """Hide a finished chat from the rail (or bring it back). No body toggles;
    {"archived": bool} sets. The chat keeps its transcript, stays searchable
    and resumable, and sits in the collapsed "archived" section at the bottom
    of the rail. Archiving unpins: a pinned chat lives on the rail by
    definition, and pinning an archived chat brings it back."""
    s = _sessions.get(sid)
    if not s:
        return jsonify({"ok": False}), 404
    body = request.get_json(silent=True) or {}
    want = bool(body["archived"]) if "archived" in body else not s.archived
    if want != bool(s.archived):
        s.archived = want
        s.archived_at = time.time() if want else None
        if want:
            s.pinned = False
        _touch(s)
        _save_meta()
        _retention_tick_soon()
    return jsonify({"ok": True, "archived": s.archived, "archived_at": s.archived_at,
                    "pinned": s.pinned})


@app.route("/voice/status")
def voice_status():
    return jsonify(voice.status())


@app.route("/voice/stt", methods=["POST"])
def voice_stt():
    """Body: a WAV file (16 kHz mono). Returns {ok, text}."""
    wav = request.get_data()
    if not wav or len(wav) < 100:
        return jsonify({"ok": False, "error": "empty"}), 400
    try:
        return jsonify({"ok": True, "text": voice.transcribe(wav)})
    except Exception as e:  # noqa: BLE001 -- the message is the UI's error caption
        return jsonify({"ok": False, "error": str(e)}), 503


@app.route("/voice/tts", methods=["POST"])
def voice_tts():
    """Body: {text, voice: "live"|"mist"|"chatterbox"}. Returns audio/wav, or 503 with
    {error, state} when that voice cannot answer (state = warming/down)."""
    body = request.get_json(silent=True) or {}
    text = (body.get("text") or "").strip()
    which = body.get("voice") if body.get("voice") in voice.ENGINES else "live"
    if not text:
        return jsonify({"ok": False, "error": "empty"}), 400
    try:
        data = voice.tts(text, which)
    except RuntimeError as e:
        return jsonify({"ok": False, "error": str(e), "state": str(e)}), 503
    except Exception as e:  # noqa: BLE001 -- say/urllib failures become a caption
        return jsonify({"ok": False, "error": str(e)}), 503
    return Response(data, mimetype="audio/wav")


@app.route("/voice/<engine>/start", methods=["POST"])
def voice_engine_start(engine):
    if engine not in voice.ENGINES:
        return jsonify({"ok": False, "error": "no such voice"}), 404
    return jsonify({"ok": True, "state": voice.engine_start(engine)})


@app.route("/send/<sid>", methods=["POST"])
def send(sid):
    s = _sessions.get(sid)
    if not s:
        return jsonify({"ok": False, "error": "no session"}), 404
    body = request.get_json(silent=True) or {}
    text = (body.get("text") or "").strip()
    # `images` is the composer's list of data URLs; `image` is the older
    # single-image field (kept for any client that still sends it).
    raw_imgs = body.get("images") if isinstance(body.get("images"), list) else []
    if body.get("image"):
        raw_imgs = [body.get("image"), *raw_imgs]
    if len(raw_imgs) > _IMG_MAX_COUNT:
        return jsonify({"ok": False, "error": "image", "too_many": _IMG_MAX_COUNT})
    # `sketches` marks the images that came from the Sketch pane and carries
    # their strokes: [{"i": index in `images`, "strokes": [...], "page": {...}}].
    # Those go to the sketch store (durable, with a strokes file beside the
    # picture); every other image is a paste, as before.
    sketch_docs = sketch.send_field(body.get("sketches"), len(raw_imgs),
                                    offset=1 if body.get("image") else 0)
    image_paths, sketches_saved = [], []
    for i, d in enumerate(raw_imgs):
        if i not in sketch_docs:
            image_paths.append(_save_pasted_image(d))
            continue
        raw, ext = _decode_image(d)
        if not raw:
            image_paths.append(None)
            continue
        try:
            saved = sketch.store(raw, ext, sketch_docs[i])
        except OSError as e:
            logging.getLogger("mist.sketch").warning("sketch not stored: %s", e)
            image_paths.append(None)
            continue
        sketches_saved.append(saved)
        image_paths.append(saved["path"])
    if not all(image_paths):
        # Never send the text alone when an image was dropped: the reply would
        # answer a message the user did not write. The front end restores both.
        return jsonify({"ok": False, "error": "image"})
    if not text and not image_paths:
        return jsonify({"ok": False, "error": "empty"}), 400
    # Auth slash commands (/login, /logout, /auth) can't run inside the headless
    # claude process — handle them out of band instead of forwarding to stdin.
    # (An image-only turn is never a command, so skip the check when text is empty.)
    if text and s.maybe_auth_command(text):
        return jsonify({"ok": True, "auth": True})
    # Context-cost cap: hold the first send into a chat that's past the threshold
    # (a resumed/large conversation re-bills its whole window every turn). The
    # front-end restores the user's text so nothing is lost; sending again overrides.
    held = s.context_gate()
    if held:
        return jsonify({"ok": False, "held": True, "pct": s.context_pct, "reason": held})
    # MIST's copy of the message names the sketch files, so a later turn can
    # open them again. The chat shows what Alex typed and the picture.
    note = sketch.note(sketches_saved) if sketches_saved else None
    if sketches_saved and not text and not s.title:
        s.title = "Sketch"   # an image-only send would title the chat "Screenshot"
    if body.get("voice") and text:
        # A spoken turn: the chat shows what was said; the model also gets the
        # spoken-reply hint (voice.VOICE_HINT) so the answer suits the ear.
        ok = s.send(text + "\n\n" + voice.VOICE_HINT, image_paths=image_paths, display=text, note=note)
    else:
        ok = s.send(text, image_paths=image_paths, note=note)
    _touch(s)   # the first send titles the chat
    _save_meta()
    return jsonify({"ok": ok, "title": s.title,
                    "sketches": [x["id"] for x in sketches_saved] or None})


# ---- the Sketch pane (sketch.py) ---------------------------------------------
_SKETCH_ORIENTS = ("portrait", "landscape-left", "landscape-right", "portrait-flipped")


@app.route("/sketch/status")
def sketch_status():
    """What the pane shows before any pen line arrives. ?device=1 adds the
    battery and wake state (one adb round trip, cached for 20 s)."""
    out = sketch.HUB.snapshot()
    out["local"] = remote.is_local(request)
    if request.args.get("device"):
        out["device"] = sketch.device_info()
    return jsonify(out)


@app.route("/sketch/stream")
def sketch_stream():
    """The pen, live (SSE). Each message is a JSON array of the lines that
    were waiting, so a burst of samples costs one message, not one each.
    The first subscriber starts the engine; it stops a short time after the
    last one leaves (sketch.PenHub)."""
    q = sketch.HUB.subscribe()

    def gen():
        try:
            yield "retry: 2000\n\n"
            while True:
                try:
                    batch = [q.get(timeout=5)]
                except queue.Empty:
                    # Also how a closed pane is noticed: the write after the
                    # page went away fails, and the hub loses its subscriber.
                    yield ": keepalive\n\n"
                    continue
                try:
                    while len(batch) < 240:
                        batch.append(q.get_nowait())
                except queue.Empty:
                    pass
                yield "data: " + json.dumps(batch, separators=(",", ":")) + "\n\n"
        except GeneratorExit:
            pass
        finally:
            sketch.HUB.unsubscribe(q)

    return Response(gen(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no",
                             "Connection": "keep-alive"})


@app.route("/sketch/page")
def sketch_page():
    """The Supernote's screen as it is now, as a PNG (about one second)."""
    try:
        data, info = sketch.HUB.grab()
    except RuntimeError as e:
        return jsonify({"ok": False, "error": str(e)}), 503
    resp = Response(data, mimetype="image/png")
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Sketch-Size"] = f"{info.get('w')}x{info.get('h')}"
    return resp


@app.route("/sketch/tablet", methods=["POST"])
def sketch_tablet():
    """Tablet mode: the pen moves this Mac's pointer. Body: {on, orient, fit}.
    Only a request from this Mac may switch it: it hands the pointer to a
    device, and that is not a decision for a phone on the tunnel."""
    if not remote.is_local(request):
        return jsonify({"ok": False, "error": "tablet mode is switched on the Mac"}), 403
    body = request.get_json(silent=True) or {}
    orient = body.get("orient") if body.get("orient") in _SKETCH_ORIENTS else None
    fit = body.get("fit") if body.get("fit") in ("display", "tablet") else None
    ok = sketch.HUB.set_tablet(bool(body.get("on")), orient, fit)
    return jsonify({"ok": ok, **({} if ok else {"error": "the pen engine is not running"})})


# ---- remote access routes ------------------------------------------------------
@app.route("/remote", methods=["GET"])
def remote_status():
    return jsonify(remote.status())


@app.route("/remote", methods=["POST"])
def remote_update():
    """{enabled?, tunnel?, remote_url?}: only the keys present change."""
    body = request.get_json(silent=True) or {}
    return jsonify(remote.update(enabled_=body.get("enabled"), tunnel_=body.get("tunnel"),
                                 remote_url=body.get("remote_url"), keep_awake=body.get("keep_awake")))


@app.route("/remote/rotate", methods=["POST"])
def remote_rotate():
    """New token: every paired phone has to scan again."""
    return jsonify(remote.rotate())


@app.route("/remote/ping")
def remote_ping():
    """Public, tokenless: 'a MIST Console answers here'. The phone races its
    candidate URLs against this before it logs in."""
    # The Mac's own name only to this Mac and the LAN (where Bonjour shows it
    # anyway). Anyone holding the tunnel URL gets a generic one; the phone only
    # checks "app" here and learns the name from /remote/config after login.
    name = "MIST"
    if not remote.via_tunnel(request):
        name = remote.local_hostname().removesuffix(".local") or "MIST"
    return jsonify({"ok": True, "app": "mist-console", "name": name, "enabled": remote.enabled()})


@app.route("/remote/login", methods=["POST"])
def remote_login():
    """Token in (JSON {token} or a form field) -> the mist_remote cookie out.
    A form post is a browser or the app's web view, so it is redirected into
    the app; JSON callers get JSON. Misses are rate-limited per address."""
    # Through the tunnel every request arrives from cloudflared on loopback, so
    # the miss counter keys on the client address Cloudflare stamps. That
    # header is only believed on the tunnel's origin port: on the LAN port a
    # client could send a fresh made-up one with each guess.
    ip = None
    if remote.via_tunnel(request):
        ip = request.headers.get("Cf-Connecting-Ip")
    ip = ip or request.remote_addr or "?"
    if not remote.enabled():
        return jsonify({"ok": False, "error": "remote access is off on this Console"}), 403
    body = request.get_json(silent=True) or {}
    tok = body.get("token") or request.form.get("token") or ""
    # A correct token always gets in, even from an address over the limit: a
    # phone that retried a stale token after a rotate must be able to re-pair
    # at once, and the token itself (256 bits) is the real protection.
    good = remote.check_token(tok)
    if not good and not remote.login_allowed(ip):
        return jsonify({"ok": False, "error": "too many attempts; wait a few minutes"}), 429
    if not good:
        remote.login_failed(ip)
        if request.form:
            return Response(remote.LOGIN_HTML.replace("<!--msg-->", "<p class=err>That token is wrong.</p>"),
                            status=403, mimetype="text/html")
        return jsonify({"ok": False, "error": "wrong token"}), 403
    remote.login_ok(ip)
    nxt = request.form.get("next") or "/"
    if not nxt.startswith("/") or nxt.startswith("//"):
        nxt = "/"
    resp = redirect(nxt, code=303) if request.form else jsonify({"ok": True})
    # Only mark the cookie Secure when the client really came over https (the
    # tunnel says so in X-Forwarded-Proto); on plain LAN http a Secure cookie
    # would never be sent back.
    secure = request.is_secure or request.headers.get("X-Forwarded-Proto", "").lower() == "https"
    resp.set_cookie(remote.COOKIE, remote.cookie_value(), max_age=remote.COOKIE_MAX_AGE,
                    httponly=True, samesite="Lax", secure=secure, path="/")
    return resp


@app.route("/remote/logout", methods=["POST"])
def remote_logout():
    resp = jsonify({"ok": True})
    resp.delete_cookie(remote.COOKIE, path="/")
    return resp


@app.route("/remote/config")
def remote_config():
    """What a paired phone re-syncs on every successful connect: the current
    candidate URLs (the tunnel one moves) and the discovery lookup for when
    none of them answer."""
    return jsonify({"urls": remote.urls(), "discovery": remote.discovery_url(),
                    "name": remote.local_hostname().removesuffix(".local") or "MIST"})


def _resume_splits_condensed(history, after):
    """True when resuming after seq `after` would cut a condensed message.

    A history fold turns an assistant message (and its tool results) into one
    `mist_msg` stamped with the seq of its FIRST event. A client that saw only
    part of that message before it dropped has `after` inside the span, so a
    resume (send seq > after) would skip the whole condensed event and leave
    the client with half a reply. archive.Condenser records the span's last
    seq as `seq_end`; a condensed event from before that field existed is
    assumed to run up to the next newer event in the list (or to the end)."""
    for i, ev in enumerate(history):
        if ev.get("type") != "mist_msg":
            continue
        start = ev.get("seq")
        if not isinstance(start, int) or start > after:
            continue
        end = ev.get("seq_end")
        if isinstance(end, int):
            if after < end:
                return True
            continue
        later = (o.get("seq") for o in history[i + 1:])
        nxt = min((sq for sq in later if isinstance(sq, int) and sq > start), default=None)
        if nxt is None or after < nxt - 1:
            return True
    return False


@app.route("/stream/<sid>")
def stream(sid):
    s = _sessions.get(sid)
    if not s:
        return jsonify({"error": "no session"}), 404

    s.ensure_imported()                     # lazily convert an imported session
    # A reconnecting client (sleep/wake, a network hop, the phone coming back
    # from the background) says where it left off; if that point is still in
    # the in-memory history, only what it missed is sent and the page keeps
    # its transcript instead of wiping and re-rendering it.
    after = request.headers.get("Last-Event-ID") or request.args.get("after")
    try:
        after = int(after) if after is not None else None
    except ValueError:
        after = None

    def gen():
        # Subscribe FIRST, then snapshot: anything broadcast while the (network-
        # paced, possibly seconds-long) replay streams out lands in the queue
        # instead of falling into the gap — the old order lost those events, so a
        # chat opened mid-turn froze mid-sentence until the next reconnect. The
        # overlap (events in both snapshot and queue) is dropped by seq stamp.
        q = s.subscribe()
        try:
            yield "retry: 2000\n\n"
            last_seq = 0
            history = s.snapshot_history()
            if after is not None and after > 0:
                seqs = [ev.get("seq") for ev in history if isinstance(ev.get("seq"), int)]
                # Resumable only if the client's last event is still inside the
                # buffer (or the buffer is empty past it), and does not fall
                # inside a message the history has since condensed (see
                # _resume_splits_condensed); otherwise full replay.
                if seqs and seqs[0] <= after + 1 and not _resume_splits_condensed(history, after):
                    history = [ev for ev in history if not (isinstance(ev.get("seq"), int) and ev["seq"] <= after)]
                    last_seq = after
                    yield _sse({"type": "resumed", "after": after, "missed": len(history)})
            for i, ev in enumerate(history):     # replay (full, or only what was missed)
                sq = ev.get("seq")
                if isinstance(sq, int) and sq > last_seq:
                    last_seq = sq
                yield _sse(_for_page(ev))
                # A big transcript is tens of MB pushed into one loopback socket
                # in a tight loop; a breather every few hundred events keeps the
                # send queue from filling faster than WebKit drains it (ENOBUFS).
                if i % 400 == 399:
                    time.sleep(0.01)
            # Boundary marker: everything above is history, everything below is
            # live. The front-end uses this to reconcile the background-task
            # monitor once (instead of flickering it during replay).
            yield _sse({"type": "replay_done"})
            while True:
                # Timed wait plus a comment line: Cloudflare drops a stream
                # idle for ~100 s, and a bare get() also left this generator
                # (and its queue subscription) blocked forever after the client
                # was gone, since only a write notices a closed socket.
                try:
                    ev = q.get(timeout=25)
                except queue.Empty:
                    yield ": keepalive\n\n"
                    continue
                sq = ev.get("seq")
                if isinstance(sq, int) and sq <= last_seq:
                    continue                     # already replayed above
                yield _sse(_for_page(ev))
        except GeneratorExit:
            s.unsubscribe(q)

    return Response(gen(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no",
                             "Connection": "keep-alive"})


# Spoken greeting on launch. Off by default: afplay/mist-say spawn extra work at
# startup, and the mist-say fallback cold-starts the heavy XTTS voice service
# (~28s + lots of RAM). The text greeting still shows instantly. Flip to re-enable.
STARTUP_VOICE = False


@app.route("/greeting")
def greeting():
    global _greeted
    i = random.randrange(len(GREETINGS))
    text = GREETINGS[i]
    if _greeted:
        return jsonify({"text": None})
    _greeted = True
    if STARTUP_VOICE:
        wav = os.path.join(GREETINGS_DIR, f"greet_{i}.wav")
        try:
            if os.path.exists(wav):
                subprocess.Popen(["/usr/bin/afplay", wav],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            elif os.path.exists(MIST_SAY):
                subprocess.Popen([MIST_SAY, text],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass
    return jsonify({"text": text})


@app.route("/quick-new", methods=["POST"])
def quick_new():
    """Quick-entry: seed a chat with the typed text (+ optional screenshot/url) and
    mark it as the session the main window should open. Targets an existing chat
    when `session` is a known id, otherwise spins up a fresh one."""
    global _pending_open
    data = request.get_json(silent=True) or {}
    text = (data.get("text") or "").strip()
    screenshot = data.get("screenshot") or None   # local file path
    url = data.get("url") or None
    target = data.get("session") or None
    sid = target if (target and target in _sessions) else _new_session()
    if text or screenshot or url:
        _sessions[sid].send(text, image_path=screenshot, url=url)
    _pending_open = sid
    _save_meta()
    return jsonify({"id": sid})


@app.route("/pending-open")
def pending_open():
    """Consumed by the main window's poll to jump to a quick-entry chat."""
    global _pending_open
    sid = _pending_open
    _pending_open = None
    return jsonify({"id": sid})


@app.route("/show-quick", methods=["POST"])
def show_quick_route():
    if show_quick:
        app = (request.get_json(silent=True) or {}).get("app")
        show_quick(app)
        return jsonify({"ok": True})
    return jsonify({"ok": False, "error": "no window"}), 503


@app.route("/raise", methods=["POST"])
def raise_route():
    """A second launch of the .app posts here so the running instance surfaces its
    main window (and a duplicate process exits) instead of two consoles fighting
    over port 5014."""
    if surface_main:
        # surface_main() returns True only if a live window was actually surfaced;
        # a windowless zombie returns False so the relaunch evicts it (see the
        # single-instance guard in desktop.py main()).
        ok = surface_main() is not False
        if ok:
            return jsonify({"ok": True})
        return jsonify({"ok": False, "error": "no window"}), 503
    return jsonify({"ok": False, "error": "no window"}), 503


@app.route("/quick-access/diag")
def quick_access_diag():
    return jsonify(quickaccess.diagnostics())


@app.route("/quick-access/request-permission", methods=["POST"])
def quick_access_request_permission():
    return jsonify({"trusted": quickaccess.request_permission()})


@app.route("/quick-access", methods=["GET"])
def quick_access_get():
    return jsonify(quickaccess.get())


@app.route("/quick-access", methods=["POST"])
def quick_access_set():
    return jsonify(quickaccess.save(request.get_json(silent=True) or {}))


# ---- Fleet: everything running, across every chat ------------------------------
# One view of the work in flight: open turns, the agents / shells / monitors each
# backend still owns (bridge.fleet_snapshot), and headless routines that
# run-routine.sh is running right now (read from the process table, because a
# routine is a separate `claude -p`, not a Console chat).
def _running_routines():
    try:
        out = subprocess.run(["ps", "-axo", "pid=,etime=,command="], capture_output=True,
                             text=True, timeout=5).stdout
    except Exception:
        return []
    rows = []
    for line in out.splitlines():
        parts = line.split(None, 2)
        if len(parts) < 3 or "run-routine" not in parts[2] or parts[2].lstrip().startswith(("grep", "ps ")):
            continue
        cmd = parts[2].split()
        name = next((c for c in reversed(cmd) if not c.startswith("-") and "run-routine" not in c
                     and not c.endswith(("bash", "sh", "mist-launch"))), "routine")
        rows.append({"pid": int(parts[0]), "name": os.path.basename(name), "elapsed": parts[1]})
    return rows


@app.route("/fleet")
def fleet():
    chats = []
    for sid, s in list(_sessions.items()):
        try:
            snap = s.fleet_snapshot()
        except Exception:
            continue
        if not snap["turn"] and not snap["tasks"]:
            continue
        chats.append(dict(snap, id=sid, title=s.title or "chat"))
    chats.sort(key=lambda c: -max([c["turn"]["age"] if c["turn"] else 0]
                                  + [t["age"] or 0 for t in c["tasks"]]))
    return jsonify({"chats": chats, "routines": _running_routines(), "now": time.time()})


# ---- Front-end beacons -> data/metrics.jsonl (read by bin/console-health) -----
METRICS_PATH = os.path.join(DATA_DIR, "metrics.jsonl")
_METRIC_KINDS = {"boot", "switch", "newchat", "reconnect", "stale"}
_metrics_lock = threading.Lock()


@app.route("/metrics", methods=["POST"])
def metrics():
    j = request.get_json(silent=True) or {}
    rows = j.get("events") if isinstance(j.get("events"), list) else [j]
    keep = []
    for e in rows[:50]:
        if not isinstance(e, dict) or e.get("kind") not in _METRIC_KINDS:
            continue
        ms = e.get("ms")
        keep.append({"ts": time.time(), "kind": e["kind"],
                     "client": str(e.get("client") or "mac")[:12],
                     "ms": round(float(ms), 1) if isinstance(ms, (int, float)) else None,
                     "what": str(e.get("what") or "")[:60]})
    if keep:
        with _metrics_lock, open(METRICS_PATH, "a") as f:
            for e in keep:
                f.write(json.dumps(e) + "\n")
    return jsonify({"ok": True, "kept": len(keep)})


@app.route("/usage")
def usage():
    # Three sources, merged in order of authority:
    #   1. RATE_UTIL_PATH — the LIVE utilization %, read from the free
    #      GET /api/oauth/usage account endpoint on a timer plus after each turn
    #      (see bridge._probe_rate_util / start_rate_poller). Stays ≤ ~1 min
    #      stale while a Console window is open, with zero token cost.
    #   2. RATE_LIVE_PATH — reset time + status from each turn's rate_limit_event
    #      (always fresh; carries no %). Fallback for reset/status if no probe yet.
    #   3. USAGE_CACHE — the interactive-CLI statusline cache; its % is often days
    #      stale during Console-only use. Last-resort %, dropped once its window
    #      has rolled.
    cache, age = {}, None
    try:
        with open(USAGE_CACHE) as f:
            cache = json.load(f) or {}
        age = int(time.time() - os.path.getmtime(USAGE_CACHE))
    except Exception:
        cache = {}
    try:
        with open(RATE_LIVE_PATH) as f:
            live = json.load(f) or {}
    except Exception:
        live = {}
    try:
        with open(RATE_UTIL_PATH) as f:
            util = json.load(f) or {}
    except Exception:
        util = {}

    rl = cache.get("rate_limits", {}) or {}
    cw = cache.get("context_window", {}) or {}

    def lim(k):
        x = rl.get(k) or {}
        pct = x.get("used_percentage")
        pct_source = "cache" if pct is not None else None
        pct_age = age
        resets_at = x.get("resets_at")
        status = None
        now = time.time()
        if resets_at and resets_at < now:
            # The CLI cache's window rolled too: no phantom %, no dead reset time.
            pct, pct_source, resets_at = None, None, None
        # Every source describes ONE window, identified by its reset time. Once
        # that reset has passed the record is about a dead window, whatever its
        # age: the CLI only emits seven_day events at thresholds, so after a
        # weekly roll the last event (and a probe that keeps 429ing) would
        # otherwise pin last week's number for days.
        lv = live.get(k) or {}
        if lv.get("resets_at") and lv["resets_at"] < now:
            lv = {}
        uv = util.get(k) or {}
        if uv.get("resets_at") and uv["resets_at"] < now:
            uv = {}
        lr = lv.get("resets_at")
        if lr:
            # A live reset time LATER than the cached one means the window has
            # rolled over, so the cached % belongs to an expired window — drop it.
            if resets_at and lr > resets_at:
                pct, pct_source = None, None
            resets_at = lr
            status = lv.get("status")
        # Two live % sources, the account-API probe and the utilization a
        # threshold rate_limit_event carries; the NEWER one wins over the cache.
        cands = [(uv.get("ts", 0), uv.get("utilization")),
                 (lv.get("ts", 0), lv.get("utilization"))]
        cands = [c for c in cands if c[1] is not None]
        if cands:
            ts, u = max(cands)
            pct = round(u * 100)
            pct_source = "probe"
            pct_age = int(now - ts)
        if uv.get("resets_at"):
            resets_at = uv["resets_at"]
        status = uv.get("status") or status
        return {"used_percentage": pct, "resets_at": resets_at, "status": status,
                "pct_source": pct_source,
                "pct_age_seconds": pct_age if pct is not None else None}

    return jsonify({"available": bool(rl or live or util),
                    "seven_day": lim("seven_day"),
                    "context_window_pct": cw.get("used_percentage"),
                    "age_seconds": age,
                    "limit_resets": bridge.read_limit_resets()})


LIMIT_RESET_TOOL = os.path.join(bridge.HARNESS, "bin", "limit-reset")


@app.route("/limit-reset/claim", methods=["POST"])
def limit_reset_claim():
    """Spend one of the plan's limit resets by hand (the strip's Use-now button).
    Runs the harness tool, which reads the account first and claims only a grant
    the server offered; `force` uses it before a limit is reached (the CLI's
    "use anyway"). Then the usage read runs again so the strip and badges update."""
    body = request.get_json(silent=True) or {}
    gid = str(body.get("grant_id") or "").strip()
    args = [LIMIT_RESET_TOOL, "claim"]
    if gid and all(c.isalnum() or c in "_-" for c in gid) and len(gid) <= 40:
        args.append(gid)
    elif body.get("force"):
        args.append("--force")
    else:
        args.append("--auto")
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=90)
    except Exception as e:
        return jsonify({"ok": False, "text": "could not run limit-reset: %s" % e}), 500
    threading.Thread(target=bridge._probe_rate_util, daemon=True).start()
    text = (r.stdout.strip() or r.stderr.strip() or "no answer").splitlines()[-1]
    return jsonify({"ok": r.returncode == 0, "rc": r.returncode, "text": text})


# ---- bookmarks + checklists (see bookmarks.py for the addressing rule) -------
def _bookmark_view(b):
    """A bookmark plus the live title of its chat, or None if the chat is gone."""
    s = _sessions.get(b.get("sid"))
    if not s:
        return None
    b = dict(b)
    b["title"] = s.title or "New chat"
    return b


@app.route("/bookmarks")
def bookmarks_all():
    """Every bookmark across every chat, newest first, each with its chat's
    title. Entries whose chat no longer exists are not shown."""
    out = [v for v in (_bookmark_view(b) for b in bookmarks.list_all()) if v]
    return jsonify({"bookmarks": out})


@app.route("/sessions/<sid>/bookmarks")
def bookmarks_for(sid):
    if sid not in _sessions:
        return jsonify({"error": "no session"}), 404
    return jsonify({"bookmarks": [v for v in (_bookmark_view(b) for b in bookmarks.list_for(sid)) if v]})


@app.route("/sessions/<sid>/bookmarks", methods=["POST"])
def bookmark_add(sid):
    """Body: {role: "user"|"mist", seq: int, preview: str}."""
    if sid not in _sessions:
        return jsonify({"ok": False, "error": "no session"}), 404
    d = request.get_json(silent=True) or {}
    try:
        b = bookmarks.add(sid, d.get("role"), d.get("seq"), d.get("preview") or "")
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    return jsonify({"ok": True, "bookmark": _bookmark_view(b)})


@app.route("/sessions/<sid>/bookmarks/<role>/<int:seq>", methods=["DELETE"])
def bookmark_remove(sid, role, seq):
    return jsonify({"ok": True, "removed": bookmarks.remove(sid, role, seq)})


@app.route("/sessions/<sid>/checks")
def checks_for(sid):
    """Checkbox state the user has toggled in this chat's messages:
    {checks: {"<role>:<seq>": {"<idx>": bool}}}."""
    if sid not in _sessions:
        return jsonify({"error": "no session"}), 404
    return jsonify({"checks": bookmarks.checks_for(sid)})


@app.route("/sessions/<sid>/checks", methods=["POST"])
def check_set(sid):
    """Body: {role, seq, idx, checked}. idx is the box's position among the
    checkboxes of that message, in document order."""
    if sid not in _sessions:
        return jsonify({"ok": False, "error": "no session"}), 404
    d = request.get_json(silent=True) or {}
    try:
        boxes = bookmarks.set_check(sid, d.get("role"), d.get("seq"), d.get("idx"), d.get("checked"))
    except (ValueError, TypeError) as e:
        return jsonify({"ok": False, "error": str(e) or "bad request"}), 400
    return jsonify({"ok": True, "boxes": boxes})


import plistlib

SCHED_DIR = os.path.expanduser("~/.claude/scheduled-tasks")
HERE = os.path.dirname(os.path.abspath(__file__))
ROUTINES_META = os.path.join(HERE, "routines-meta")   # Console-owned schedule state
LAUNCH_AGENTS = os.path.expanduser("~/Library/LaunchAgents")
MIST_LAUNCH = os.path.expanduser("~/.local/bin/mist-launch")   # harness maintenance/mist-launch
RUNNER = os.path.join(HERE, "run-routine.sh")
# Keep the routine log OUTSIDE ~/Documents. Documents is TCC-protected, and a
# file created there by the Console app (Python, with the app's own TCC grant)
# gets a com.apple.macl that excludes standalone launchd `bash`. launchd then
# can't open it as StandardOutPath and every routine dies with EX_CONFIG(78)
# before its program runs. ~/Library/Logs is not TCC-gated, so both the app and
# launchd can write it freely. (Diagnosed 2026-06-26.)
ROUTINE_LOG = os.path.expanduser("~/Library/Logs/mist-routines.log")
os.makedirs(os.path.dirname(ROUTINE_LOG), exist_ok=True)
LABEL_PREFIX = "com.mist.routine."


def _parse_routine(path):
    """Read a routine SKILL.md: pull name/description from YAML frontmatter and
    return the prompt body."""
    try:
        with open(path) as f:
            text = f.read()
    except Exception:
        return None
    name, desc, body = None, None, text
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            fm = text[3:end]
            body = text[end + 4:].lstrip("\n")
            for line in fm.splitlines():
                if line.startswith("name:"):
                    name = _yaml_val(line[5:])
                elif line.startswith("description:"):
                    desc = _yaml_val(line[12:])
    return {"name": name, "description": desc, "prompt": body.strip()}


def _yaml_val(raw):
    """Read a scalar frontmatter value: JSON-decode if it's a quoted string
    (how we write them, colon-safe), else return the trimmed raw text."""
    raw = raw.strip()
    if raw[:1] == '"':
        try:
            return json.loads(raw)
        except Exception:
            return raw.strip('"')
    return raw


def _slug(s):
    s = re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")
    return s or "routine"


def _rt_other_keys(fm):
    """The lines of a routine's frontmatter that the editor does not own.

    run-routine.sh reads more keys than the editor shows (fallback_model,
    postcheck, probe_hosts). A save used to write name, description and model
    only, so one edit of a routine's text in the Console removed its postcheck
    and its network probe with no sign. Every other top-level key is kept as it
    was written, with its indented continuation lines."""
    keep, on = [], False
    for ln in (fm or "").splitlines():
        if not ln.strip():
            continue
        if ln[:1] in " \t":
            if on:
                keep.append(ln)
            continue
        on = re.match(r"[A-Za-z_][\w-]*\s*:", ln) is not None and not re.match(r"(name|description|model)\s*:", ln)
        if on:
            keep.append(ln)
    return "".join(ln + "\n" for ln in keep)


def _rt_meta_path(d):
    return os.path.join(ROUTINES_META, d + ".json")


def _rt_load_meta(d):
    try:
        with open(_rt_meta_path(d)) as f:
            return json.load(f)
    except Exception:
        return {"cron": "", "enabled": False}


def _rt_save_meta(d, cron, enabled):
    os.makedirs(ROUTINES_META, exist_ok=True)
    with open(_rt_meta_path(d), "w") as f:
        json.dump({"cron": cron or "", "enabled": bool(enabled)}, f, indent=2)


# The cron and calendar math lives in ops.py, which the operations dashboard
# shares with the routines below.
from ops import cron_to_calendar  # noqa: E402


def _label(d):
    return LABEL_PREFIX + d


def _plist_path(d):
    return os.path.join(LAUNCH_AGENTS, _label(d) + ".plist")


def _loaded_labels():
    """Labels of the launchd jobs loaded in this GUI session, or None when
    launchctl cannot be read (then callers fall back to the plist files)."""
    r = _launchctl(["list"])
    if not r or r.returncode != 0:
        return None
    return {ln.split("\t")[-1] for ln in r.stdout.splitlines()[1:] if ln.strip()}


def _rt_job(d, meta, loaded):
    """Find the launchd job that runs routine d. Returns (label, external, live).

    A routine's job is com.mist.routine.<d>, or the label in its meta
    "launchd" key, or com.exobrain.<d>. external is True when the Console did
    not generate the job (another runner script, or another label): the
    Console must then show it but never rewrite or remove it on save."""
    cands = [(_label(d), _plist_path(d))]
    if meta.get("launchd"):
        cands.append((meta["launchd"], os.path.join(LAUNCH_AGENTS, meta["launchd"] + ".plist")))
    ex = "com.exobrain." + d
    cands.append((ex, os.path.join(LAUNCH_AGENTS, ex + ".plist")))
    for label, path in cands:
        if not os.path.exists(path):
            continue
        try:
            with open(path, "rb") as f:
                argv = plistlib.load(f).get("ProgramArguments") or []
        except Exception:
            argv = []
        external = label != _label(d) or RUNNER not in argv
        live = (label in loaded) if loaded is not None else True
        return label, external, live
    return "", False, False


def _launchctl(args):
    try:
        return subprocess.run(["launchctl"] + args, capture_output=True, text=True, timeout=15)
    except Exception:
        return None


def _apply_schedule(d, cron, enabled):
    """Generate/refresh or remove the launchd job for routine d. Returns (ok, err)."""
    label = _label(d)
    plist = _plist_path(d)
    domain = "gui/%d" % os.getuid()
    # Always boot out the old job first so edits take effect.
    _launchctl(["bootout", "%s/%s" % (domain, label)])
    if not enabled:
        try:
            if os.path.exists(plist):
                os.remove(plist)
        except Exception:
            pass
        return True, None
    try:
        intervals = cron_to_calendar(cron)
    except ValueError as e:
        return False, str(e)
    # Declared through mist-launch when it is installed (harness
    # maintenance/mist-launch): Login Items then shows the job under MIST
    # Console instead of a row called "bash", and the job's file access is
    # the launcher's Full Disk Access rather than bash's. Plain bash otherwise.
    argv = ["/bin/bash", RUNNER, d]
    if os.access(MIST_LAUNCH, os.X_OK):
        argv = [MIST_LAUNCH] + argv
    spec = {
        "Label": label,
        "ProgramArguments": argv,
        "AssociatedBundleIdentifiers": ["com.exobrain.mist-console"],
        "StartCalendarInterval": intervals if len(intervals) > 1 else intervals[0],
        "StandardOutPath": ROUTINE_LOG,
        "StandardErrorPath": ROUTINE_LOG,
        "RunAtLoad": False,
    }
    os.makedirs(LAUNCH_AGENTS, exist_ok=True)
    with open(plist, "wb") as f:
        plistlib.dump(spec, f)
    r = _launchctl(["bootstrap", domain, plist])
    if r is not None and r.returncode != 0:
        # bootstrap can fail if a stale job lingers; surface but keep the plist.
        return True, (r.stderr or "").strip() or None
    return True, None


@app.route("/routines")
def routines():
    """List routines (from ~/.claude/scheduled-tasks) with their Console-owned
    schedule + enabled state."""
    out = []
    loaded = _loaded_labels()
    try:
        for d in sorted(os.listdir(SCHED_DIR)):
            sk = os.path.join(SCHED_DIR, d, "SKILL.md")
            if not os.path.isfile(sk):
                continue
            r = _parse_routine(sk)
            if not r:
                continue
            r["name"] = r.get("name") or d
            r["dir"] = d
            meta = _rt_load_meta(d)
            r["cron"] = meta.get("cron", "")
            label, external, live = _rt_job(d, meta, loaded)
            # The badge and the switch show what launchd really holds, not the
            # meta flag: routines installed outside the Console have no meta
            # and showed "off" while they ran every day.
            r["enabled"] = live
            r["scheduled"] = live
            r["job"] = label
            r["external"] = external
            out.append(r)
    except Exception:
        pass
    return jsonify({"routines": out})


@app.route("/routines/save", methods=["POST"])
def routines_save():
    """Create or update a routine: write SKILL.md (name/description/prompt) and
    apply its schedule via launchd."""
    b = request.get_json(silent=True) or {}
    name = (b.get("name") or "").strip()
    desc = (b.get("description") or "").strip()
    prompt = (b.get("prompt") or "").strip()
    cron = (b.get("cron") or "").strip()
    enabled = bool(b.get("enabled"))
    d = (b.get("dir") or "").strip() or _slug(name)
    if not re.fullmatch(r"[a-z0-9-]+", d or ""):
        return jsonify({"ok": False, "error": "invalid routine id"}), 400
    if not name:
        return jsonify({"ok": False, "error": "name is required"}), 400
    if enabled:  # validate cron before writing anything
        try:
            cron_to_calendar(cron)
        except ValueError as e:
            return jsonify({"ok": False, "error": str(e)}), 400
    rdir = os.path.join(SCHED_DIR, d)
    os.makedirs(rdir, exist_ok=True)
    # Keep a per-routine `model:` line (run-routine.sh passes it as --model)
    # across saves: the editor does not know the field, and dropping it would
    # silently move a routine back to the default model.
    sk_path = os.path.join(rdir, "SKILL.md")
    old_fm = ""
    try:
        with open(sk_path) as f:
            old_text = f.read()
        if old_text.startswith("---"):
            old_fm = old_text[3:].split("\n---", 1)[0]
    except Exception:
        old_fm = ""
    model = (b.get("model") or "").strip()
    if not model:
        m = re.search(r"^model:\s*\"?([^\"\n]+)\"?\s*$", old_fm, re.M)
        model = m.group(1).strip() if m else ""
    fm = "---\nname: %s\ndescription: %s\n%s%s---\n\n%s\n" % (
        json.dumps(name), json.dumps(desc), ("model: %s\n" % model) if model else "",
        _rt_other_keys(old_fm), prompt)
    # Through a temporary file: a routine that starts at this moment reads the
    # old text or the new text, never half of one.
    with open(sk_path + ".tmp", "w") as f:
        f.write(fm)
    os.replace(sk_path + ".tmp", sk_path)
    # A job the Console did not generate (catch-up runner, a harness script,
    # a hand-made plist) keeps its schedule: saving the text must not boot it
    # out or delete its plist.
    meta = _rt_load_meta(d)
    label, external, _live = _rt_job(d, meta, None)
    if external:
        return jsonify({"ok": True, "dir": d, "error": "schedule kept: managed outside the Console by " + label})
    _rt_save_meta(d, cron, enabled)
    ok, err = _apply_schedule(d, cron, enabled)
    return jsonify({"ok": ok, "dir": d, "error": err})


@app.route("/routines/run", methods=["POST"])
def routines_run():
    """Fire a routine now (detached)."""
    d = ((request.get_json(silent=True) or {}).get("dir") or "").strip()
    if not re.fullmatch(r"[a-z0-9-]+", d or ""):
        return jsonify({"ok": False, "error": "invalid routine id"}), 400
    if not os.path.isfile(os.path.join(SCHED_DIR, d, "SKILL.md")):
        return jsonify({"ok": False, "error": "routine not found"}), 404
    try:
        with open(ROUTINE_LOG, "a") as logf:
            subprocess.Popen(["/bin/bash", RUNNER, d], stdout=logf, stderr=logf,
                             start_new_session=True)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    return jsonify({"ok": True})


@app.route("/routines/delete", methods=["POST"])
def routines_delete():
    """Remove a routine entirely: launchd job, schedule meta, and SKILL.md dir."""
    d = ((request.get_json(silent=True) or {}).get("dir") or "").strip()
    if not re.fullmatch(r"[a-z0-9-]+", d or ""):
        return jsonify({"ok": False, "error": "invalid routine id"}), 400
    _apply_schedule(d, "", False)   # bootout + remove plist
    try:
        if os.path.exists(_rt_meta_path(d)):
            os.remove(_rt_meta_path(d))
    except Exception:
        pass
    try:
        shutil.rmtree(os.path.join(SCHED_DIR, d))
    except Exception:
        pass
    return jsonify({"ok": True})


# ---- operations dashboard ------------------------------------------------------
# static/ops.html is the full-screen dashboard for every launchd job and for the
# Discord alert policy. Its API is /ops/api/*, built in ops.py.
import ops  # noqa: E402

OPS = ops.Ops(harness=HARNESS, data_dir=DATA_DIR)
ops.register(app, OPS)

import opschat  # noqa: E402


@app.route("/ops/chat", methods=["POST"])
def ops_chat():
    """The dashboard's Chat controls: open a chat whose first message is the
    state of the clicked item, as this server reads it now. Body: {kind:
    "job", label} | {kind: "discord"} | {kind: "fleet"}, each with an optional
    `focus` that names one row (opschat.py)."""
    if not request.is_json:
        return jsonify({"ok": False, "error": "The request must carry a JSON body."}), 415
    b = request.get_json(silent=True)
    b = b if isinstance(b, dict) else {}
    focus = b.get("focus") if isinstance(b.get("focus"), dict) else None
    kind = b.get("kind")
    try:
        if kind == "job":
            label = str(b.get("label") or "")
            x = OPS.detail(label)
            row = next((j for j in OPS.overview()["jobs"] if j["label"] == label), None)
            seed, title = opschat.job_seed(x, row, focus), opschat.job_title(x, focus)
        elif kind == "discord":
            seed, title = opschat.discord_seed(OPS.discord(), focus), opschat.discord_title(focus)
        elif kind == "fleet":
            seed, title = opschat.fleet_seed(OPS.overview()), "Ops: jobs that need attention"
        else:
            return jsonify({"ok": False, "error": "Unknown kind."}), 400
    except ops.OpsError as e:
        return jsonify({"ok": False, "error": str(e)}), e.status
    sid = _new_session(warm=False)
    s = _sessions[sid]
    s.title = title   # before the send, which names an untitled chat from its text
    _touch(s)
    s.send(seed)
    _save_meta()
    return jsonify({"ok": True, "sid": sid, "title": title})


import mailchat  # noqa: E402


@app.route("/mail/chat", methods=["POST"])
def mail_chat():
    """The Inbox app's "Send to MIST" button: open a chat whose first message
    names one Gmail thread and tells MIST to read it (mailchat.py). Body:
    {threadId, subject?, sender?, snippet?, focus?}. With `focus`, the Mac
    window shows the chat the next time it comes to the front."""
    global _pending_focus
    if not request.is_json:
        return jsonify({"ok": False, "error": "The request must carry a JSON body."}), 415
    b = request.get_json(silent=True)
    d = mailchat.clean(b)
    if not d:
        return jsonify({"ok": False, "error": "The thread id is missing or not valid."}), 400
    title = mailchat.title_for(d)
    sid = _new_session(warm=False)
    s = _sessions[sid]
    s.title = title   # before the send, which names an untitled chat from its text
    _touch(s)
    s.send(mailchat.seed(d))
    _save_meta()
    if isinstance(b, dict) and b.get("focus") is True:
        _pending_focus = sid
    return jsonify({"ok": True, "sid": sid, "title": title})


def _image_blocks(content):
    """Base64 image blocks in a message's content, tool results included."""
    for c in content if isinstance(content, list) else ():
        if not isinstance(c, dict):
            continue
        if c.get("type") == "image" and isinstance(c.get("source"), dict) and c["source"].get("data"):
            yield c
        if c.get("type") == "tool_result":
            yield from _image_blocks(c.get("content"))


def _for_page(ev):
    """The event as the page receives it: base64 images dropped. The page never
    shows them (tool results render as text), yet a screenshot-heavy chat
    replayed 137 MB of them into the web view on every open (s1220: 455 images
    of ~500 KB). History on disk and in memory keeps them; only this copy is
    trimmed, and only when there is something to trim."""
    msg = ev.get("message") if isinstance(ev, dict) else None
    if not isinstance(msg, dict) or not any(True for _ in _image_blocks(msg.get("content"))):
        return ev
    ev = json.loads(json.dumps(ev))
    for c in _image_blocks(ev["message"].get("content")):
        c["source"] = {"type": "omitted", "media_type": c["source"].get("media_type"),
                       "bytes": len(c["source"].get("data") or "")}
    return ev


def _sse(obj):
    # Events carry their seq as the SSE id, so a browser that reconnects sends
    # Last-Event-ID and the stream can resume instead of replaying everything.
    sq = obj.get("seq") if isinstance(obj, dict) else None
    head = f"id: {sq}\n" if isinstance(sq, int) else ""
    return head + "data: " + json.dumps(obj) + "\n\n"


def _import_existing():
    """Surface recent Claude Code conversations as dormant tabs.

    Runs on a thread after the server is up, not at import: the scan reads
    transcript files and held the port closed (and so the window and its chat
    list) for 1 to 1.5 s on every launch. A chat it adds reaches open pages
    over /events like any other new chat."""
    import importer
    time.sleep(5)   # after the first page load and its chat open, not under them
    with _meta_lock:
        known = {s.claude_session_id for s in _sessions.values() if s.claude_session_id}
        known |= {os.path.splitext(os.path.basename(s.import_path))[0]
                  for s in _sessions.values() if s.import_path}
    added = 0
    for info in importer.scan_recent(days=7, min_user_turns=2, skip=known,
                                     cache_path=os.path.join(DATA_DIR, "import-scan.json")):
        sid = "i_" + info["uuid"]
        with _meta_lock:
            if sid in _sessions:
                continue
            s = ClaudeSession(
                id=sid, title=info["title"], claude_session_id=info["uuid"],
                import_path=info["path"], last_activity=info["mtime"], autostart=False)
            _sessions[sid] = s
            _order.append(sid)
            _touch(s, created=True)
        added += 1
    if added:
        _save_meta()


def _periodic_save():
    """The only writer of sessions.json. Wakes when a change is flagged, waits a
    beat so a burst (create + init + retitle) becomes one write, and otherwise
    writes every 10s regardless: last_activity moves on every send and result
    without flagging, and the 10s cadence is what persists it."""
    while True:
        if _meta_dirty.wait(10):
            time.sleep(0.25)
        _meta_dirty.clear()   # before the snapshot: a change landing mid-write re-flags
        _save_meta_now()


def _archiver():
    """Condense chats that have sat untouched for archive.ARCHIVE_AFTER_DAYS
    (see archive.py). Runs a couple of minutes after boot, then daily. Each
    pass is bounded so a first run over hundreds of old chats can't hog the
    server; the rest wait for the next pass."""
    time.sleep(120)
    while True:
        try:
            now = time.time()
            done = 0
            for s in list(_sessions.values()):
                if done >= 60:
                    break
                if not archive.due(s, now) or not s._jsonl:
                    continue
                try:
                    res = archive.condense(s._jsonl)
                except Exception as e:
                    logging.getLogger("mist.archive").warning("condense %s failed: %s", s.id, e)
                    continue
                s.condensed = True
                with s._hist_lock:
                    s.history = []
                    s._history_loaded = False
                done += 1
                if res:
                    logging.getLogger("mist.archive").info(
                        "condensed %s: %d -> %d events", s.id, res[0], res[1])
            if done:
                _save_meta()
        except Exception:
            pass
        time.sleep(24 * 3600)


def _retention_tick():
    try:
        retention.tick(list(_sessions.values()), ClaudeSession._cli_transcript_path,
                       RETENTION_STATE)
    except Exception as e:  # noqa: BLE001 -- the next tick tries again
        logging.getLogger("mist.retention").warning("retention tick failed: %s", e)


def _retention_tick_soon():
    """Run a tick off the request thread: it walks each pinned chat's files."""
    threading.Thread(target=_retention_tick, daemon=True).start()


def _retention_keeper():
    """Hold the CLI transcript clock still for pinned chats, so Claude Code's
    retention sweep never deletes them while they stay pinned (retention.py).
    Sleeps first: the clocks persist, so a late first tick loses nothing, and
    boot (or a test importing app) does not walk session folders."""
    while True:
        time.sleep(retention.TICK_SEC)
        _retention_tick()


def _reaper():
    """Put idle chat backends dormant so they stop pinning RAM/CPU once a
    conversation has gone quiet (see bridge.IDLE_REAP_SEC). Dormant chats keep
    their on-disk transcript and revive on the next send via --resume, so this is
    invisible to the user beyond freeing memory."""
    if IDLE_REAP_SEC <= 0:
        return
    while True:
        time.sleep(60)
        try:
            for s in list(_sessions.values()):
                s.reap_if_idle(IDLE_REAP_SEC)
        except Exception:
            pass


import bridge as _bridge
_bridge.on_meta_dirty = _save_meta   # let a session persist its claude_session_id on init
_bridge.on_activity = lambda s: _registry_publish({"type": "session_updated",
                                                   "session": _session_meta(s.id, s)})
_bridge.start_rate_poller(_sessions)   # keep the usage badges' % near-real-time (free read)

_load_meta()
quickaccess.load()
remote.init()   # tunnel supervisor; a no-op until remote access + tunnel are on


def _serve_tunnel_origin():
    """Second listener, loopback only, on remote.ORIGIN_PORT: the address the
    Cloudflare tunnel points at. Same app, but remote.is_local() treats every
    request that arrives here as non-local, so the tunnel never inherits the
    trust loopback callers have. Loopback keeps it out of reach of a VPN's LAN
    rules and lets the tunnel's public URL survive a network hop."""
    try:
        from werkzeug.serving import make_server
        srv = make_server("127.0.0.1", remote.ORIGIN_PORT, app, threaded=True)
        srv.serve_forever()
    except Exception as e:   # a busy port must not take the Console down
        logging.getLogger("mist.remote").warning("tunnel origin listener not started: %s", e)


threading.Thread(target=_serve_tunnel_origin, daemon=True, name="tunnel-origin").start()
threading.Thread(target=_periodic_save, daemon=True).start()
threading.Thread(target=_reaper, daemon=True).start()
threading.Thread(target=_archiver, daemon=True).start()
threading.Thread(target=_retention_keeper, daemon=True, name="retention").start()
threading.Thread(target=_import_existing, daemon=True, name="importer").start()


if __name__ == "__main__":
    # 0.0.0.0, not loopback: the phone reaches the Console over the LAN or a
    # tunnel. _remote_guard refuses every non-local request unless remote
    # access is on and the caller holds the pairing token.
    app.run(host="0.0.0.0", port=5014, threaded=True, use_reloader=False)
