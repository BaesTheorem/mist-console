"""
bridge.py — manages headless `claude` processes and relays their stream-json
event protocol to subscribers (the SSE endpoint), with per-session history
persistence so conversations survive reloads, tab switches, and app restarts.

A session can be DORMANT (loaded from disk, transcript visible, no process) and
starts its claude process lazily on the first send.
"""
import collections
import json
import logging
import os
import queue
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request

import archive
import embeds
import replay
import v4first

HARNESS = "/Users/alexhedtke/Documents/Exobrain harness"
# API-credit fallback (see claude-api-gate's docstring). Chats run on the plan.
# A chat moves to the API key only after a turn fails on the plan limit AND the
# gate reads the weekly window at 100%; it moves back when the gate closes.
API_GATE = os.path.join(HARNESS, "bin", "claude-api-gate")
PLAN_LIMIT_MARKERS = ("session limit", "weekly limit", "usage limit", "hit your limit",
                      "limit reached", "out of usage credits")


def api_gate_status():
    """(open, reason) from claude-api-gate. Fails closed. The gate spends a held
    limit reset before it opens, and says so in the reason."""
    try:
        r = subprocess.run([API_GATE, "status"], capture_output=True, text=True, timeout=150)
    except Exception:
        return False, ""
    return r.returncode == 0, r.stdout.strip()


def api_gate_open():
    """True only when claude-api-gate says the plan is at its limit. Fails closed."""
    return api_gate_status()[0]


def _find_claude():
    """Locate the `claude` CLI instead of hardcoding one install path.

    WHY: the CLI has moved homes before. It used to live in the npm-global
    prefix; the native installer puts it at ~/.local/bin/claude. A hardcoded
    path survives an upgrade but not a *reinstall by another method*, and the
    failure is opaque — every session dies at spawn with a missing-file error
    and the Console just says "error" on send. Probe the known homes, then
    fall back to PATH.
    """
    candidates = [
        os.path.expanduser("~/.local/bin/claude"),      # native installer
        os.path.expanduser("~/.npm-global/bin/claude"),  # npm global prefix
        "/opt/homebrew/bin/claude",
        "/usr/local/bin/claude",
    ]
    for path in candidates:
        if os.access(path, os.X_OK):
            return path
    return shutil.which("claude") or candidates[0]


CLAUDE = _find_claude()
# Every subprocess we spawn puts the CLI's own directory on PATH, so `claude`
# is callable by name from anything the session shells out to.
CLAUDE_BIN_DIR = os.path.dirname(CLAUDE)
# Persona comes from the harness CLAUDE.md (auto-loaded via cwd=HARNESS), not a side file.
# MIST_CONSOLE_DATA_DIR lets a test instance (or a second Console) keep its
# transcripts and sessions.json away from the live server's data/.
DATA_DIR = (os.environ.get("MIST_CONSOLE_DATA_DIR")
            or os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"))
os.makedirs(DATA_DIR, exist_ok=True)

DEFAULT_PERMISSION_MODE = "bypassPermissions"

# ---- Claude Mods (plugins of function hooks, CLI 2.1.287+) ------------------
# A mod is a plugin folder whose hooks/hooks.json names a TypeScript module; the
# CLI loads every child of CLAUDE_CODE_PLUGIN_DIRS exactly as --plugin-dir
# would, headless included (verified 2026-10-03). The Console ships its own
# folder of them (mods/ in this repo) and watches it, so a saved edit reloads
# the module in every live chat. MIST_CONSOLE_MODS_DIR points elsewhere.
CONSOLE_DIR = os.path.dirname(os.path.abspath(__file__))
MODS_DIR = os.environ.get("MIST_CONSOLE_MODS_DIR") or os.path.join(CONSOLE_DIR, "mods")

# The Console attaches to each backend as a remote drawing surface, the same
# way Claude Code Desktop does: `ui_attach` names the surface and a client id,
# then the UI asks `ui_render` for every site a mod may draw (a pane, the band
# above the prompt, a tool row...) and relays presses back. The CLI accepts
# only desktop / mobile / vscode as surface names; desktop is the one whose
# element table (Box, Text, Button, Input, Select, Svg, Link, Code, Markdown,
# Client) matches what a web view can draw.
UI_SURFACE = "desktop"
UI_CLIENT_ID = "mist-console"
# Engine-originated asks this client answers on a plugin's behalf: its
# clipboard ($.ui.copy) and its composer ($.prompt.read / fill / suggest). The
# CLI waits 5 s for each; UI_ASK_TIMEOUT answers with the "nothing happened"
# shape just before that so a closed window never stalls a hook.
UI_ANSWERS = ["ui_copy", "ui_prompt_read", "ui_prompt_fill", "ui_prompt_suggest"]
UI_ASK_TIMEOUT = 4.5
UI_DEFAULT_VIEWPORT = {"columns": 100, "rows": 40, "isFullscreen": True}
# Pushes the hooks engine sends a remote surface. Ephemeral state, so they are
# broadcast live and not recorded (a replayed status line or toast would be
# stale). ui_log IS recorded: it is a transcript line.
UI_PUSH_SUBTYPES = ("ui_status", "ui_toast", "ui_panes", "ui_invalidate",
                    "ui_focus", "ui_scroll")

# request_user_dialog kinds the Console renders. The CLI only sends a kind the
# host declared in `initialize`, and an undeclared one must NOT be answered
# (the CLI cancels it on its own deadline), so this list is the contract.
DIALOG_KINDS = ["refusal_fallback_prompt"]

# ---- global claude flags (settings -> "claude flags") ----------------------
# Spawn-time switches every NEW backend gets. Persisted in data/flags.json by
# app.py; a change applies when a chat's backend next starts.
FLAGS_PATH = os.path.join(DATA_DIR, "flags.json")
FLAG_DEFAULTS = {
    "prompt_suggestions": True,   # --prompt-suggestions: a predicted next prompt after each turn
    "hook_events": True,          # --include-hook-events: hook_started / hook_response in the stream
    "subagent_text": True,        # --forward-subagent-text: subagent text under its Agent card
    "chrome": False,              # --chrome: Claude in Chrome integration
    "fallback_model": "",         # --fallback-model <id>
    "autocompact": "",            # --autocompact auto|<tokens>
    "max_budget_usd": "",         # --max-budget-usd <amount>
}
FLAGS = dict(FLAG_DEFAULTS)


def load_flags():
    """Read data/flags.json over the defaults (unknown keys dropped)."""
    try:
        with open(FLAGS_PATH) as f:
            saved = json.load(f) or {}
    except Exception:
        saved = {}
    FLAGS.clear()
    FLAGS.update(FLAG_DEFAULTS)
    for k, v in saved.items():
        if k in FLAG_DEFAULTS and isinstance(v, type(FLAG_DEFAULTS[k])):
            FLAGS[k] = v
    return dict(FLAGS)


def save_flags(update):
    """Merge `update` into FLAGS (typed per FLAG_DEFAULTS) and persist."""
    for k, v in (update or {}).items():
        if k not in FLAG_DEFAULTS:
            continue
        want = type(FLAG_DEFAULTS[k])
        if want is bool:
            FLAGS[k] = bool(v)
        else:
            FLAGS[k] = str(v or "").strip()
    try:
        tmp = FLAGS_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(FLAGS, f, indent=1)
        os.replace(tmp, FLAGS_PATH)
    except Exception:
        pass
    return dict(FLAGS)


load_flags()

# Graceful pause (the composer's pause button, next to stop). Stop is the CLI's
# hard interrupt: the turn ends wherever it is. Pause is a mid-turn user message,
# so it reaches the model at its next step; the model finishes the tool call in
# flight, writes a checkpoint and ends the turn on its own. Resume sends the
# matching nudge. Both are recorded as user_text events with a `kind` so the
# page renders them as control chips, not as things Alex typed.
PAUSE_PROMPT = ("[Console: pause requested] Finish only the tool call already in flight, "
                "then stop; start nothing new. End this turn with a short checkpoint "
                "under a '⏸ Paused' heading: what is done, what was in progress, and the "
                "exact next step, so a later resume picks up cleanly. Then wait.")
PAUSE_DISPLAY = "⏸ Pause"
RESUME_PROMPT = "[Console: resume] Pick up from your last checkpoint and carry on with the next step."
RESUME_DISPLAY = "▶ Resume"
# A permission-mode pick that has to move the chat on (pick_permission). The
# first text is what the mist-ask-mode banner buttons always sent, word for word.
MODE_GO_PROMPT = "Permission mode set to {mode}. Go ahead."
MODE_CONTINUE_PROMPT = ("[Console: permission mode] Alex set the permission mode to {mode}. "
                        "The switch restarted the backend, so the step in progress did not "
                        "finish. Continue from that step. If you were about to ask which "
                        "permission mode to use, this pick is the answer: do not ask.")
MODE_CARD_ANSWER = ("This call did not run, and it does not have to: Alex picked the "
                    "permission mode in the Console, and it is now {mode}. Do not ask for "
                    "the mode again. Go ahead with the work.")
MODE_ASK_TOOL = "mist-ask-mode"   # the script that asks Alex for a mode after a plan
HISTORY_CAP = 8000   # max events kept in memory for replay (jsonl keeps all)

# Where the Console answers, and where its own CLI tools live. Both are handed to
# every session's environment so a shell inside a chat can talk back to that chat
# (see ensure_started + the /progress route).
CONSOLE_BIN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bin")
CONSOLE_URL = os.environ.get("MIST_CONSOLE_URL", "http://127.0.0.1:5014")
# Where the CLI keeps its session transcripts (CLAUDE_CONFIG_DIR moves ~/.claude).
CLI_PROJECTS = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR")
                            or os.path.expanduser("~/.claude"), "projects")
# The tool result for a "Chat about this" answer on a permission card.
CHAT_ABOUT_THIS = (
    "Alex chose \"Chat about this\" on the permission card. He has not approved "
    "or denied this call, and it did not run. Do not retry it, and do not do the "
    "same work another way. In plain text, say what the call does, why it is "
    "needed, and what the risk is. Then end your turn and wait for his reply. "
    "If he approves it in chat, run the same call again. It will show a new card.")

# Banners for blocking permission asks (see _notify_permission).
NOTIFY_BIN = os.path.join(HARNESS, "mist-voice", "bin", "mist-notify")

# Progress-event policy. A download posts many updates a second; broadcasting all
# of them is fine (SSE is cheap) but PERSISTING all of them is not — the jsonl is
# replayed on every open, and a 10-minute install would bury the transcript in
# thousands of dead ticks. So intermediate ticks are ephemeral (live subscribers
# only) and only the first event for a bar and its terminal state hit disk: a
# replayed transcript shows each transfer once, in its final state.
PROGRESS_MIN_INTERVAL = 0.15   # seconds between broadcasts per bar (terminal always passes)
PROGRESS_TERMINAL = ("done", "error", "canceled")

# app.py sets this to its _save_meta so a session can persist itself the instant
# its claude_session_id is assigned (on the backend's init event) — otherwise the
# id lives only in memory until the 10s periodic saver, and a window close /
# crash in between reopens the chat empty with its transcript orphaned.
on_meta_dirty = None
# Set by app.py: called with the session when the CLI's title generator names
# a chat (ClaudeSession._ai_title), so the rail and sessions.json follow.
on_title = None
TITLE_INIT_WAIT = 45.0   # seconds _ai_title waits for a backend that starts
# Called with the session when a turn ends (its last_activity just moved), so
# the registry can tell every open page to re-sort its rail.
on_activity = None

# Event slimming. Raw stream-json events carry a `tool_use_result` sidecar that
# nothing in the Console reads; for edits/reads of large files it embeds whole
# file snapshots — one edit to the 13 MB dnd-sheet index.html persisted ~14 MB,
# and a single coding session's jsonl reached 1.5 GB (data/ hit 21 GB, and the
# nightly Exobrain backup ballooned with it). Oversized payloads are stubbed
# before they reach history/disk; a generic string cap then bounds any future
# event shape we haven't met yet. Raise the caps if a feature ever needs the
# full payloads back.
TOOL_RESULT_STUB_OVER = 32_768   # bytes of serialized tool_use_result kept as-is
STRING_CAP = 262_144             # any longer string field is truncated


def _slim_event(obj):
    """Return obj with oversized payloads stubbed/truncated. Copy-on-write:
    the dict already broadcast to live subscribers is never mutated."""
    try:
        out = obj
        tur = obj.get("tool_use_result")
        if tur is not None:
            blob = json.dumps(tur)
            if len(blob) > TOOL_RESULT_STUB_OVER:
                out = dict(obj)
                out["tool_use_result"] = {"_stubbed": True, "_bytes": len(blob)}
        if len(json.dumps(out)) > 2 * STRING_CAP:
            def walk(v):
                if isinstance(v, str) and len(v) > STRING_CAP:
                    return v[:STRING_CAP] + "…[+%d chars stripped]" % (len(v) - STRING_CAP)
                if isinstance(v, list):
                    return [walk(x) for x in v]
                if isinstance(v, dict):
                    return {k: walk(x) for k, x in v.items()}
                return v
            out = walk(out)
        return out
    except Exception:
        return obj

# Context-cost cap. A headless `claude -p --resume` re-bills the WHOLE conversation
# every turn, so a long-lived chat gets expensive — the token sink behind "the
# Console burns tokens during heavy coding". The CLI's auto-compact DOES run in
# headless mode (compact_boundary events show up in Console transcripts), but
# only near the top of the window; well before that point compaction is the
# cheap fix, since it shrinks what every later turn re-bills. So: a one-shot
# notice when occupancy crosses CTX_WARN_PCT and a soft gate at CTX_HARD_PCT
# that holds the first over-threshold send (the next one passes, so the user is
# never locked out), both offering "compact now" (see compact()) alongside "new
# chat". Thresholds match the ctx badge's yellow(60)/red(80) cues in app.js.
CTX_WARN_PCT = 60
CTX_HARD_PCT = 80

# Idle-process reaper. Each open chat holds a live `claude` backend (~300 MB plus
# a steady sliver of CPU) for as long as the Console runs, even when the
# conversation has been untouched for hours — so a day of chat-hopping leaves a
# dozen idle backends pinning GBs of RAM. After IDLE_REAP_SEC of no activity (and
# no in-flight turn) the reaper puts a backend dormant; the next send revives it
# via --resume with full context. This is pure RAM/CPU reclamation: a --resume
# turn re-bills the whole conversation regardless (see the CTX cost note above),
# and the warm prompt cache is already gone after ~5 min idle, so reaping a
# long-idle chat costs zero extra tokens. Set MIST_CONSOLE_IDLE_REAP_SEC=0 to
# disable.
IDLE_REAP_SEC = int(os.environ.get("MIST_CONSOLE_IDLE_REAP_SEC", "900"))
# Background tasks (Agent subagents, run_in_background shells) live inside the
# backend process, so reaping a chat whose turn ended but whose agents still run
# kills them mid-flight (2026-10-15: the backend exited 15m37s after the turn
# ended and three research agents died with it, no API error). While the ledger holds an
# open task the reaper waits, up to BG_TASK_REAP_SEC after the newest task event.
# The ceiling only matters when a terminal event never arrives: a lost
# task_notification must not pin a backend forever. 4 h covers the 2 h cap on a
# background shell plus agents, which emit task_progress as they work.
BG_TASK_REAP_SEC = int(os.environ.get("MIST_CONSOLE_BG_TASK_REAP_SEC", "14400"))
# Seconds to wait for the CLI's answer to a live switch (thinking depth). The
# CLI answers in milliseconds, in the middle of a tool call too; after this
# wait the switch goes to the restart path, which never cuts a turn off.
SWITCH_CALL_TIMEOUT = 10.0


def _iter_jsonl(path):
    """Yield the parsed events of a Console jsonl in order, one line at a time.
    A truncated or corrupt line is skipped, the rest are kept."""
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except Exception:  # noqa: S110, BLE001 -- a corrupt line is skipped, the rest are kept
                pass


# Line prefixes archive.Condenser drops by type alone (it keeps a system event
# only when it is a compact_boundary). In a long chat these are ~98% of the
# lines: stream deltas and system ticks.
_FOLD_DROP = (b'{"type": "stream_event"', b'{"type": "system"')
# How far the parse-free zone stays from the raw tail. A blank or corrupt line
# is not an event, so the tail can reach back past `cap` lines; this many of
# them in the tail would be needed before the shortcut changes the result.
FOLD_MARGIN = 1000


def _iter_jsonl_for_fold(path, cap=None):
    """_iter_jsonl for fold_history(..., cap): the same result, much faster on
    a long chat. A line far enough from the end that it can only reach the
    condenser, and that the condenser drops by its type, is skipped without
    being parsed. The first open of a 257 MB chat went from 1.9 s to 0.7 s of
    server time; json.loads of the stream deltas was most of it."""
    cap = HISTORY_CAP if cap is None else cap
    with open(path, "rb") as f:
        total = sum(buf.count(b"\n") for buf in iter(lambda: f.read(1 << 20), b""))
    zone = total - cap - FOLD_MARGIN
    with open(path, "rb") as f:
        for i, raw in enumerate(f):
            if i < zone and raw.startswith(_FOLD_DROP) and b'"compact_boundary"' not in raw:
                continue
            line = raw.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except Exception:  # noqa: S110, BLE001 -- a corrupt line is skipped, the rest are kept
                pass


def fold_history(events, cap=None):
    """Bound a chat's in-memory replay window without losing its beginning.

    The newest `cap` (default HISTORY_CAP) raw events stay exactly as recorded,
    deltas and all, so a live turn keeps streaming and rewind anchors are exact.
    Everything older goes through archive.Condenser: each assistant message
    becomes one `mist_msg` event and the stream deltas, hook ticks and tool
    sidecars that make up ~97% of a chat's lines are dropped. The raw tail is
    then cut back to the first `user_text` inside it so the seam falls on a turn
    boundary rather than mid-message (a single turn longer than `cap` events
    keeps a mid-message seam, which the renderer already tolerates). Under
    `cap` events the input comes back unchanged.

    WHY: the old window was the last HISTORY_CAP raw events, full stop. The
    FRI work trial chat had 38,893 events for 9 user turns, so the replay
    began three turns from the end and the rail showed a chat with no start.
    138 chats in data/ were over the cap."""
    cap = HISTORY_CAP if cap is None else cap
    tail = collections.deque()
    cond = None
    for obj in events:
        if len(tail) >= cap:
            if cond is None:
                cond = archive.Condenser()
            cond.feed(tail.popleft())
        tail.append(obj)
    if cond is None:
        return list(tail)
    first_user = next((i for i, o in enumerate(tail) if o.get("type") == "user_text"), None)
    if first_user:
        for _ in range(first_user):
            cond.feed(tail.popleft())
    return cond.finish() + list(tail)

# Live rate-limit store, refreshed from each Console turn's rate_limit_event.
# WHY: the usage badges' % comes from ~/.claude/usage-cache.json, which only the
# interactive-CLI statusline refreshes. During Console-only use that cache goes
# stale and, once its window's resets_at passes, the front-end drops it and the
# 7d badge goes BLANK. The headless stream still emits rate_limit_event every
# turn carrying the live resets_at + status (but not the %), so we persist that
# here and /usage merges it — keeping a fresh reset countdown + blocked status
# (and preserving the cached % while the window hasn't rolled) so the badge
# stays populated whenever MIST has run at least one turn.
RATE_LIVE_PATH = os.path.join(DATA_DIR, "rate-live.json")
_rate_lock = threading.Lock()


def record_rate_limit(info):
    """Persist a live rate_limit_event's resets_at + status per window (atomic)."""
    # Only the weekly window exists: Anthropic removed the 5-hour window on
    # 2026-11-01, so a stray five_hour event is ignored.
    t = (info or {}).get("rateLimitType")
    if t != "seven_day":
        return
    now = int(time.time())
    rec = {"resets_at": info.get("resetsAt"), "status": info.get("status"),
           "ts": now}
    if not rec["resets_at"]:
        return
    # Threshold events (seven_day ones, in practice) also carry the live
    # utilization of the other windows under unifiedWindows. Keep it: /usage treats
    # it as a probe-quality % and it costs no API call.
    if isinstance(info.get("utilization"), (int, float)):
        rec["utilization"] = float(info["utilization"])
    extra = {}
    for k, w in (info.get("unifiedWindows") or {}).items():
        if k == t or k != "seven_day" or not isinstance(w, dict):
            continue
        if isinstance(w.get("utilization"), (int, float)) and w.get("resetsAt"):
            extra[k] = {"utilization": float(w["utilization"]),
                        "resets_at": w["resetsAt"], "ts": now}
    with _rate_lock:
        try:
            with open(RATE_LIVE_PATH) as f:
                d = json.load(f) or {}
        except Exception:
            d = {}
        d[t] = rec
        for k, w in extra.items():
            prev = d.get(k) or {}
            # Keep that window's own status; only refresh its % and reset.
            d[k] = {**prev, **w, "status": prev.get("status")}
        tmp = RATE_LIVE_PATH + ".tmp.%d" % os.getpid()
        try:
            with open(tmp, "w") as f:
                json.dump(d, f)
            os.replace(tmp, RATE_LIVE_PATH)
        except Exception:
            pass
    # A rate_limit_event means a real turn just ran, so the 7d window is
    # ACTIVE right now — the one safe moment to read the live utilization %.
    maybe_probe_rate_util()


# Live utilization %, read from the account API: GET api.anthropic.com/api/oauth/usage
# with Claude Code's own subscription OAuth token returns per-window utilization
# (0-100) and resets_at. It is a METADATA READ — no message is sent, no tokens are
# consumed, and it does not open or extend a rate-limit window (verified: three
# consecutive reads return identical numbers). That retires the old probe, which
# sent a real 1-token haiku /v1/messages call to harvest response headers and
# therefore could only safely fire right after a turn, inside an already-open
# window — leaving the % stale whenever the Console sat idle.
#
# Being free and side-effect-less, it can poll on a timer (see start_rate_poller):
# every RATE_POLL_ACTIVE_SEC while someone is looking at a Console window (any
# live SSE subscriber), every RATE_POLL_IDLE_SEC otherwise, plus an immediate
# read after each turn's rate_limit_event. /usage merges the result in as the
# authoritative %.
RATE_UTIL_PATH = os.path.join(DATA_DIR, "rate-util.json")
_PROBE_MIN_INTERVAL = 20           # floor between reads (post-turn bursts coalesce)
RATE_POLL_ACTIVE_SEC = 60          # someone has a Console window open
RATE_POLL_IDLE_SEC = 600           # server running, nobody watching
# The endpoint rate-limits its own readers: under a fixed 60s poll it answered
# 429 on every other call (601 failures in one log window), because a success
# reset the backoff straight back to 60s and the next call tripped it again.
# The interval is adaptive now: a 429 doubles it, a success walks it back down
# by PROBE_STEP but never below the last interval that 429'd plus one step, so
# the poll settles just above whatever spacing the endpoint tolerates instead
# of oscillating across it.
PROBE_STEP = 15
_probe_state = {"last_ts": 0.0, "fails": 0, "next_ok": 0.0,
                "interval": float(RATE_POLL_ACTIVE_SEC), "floor": 0.0}
_probe_state_lock = threading.Lock()
_PROBE_BACKOFF_MAX = 900           # cap on the 429 backoff (seconds)


def probe_interval():
    with _probe_state_lock:
        return _probe_state["interval"]
_usage_log = logging.getLogger("mist.usage")


def _read_oauth_token():
    """Claude Code's subscription OAuth access token, read fresh from Keychain
    (Claude Code keeps it refreshed; reading per-probe means we always get a
    current token, or None if absent/locked)."""
    try:
        out = subprocess.run(
            ["security", "find-generic-password", "-s", "Claude Code-credentials", "-w"],
            capture_output=True, text=True, timeout=5)
        if out.returncode != 0:
            return None
        return (json.loads(out.stdout).get("claudeAiOauth") or {}).get("accessToken")
    except Exception:
        return None


def _iso_to_epoch(raw):
    try:
        from datetime import datetime
        return int(datetime.fromisoformat(raw).timestamp())
    except Exception:
        return None


def _probe_rate_util():
    """Read GET /api/oauth/usage (free, no side effects) and persist per-window
    utilization. Silent no-op on any failure (expired token, offline) so the
    badge falls back to the live reset countdown and the CLI cache."""
    token = _read_oauth_token()
    if not token:
        return
    # cedar_ember=1 adds the plan's limit resets (the CLI's /limit-reset grants)
    # to the same free read; the server only answers it to a CLI surface, so the
    # request carries the CLI's own x-app and User-Agent. See bin/limit-reset
    # in the harness for the claim side.
    req = urllib.request.Request(
        "https://api.anthropic.com/api/oauth/usage?cedar_ember=1&skip_spend=1",
        headers={"Authorization": "Bearer " + token,
                 "anthropic-beta": "oauth-2025-04-20",
                 "User-Agent": "claude-cli/%s (external, cli)" % _cli_version(),
                 "x-app": "cli"})
    try:
        with v4first.opener.open(req, timeout=15) as resp:   # v4 first: an AAAA stall cost 15s a poll
            data = json.loads(resp.read().decode()) or {}
    except urllib.error.HTTPError as e:
        _probe_failed("HTTP %s" % e.code)
        return
    except Exception as e:
        _probe_failed(repr(e))
        return
    with _probe_state_lock:
        st = _probe_state
        if st["fails"]:
            _usage_log.warning("usage probe recovered after %d failure(s); polling every %ds",
                               st["fails"], st["interval"])
        st["fails"] = 0
        # Ease back toward the fast cadence, but stay a step above the spacing
        # that last drew a 429 (see PROBE_STEP).
        st["interval"] = max(float(RATE_POLL_ACTIVE_SEC), st["floor"] + PROBE_STEP,
                             st["interval"] - PROBE_STEP)
        # Post-turn probes (record_rate_limit) ride the same budget: at most one
        # extra read per half interval.
        st["next_ok"] = time.time() + st["interval"] / 2
    rec, now = {}, int(time.time())
    for win in ("seven_day",):
        w = data.get(win) or {}
        util = w.get("utilization")
        if util is None:
            continue
        try:
            # The endpoint reports 0-100; rate-util.json keeps the 0-1 fraction
            # the old header probe wrote, so /usage and its readers don't change.
            rec[win] = {"utilization": float(util) / 100.0,
                        "resets_at": _iso_to_epoch(w.get("resets_at") or ""),
                        "status": None,
                        "ts": now}
        except (TypeError, ValueError):
            continue
    _write_limit_resets(data.get("cedar_ember"), now)
    if not rec:
        return
    tmp = RATE_UTIL_PATH + ".tmp.%d" % os.getpid()
    try:
        with open(tmp, "w") as f:
            json.dump(rec, f)
        os.replace(tmp, RATE_UTIL_PATH)
    except Exception:
        pass


LIMIT_RESETS_PATH = os.path.join(DATA_DIR, "limit-resets.json")
_cli_version_cache = {}


def _cli_version():
    """The installed CLI's version for the usage read's User-Agent (cached)."""
    v = _cli_version_cache.get("v")
    if v:
        return v
    v = "2.1.310"
    try:
        out = subprocess.run([_find_claude(), "--version"], capture_output=True, text=True, timeout=10)
        first = (out.stdout.split() or [""])[0]
        if first and first[0].isdigit():
            v = first
    except Exception:
        pass
    _cli_version_cache["v"] = v
    return v


def _write_limit_resets(block, now):
    """Persist the usage read's limit-reset block (grants with a count left, the
    at-limit state) for /usage and the top-bar strip. A missing block clears it,
    so a grant that was spent elsewhere disappears on the next read."""
    grants = []
    if isinstance(block, dict):
        for g in block.get("grants") or []:
            if isinstance(g, dict) and isinstance(g.get("id"), str) and (g.get("resets_left") or 0) > 0:
                grants.append({k: g.get(k) for k in ("id", "label", "type", "resets_left", "resets_total",
                                                     "ends_at", "clears", "paused", "usable_now",
                                                     "use_requires_limit", "unavailable_reason")})
    rec = {"ts": now, "grants": grants,
           "at_limit": bool(isinstance(block, dict) and block.get("at_limit")),
           "exhausted": list((block or {}).get("exhausted") or []) if isinstance(block, dict) else [],
           "ineligible_reason": (block or {}).get("ineligible_reason") if isinstance(block, dict) else None}
    tmp = LIMIT_RESETS_PATH + ".tmp.%d" % os.getpid()
    try:
        with open(tmp, "w") as f:
            json.dump(rec, f)
        os.replace(tmp, LIMIT_RESETS_PATH)
    except Exception:
        pass


def read_limit_resets():
    try:
        with open(LIMIT_RESETS_PATH) as f:
            rec = json.load(f) or {}
        return rec if isinstance(rec, dict) else {}
    except Exception:
        return {}


def _probe_failed(why):
    """The endpoint itself is rate limited (it 429s under the 60s poll plus
    post-turn bursts, retry-after 0). A silent failure left the % frozen with
    nothing in any log, so: say so once per failure streak, and back off
    exponentially (60s, 120s, ... capped) so the poller stops feeding the 429."""
    with _probe_state_lock:
        st = _probe_state
        st["fails"] += 1
        n = st["fails"]
        if why == "HTTP 429":
            # Remember the spacing that was too tight, then double it.
            st["floor"] = max(st["floor"], st["interval"])
            st["interval"] = min(_PROBE_BACKOFF_MAX, st["interval"] * 2)
            delay = st["interval"]
        else:
            delay = min(_PROBE_BACKOFF_MAX, RATE_POLL_ACTIVE_SEC * (2 ** min(n - 1, 6)))
        st["next_ok"] = time.time() + delay
    if n in (1, 5) or n % 20 == 0:
        _usage_log.warning("usage probe failed (%s), %d in a row, next try in %ds",
                           why, n, delay)


def maybe_probe_rate_util():
    """Throttled, non-blocking trigger (the read is free; the floor just keeps a
    burst of back-to-back turns from stampeding the endpoint, and the 429
    backoff holds it off while the endpoint is refusing us)."""
    with _probe_state_lock:
        now = time.time()
        if now - _probe_state["last_ts"] < _PROBE_MIN_INTERVAL:
            return
        if now < _probe_state["next_ok"]:
            return
        _probe_state["last_ts"] = now
    threading.Thread(target=_probe_rate_util, daemon=True).start()


def start_rate_poller(sessions):
    """Poll the free usage read on a timer so the badges stay near-real-time even
    while the Console just sits there: usage spent in the interactive CLI, in a
    background routine, or on the phone shows up within a minute, not on the next
    Console turn. Faster while any chat has a live SSE subscriber (a window is
    actually looking at the badges), slower when nobody is."""
    def loop():
        while True:
            try:
                watched = any(s._subscribers for s in list(sessions.values()))
            except Exception:
                watched = False
            maybe_probe_rate_util()
            time.sleep(max(probe_interval(), RATE_POLL_ACTIVE_SEC) if watched
                       else RATE_POLL_IDLE_SEC)
    threading.Thread(target=loop, daemon=True).start()


# Scoped to Console sessions only (see _build_cmd). Stops MIST from talking at
# the room unprompted, without stopping her from handing over a file when asked.
# The Console already serves and plays .mp3/.wav inline (see _AUDIO_EXTS in
# app.py), so an audio *reply* is just another embed. What doesn't belong in a
# chat window is unrequested noise through the speakers.
NO_VOICE_PROMPT = (
    "You are running inside the MIST Console, a chat surface that renders audio "
    "inline but never expects sound it wasn't asked for. Do NOT speak aloud on "
    "your own initiative: no bare mist-say (it plays by default), no afplay, no "
    "`say`, no mist-notify sounds, nothing that comes out of the speakers unbidden. "
    "Default to text.\n"
    "When Alex explicitly asks for an audio or spoken response, render it and embed "
    "it: pipe your reply text to "
    "`'/Users/alexhedtke/Documents/Exobrain harness/mist-voice/.venv/bin/python' "
    "'/Users/alexhedtke/Documents/Exobrain harness/mist-voice/scripts/narrate.py' - "
    "-o '/Users/alexhedtke/Documents/Exobrain harness/tmp/audio/<name>.mp3'`, then put "
    "`![reply](/Users/alexhedtke/Documents/Exobrain harness/tmp/audio/<name>.mp3)` in "
    "your message so the Console shows a player. Write the path RAW, with literal "
    "spaces, and never percent-encode it. Always include the written text too; the audio "
    "is an addition to the reply, not a replacement for it. Synthesis is slower than "
    "real time, so keep spoken replies short and wrap the render in `mist-progress run`."
)

# The Console renders a first-class recipe card (ingredients checklist, step
# timers, a full-screen cooking mode) whenever the model emits a ```recipe
# fence. This prompt teaches the model the contract; static/app.js renders it.
RECIPE_PROMPT = (
    "When you give Alex a recipe, the Console renders it as an interactive "
    "recipe card with a cooking mode and clickable timers. Emit the recipe as a "
    "fenced code block with language `recipe` containing ONE JSON object:\n"
    '{"title": str, "serves": str, "time": {"prep": str, "cook": str, "total": str}, '
    '"ingredients": [str, ...] or [{"group": str, "items": [str, ...]}, ...], '
    '"steps": [{"text": str, "timer": seconds} or str, ...], "notes": str}\n'
    "Set \"timer\" (integer seconds) on every step that involves timed waiting "
    "(simmer, bake, rest, proof); omit it otherwise. Only title, ingredients, "
    "and steps are required. Keep prose around the block brief: the card IS "
    "the recipe. Use the block for any real recipe, not for one-line food tips.\n"
    "Also add \"cfe\", which gives the card its Cooking for Engineers table view: "
    '{"before": [str], "ops": [{"op": str, "in": [...], "timer": seconds, "name": str}]}. '
    "An int in \"in\" is an ingredient index (the flattened list, from 0); \"@k\" is "
    "the result of op k (earlier ops only). Each ingredient goes into exactly one op, "
    "each op except the last feeds exactly one later op, and the last op is the "
    "finished dish. \"op\" is a short verb phrase (\"whisk\", \"simmer 10 min\"); "
    "\"before\" holds setup steps (preheat the oven); \"name\" labels a sub-recipe. "
    "For a recipe in the vault, run `recipes/bin/recipe card \"<title>\"` and paste "
    "its fence instead of typing the recipe."
)

# Markdown task lines (`- [ ] item`) render as real checkboxes whose state is
# saved per message (static/app.js hydrateTaskBoxes, bookmarks.py). This prompt
# tells the model when a list should be one.
CHECKLIST_PROMPT = (
    "This Console renders GitHub-style task lines (`- [ ] item`) as interactive "
    "checkboxes whose ticked state is saved per message. Use them, judiciously, "
    "whenever you hand Alex things for HIM to do: recommended edits to something, "
    "a to-do list, steps he has to carry out by hand, items to review or decide. "
    "Plain bullets stay plain for findings, options, explanations, or anything "
    "that is not an action of his. Never use task lines for work you are doing "
    "yourself, and never pre-tick a box (`- [x]`) unless the item is already done."
)

# 3D models embed as an orbitable viewer (static/model.js + vendor/three.js);
# this prompt is how the model learns to show a part instead of a render of it.
MODEL_PROMPT = (
    "This Console renders 3D models inline. `![name](/abs/path.stl)` (also .3mf, "
    ".obj, .glb, .gltf) becomes a turntable viewer Alex can orbit, zoom and reset, "
    "with the part's measured size in mm in the caption and a Save to Downloads "
    "button. Use it whenever you design or inspect a printable part or any mesh: "
    "embed the model file itself, not just a rendered PNG. The file can sit in any "
    "project under ~/Documents, the vault, Desktop, or the harness (for example "
    "`3dprint/out/`), never /tmp, and the path is written RAW with literal spaces, "
    "never percent-encoded. Embed each part of a multi-part print separately."
)

# The Console renders a real, in-place progress element (see /progress + the
# `progress` event), so a long download/upload/install never looks like a hang.
# Every session gets the `mist-progress` CLI on PATH plus the env vars it needs
# to address THIS chat, and this prompt is how the model learns it exists.
PROGRESS_PROMPT = (
    "This Console renders live progress bars. Whenever a command you run has to "
    "download, upload, install, clone, sync, or otherwise transfer something that "
    "takes more than a few seconds, run it through `mist-progress run --label "
    "\"<what it is>\" -- <command>` (it passes the command's output through "
    "unchanged and draws a bar that updates in place in this chat). For work "
    "whose progress you compute yourself, use `mist-progress start/set/done`. "
    "Never leave the user watching a silent wait."
)


class _Cards(dict):
    """The open cards of one chat (ClaudeSession._pending_perms). It tells the
    session each time the set changes, so the chat's `waiting` state on the
    rail follows every path that opens, answers or drops a card."""

    def __init__(self, changed):
        super().__init__()
        self._changed = changed

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        self._changed()

    def pop(self, *args):
        had = len(self)
        out = super().pop(*args)
        if len(self) != had:
            self._changed()
        return out

    def clear(self):
        had = len(self)
        super().clear()
        if had:
            self._changed()


class ClaudeSession:
    """One conversation: a persisted event history + (lazily) a claude process."""

    def __init__(self, id=None, title=None, pinned=False, claude_session_id=None,
                 last_activity=None, autostart=True, import_path=None,
                 permission_mode=DEFAULT_PERMISSION_MODE, model=None, cwd=HARNESS,
                 pin_order=0, effort=None):
        self.id = id
        self.title = title
        # True while the title is the cut of the first message that send() gave
        # it. _ai_title() then replaces it. A title that Alex or a seeded chat
        # set is never auto, so the generator leaves it alone.
        self.title_auto = False
        self._titling = False
        self.pinned = pinned
        self.pin_order = pin_order   # manual sort position among pinned chats
        self.import_path = import_path   # Claude Code jsonl to lazily import on open
        self._import_done = False
        self.last_activity = last_activity or time.time()
        self.claude_session_id = claude_session_id   # for --resume after a restart
        self.permission_mode = permission_mode
        self.model = model
        self.effort = effort   # None -> omit --effort, let the CLI use its default
        self.cwd = cwd

        self.proc = None
        self.alive = False
        self.session_id = None
        self.last_init = None
        self.context_pct = None
        self._last_msg_usage = None  # usage of the latest assistant message (single-call snapshot)

        self.history = []
        self._jsonl = os.path.join(DATA_DIR, f"{id}.jsonl") if id else None
        self._subscribers = []
        self._lock = threading.Lock()
        self._hist_lock = threading.Lock()
        # stdin is a line-oriented JSON protocol shared by several writers (send,
        # control responses, interrupt, stop_task, the reader thread's auto-
        # decline). Interleaved partial writes corrupt it — a pasted image is
        # megabytes, far beyond one pipe write — so every write holds this lock.
        # Deliberately NOT self._lock: a big image write can block until the CLI
        # drains the pipe, and that must not stall the rest of the session.
        self._stdin_lock = threading.Lock()
        self._ev_seq = 0             # monotonic event stamp (see stream() dedup)
        self._resume_tried = False
        self._started_at = 0.0
        self._saw_init = False
        self._intentional_stop = False
        self._turn_active = False    # a send is in flight (no result yet); blocks reaping
        # The CLI is inside a turn: set at its `init` (one per turn, and none at
        # a bare spawn; claude 2.1.341), cleared at the `result`. It also covers
        # a turn that the CLI starts by itself after a background task ends,
        # which _turn_active does not see.
        self._cli_turn = False
        # Why this backend must start again, or None: a switch that needs a
        # new process arrived while a turn ran, so the stop waits for the next
        # send that starts a turn (_restart_or_defer).
        self._restart_pending = None
        self._pause_pending = False  # a pause was sent; the next result marks the chat paused
        self.paused = False          # last turn ended on a pause; cleared by the next send
        self.api_mode = False        # next spawn goes through claude-api-gate (plan at its limit)
        self._api_running = False    # the live backend is on the API key
        self._ctx_warned = False     # one-shot soft warning at CTX_WARN_PCT
        self._ctx_override = False    # one-shot hard-cap override (next send passes)
        self._ctl_seq = 0            # control_request id counter (stop_task)
        self._pending_stops = {}     # control request_id -> task_id awaiting ack
        # Background tasks (Agent subagents, backgrounded shells) the LIVE backend
        # owns: task_id -> description. They die with the process, so whatever is
        # still here when it exits gets a synthesized terminal event (see
        # _close_open_tasks); otherwise the monitor shows them "running" forever.
        self._open_tasks = {}
        # Same ids, with what the fleet panel shows (/fleet): type, start time,
        # background flag, newest progress line. Kept beside _open_tasks, not in
        # it, so the ledger's id -> description contract stays as tested.
        self._task_info = {}
        self._turn_started = 0.0     # time the open turn was sent (0 = no turn)
        self._last_task_event = 0.0  # time of the newest task_* event (reaper grace)
        self._pending_perms = _Cards(self._sync_waiting)   # can_use_tool request_id -> {input, suggestions}
        self._waiting_sent = ""      # the value the registry feed last carried
        # Time mist-ask-mode asked Alex which mode to work in, or None. While it
        # is set, a mode pick from any surface answers the ask (pick_permission).
        # Persisted in sessions.json so a Console restart does not drop the ask.
        self.mode_ask = None
        self._init_sent = False      # control-protocol initialize handshake sent?
        self._progress = {}          # progress bar id -> {last: ts, done: bool}
        self._pending_ctl = {}       # control request_id -> {"ev": Event, "resp": dict}
        # Mods + remote surface (see UI_SURFACE above). mod_status: the pinned
        # status line per plugin ($.ui.status); panes: the pane roster as the
        # engine last pushed it; _pending_ui_asks: engine-originated asks
        # (ui_copy, ui_prompt_*) waiting on the front end, answered with their
        # default when it does not answer in time.
        self.mod_status = {}
        self.panes = None
        self._pending_ui_asks = {}
        self._ui_viewport = dict(UI_DEFAULT_VIEWPORT)
        self._ui_attached = False
        self._ctx_window = 0         # context window of the last result (for compaction math)
        # Rewind: the next spawn resumes the conversation truncated at this CLI
        # message uuid (--resume-session-at + --fork-session). See rewind()/branch().
        self._resume_at = None
        self._fork_next = False      # next spawn adds --fork-session (whole-chat branch)
        # Expired transcript (see replay.py). _seed_pending: this chat's CLI
        # session file is gone, so the next spawn starts fresh and the next
        # send carries the conversation rebuilt from data/<id>.jsonl. It clears
        # on the init that follows a seeded send (_seed_inflight), so a seeded
        # spawn that dies first gets the replay again on the retry.
        self._seed_pending = False
        self._seed_inflight = False
        self._resume_missing = False  # stderr said "No conversation found" (see _watch)
        self._inflight = None         # (content, seq) of the send awaiting its turn
        self.condensed = False       # condensed transcript (see archive.py); rail folds it
        self.archived = False        # hidden from the rail by Alex; see /sessions/<id>/archive
        self.archived_at = None

        # History loads lazily on first open (snapshot_history), NOT here. At
        # startup app.py constructs a ClaudeSession for every saved chat; eagerly
        # reading each one's full jsonl made cold start scale with the whole
        # data/ corpus (GBs). Dormant sessions now cost nothing until viewed.
        self._history_loaded = False
        if autostart:
            self.ensure_started()

    # ---- history persistence ----------------------------------------------
    def _load_history(self):
        # The ENTIRE load happens under _hist_lock. The old shape (set the flag
        # under the lock, then append outside it) let a second reader — another
        # window opening the same chat, or a live _record during the load — see a
        # half-loaded list and render a truncated transcript, or interleave a
        # fresh event in front of older history lines.
        with self._hist_lock:
            if self._history_loaded:
                return
            self._history_loaded = True
            if not self._jsonl or not os.path.exists(self._jsonl):
                return
            try:
                # One streaming pass over the jsonl (a chat can be hundreds of
                # MB, so it is never read into memory whole): the newest
                # HISTORY_CAP events stay raw, everything older is condensed on
                # the way through (see fold_history), so the replay still
                # starts at the first message. This is lazy, per chat, on first
                # open; cold start never touches it.
                loaded = fold_history(_iter_jsonl_for_fold(self._jsonl))
                # Anything recorded while we were reading the file is NEWER than
                # every line in it — it belongs after the loaded tail. Except
                # events this process recorded BEFORE the first open (a chat
                # seeded from a notification tap, a quick-entry send): those are
                # in memory and on disk both, so the file's copy is dropped by
                # seq, or the seed showed twice (2026-09-30).
                have = {o.get("seq") for o in self.history if isinstance(o.get("seq"), int)}
                if have:
                    loaded = [o for o in loaded if o.get("seq") not in have]
                self.history = loaded + self.history
                # keep the event stamp monotonic across dormancy (stream() dedup
                # compares live queue stamps against replayed history stamps)
                for obj in self.history:
                    s = obj.get("seq")
                    if isinstance(s, int) and s > self._ev_seq:
                        self._ev_seq = s
                # restore context % from the last context event we saw
                for obj in reversed(self.history):
                    if obj.get("type") == "context":
                        self.context_pct = obj.get("pct")
                        break
            except Exception:  # noqa: S110, BLE001 -- best effort: an unreadable jsonl opens empty rather than failing the page
                pass

    def _record(self, obj):
        obj = _slim_event(obj)
        # Media a reply embeds is copied aside now, so the bubble keeps showing
        # this version even if the file is overwritten later (see embeds.py).
        embeds.snapshot_event(obj)
        with self._hist_lock:
            self.history.append(obj)
            if len(self.history) > HISTORY_CAP:
                # Condense the older half rather than drop it, so a page that
                # reconnects to a long live session still replays from the top.
                # Runs once per HISTORY_CAP/2 new events; milliseconds.
                self.history = fold_history(self.history, HISTORY_CAP // 2)
            # The file append stays under the lock too: a large event is many
            # write() syscalls, and two threads appending concurrently interleave
            # them — both lines land mangled and replay silently skips them.
            if self._jsonl:
                try:
                    with open(self._jsonl, "a") as f:
                        f.write(json.dumps(obj) + "\n")
                except Exception:
                    pass

    def snapshot_history(self):
        self._load_history()   # lazy: read this chat's jsonl tail on first open
        with self._hist_lock:
            return list(self.history)

    def ensure_imported(self):
        """First time an imported tab is opened, convert its Claude Code jsonl
        into display events (then they persist to data/<id>.jsonl like any chat)."""
        if self._import_done or not self.import_path:
            return
        self._import_done = True
        # History is loaded lazily, so pull it in before deciding whether to
        # import — otherwise an already-converted chat looks empty on a fresh
        # process and we'd re-import, duplicating every event into the jsonl.
        self._load_history()
        if self.history:
            return
        try:
            import importer
            for ev in importer.convert(self.import_path):
                self._record(ev)
        except Exception:
            pass

    # ---- process lifecycle ------------------------------------------------
    def _build_cmd(self):
        cmd = [CLAUDE, "-p",
               "--input-format", "stream-json",
               "--output-format", "stream-json",
               "--include-partial-messages", "--verbose"]
        if self.permission_mode == "bypassPermissions":
            cmd.append("--dangerously-skip-permissions")
        elif self.permission_mode:
            cmd += ["--permission-mode", self.permission_mode]
        # Route every "ask" permission decision back to us over the control
        # protocol as a can_use_tool control_request (see _handle_control_request
        # + respond_permission), so default/acceptEdits/plan modes surface real
        # Allow/Deny cards in the UI instead of silently auto-running. Bypass
        # gets it too: the CLI itself never asks there, but a PreToolUse hook
        # that returns "ask" (the harness guard-identity hook) does, and with
        # no prompt tool that ask became a silent deny. Probed 2026-10-22:
        # bypass + stdio routes the hook ask as can_use_tool, and ordinary
        # tool calls still run with no request.
        if self.permission_mode:
            cmd += ["--permission-prompt-tool", "stdio"]
        # AskUserQuestion is an interactive picker. In the non-bypass modes it
        # arrives over the same control protocol as any other ask (a can_use_tool
        # with requires_user_interaction) and the answers ride back inside
        # updatedInput, so the Console renders it as a question card (see
        # _handle_control_request / respond_permission; confirmed live against
        # claude 2.1.261). With --dangerously-skip-permissions there is no prompt
        # tool and no TTY, so the picker would auto-dismiss with no answer:
        # disable it there so the model asks in plain text instead.
        if self.permission_mode == "bypassPermissions" or not self.permission_mode:
            cmd += ["--disallowed-tools", "AskUserQuestion"]
        # Full MCP parity with the interactive CLI: load every scope (user +
        # project + local) — the local stdio servers (things3/fitbit/withings),
        # linkedin (uvx @latest), and the claude.ai OAuth connectors
        # (Gmail/Calendar/Drive/MyChart). No --strict-mcp-config, so claude uses
        # its normal full resolution. The @latest/uvx servers resolve over the
        # network, so they connect a beat slower than the local ones.
        if self.claude_session_id and not self._resume_tried and not self._seed_pending:
            cmd += ["--resume", self.claude_session_id]  # restore model context
            if self._resume_at:
                # Truncating resume: keep the CLI transcript up to and including
                # this entry, drop the rest, and fork so the original session
                # file stays intact. Confirmed 2026-09-20 against claude 2.1.278:
                # only entries after the LAST compaction are addressable, which
                # rewind_plan() checks before anything is truncated.
                cmd += ["--resume-session-at", self._resume_at, "--fork-session"]
            elif self._fork_next:
                cmd += ["--fork-session"]   # a branch of the whole conversation
        if self.model:
            cmd += ["--model", self.model]
        # Thinking depth. Omitted entirely when unset so the CLI applies its own
        # default; an unrecognised value is only warned about, not rejected, so
        # the valid set is enforced at the route (_VALID_EFFORTS in app.py).
        if self.effort:
            cmd += ["--effort", self.effort]
        # A display name for the CLI's own session list (`claude --resume`
        # picker, `claude agents`), so a Console chat is findable from a
        # terminal too. rename_live() keeps it in step with a rail rename.
        if self.title:
            cmd += ["--name", self.title[:80]]
        # Global switches (settings -> claude flags; bridge.FLAGS).
        if FLAGS.get("prompt_suggestions"):
            cmd += ["--prompt-suggestions"]       # prompt_suggestion after each turn
        if FLAGS.get("hook_events"):
            cmd += ["--include-hook-events"]      # hook_started / hook_response
        if FLAGS.get("subagent_text"):
            cmd += ["--forward-subagent-text"]    # subagent text, parent_tool_use_id set
        if FLAGS.get("chrome"):
            cmd += ["--chrome"]
        if FLAGS.get("fallback_model"):
            cmd += ["--fallback-model", FLAGS["fallback_model"]]
        if FLAGS.get("autocompact"):
            cmd += ["--autocompact", FLAGS["autocompact"]]
        if FLAGS.get("max_budget_usd"):
            cmd += ["--max-budget-usd", FLAGS["max_budget_usd"]]
        # Thinking display. The current model family (Fable 5 / Opus 5 and
        # kin) defaults thinking display to "omitted": the API streams
        # thinking blocks whose text is EMPTY (only estimated_tokens ticks),
        # so the UI's thinking cards render blank. "summarized" opts into a
        # readable summary of the reasoning. Visibility only — thinking runs
        # and bills the same either way; raw chain of thought is never sent.
        # The summary is per STRETCH of thought: while a stretch runs the API
        # sends nothing (no deltas, no thinking_tokens ticks), then streams the
        # summary the instant the next tool call or text begins. The UI covers
        # that silent window with a clock (app.js tickThinking).
        cmd += ["--thinking-display", "summarized"]
        # MIST's persona is NOT injected from a side file. It lives in the
        # Exobrain's CLAUDE.md ("Identity & Voice: MIST"), which `claude`
        # auto-loads because we run in the harness cwd (see HARNESS / cwd below).
        #
        # Voice is opt-in in the Console. CLAUDE.md grants MIST audio tools
        # (mist-say / mist-notify / mist-voice), and with bypassPermissions she
        # can run them unprompted, so she'd occasionally speak aloud mid-chat.
        # We scope a "don't speak unless asked" instruction to THIS session: an
        # explicit request still gets a rendered, embedded track. Other surfaces
        # (news-briefing podcast, note narration, the mist-terminal greeting)
        # are untouched, and we don't edit CLAUDE.md.
        cmd += ["--append-system-prompt",
                NO_VOICE_PROMPT + "\n\n" + PROGRESS_PROMPT + "\n\n" + RECIPE_PROMPT
                + "\n\n" + CHECKLIST_PROMPT + "\n\n" + MODEL_PROMPT]
        return cmd

    def ensure_started(self):
        spawn_err = None
        with self._lock:
            if self.alive:
                return
            # A new backend inherits no tasks. Normally the old process's _watch
            # closed them, but a replace-in-place (model switch, mode switch)
            # can spawn before the old watcher wakes, and that watcher then
            # stands down (`self.proc is not proc`) without closing anything.
            orphans = self._take_open_tasks()
            env = dict(os.environ)
            env["PATH"] = (CLAUDE_BIN_DIR
                           + ":" + os.path.expanduser("~/.npm-global/bin")
                           + ":/opt/homebrew/bin:/usr/local/bin:" + CONSOLE_BIN
                           + ":" + env.get("PATH", ""))
            # Address THIS chat from anything the session shells out to. A script
            # (or mist-progress) posts to $MIST_CONSOLE_URL/progress/$MIST_CONSOLE_SESSION
            # and its bar renders inline in the conversation that started it.
            env["MIST_CONSOLE_SESSION"] = self.id or ""
            env["MIST_CONSOLE_URL"] = CONSOLE_URL
            # The CLI prefers ANTHROPIC_API_KEY over the plan whenever it is set,
            # so it never passes through. Only claude-api-gate adds it.
            env.pop("ANTHROPIC_API_KEY", None)
            cmd = self._build_cmd()
            self._api_running = False
            if self.api_mode:
                if api_gate_open():
                    env["MIST_API_GATE_CALLER"] = "Console chat " + (self.id or "")
                    cmd = [API_GATE, "exec", "--"] + cmd
                    self._api_running = True
                else:
                    self.api_mode = False
            # Claude Mods: the Console's folder of plugins, plus whatever the
            # environment already names, each child loaded as a --plugin-dir.
            # DIR_WATCH makes this long-lived headless session reload a mod
            # when its files change (reload lines arrive as ui_log).
            dirs = [d for d in (env.get("CLAUDE_CODE_PLUGIN_DIRS") or "").split(os.pathsep) if d]
            if os.path.isdir(MODS_DIR) and MODS_DIR not in dirs:
                dirs.insert(0, MODS_DIR)
            if dirs:
                env["CLAUDE_CODE_PLUGIN_DIRS"] = os.pathsep.join(dirs)
            env.setdefault("CLAUDE_CODE_PLUGIN_DIR_WATCH", "1")
            if self._transcript_gone():
                # Claude Code's retention sweep deleted this chat's CLI session
                # file, so --resume could only fail. Start fresh instead; the
                # next send carries the conversation rebuilt from the Console log.
                self._seed_pending = True
            try:
                self.proc = subprocess.Popen(
                    cmd, cwd=self.cwd, env=env,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    text=True, bufsize=1)
            except Exception as e:
                # Broadcast AFTER releasing the lock: _broadcast re-acquires
                # self._lock, and threading.Lock is not reentrant — doing it here
                # deadlocked the whole session the first time a spawn failed
                # (deleted cwd, claude binary mid-update).
                spawn_err = str(e)
            else:
                self.alive = True
                self._started_at = time.time()
                self._saw_init = False
                self._cli_turn = False
                self._restart_pending = None   # this process has the new configuration
                self._resume_missing = False
                self._init_sent = False
                self._pending_perms.clear()
                self._ui_attached = False
                self._pending_ui_asks = {}
                # A fresh backend starts un-flagged. If the OLD process's watcher
                # never consumed a pending _intentional_stop (it skips itself once
                # self.proc is replaced), leaving it set would make this new
                # backend's first real crash look intentional and go unreported.
                self._intentional_stop = False
                # Each worker is pinned to THE process it was started for. They
                # check `self.proc is proc` before touching shared state, so a
                # thread belonging to an old backend (model switch, reap, crash +
                # respawn) can't flip flags or broadcast into the new one.
                proc = self.proc
                threading.Thread(target=self._read_stdout, args=(proc,), daemon=True).start()
                threading.Thread(target=self._read_stderr, args=(proc,), daemon=True).start()
                threading.Thread(target=self._watch, args=(proc,), daemon=True).start()
        self._close_tasks(orphans)
        if spawn_err is not None:
            self._broadcast({"type": "process_exit", "code": -1, "error": spawn_err})
            return
        # Enable the SDK control protocol so the CLI will route permission
        # decisions to us as can_use_tool control_requests. Every mode wires
        # the prompt tool; in bypass only a hook "ask" ever uses it.
        self._maybe_init_control()

    def _transcript_gone(self):
        """True when this chat points at a CLI session whose file exists in no
        project folder, which means Claude Code's retention sweep deleted it."""
        if not self.claude_session_id or self._seed_pending or self._resume_tried:
            return False
        return not os.path.exists(self._cli_transcript_path(self.cwd, self.claude_session_id))

    def _maybe_init_control(self):
        """Send the SDK `initialize` handshake. Needed for permission routing in
        the non-bypass modes and for every control call the Console makes
        (set_model, mcp_status, get_context_usage...). Harmless in bypass mode
        (confirmed live: the CLI answers with its command list and nothing
        else changes), so it is sent for every backend."""
        if self._init_sent or not self.alive:
            return
        self._init_sent = True
        req = {"type": "control_request", "request_id": self._next_ctl_id("init"),
               "request": {"subtype": "initialize", "hooks": None,
                           # Dialogs the Console renders (request_user_dialog).
                           # Absent, the CLI fails closed: a refused request
                           # ends in the classic refusal error instead of the
                           # "retry on the fallback model?" card.
                           "supportedDialogKinds": list(DIALOG_KINDS)}}
        self._write_stdin(req)

    def _next_ctl_id(self, prefix):
        with self._lock:
            self._ctl_seq += 1
            return f"console-{prefix}-{self._ctl_seq}"

    def _write_stdin(self, obj):
        """Write one JSON line to the claude process stdin. Returns True on success.
        Serialized: concurrent writers interleaving partial lines would corrupt
        the protocol (see _stdin_lock)."""
        if not self.alive or not self.proc or self.proc.stdin is None:
            return False
        try:
            with self._stdin_lock:
                self.proc.stdin.write(json.dumps(obj) + "\n")
                self.proc.stdin.flush()
            return True
        except (BrokenPipeError, ValueError, OSError):
            self.alive = False
            return False

    # ---- background-task ledger --------------------------------------------
    TASK_TERMINAL = ("completed", "failed", "killed", "stopped")

    def _note_task_event(self, obj):
        """Track the CLI's task_* lifecycle so _close_open_tasks knows what a
        dying backend leaves behind. started/progress open an id (progress
        too: after a reconnect the start can predate what we saw); a
        notification/update with a terminal status closes it."""
        sub = obj.get("subtype")
        tid = obj.get("task_id")
        if not tid:
            return
        self._last_task_event = time.time()
        if sub in ("task_started", "task_progress"):
            self._open_tasks.setdefault(tid, obj.get("description") or "background task")
            info = self._task_info.setdefault(tid, {
                "desc": obj.get("description") or "background task",
                "type": obj.get("task_type") or "",
                "background": bool(obj.get("is_backgrounded")),
                "started": obj.get("ts") or time.time()})
            if sub == "task_progress" and obj.get("description"):
                info["last"] = obj.get("description")
            if obj.get("is_backgrounded"):
                info["background"] = True
        elif sub in ("task_notification", "task_updated"):
            status = obj.get("status") or (obj.get("patch") or {}).get("status")
            if status in self.TASK_TERMINAL:
                self._open_tasks.pop(tid, None)
                self._task_info.pop(tid, None)

    def _take_open_tasks(self):
        """Atomically hand over the open-task ledger (caller may hold _lock)."""
        tasks, self._open_tasks = self._open_tasks, {}
        self._task_info = {}
        return tasks

    def fleet_snapshot(self):
        """What this backend is doing right now, for the cross-chat fleet
        panel: the open turn (if any) and every task it still owns."""
        now = time.time()
        tasks = [dict(info, id=tid, age=round(now - (info.get("started") or now)))
                 for tid, info in list(self._task_info.items()) if tid in self._open_tasks]
        tasks += [{"id": tid, "desc": d, "type": "", "background": True, "age": None}
                  for tid, d in list(self._open_tasks.items()) if tid not in self._task_info]
        turn = None
        if self._turn_active:
            started = self._turn_started or self.last_activity or now
            turn = {"since": started, "age": round(now - started)}
        return {"alive": bool(self.alive), "turn": turn, "tasks": tasks}

    def _close_tasks(self, tasks):
        """Broadcast a synthesized terminal event for each orphaned task. Same
        shape as the stop_task ack, so the monitor (and the replay, since it
        is recorded) resolves them. Never call under _lock: _broadcast takes it."""
        for tid, desc in tasks.items():
            self._broadcast({"type": "system", "subtype": "task_updated",
                             "task_id": tid, "status": "killed",
                             "summary": "The Claude process that owned this task exited "
                                        "before it finished: " + str(desc)})

    def _watch(self, proc):
        code = proc.wait()
        with self._lock:
            if self.proc is not proc:
                return   # an old backend finally died; the live one is not ours to touch
            self.alive = False
            self._turn_active = False
            self._cli_turn = False
        # Whatever this process was running in the background died with it,
        # crash or not: a reap, a model switch and a window close all kill the
        # subagents too. Close them in the stream so the monitor and the replay
        # agree, instead of three spinners that outlive their process.
        self._close_tasks(self._take_open_tasks())
        if self._intentional_stop:           # close or model switch — not a crash
            self._intentional_stop = False
            return
        if self._resume_at and not self._saw_init:
            # A truncating resume the CLI refused (uuid not found). Retrying
            # fresh here would drop the WHOLE conversation from the model's
            # memory without a word; say so instead and leave the full session
            # id in place so the next send resumes everything.
            self._resume_at = None
            self._broadcast({"type": "notice", "err": True,
                             "text": "Rewind failed: the CLI could not resume at that "
                                     "point. The full conversation is still attached; "
                                     "send again to continue from the end."})
            self._broadcast({"type": "process_exit", "code": code})
            return
        if self._resume_missing and not self._saw_init:
            # The CLI found no session file although the pre-spawn check did
            # (deleted in between, or kept under another project folder). Same
            # cure as _transcript_gone: a fresh session seeded from the Console
            # log, and the message that was in flight goes again, so Alex does
            # not have to resend it.
            self._resume_missing = False
            self._seed_pending = True
            inflight, self._inflight = self._inflight, None
            self.ensure_started()
            if inflight and self.alive:
                with self._lock:
                    self._turn_active = True
                self._write_user(*inflight)
            return
        # If a --resume start died almost immediately without initializing, the
        # resumed session was probably invalid: retry once fresh, and seed the
        # next send from the Console log so the fresh session is not blank.
        if (self.claude_session_id and not self._resume_tried and not self._saw_init
                and time.time() - self._started_at < 5):
            self._resume_tried = True
            self.claude_session_id = None
            self._seed_pending = True
            self.ensure_started()
            return
        self._broadcast({"type": "process_exit", "code": code})

    def _api_after_result(self, obj):
        """Move this chat onto or off the API key after a turn. The gate read is
        a network call, so it runs off the reader thread."""
        text = str(obj.get("result") or "").lower()
        hit = bool(obj.get("is_error")) and any(m in text for m in PLAN_LIMIT_MARKERS)
        if not (hit and not self._api_running) and not self._api_running:
            return

        def decide():
            is_open, why = api_gate_status()
            if hit and not is_open and "limit reset applied" in why:
                # The gate used a held limit reset: the plan is refilled.
                self._broadcast({"type": "notice", "text": "Plan limit reached; a held limit reset refilled it. Send the message again."})
                return
            if self._api_running and not is_open:
                # The plan has capacity again: back to it at the next send.
                self.api_mode = False
                self._broadcast({"type": "notice", "text": "Plan has capacity again; the next message runs on the plan, not the API."})
                self.restart_backend()
            elif hit and not self._api_running and is_open:
                self.api_mode = True
                self._broadcast({"type": "notice", "text": "Plan limit reached. Send the message again to run it on the API credits."})
                self.restart_backend()

        threading.Thread(target=decide, daemon=True).start()

    def set_model(self, model):
        """Switch model. On a live backend this goes over the control protocol
        (`set_model`, the same request the TUI's /model sends) and applies to
        the next API call with no restart: no cold MCP boot, no spawn delay,
        prompt cache kept. Returns True when it applied live. A dormant chat
        just records the choice for its next spawn (--model). A live one whose
        control call fails needs a new backend, and that restart never cuts a
        turn off (_restart_or_defer)."""
        model = model or None
        self.model = model
        if not self.alive:
            return False
        payload = {"model": model} if model else {}
        if self._binary_newer_than_backend():
            # The CLI updated after this backend started. The running process
            # has the old model catalog, so a model the update added may not be
            # known to it: restart under the new binary (--resume keeps context).
            if self._restart_or_defer("model") != "deferred":
                return False
            # A turn runs, so the restart waits for its end. For the rest of
            # the turn the old process switches by its own catalog, when it
            # knows the name.
            ok, _ = self.control_call("set_model", payload)
            return bool(ok)
        ok, _ = self.control_call("set_model", payload)
        if ok:
            return True
        self._restart_or_defer("model")
        return False

    def _binary_newer_than_backend(self):
        try:
            return os.path.getmtime(os.path.realpath(CLAUDE)) > (self._started_at or 0) > 0
        except Exception:
            return False

    def set_effort(self, effort):
        """Switch thinking depth. On a live backend this goes over the control
        protocol: `apply_flag_settings` with `effortLevel` puts the level in the
        CLI's flag settings (null gives the CLI's own default), with no
        restart: no cold MCP boot, and the prompt cache stays. The CLI holds
        one level for a whole turn, so a turn in progress keeps its depth and
        the next message uses the new one (read from the requests of claude
        2.1.341 on 2026-12-10). The CLI answers "success" to a level that it
        does not know and changes nothing, so `get_settings` then confirms the
        level in force.

        A dormant chat just records the choice for its next spawn (--effort).
        When the live call fails, or the CLI holds a different level, the
        backend must start again: at once when it is idle, after the turn when
        one runs (_restart_or_defer). Before 2026-12-10 every switch stopped
        the backend, in the middle of a turn too, and nothing started the turn
        again: a chat stayed dead for an hour.

        Returns a dict: `changed`, `live` (in force with no restart),
        `deferred` (a restart waits for the turn to end) and `busy` (a turn
        was in progress, and it keeps its depth)."""
        effort = effort or None
        out = {"changed": effort != self.effort, "live": False, "deferred": False,
               "busy": self._turn_running()}
        if not out["changed"]:
            return out
        self.effort = effort
        if not self.alive:
            return out
        ok, _ = self.control_call("apply_flag_settings", {"settings": {"effortLevel": effort}},
                                  timeout=SWITCH_CALL_TIMEOUT)
        if ok and self._effort_in_force(effort):
            out["live"] = True
            return out
        out["deferred"] = self._restart_or_defer("effort") == "deferred"
        return out

    def _effort_in_force(self, effort):
        """True when the live CLI holds `effort` for its next turn. None is the
        CLI's own default, which has no fixed name to compare with."""
        if effort is None:
            return True
        ok, resp = self.control_call("get_settings", timeout=SWITCH_CALL_TIMEOUT)
        if not ok or not isinstance(resp, dict):
            return False
        return (resp.get("applied") or {}).get("effort") == effort

    def restart_backend(self, force=False):
        """Stop the backend and let the next send resume it (same transcript,
        same cwd). This is how a chat picks up a config change the CLI only
        reads at spawn: a new MCP server, a plugin, a settings edit. While a
        turn runs, the stop waits for the end of the turn (_restart_or_defer).
        `force` stops at once, for a backend that hangs. Returns True when a
        live backend was stopped or its restart is now pending."""
        if not self.alive:
            return False
        if force:
            self._restart_pending = None
            self._resume_tried = False
            self.stop()
            return True
        return self._restart_or_defer("config") != "dormant"

    def _turn_running(self):
        """A turn is in flight: one that send() started and that has no result
        yet, or one that the CLI reports (its `init` came, its `result` did
        not). A stop of the backend now would cut it off."""
        return bool(self._turn_active or self._cli_turn)

    @property
    def restart_pending(self):
        """Why this backend restarts at the next message, or None."""
        return self._restart_pending

    def _restart_or_defer(self, why):
        """Stop the backend so that the next send starts it again with the
        configuration of that moment (--resume keeps the conversation). A turn
        in flight is never cut off: the stop then waits, and the next send
        that starts a turn does it (_apply_pending_restart). The wait is until
        that send, not until the end of the turn, because a backend that
        finished its turn can still hold agents and shells at work. Returns
        "stopped", "deferred", or "dormant" (no live backend, nothing to do)."""
        with self._lock:
            if not self.alive:
                return "dormant"
            if self._turn_running():
                self._restart_pending = why
                return "deferred"
            self._restart_pending = None
            self._resume_tried = False
            self._stop_locked()
        return "stopped"

    def _apply_pending_restart(self):
        """Do the restart that _restart_or_defer held back, now that no turn
        runs. send() calls this before it starts a turn. A message that
        arrives in the middle of a turn goes to the running backend and leaves
        the restart pending. Returns True when the backend was stopped."""
        with self._lock:
            if not self._restart_pending or not self.alive or self._turn_running():
                return False
            proc = self.proc
            self._restart_pending = None
            self._resume_tried = False
            self._stop_locked()
        try:
            # The new process resumes from the transcript of this one.
            if proc is not None:
                proc.wait(timeout=5)
        except Exception:   # noqa: BLE001, S110 -- a slow exit must not block the send
            pass
        return True

    def set_permission(self, mode):
        """Switch permission mode. Between the asking modes (default /
        acceptEdits / plan) this goes live over `set_permission_mode`, exactly
        like the TUI's Shift+Tab, and returns True. Any switch involving
        bypassPermissions still restarts the backend: the CLI refuses to enter
        bypass on a process that was not started with the flag."""
        if not mode or mode == self.permission_mode:
            return False
        old = self.permission_mode
        self.permission_mode = mode
        if not self.alive:
            return False
        bypass = "bypassPermissions"
        if old != bypass and mode != bypass:
            ok, _ = self.control_call("set_permission_mode", {"mode": mode})
            if ok:
                return True
        self._resume_tried = False
        self.stop()
        return False

    def await_mode_pick(self):
        """mist-ask-mode asked Alex for a mode, and the chat now waits on him.
        His next pick answers the ask (pick_permission); a message from him
        in its place withdraws it (send)."""
        self.mode_ask = time.time()
        self._sync_waiting()

    def waiting(self):
        """Why this chat waits on Alex, or "" when it does not:
          card      a permission, question, elicitation or dialog card is open
          mode      mist-ask-mode asked for a permission mode
        Only a chat that is blocked counts. A finished turn that leaves an open
        question (a mist-ask banner, a closing "?") does not: 12 such chats
        called at the same time on 2026-12-29, and none of them was blocked.
        The rail marker of the chat shows this state (`waiting` in the chat's
        meta), on each page and on the phone."""
        if self._pending_perms:
            return "card"
        if self.mode_ask is not None:
            return "mode"
        return ""

    def _sync_waiting(self):
        """Push the chat's meta when its waiting state changed."""
        now = self.waiting()
        if now != self._waiting_sent:
            self._waiting_sent = now
            self._notify_activity()

    def pick_permission(self, mode, go=False):
        """A mode picked by Alex: the badge card, the phone sheet, or a
        mist-ask-mode banner button. Sets the mode like set_permission and
        then keeps the chat moving, which set_permission alone does not:

        - A switch through bypass stops the backend. Mid-turn that killed the
          turn, and nothing started it again (2026-12-05: a pick in the badge
          card while a card for the mist-ask-mode call waited left the chat
          dead for 7 minutes). Now the turn gets MODE_CONTINUE_PROMPT.
        - Only the banner buttons sent the message that answers a mode ask, so
          a pick in the badge card answered nothing. Now any pick while
          `mode_ask` is set sends MODE_GO_PROMPT. `go` is the banner button's
          own request for that message, which does not depend on the marker.
        - A live switch (no restart) while the card for the mist-ask-mode call
          itself waits answers that card: the pick is what it was going to ask.

        Returns (live, resumed): `live` as set_permission, `resumed` when the
        model was told to carry on."""
        busy = self._turn_active
        asked = bool(go) or self.mode_ask is not None
        self.mode_ask = None
        self._sync_waiting()
        old_proc = self.proc if self.alive else None
        changed = bool(mode) and mode != self.permission_mode
        open_cards = list(self._pending_perms)
        live = self.set_permission(mode)
        restarted = changed and old_proc is not None and not live
        if restarted:
            # Every open card belonged to the stopped process. Wait for that
            # process to finish its transcript before a new one resumes from it.
            self._pending_perms.clear()
            self._settle_cards(open_cards)
            try:
                old_proc.wait(timeout=5)
            except Exception:   # noqa: BLE001 -- a slow exit must not block the pick
                pass
        name = self._MODE_NAMES.get(mode, mode)
        if busy and restarted:
            text, shown = MODE_CONTINUE_PROMPT, f"Permission mode: {name} · continue"
        elif busy and self._answer_mode_ask_cards(mode):
            return live, True   # the turn goes on from the answered card
        elif asked:
            text, shown = MODE_GO_PROMPT, f"Permission mode: {name} · go ahead"
        else:
            return live, False
        return live, bool(self.send(text.format(mode=mode), kind="mode", display=shown))

    def _answer_mode_ask_cards(self, mode):
        """Answer every open card for the mist-ask-mode call with the pick.
        In default mode that call needs approval, so the ask for a mode waits
        behind a card of its own; the pick makes the call pointless."""
        done = []
        for rid, pend in list(self._pending_perms.items()):
            cmd = str((pend.get("input") or {}).get("command") or "")
            if pend.get("tool_name") != "Bash" or MODE_ASK_TOOL not in cmd:
                continue
            if self.respond_permission(rid, "chat", message=MODE_CARD_ANSWER.format(mode=mode)):
                done.append(rid)
        self._settle_cards(done)
        return len(done)

    def _settle_cards(self, request_ids):
        """Tell the page that these cards got their answer somewhere else, so
        it stops offering buttons for them (live and on replay)."""
        if request_ids:
            self._broadcast({"type": "perm_resolved", "request_ids": list(request_ids)})

    def set_cwd(self, cwd):
        """Switch the working directory (repo MIST runs in). Goes dormant and
        starts FRESH in the new repo on the next send. We clear the resume id
        because a claude transcript is keyed to the cwd it was created in, so
        --resume can't carry a conversation across directories — and a different
        repo means a different CLAUDE.md/context anyway."""
        if not cwd or cwd == self.cwd:
            return
        self.cwd = cwd
        self.claude_session_id = None
        self._resume_tried = False
        if self.alive:
            self.stop()

    def reap_if_idle(self, timeout):
        """Put a live-but-idle backend dormant to reclaim its RAM/CPU; returns
        True if reaped. Skips any session with an in-flight turn — a long coding
        turn looks 'idle' by last_activity alone (it's only refreshed on send and
        result), so the _turn_active guard is what keeps the reaper from killing
        work mid-stream. The next send revives via --resume with full context, so
        no conversation is lost and no extra tokens are spent (see IDLE_REAP_SEC).
        Mirrors set_model/set_permission: clear _resume_tried first so the revive
        actually --resumes instead of starting fresh."""
        # Checks AND the stop happen under the session lock, mutually exclusive
        # with send() reserving the turn (which sets _turn_active under the same
        # lock). Without this, a send landing in the gap between the checks and
        # stop() had its message written to a process the reaper was about to
        # SIGTERM — and because the stop was "intentional", the exit was swallowed
        # and the message vanished with a spinner left behind.
        with self._lock:
            # _turn_running, not _turn_active alone: a turn that the CLI starts
            # by itself (a background agent ended and MIST reports on it) has
            # no send, and last_activity is then as old as the previous result.
            if timeout <= 0 or not self.alive or self._turn_running():
                return False
            if time.time() - self.last_activity < timeout:
                return False
            # A finished turn can leave agents or shells running in this
            # process; reaping now would kill them (see BG_TASK_REAP_SEC).
            if self._open_tasks and time.time() - self._last_task_event < BG_TASK_REAP_SEC:
                return False
            self._resume_tried = False
            self._stop_locked()
        return True

    # ---- io ----------------------------------------------------------------
    def _read_stdout(self, proc):
        for line in proc.stdout:
            if self.proc is not proc:
                return   # replaced backend: stop relaying a dead process's output
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                obj = {"type": "raw", "text": line}
            if obj.get("type") == "system" and obj.get("subtype") == "init":
                self._saw_init = True
                self._cli_turn = True        # one init per turn; the result closes it
                self._resume_at = None       # the truncating resume (if any) took
                self._fork_next = False
                self.session_id = obj.get("session_id")
                new_csid = obj.get("session_id")
                # Persist the id→transcript link the moment it exists, so a window
                # close or crash before the next periodic save can't leave this chat
                # reopening empty. Only fire when it actually changed (once per start).
                _changed = new_csid and new_csid != self.claude_session_id
                self.claude_session_id = new_csid
                self.last_init = obj
                if self._seed_inflight:
                    # The seeded message reached a live session, so the replay is
                    # now in the new CLI transcript and later resumes carry it.
                    self._seed_inflight = False
                    self._seed_pending = False
                if _changed and on_meta_dirty:
                    try:
                        on_meta_dirty()
                    except Exception:
                        pass
                # A fresh process knows no status lines or panes yet.
                self.mod_status = {}
                self.panes = None
                # Join the session as a drawing surface (see UI_SURFACE). Off the
                # reader thread: the attach is a control call that waits for its
                # own response, which this very thread delivers.
                threading.Thread(target=self._ui_attach_async, daemon=True).start()
            elif obj.get("type") == "system" and obj.get("subtype") in UI_PUSH_SUBTYPES:
                self._note_ui_push(obj)
                self._broadcast(obj, record=False)
                continue
            elif obj.get("type") == "prompt_suggestion":
                # --prompt-suggestions: the predicted next prompt. Live only; a
                # replayed suggestion would offer last week's next step.
                self._broadcast(obj, record=False)
                continue
            elif obj.get("type") == "system" and obj.get("subtype") in ("hook_started", "hook_progress"):
                # --include-hook-events. Only hook_response is kept for replay;
                # the start/progress ticks are live chrome.
                self._broadcast(obj, record=False)
                continue
            elif obj.get("type") == "assistant":
                # Each assistant message carries the usage of ONE API call — a true
                # snapshot of current context occupancy. Keep the latest for ctx %.
                # Skip subagent (sidechain) messages: they carry the SUBAGENT's
                # context, not this session's, and would skew ctx way low.
                mu = (obj.get("message") or {}).get("usage")
                if mu and not obj.get("parent_tool_use_id"):
                    self._last_msg_usage = mu
            elif obj.get("type") == "system" and obj.get("subtype") == "compact_boundary":
                # Compaction just replaced the history with a summary: the last
                # message's usage is stale, so restate occupancy from the
                # boundary's own post_tokens and re-arm the cost warnings.
                meta = obj.get("compact_metadata") or {}
                self._last_msg_usage = None
                post = meta.get("post_tokens")
                if isinstance(post, (int, float)) and self._ctx_window:
                    self.context_pct = round(min(post / self._ctx_window, 1.0) * 100, 1)
                    self._ctx_warned = False
                    self._ctx_override = False
                    self._broadcast({"type": "context", "pct": self.context_pct,
                                     "used": int(post), "window": self._ctx_window})
            elif obj.get("type") == "system" and str(obj.get("subtype", "")).startswith("task_"):
                self._note_task_event(obj)
            elif obj.get("type") == "result":
                self.last_activity = time.time()
                self._turn_active = False   # turn done; reaper may reclaim once idle
                self._cli_turn = False
                if self._saw_init:
                    # A refused --resume also ends in an (error) result, but it
                    # never inits; _watch still needs its message to resend.
                    self._inflight = None
                self._emit_context(obj)
                self._api_after_result(obj)
                if self._pause_pending:
                    # The turn ended after a pause request: this chat is paused
                    # until the next send (the composer offers resume).
                    self._pause_pending = False
                    self.paused = True
                    self._broadcast({"type": "paused"})
                self._waiting_sent = self.waiting()   # the publish below carries it
                self._notify_activity()
            elif obj.get("type") == "rate_limit_event":
                # Keep the usage badges' reset/status fresh during Console-only
                # use (see RATE_LIVE_PATH note); the front-end reads it via /usage.
                record_rate_limit(obj.get("rate_limit_info") or {})
            elif obj.get("type") == "control_response":
                # Ack for a stop_task we sent (see stop_task below). Translate it
                # into the same task lifecycle event the monitor already speaks —
                # a synthesized task_updated — so a kill resolves in the UI even
                # if the task registry never emits its own terminal event.
                resp = obj.get("response") or {}
                waiter = self._pending_ctl.get(resp.get("request_id"))
                if waiter is not None:
                    waiter["resp"] = resp
                    waiter["ev"].set()
                    continue          # an internal call; nothing for the UI
                task_id = self._pending_stops.pop(resp.get("request_id"), None)
                if task_id:
                    if resp.get("subtype") == "success":
                        self._open_tasks.pop(task_id, None)
                        self._task_info.pop(task_id, None)
                        self._broadcast({"type": "system", "subtype": "task_updated",
                                         "task_id": task_id, "status": "killed"})
                    else:
                        self._broadcast({"type": "system", "subtype": "task_stop_failed",
                                         "task_id": task_id,
                                         "error": str(resp.get("error") or "stop failed")})
                # Every control_response answers something the Console asked; the
                # UI has no use for the raw ack, and the initialize reply alone
                # is ~80 KB (the full command list). Recording it appended that
                # much to a chat's jsonl on every spawn.
                continue
            elif obj.get("type") == "control_request":
                # The CLI is asking US something over the control protocol. The
                # one we care about is can_use_tool (a permission "ask"); surface
                # it as a card. Anything else blocking, we decline so the CLI
                # falls back to its default and never hangs waiting on us.
                if self._handle_control_request(obj):
                    continue   # handled + will emit its own UI event; don't raw-broadcast
            self._broadcast(obj)

    def _handle_control_request(self, obj):
        """Inbound control_request from the CLI. Returns True if consumed."""
        req = obj.get("request") or {}
        sub = req.get("subtype")
        req_id = obj.get("request_id")
        if sub == "can_use_tool":
            tool_name = req.get("tool_name")
            tool_input = req.get("input") or {}
            self._pending_perms[req_id] = {
                "tool_name": tool_name,
                "input": tool_input,
                "suggestions": req.get("permission_suggestions") or [],
            }
            if tool_name == "AskUserQuestion":
                # Not a yes/no: the model wants answers. Own event type so the
                # UI renders a form instead of Allow/Deny, and the banner
                # carries the first question with its options as buttons.
                questions = tool_input.get("questions") or []
                self._broadcast({
                    "type": "question_request",
                    "request_id": req_id,
                    "tool_use_id": req.get("tool_use_id"),
                    "questions": questions,
                })
                self._notify_question(req_id, questions)
                return True
            why = self._perm_reason(req, self.permission_mode)
            self._broadcast({
                "type": "permission_request",
                "request_id": req_id,
                "tool_name": req.get("tool_name"),
                "input": req.get("input") or {},
                "suggestions": req.get("permission_suggestions") or [],
                "blocked_path": req.get("blocked_path"),
                "why": why,
            })
            self._notify_permission(req_id, req.get("tool_name"),
                                    req.get("input") or {}, why)
            return True
        if sub == "elicitation":
            # An MCP server wants input from the user (MCP elicitation): a form
            # described by a JSON schema, or a URL to visit. It used to fall
            # through to the decline below, which cancelled the request before
            # anyone saw it. Same lifecycle as a permission card: parked in
            # _pending_perms so interrupt() and clearPermCards drop it.
            self._pending_perms[req_id] = {"tool_name": "__elicitation__"}
            ev = {"type": "elicitation_request", "request_id": req_id,
                  "server": req.get("mcp_server_name") or req.get("display_name") or "",
                  "message": req.get("message") or "",
                  "mode": req.get("mode") or ("url" if req.get("url") else "form"),
                  "url": req.get("url"),
                  "schema": req.get("requested_schema") or {},
                  "title": req.get("title") or ""}
            self._broadcast(ev)
            self._notify_elicitation(ev)
            return True
        if sub == "request_user_dialog":
            kind = req.get("dialog_kind")
            if kind not in DIALOG_KINDS:
                # Protocol rule: a kind this client did not declare must not be
                # answered at all (an error reply is discarded, a "cancelled"
                # reply counts as the user dismissing it). The CLI settles it
                # on its own deadline.
                return True
            self._pending_perms[req_id] = {"tool_name": "__dialog__", "kind": kind}
            ev = {"type": "dialog_request", "request_id": req_id, "kind": kind,
                  "payload": req.get("payload") or {},
                  "tool_use_id": req.get("tool_use_id")}
            self._broadcast(ev)
            self._notify_dialog(ev)
            return True
        if sub in UI_ANSWERS:
            # The engine asks THIS surface for something only the page has: its
            # clipboard or its composer. Relay to the front end and answer with
            # the default shape if nobody answers in time (or no page is open).
            self._relay_ui_ask(req_id, sub, req)
            return True
        # Unknown blocking request: decline politely so the CLI applies its
        # default and the turn keeps moving.
        if req_id:
            self._write_stdin({"type": "control_response", "response": {
                "subtype": "error", "request_id": req_id,
                "error": f"unsupported control_request: {sub}"}})
            return True
        return False

    # ---- mods + remote surface ------------------------------------------------
    def _note_ui_push(self, obj):
        """Keep the engine's pushed state so a page that connects later (or
        switches back to this chat) can paint it without a replay."""
        sub = obj.get("subtype")
        if sub == "ui_status":
            plugin = str(obj.get("plugin") or "")
            text = obj.get("text")
            if text:
                self.mod_status[plugin] = str(text)
            else:
                self.mod_status.pop(plugin, None)
        elif sub == "ui_panes":
            self.panes = {k: obj.get(k) for k in ("panes", "shown_id", "focused_id",
                                                  "focus_requested_id")}

    def _ui_attach_async(self):
        try:
            self.ui_attach(None)
        except Exception as e:  # noqa: BLE001 -- a failed attach must not kill the reader
            logging.getLogger("mist.mods").warning("ui_attach failed: %s", e)

    def ui_attach(self, viewport=None):
        """Join (or re-measure) this backend as the Console drawing surface.
        Idempotent per client id; a new viewport re-runs the hooked sites."""
        if isinstance(viewport, dict):
            vp = dict(self._ui_viewport)
            for k in ("columns", "rows"):
                try:
                    v = int(viewport.get(k))
                    if v > 0:
                        vp[k] = v
                except (TypeError, ValueError):
                    pass
            if isinstance(viewport.get("isFullscreen"), bool):
                vp["isFullscreen"] = viewport["isFullscreen"]
            self._ui_viewport = vp
        if not self.alive:
            return False, "backend not running"
        ok, resp = self.control_call("ui_attach", {
            "surface": UI_SURFACE, "client_id": UI_CLIENT_ID,
            "viewport": dict(self._ui_viewport), "answers": list(UI_ANSWERS)})
        self._ui_attached = bool(ok)
        if ok:
            # The roster as it stands now: a pane opened before the stream
            # armed pushes nothing, so read it once on attach.
            pk, panes = self.control_call("ui_panes", {"client_id": UI_CLIENT_ID})
            if pk and isinstance(panes, dict):
                self.panes = panes
                self._broadcast(dict(panes, type="system", subtype="ui_panes"), record=False)
        return ok, resp

    def ui_call(self, subtype, payload=None, timeout=20.0):
        """One remote-surface control request (ui_render, ui_press, ui_input,
        ui_select, ui_panes, ui_pane_show, ui_pane_focus, ui_close,
        ui_client_module), stamped with this client's surface and id."""
        if not self.alive:
            return False, "backend not running"
        if not self._ui_attached:
            self.ui_attach(None)
        body = dict(payload or {})
        body.setdefault("client_id", UI_CLIENT_ID)
        if subtype in ("ui_render", "ui_press", "ui_input", "ui_select",
                       "ui_pane_show", "ui_pane_focus"):
            body.setdefault("surface", UI_SURFACE)
        if subtype == "ui_render":
            body.setdefault("viewport", dict(self._ui_viewport))
        return self.control_call(subtype, body, timeout=timeout)

    @staticmethod
    def _ui_default_answer(sub):
        return {"ui_copy": {"copied": False},
                "ui_prompt_read": {"text": "", "cursor": 0},
                "ui_prompt_fill": {"filled": False},
                "ui_prompt_suggest": {"shown": False}}.get(sub, {})

    def _relay_ui_ask(self, req_id, sub, req):
        ev = {"type": "ui_ask", "request_id": req_id, "ask": sub}
        for k in ("plugin", "text", "mode", "decorations"):
            if k in req:
                ev[k] = req[k]
        with self._lock:
            has_page = bool(self._subscribers)
        if not has_page:
            self._write_stdin({"type": "control_response", "response": {
                "subtype": "success", "request_id": req_id,
                "response": self._ui_default_answer(sub)}})
            return
        timer = threading.Timer(UI_ASK_TIMEOUT, self.respond_ui_ask, args=(req_id, None))
        timer.daemon = True
        self._pending_ui_asks[req_id] = {"ask": sub, "timer": timer}
        timer.start()
        self._broadcast(ev, record=False)

    def respond_ui_ask(self, request_id, response):
        """Answer an engine-originated ask (see _relay_ui_ask). `response`
        None means the default "nothing happened" shape for that ask."""
        pend = self._pending_ui_asks.pop(request_id, None)
        if pend is None:
            return False
        try:
            pend["timer"].cancel()
        except Exception:
            pass
        if not isinstance(response, dict):
            response = self._ui_default_answer(pend["ask"])
        return self._write_stdin({"type": "control_response", "response": {
            "subtype": "success", "request_id": request_id, "response": response}})

    def respond_dialog(self, request_id, result=None):
        """Settle a request_user_dialog card. `result` is the kind's own
        choice (refusal_fallback_prompt: retry_fallback / edit_prompt /
        cancelled); None or "cancelled" dismisses it."""
        pend = self._pending_perms.pop(request_id, None)
        if pend is None or pend.get("tool_name") != "__dialog__":
            return False
        if result in (None, "", "cancelled"):
            resp = {"behavior": "cancelled"}
        else:
            resp = {"behavior": "completed", "result": result}
        return self._write_stdin({"type": "control_response", "response": {
            "subtype": "success", "request_id": request_id, "response": resp}})

    def _notify_dialog(self, ev):
        kind = ev.get("kind")
        pl = ev.get("payload") or {}
        if kind == "refusal_fallback_prompt":
            msg = ("The API refused a request on %s. Retry on %s?"
                   % (pl.get("originalModel") or "the current model",
                      pl.get("fallbackModel") or "the fallback model"))
        else:
            msg = "MIST needs a decision in the Console (%s)." % kind
        url = f"{CONSOLE_URL}/sessions/{self.id}/dialog-response"
        rid = ev.get("request_id")
        try:
            cmd = [NOTIFY_BIN, msg, "MIST needs a decision", "Purr", f"console:{self.id}",
                   "--subtitle", "Claude Code dialog", "--urgency", "timeSensitive",
                   "--group", f"perm-{self.id}", "--id", f"perm-{rid}", "--no-voice"]
            if kind == "refusal_fallback_prompt":
                cmd += ["--action", self._curl_button("Retry on fallback", url,
                                                      {"request_id": rid, "result": "retry_fallback"}),
                        "--action", self._curl_button("Cancel", url,
                                                      {"request_id": rid, "result": "cancelled"})]
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass

    def rename_live(self, title):
        """Tell a live backend its new title (`rename_session`, source host),
        so the CLI's session list agrees with the rail. Dormant chats get it
        at their next spawn through --name."""
        if not self.alive or not title:
            return False
        ok, _ = self.control_call("rename_session", {"title": title[:80], "source": "host"})
        return ok

    def _ai_title(self, text):
        """Replace the provisional title with a short one from the CLI's own
        generator (`generate_session_title`, the request behind the TUI's
        ai-title). It runs beside the turn, off the send path, and costs one
        small-model call. Probed 2026-12-30 on claude 2.1.358: 0.5 to 1.4 s, also
        during a turn and on a session started with --name. `persist` stays
        false because rename_live() then records the result as the session's
        name, which is the record the CLI's lists read first."""
        try:
            deadline = time.time() + TITLE_INIT_WAIT
            while self.alive and not self._saw_init and time.time() < deadline:
                time.sleep(0.2)
            if not (self.alive and self._saw_init):
                return   # no backend to ask: the next send tries again
            # The first message, when this is a later try: the provisional title
            # is its opening, and the current message adds the topic.
            desc = text if self.title.rstrip("…") in text else self.title + "\n" + text
            ok, resp = self.control_call("generate_session_title",
                                         {"description": desc[:4000], "persist": False},
                                         timeout=30.0)
            title = resp.get("title") if ok and isinstance(resp, dict) else None
            title = " ".join(title.split())[:80] if isinstance(title, str) else ""
            if not title or not self.title_auto:   # no answer, or renamed meanwhile
                return
            self.title = title
            self.title_auto = False
            self.rename_live(title)
            if on_title:
                on_title(self)
        except Exception as e:  # noqa: BLE001 -- a title must never break a chat
            logging.getLogger("mist.title").warning("title of %s failed: %s", self.id, e)
        finally:
            self._titling = False

    def rate_message(self, message_uuid, sentiment, cleared=False):
        """Thumbs up / down on a reply (`message_rated`), the TUI's own rating."""
        if not message_uuid or sentiment not in ("positive", "negative"):
            return False, "bad rating"
        if not self.alive and not self.wake():
            return False, "backend not running"
        payload = {"messageUuid": message_uuid, "sentiment": sentiment,
                   "surface": "assistant_text"}
        if cleared:
            payload["cleared"] = True
        return self.control_call("message_rated", payload)

    def usage_detail(self):
        """Structured /usage: session cost + plan rate-limit windows (`get_usage`)."""
        if not self.alive:
            return False, "backend not running"
        return self.control_call("get_usage", {"skip_behaviors": True}, timeout=15.0)

    def list_models(self):
        """The CLI's own selectable model catalog (`list_models`)."""
        if not self.alive:
            return False, "backend not running"
        return self.control_call("list_models", {}, timeout=15.0)

    def workspace_diff(self):
        """Git diff of this chat's cwd as the CLI's /diff shows it."""
        if not self.alive and not self.wake():
            return False, "backend not running"
        return self.control_call("get_workspace_diff", {}, timeout=30.0)

    def reload_plugins(self):
        """Reload mods from disk (`reload_plugins`); answers the refreshed set."""
        if not self.alive and not self.wake():
            return False, "backend not running"
        return self.control_call("reload_plugins", {}, timeout=60.0)

    def _user_uuid_for_cut(self, cut_seq):
        """The CLI uuid of the user message a rewind at `cut_seq` discards:
        the first user-role chain entry after the rewind anchor in the CLI's
        transcript (or the very first one when the cut is before any reply)."""
        ok, plan = self.rewind_plan(cut_seq)
        if not ok:
            return None, plan
        if not self.claude_session_id:
            return None, "no CLI session"
        path = self._cli_transcript_path(self.cwd, self.claude_session_id)
        anchor = plan.get("resume_at")
        passed = anchor is None
        try:
            with open(path) as f:
                for line in f:
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if not passed:
                        if obj.get("uuid") == anchor:
                            passed = True
                        continue
                    if obj.get("type") != "user" or obj.get("isSidechain") or obj.get("isMeta"):
                        continue
                    content = (obj.get("message") or {}).get("content")
                    if isinstance(content, list) and any(
                            isinstance(c, dict) and c.get("type") == "tool_result" for c in content):
                        continue
                    if obj.get("uuid"):
                        return obj["uuid"], None
        except OSError as e:
            return None, f"could not read the CLI transcript: {e}"
        return None, "no user message found after that point"

    def rewind_files(self, cut_seq, dry_run=True):
        """Undo file edits made since the user message at `cut_seq`
        (`rewind_files`, the TUI's /rewind "restore code"). Dry run first:
        the answer says canRewind and which files move."""
        uuid, why = self._user_uuid_for_cut(cut_seq)
        if not uuid:
            return False, why or "no message"
        if not self.alive and not self.wake():
            return False, "backend not running"
        return self.control_call("rewind_files", {"user_message_id": uuid, "dry_run": bool(dry_run)},
                                 timeout=60.0)

    _MODE_NAMES = {"default": "Default", "acceptEdits": "Accept edits", "plan": "Plan",
                   "auto": "Auto", "dontAsk": "Don't ask",
                   "bypassPermissions": "Bypass"}

    @staticmethod
    def _perm_reason(req, mode=None):
        """Why the CLI raised this ask, in plain language for the card and the
        banner. Returns {"text", "short", "raw"} or None when there is nothing
        to say (a plan, a question).

        The CLI states its own reason on every can_use_tool request, in
        `decision_reason` and `decision_reason_type` (probed 2026-11-11,
        claude 2.1.322: "safetyCheck", "hook", "other", or absent with a
        `blocked_path`). The card used to drop it, so an ask in bypass mode
        looked like the mode had failed. `raw` keeps the CLI's exact words so
        a reason this map does not know still reaches the reader."""
        req = req if isinstance(req, dict) else {}
        if req.get("tool_name") in ("AskUserQuestion", "ExitPlanMode"):
            return None
        raw = " ".join(str(req.get("decision_reason") or "").split())
        kind = str(req.get("decision_reason_type") or "")
        bypass = mode == "bypassPermissions"
        even = " It asks in every mode, bypass too." if bypass else ""
        if kind == "safetyCheck":
            if "working directory or its ancestor" in raw:
                target = raw.rsplit(": ", 1)[-1] if ": " in raw else ""
                text = ("This command deletes the folder that MIST's shell is in, or a "
                        "folder above it. Claude Code always stops to check before a "
                        "delete like that." + even)
                if target:
                    text += f" Folder: {target}"
                return {"text": text, "short": "deletes its own working folder", "raw": raw}
            return {"text": "A built-in Claude Code safety check stopped this command."
                            + even, "short": "built-in safety check", "raw": raw}
        if kind == "hook":
            if raw.startswith("Identity guard:"):
                what = raw[len("Identity guard:"):].split(". ")[0].strip().rstrip(".")
                what = what.replace("Alex's", "your")
                text = (f"The identity guard stopped it: {what}. Your personal details "
                        "do not leave this Mac in a web request unless you approve it.")
                return {"text": text, "short": "identity guard", "raw": raw}
            return {"text": "A safety hook on this Mac asked for your decision." + even,
                    "short": "safety hook", "raw": raw}
        if kind == "rule":
            return {"text": "A permission rule in the settings says to ask before this.",
                    "short": "a settings rule says ask", "raw": raw}
        if bypass:
            return {"text": "Claude Code asked for approval although this chat is in "
                            "Bypass mode.", "short": "asked in bypass", "raw": raw}
        name = ClaudeSession._MODE_NAMES.get(mode or "", mode or "this")
        path = req.get("blocked_path")
        text = (f"This chat is in {name} mode, and no rule allows this action "
                "automatically, so MIST asks first.")
        if isinstance(path, str) and path:
            text += f" It changes {path}"
        return {"text": text, "short": f"{name} mode asks first", "raw": raw}

    @staticmethod
    def _perm_summary(tool_name, tool_input):
        """One line describing what is being asked for, for the banner body."""
        d = tool_input if isinstance(tool_input, dict) else {}
        for key in ("command", "file_path", "path", "url", "pattern", "prompt"):
            val = d.get(key)
            if isinstance(val, str) and val.strip():
                val = " ".join(val.split())
                if len(val) > 140:
                    val = val[:139] + "…"
                return f"{tool_name or 'A tool'}: {val}"
        return f"{tool_name or 'A tool'} wants to run."

    @staticmethod
    def _curl_button(label, url, payload):
        """A mist-notify --action that POSTs `payload` to `url` when tapped.
        Single-quoted for sh -c, so any embedded quote is broken out; '=' is
        the label/target separator, so it can't appear in the label."""
        body = json.dumps(payload).replace("'", "'\\''")
        label = str(label).replace("=", " ")
        return (f"{label}=cmd:/usr/bin/curl -sS -X POST {url} "
                f"-H 'Content-Type: application/json' -d '{body}'")

    def _notify_question(self, req_id, questions):
        """Banner for a pending AskUserQuestion, same reasoning as
        _notify_permission: the card only exists inside the window, so away
        from the machine the turn would sit parked on it. A single plain choice
        question with two or three options gets those options as buttons, each
        POSTing the answer straight back. Anything richer (several questions,
        multi-select, free text, a number) gets the plain banner, and tapping
        it raises the Console where the full form is."""
        if not req_id or not questions:
            return
        try:
            url = f"{CONSOLE_URL}/sessions/{self.id}/permission-response"
            first = questions[0] if isinstance(questions[0], dict) else {}
            body = " ".join(str(first.get("question") or "").split())
            if len(body) > 140:
                body = body[:139] + "…"
            args = [NOTIFY_BIN, body or "MIST has a question.",
                    "MIST has a question", "Purr", f"console:{self.id}",
                    "--subtitle", str(first.get("header") or "Question"),
                    "--urgency", "timeSensitive",
                    "--group", f"perm-{self.id}",
                    "--id", f"perm-{req_id}",
                    "--no-voice"]
            opts = first.get("options") or []
            simple = (len(questions) == 1 and not first.get("multiSelect")
                      and not first.get("kind") and 2 <= len(opts) <= 3
                      and all(isinstance(o, dict) and o.get("label") for o in opts))
            if simple:
                for o in opts:
                    args += ["--action", self._curl_button(
                        str(o["label"])[:24], url,
                        {"request_id": req_id, "decision": "allow",
                         "answers": {first.get("question"): o["label"]}})]
            subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass   # a missing/broken notifier must never swallow the question card

    def _notify_elicitation(self, ev):
        """Banner for a pending MCP elicitation; tapping it raises the chat where
        the form is. No answer buttons: the fields are schema-driven."""
        try:
            body = " ".join(str(ev.get("message") or "").split())[:140] or "needs your input."
            subprocess.Popen(
                [NOTIFY_BIN, body, f"{ev.get('server') or 'An MCP server'} needs input",
                 "Purr", f"console:{self.id}", "--subtitle", "MCP elicitation",
                 "--urgency", "timeSensitive", "--group", f"perm-{self.id}",
                 "--id", f"perm-{ev.get('request_id')}", "--no-voice"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass

    def _notify_permission(self, req_id, tool_name, tool_input, why=None):
        """Put a blocking permission ask on a banner with the decision buttons
        wired straight back to /permission-response.

        Without this the ask only exists inside the Console window, so stepping
        away from the machine leaves the turn parked indefinitely on a card
        nobody is looking at. Only an ask reaches here: the asking modes, or a
        PreToolUse hook that returns "ask" in bypass (the identity guard), so
        there is no focus check and no quiet-hours logic: if this fires, a
        human decision is wanted. Voice is off because a coding turn can stack several asks in a
        row and narrating each one would be unbearable; the sound still plays.
        """
        if not req_id:
            return
        try:
            url = f"{CONSOLE_URL}/sessions/{self.id}/permission-response"

            def button(label, payload):
                return self._curl_button(label, url, payload)

            subprocess.Popen(
                [NOTIFY_BIN, self._perm_summary(tool_name, tool_input),
                 "MIST needs permission", "Purr", f"console:{self.id}",
                 "--subtitle", (f"{tool_name or 'tool'}: {why['short']}"
                                if why else str(tool_name or "tool")),
                 "--urgency", "timeSensitive",
                 "--group", f"perm-{self.id}",
                 "--id", f"perm-{req_id}",
                 "--no-voice",
                 "--action", button("Allow", {"request_id": req_id, "decision": "allow"}),
                 "--action", button("Always allow", {"request_id": req_id,
                                                     "decision": "allow", "remember": True}),
                 "--action", button("Deny", {"request_id": req_id, "decision": "deny"}),
                 "--action", button("Chat about this", {"request_id": req_id,
                                                        "decision": "chat"})],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass   # a missing/broken notifier must never swallow the permission card

    def _read_stderr(self, proc):
        for line in proc.stderr:
            if self.proc is not proc:
                return
            if "No conversation found with session ID" in line:
                self._resume_missing = True   # _watch reseeds and resends
            if line.strip():
                self._broadcast({"type": "stderr", "text": line.rstrip()})

    def _emit_context(self, result):
        try:
            # Use the latest assistant message's usage (one API call = current context
            # occupancy), NOT result.usage — the latter is the turn's CUMULATIVE total
            # across every internal tool-call round trip, so on a multi-step turn it sums
            # the context many times over and reads way past 100% (the old 357% bug).
            u = self._last_msg_usage or result.get("usage", {}) or {}
            used = (u.get("input_tokens", 0)
                    + u.get("cache_read_input_tokens", 0)
                    + u.get("cache_creation_input_tokens", 0))
            if not used:
                return   # a result with no API call (compaction, a local command)
            window = 0
            for mu in (result.get("modelUsage") or {}).values():
                window = max(window, mu.get("contextWindow", 0))
            if window:
                self._ctx_window = window
                self.context_pct = round(min(used / window, 1.0) * 100, 1)
                self._broadcast({"type": "context", "pct": self.context_pct,
                                 "used": used, "window": window})
                self._check_context_cost()
        except Exception:
            pass

    def _check_context_cost(self):
        """Emit a one-shot warning when the conversation gets large enough that
        re-billing the whole window each turn is wasteful, and re-arm the warnings
        if occupancy falls back down (e.g. after a /compact or a fresh process)."""
        pct = self.context_pct
        if pct is None:
            return
        if pct < CTX_WARN_PCT:
            self._ctx_warned = False
            self._ctx_override = False
        elif CTX_WARN_PCT <= pct < CTX_HARD_PCT and not self._ctx_warned:
            self._ctx_warned = True
            self._broadcast({
                "type": "context_warning", "level": "warn", "pct": pct,
                "actions": ["compact", "new"],
                "text": (f"This chat is at {pct:.0f}% of the context window. Every "
                         "message re-bills the whole history. Compact to shrink it "
                         "and keep going here, or start a new chat for unrelated work.")})

    def context_gate(self):
        """Cost cap checked before forwarding a message. Returns a reason string
        when the FIRST over-threshold send should be held (and arms a one-shot
        override so the immediate next send goes through), else None. Restored
        context_pct from a resumed transcript means this fires on the very first
        message into a big resumed chat — exactly the expensive case."""
        pct = self.context_pct
        if pct is None or pct < CTX_HARD_PCT:
            return None
        if self._ctx_override:
            return None
        self._ctx_override = True
        return (f"This chat is at {pct:.0f}% of the context window. Every message "
                "now re-bills the whole conversation, which burns tokens fast. "
                "Compact to shrink it, start a new chat, or send again to continue "
                "here as is.")

    # ---- progress bars -----------------------------------------------------
    def progress(self, payload):
        """Update one in-place progress bar in this chat. `payload` is the parsed
        body of POST /progress/<sid>: {id, label, status, pct, current, total,
        unit, detail, rate, eta}. Returns False only for an unusable payload.

        Throttled + mostly ephemeral (see PROGRESS_MIN_INTERVAL): a live viewer
        sees every meaningful tick, disk sees the start and the end."""
        pid = str(payload.get("id") or "").strip()
        if not pid:
            return False
        status = payload.get("status") or "running"
        if status not in ("running",) + PROGRESS_TERMINAL:
            status = "running"
        terminal = status in PROGRESS_TERMINAL
        now = time.time()
        with self._lock:
            st = self._progress.get(pid)
            first = st is None
            if first:
                st = self._progress[pid] = {"last": 0.0, "done": False, "gen": 0}
            if st["done"] and not first:
                # The docs sell --id as a STABLE key, so a script reusing one
                # (`--id model-download`, run daily) must get a fresh bar, not
                # silence forever. A running post well clear of the settle is a
                # new generation — new element in the UI via a suffixed id. Posts
                # right after the terminal frame are stragglers and stay ignored,
                # except an explicit `start` (mist-progress start sends start:
                # true): a downloader that opens the next file's bar the instant
                # the last one closes lost its label to this window, and every
                # later bar then rendered as an anonymous "working".
                if not terminal and (payload.get("start") or now - st["last"] > 5):
                    st["done"] = False
                    st["gen"] += 1
                    first = True     # record the new bar's opening frame
                else:
                    return True
            if not terminal and not first and now - st["last"] < PROGRESS_MIN_INTERVAL:
                return True          # coalesce: the next tick is milliseconds away
            st["last"] = now
            gen = st["gen"]
            label = payload.get("label")
            if label:
                st["label"] = str(label)
            elif first and st.get("label"):
                # A reused id's new generation opened on a `set` tick that has
                # no label: carry the last known one so the bar still says what
                # it is.
                payload = dict(payload, label=st["label"])
            if terminal:
                st["done"] = True
                # Settled bars stay registered to absorb late stragglers, but a
                # long-lived chat shouldn't accumulate them forever: keep the
                # newest 200 settled entries and drop the oldest beyond that.
                done = [k for k, v in self._progress.items() if v["done"]]
                for k in done[:-200]:
                    del self._progress[k]
        # Later generations broadcast a suffixed id so the UI keys a NEW element
        # instead of resurrecting the settled bar sitting mid-transcript.
        ev_id = pid if not gen else "%s~%d" % (pid, gen)
        ev = {"type": "progress", "id": ev_id, "status": status}
        for k in ("label", "detail", "rate", "unit"):
            v = payload.get(k)
            if v is not None:
                ev[k] = str(v)[:200]
        for k in ("pct", "current", "total", "eta"):
            v = payload.get(k)
            if isinstance(v, (int, float)):
                ev[k] = v
        # A caller that reports bytes but no percentage still gets a real bar.
        if "pct" not in ev and ev.get("total"):
            try:
                ev["pct"] = max(0.0, min(100.0, ev["current"] / ev["total"] * 100))
            except (KeyError, TypeError, ZeroDivisionError):
                pass
        if terminal and status == "done" and "pct" in ev:
            ev["pct"] = 100.0
        # Only the opening and closing frames are worth keeping (see the policy
        # note at PROGRESS_MIN_INTERVAL).
        self._broadcast(ev, record=(first or terminal))
        return True

    # ---- pub/sub -----------------------------------------------------------
    def _broadcast(self, obj, record=True):
        # Stamp every event with the wall-clock time it was seen, so the front-end
        # can show an accurate per-message timestamp on both live turns and replay.
        if "ts" not in obj:
            obj["ts"] = time.time()
        with self._lock:
            # Monotonic stamp, persisted with the event: /stream subscribes BEFORE
            # snapshotting history and uses this to drop the overlap (an event in
            # both the snapshot and the queue), instead of the old subscribe-after
            # shape that silently LOST everything broadcast during a slow replay.
            self._ev_seq += 1
            obj["seq"] = self._ev_seq
            subs = list(self._subscribers)
        if record:
            self._record(obj)
        for q in subs:
            try:
                q.put_nowait(obj)
            except queue.Full:
                # Drop the OLDEST event, not this one. A stalled client that
                # drops whatever arrives next loses exactly the events that
                # matter most — the result that stops the spinner, a permission
                # card, a bar's terminal frame — and desyncs until a manual
                # reload. Old deltas are the expendable ones.
                try:
                    q.get_nowait()
                    q.put_nowait(obj)
                except Exception:
                    pass

    def subscribe(self):
        q = queue.Queue(maxsize=4000)
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q):
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    # ---- public api --------------------------------------------------------
    def send(self, text, image_path=None, url=None, kind=None, display=None, image_paths=None,
             note=None):
        """`kind` marks a Console control message (pause / resume): it is shown
        as `display` in a control chip and never titles the chat. `note` goes
        after the text in the model's copy only (the file paths of a sketch):
        the chat and the title do not show it."""
        # A switch that needed a new backend waited for the turn to end. This
        # send starts a turn, so the old backend stops first and the new one
        # (below) gets the message. In the middle of a turn nothing happens.
        self._apply_pending_restart()
        self.ensure_started()
        if not self.alive or not self.proc or self.proc.stdin is None:
            return False
        # Load the log before stamping this send. A chat that gets a message
        # before anyone opens it (a notification reply, quick entry) still has
        # _ev_seq at 0, so its user_text took seq 1 and collided with the
        # log's own early events; the expired-transcript replay cuts at this
        # seq and came out empty (caught live 2026-10-02). One read per chat.
        self._load_history()
        full = text
        display = display if display is not None else text
        if url:
            full = (text + "\n\n" if text else "") + f"[Current page: {url}]"
            display = (text + "\n" if text else "") + f"🔗 {url}"
        if note:
            full = (full + "\n\n" if full else "") + note
        content = [{"type": "text", "text": full or "(see attachment)"}]
        paths = [p for p in [image_path, *(image_paths or [])] if p and os.path.exists(p)]
        imgs_for_display = []
        for p in paths:
            try:
                import base64
                ext = os.path.splitext(p)[1].lower().lstrip(".")
                media = {"jpg": "jpeg", "jpeg": "jpeg", "gif": "gif",
                         "webp": "webp"}.get(ext, "png")
                with open(p, "rb") as f:
                    b64 = base64.b64encode(f.read()).decode()
                content.append({"type": "image", "source": {
                    "type": "base64", "media_type": "image/" + media, "data": b64}})
                # Hand the front-end the path so it renders an inline thumbnail
                # (served via /file); falls back to a 📷 marker if it can't.
                imgs_for_display.append(p)
            except Exception:
                pass
        if not self.title and not kind:
            t = text or "Screenshot" if paths else (text or url or "New chat")
            self.title = (t[:40] + "…") if len(t) > 40 else t
            self.title_auto = bool(text)   # nothing to summarize in a bare image or link
        # A send that still has the provisional title asks again: the first ask
        # can fail (offline, a backend that died), and the next send catches up.
        retitle = bool(self.title_auto and text and not kind)
        # Reserve the turn BEFORE broadcasting/writing, under the session lock:
        # once _turn_active is set the reaper (which checks it under the same
        # lock) can no longer put this backend dormant out from under the write.
        with self._lock:
            if not self.alive:
                return False
            self.last_activity = time.time()
            self._turn_active = True   # cleared on the matching result (or exit)
            self._turn_started = time.time()
            self.paused = False        # any message after a pause is a resume
            self._pause_pending = kind == "pause"
            if not kind:
                self.mode_ask = None   # he answered in words; a later pick is only a pick
            self._waiting_sent = self.waiting()     # the publish below carries it
        self._notify_activity()   # the rail's busy flag (a phone with this stream closed reopens it)
        ev = {"type": "user_text", "text": display}   # for live + replay
        if kind:
            ev["kind"] = kind
        if imgs_for_display:
            # `image` (the first) stays for readers of older logs; `images` has all.
            ev["image"] = imgs_for_display[0]
            if len(imgs_for_display) > 1:
                ev["images"] = imgs_for_display
        self._broadcast(ev)
        ok = self._write_user(content, ev.get("seq"))
        if ok and retitle and not self._titling:
            self._titling = True
            threading.Thread(target=self._ai_title, args=(text,), daemon=True).start()
        return ok

    def _write_user(self, content, seq):
        """Write one user message to the CLI. If this chat's transcript expired,
        the conversation before event `seq` goes in front of it as one text
        block (replay.build), and a notice in the chat says so."""
        self._inflight = (content, seq)
        if self._seed_pending:
            built = None
            try:
                if self._jsonl and os.path.exists(self._jsonl):
                    built = replay.build(_iter_jsonl(self._jsonl), stop_seq=seq)
            except Exception as e:  # noqa: BLE001 -- a broken log must not block the send
                logging.getLogger("mist.replay").warning("replay of %s failed: %s", self.id, e)
            if built:
                text, n_msgs, omitted = built
                content = [{"type": "text", "text": text}, *content]
                self._seed_inflight = True
                note = ("This chat's CLI transcript expired, so this reply comes from a "
                        f"new session. It got the earlier conversation as text from the "
                        f"Console log: {n_msgs} messages, without tool output.")
                if omitted:
                    note += f" {omitted} messages from the middle were left out to fit."
                self._broadcast({"type": "notice", "text": note})
            else:
                self._seed_pending = False   # nothing to replay: a plain fresh start
        msg = {"type": "user", "message": {"role": "user", "content": content}}
        try:
            # _stdin_lock, not self._lock: an image payload is megabytes and this
            # write can block until the CLI drains the pipe — the session must
            # stay responsive (progress posts, /interrupt) while it does.
            with self._stdin_lock:
                self.proc.stdin.write(json.dumps(msg) + "\n")
                self.proc.stdin.flush()
            return True
        except (BrokenPipeError, ValueError, OSError, AttributeError):
            self.alive = False
            self._turn_active = False
            return False

    def stop_task(self, task_id):
        """Kill a running background task (agent or run_in_background shell) via
        the stream-json control protocol: {"subtype":"stop_task","task_id":...}.
        The CLI acks with a control_response, which _read_stdout translates into
        a task_updated(status=killed) for the monitor; it also treats
        not_found/not_running as success, so racing a task that just finished is
        harmless. Returns False only when there's no live process to signal —
        a dormant backend has no background tasks to kill anyway."""
        if not self.alive or not self.proc or self.proc.stdin is None:
            return False
        with self._lock:
            self._ctl_seq += 1
            req_id = f"console-stop-{self._ctl_seq}"
        self._pending_stops[req_id] = task_id
        req = {"type": "control_request", "request_id": req_id,
               "request": {"subtype": "stop_task", "task_id": task_id}}
        try:
            self.proc.stdin.write(json.dumps(req) + "\n")
            self.proc.stdin.flush()
            return True
        except (BrokenPipeError, ValueError, OSError):
            self._pending_stops.pop(req_id, None)
            self.alive = False
            return False

    def respond_permission(self, request_id, decision, remember=False,
                           updated_input=None, message=None, answers=None,
                           response=None):
        """Answer a can_use_tool permission request the UI surfaced. `decision`
        is "allow", "deny", or "chat" (did not run, Alex wants to talk about it
        first; see CHAT_ABOUT_THIS). `remember=True` returns the CLI's own suggestions
        as updatedPermissions (the "don't ask again this session" affordance).
        Sends the control_response the CLI is blocked waiting on.

        For an AskUserQuestion request, `answers` maps each question's text to
        the chosen option label (multi-select joined with ", ", or whatever the
        user typed for "Other"), and `response` is an optional freeform reply
        in place of per-question answers. Both ride back inside updatedInput
        next to the original questions, which is how the CLI expects them.
        Denying a question does not interrupt the turn: the model is told the
        card was dismissed and carries on."""
        pend = self._pending_perms.pop(request_id, None)
        if pend is None:
            return False   # stale / already answered
        is_question = pend.get("tool_name") == "AskUserQuestion"
        if decision == "allow":
            new_input = (updated_input if updated_input is not None
                         else pend.get("input", {}))
            if is_question:
                new_input = dict(new_input)
                new_input["answers"] = answers if isinstance(answers, dict) else {}
                if response:
                    new_input["response"] = str(response)
            result = {"behavior": "allow", "updatedInput": new_input}
            if remember and pend.get("suggestions"):
                result["updatedPermissions"] = pend["suggestions"]
        elif decision == "chat" and not is_question:
            # "Chat about this": Alex wants to ask about the call before he
            # decides. The call does not run, the turn is not interrupted, and
            # the model is told to explain and stop. If he then approves in
            # chat, the retried call raises a fresh card.
            result = {"behavior": "deny",
                      "message": message or CHAT_ABOUT_THIS,
                      "interrupt": False}
        elif is_question:
            result = {"behavior": "deny",
                      "message": message or ("The user dismissed the question card "
                                             "without answering. Use your best "
                                             "judgment, or ask in plain text."),
                      "interrupt": False}
        else:
            result = {"behavior": "deny",
                      "message": message or "Denied by the user.",
                      "interrupt": True}
        return self._write_stdin({"type": "control_response", "response": {
            "subtype": "success", "request_id": request_id, "response": result}})

    def control_call(self, subtype, payload=None, timeout=20.0):
        """Send one control_request and wait for its control_response. Returns
        (ok, response) where response is the CLI's `response` dict on success
        or an error string. Needs a live backend and the initialize handshake
        (sent at spawn); this never starts a process on its own, so a dormant
        chat answers (False, "backend not running") and the caller decides
        whether waking it is worth it."""
        if not self.alive or not self.proc or self.proc.stdin is None:
            return False, "backend not running"
        self._maybe_init_control()
        req_id = self._next_ctl_id(subtype.replace("_", "-"))
        waiter = {"ev": threading.Event(), "resp": None}
        self._pending_ctl[req_id] = waiter
        req = {"type": "control_request", "request_id": req_id,
               "request": dict(payload or {}, subtype=subtype)}
        if not self._write_stdin(req):
            self._pending_ctl.pop(req_id, None)
            return False, "write failed"
        if not waiter["ev"].wait(timeout):
            self._pending_ctl.pop(req_id, None)
            return False, "timed out"
        self._pending_ctl.pop(req_id, None)
        resp = waiter["resp"] or {}
        if resp.get("subtype") == "success":
            return True, resp.get("response") or {}
        return False, str(resp.get("error") or "control request failed")

    def wake(self, timeout=25.0):
        """Start (or resume) the backend and wait for its init event, so a
        control call has something to talk to. Returns True once live+inited.
        Costs no tokens: init fires on spawn for a resumed session."""
        self.ensure_started()
        if not self.alive:
            return False
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._saw_init:
                return True
            if not self.alive:
                return False
            time.sleep(0.2)
        return self.alive

    def compact(self):
        """Compact the conversation now (the CLI's /compact): the history is
        replaced by a summary, so every later turn re-bills a fraction of what
        it did. Sent as a user message because stream-json executes built-in
        slash commands typed as input (confirmed live 2026-09-20: status
        'compacting', then compact_boundary, then a result with num_turns 0).
        Not echoed as a user bubble; the boundary divider is the visible
        trace. Wakes a dormant chat first, since compacting is exactly what a
        big resumed chat wants before its next expensive turn."""
        if not self.alive:
            if not self.wake():
                return False
        with self._lock:
            if self._turn_active:
                return False
            self._turn_active = True
            self.last_activity = time.time()
        self._notify_activity()
        self._broadcast({"type": "system", "subtype": "status", "status": "compacting"},
                        record=False)
        msg = {"type": "user", "message": {"role": "user", "content": "/compact"}}
        if not self._write_stdin(msg):
            self._turn_active = False
            return False
        return True

    def context_usage(self):
        """The CLI's own context breakdown (`get_context_usage`: system prompt,
        tools, MCP tools, memory, messages...), the data behind /context."""
        if not self.alive:
            return False, "backend not running"
        return self.control_call("get_context_usage")

    def mcp_status(self):
        """Live MCP server list with connection state, from `mcp_status`."""
        if not self.alive:
            return False, "backend not running"
        ok, resp = self.control_call("mcp_status")
        if not ok:
            return False, resp
        return True, (resp.get("mcpServers") if isinstance(resp, dict) else resp) or []

    def mcp_action(self, action, server, enabled=None):
        """reconnect / toggle / authenticate / clear_auth one MCP server by name,
        over the same control requests the TUI's /mcp screen uses."""
        if not server:
            return False, "no server"
        if not self.alive and not self.wake():
            return False, "backend not running"
        if action == "reconnect":
            return self.control_call("mcp_reconnect", {"serverName": server}, timeout=60)
        if action == "toggle":
            return self.control_call("mcp_toggle", {"serverName": server,
                                                    "enabled": bool(enabled)}, timeout=60)
        if action == "authenticate":
            return self.control_call("mcp_authenticate", {"serverName": server}, timeout=180)
        if action == "clear_auth":
            return self.control_call("mcp_clear_auth", {"serverName": server})
        return False, "unknown action"

    def respond_elicitation(self, request_id, action, content=None):
        """Answer an MCP elicitation card. `action` is accept / decline / cancel;
        `content` is the form's values for accept. Shape per the MCP spec
        (ElicitResult), relayed as the control_response the CLI is waiting on."""
        pend = self._pending_perms.pop(request_id, None)
        if pend is None or pend.get("tool_name") != "__elicitation__":
            return False
        if action not in ("accept", "decline", "cancel"):
            action = "cancel"
        result = {"action": action}
        if action == "accept":
            result["content"] = content if isinstance(content, dict) else {}
        return self._write_stdin({"type": "control_response", "response": {
            "subtype": "success", "request_id": request_id, "response": result}})

    # ---- rewind / branch ---------------------------------------------------
    @staticmethod
    def _cli_transcript_path(cwd, csid):
        """The CLI's own session file: ~/.claude/projects/<cwd slug>/<id>.jsonl,
        the slug being the REAL path of the cwd (/tmp is /private/tmp to the
        CLI) with every '/' and space turned into '-'. Falls back to a search
        across all project dirs, since the file's name is the session id."""
        root = CLI_PROJECTS
        try:
            real = os.path.realpath(cwd or "")
        except Exception:
            real = cwd or ""
        slug = "".join("-" if ch in "/ " else ch for ch in real)
        path = os.path.join(root, slug, f"{csid}.jsonl")
        if os.path.exists(path):
            return path
        import glob
        hits = glob.glob(os.path.join(root, "*", f"{csid}.jsonl"))
        return hits[0] if hits else path

    def rewind_plan(self, cut_seq):
        """Work out how to resume the conversation with everything from event
        `cut_seq` onward dropped. Returns (ok, plan|reason). A plan is
        {"resume_at": uuid|None, "kept": n, "dropped": n}; resume_at None means
        the cut is before the first reply, so the next spawn starts fresh.

        The anchor is the last assistant entry before the cut (its uuid is the
        CLI transcript's own, and --resume-session-at keeps everything up to
        and including it). Two things make a cut impossible, both checked here
        BEFORE any transcript is touched: the anchor sits before the last
        compaction (the CLI only loads entries after it), or the CLI session
        file no longer holds that uuid (aged out, or never persisted)."""
        if not self._jsonl or not os.path.exists(self._jsonl):
            return False, "no transcript"
        anchor = None
        last_compact = -1
        kept = dropped = 0
        cutting = False
        try:
            with open(self._jsonl) as f:
                for line in f:
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    seq = obj.get("seq")
                    # Positional cut: from the first event at/after cut_seq on,
                    # everything goes, including legacy lines with no seq stamp.
                    if isinstance(seq, int) and seq >= cut_seq:
                        cutting = True
                    if cutting:
                        dropped += 1
                        continue
                    kept += 1
                    t = obj.get("type")
                    if t == "system" and obj.get("subtype") == "compact_boundary":
                        last_compact = seq if isinstance(seq, int) else kept
                    if not obj.get("uuid") or obj.get("parent_tool_use_id"):
                        continue
                    pos = seq if isinstance(seq, int) else kept
                    if t in ("assistant", "mist_msg"):
                        anchor = (pos, obj["uuid"])
                    elif t == "user" and self._is_chain_user(obj):
                        # The CLI's own user entries (a compaction summary, a
                        # local command echo) are chain entries too; the summary
                        # is what makes a cut right after a compaction possible.
                        anchor = (pos, obj["uuid"])
        except Exception as e:
            return False, f"could not read transcript: {e}"
        if not dropped:
            # Nothing to cut: the whole conversation, resumed as-is (and forked
            # by the caller). No anchor needed, so compaction is no obstacle.
            return True, {"resume_at": None, "kept": kept, "dropped": 0, "whole": True}
        if anchor is None:
            return True, {"resume_at": None, "kept": kept, "dropped": dropped}
        if anchor[0] < last_compact:
            return False, ("that point is before the last compaction; the CLI can only "
                           "rewind to messages after it")
        if self.claude_session_id:
            path = self._cli_transcript_path(self.cwd, self.claude_session_id)
            needle = '"uuid":"%s"' % anchor[1]
            try:
                with open(path, "rb") as f:
                    found = any(needle.encode() in ln for ln in f)
            except OSError:
                found = False
            if not found:
                return False, ("the CLI's copy of this conversation no longer has that "
                               "message (it may have aged out), so it can't be rewound")
        return True, {"resume_at": anchor[1], "kept": kept, "dropped": dropped}

    @staticmethod
    def _is_chain_user(obj):
        """A CLI-echoed user entry that lives in the transcript chain (string
        content, or text blocks), as opposed to a tool_result carrier."""
        content = (obj.get("message") or {}).get("content")
        if isinstance(content, str):
            return True
        if isinstance(content, list):
            return not any(isinstance(b, dict) and b.get("type") == "tool_result"
                           for b in content)
        return False

    def _copy_transcript_until(self, cut_seq, dest):
        """Stream this chat's jsonl into `dest`, keeping everything before the
        first event stamped at or after cut_seq (same positional rule as
        rewind_plan, so legacy seq-less lines follow their neighbours)."""
        tmp = dest + ".tmp.%d" % os.getpid()
        n = 0
        cutting = False
        with open(self._jsonl) as src, open(tmp, "w") as out:
            for line in src:
                try:
                    seq = json.loads(line).get("seq")
                except Exception:
                    continue
                if isinstance(seq, int) and seq >= cut_seq:
                    cutting = True
                if cutting:
                    continue
                out.write(line if line.endswith("\n") else line + "\n")
                n += 1
        os.replace(tmp, dest)
        return n

    def rewind(self, cut_seq):
        """Truncate THIS chat in place at event `cut_seq` (the seq of a user
        message, typically): the transcript loses that message and everything
        after it, and the next send resumes the model's memory cut at the same
        point. The tail is gone for good, so the UI confirms first. Returns
        (ok, plan|reason)."""
        ok, plan = self.rewind_plan(cut_seq)
        if not ok:
            return False, plan
        with self._lock:
            if self._turn_active:
                return False, "a turn is still running; stop it first"
            if self.alive:
                self._stop_locked()
        with self._hist_lock:
            self._copy_transcript_until(cut_seq, self._jsonl)
            self.history = []
            self._history_loaded = False
            self.context_pct = None
            self._last_msg_usage = None
            self._ctx_warned = False
            self._ctx_override = False
        self._load_history()
        self._resume_tried = False
        if plan["resume_at"]:
            self._resume_at = plan["resume_at"]
        else:
            self._resume_at = None
            self.claude_session_id = None
        if on_meta_dirty:
            try:
                on_meta_dirty()
            except Exception:
                pass
        return True, plan

    def seed_branch(self, other, cut_seq):
        """Populate a brand-new session `other` with this chat's transcript up
        to `cut_seq` and point it at the same CLI session, truncated + forked
        (a branch, in claude.ai terms). This chat is untouched. cut_seq None
        means the whole conversation. Returns (ok, plan|reason)."""
        if cut_seq is None:
            cut_seq = 1 << 62
        ok, plan = self.rewind_plan(cut_seq)
        if not ok:
            return False, plan
        with self._hist_lock:
            self._copy_transcript_until(cut_seq, other._jsonl)
        whole = bool(plan.get("whole"))
        other.claude_session_id = (self.claude_session_id
                                   if (plan["resume_at"] or whole) else None)
        other._resume_at = plan["resume_at"]
        other._fork_next = whole and bool(self.claude_session_id)
        other._resume_tried = False
        other.model = self.model
        other.effort = self.effort
        other.permission_mode = self.permission_mode
        other.cwd = self.cwd
        other.title = ("↳ " + self.title) if self.title else None
        other._history_loaded = False
        other.history = []
        other._load_history()
        return True, plan

    def interrupt(self):
        """Stop the in-flight turn via the control protocol (the Esc the TUI has),
        without killing the process — context is preserved and the next send just
        continues. The CLI ends the turn and emits a result, which clears
        _turn_active. Any permission cards still pending are moot, so drop them."""
        if not self.alive or not self.proc or self.proc.stdin is None:
            return False
        for rid, pend in list(self._pending_perms.items()):
            if pend.get("tool_name") == "__dialog__":
                self.respond_dialog(rid, None)
        self._pending_perms.clear()
        self._pause_pending = False   # a hard stop is not a pause
        req = {"type": "control_request", "request_id": self._next_ctl_id("interrupt"),
               "request": {"subtype": "interrupt"}}
        return self._write_stdin(req)

    def pause(self):
        """Ask the running turn to wind down at its next step (see PAUSE_PROMPT).
        Returns "ok", "idle" (nothing to pause) or "dead" (no backend)."""
        if not self._turn_active:
            return "idle"
        if not self.alive or not self.proc or self.proc.stdin is None:
            return "dead"
        return "ok" if self.send(PAUSE_PROMPT, kind="pause", display=PAUSE_DISPLAY) else "dead"

    def resume(self):
        """Continue from the checkpoint a pause left. Safe when not paused: the
        model just carries on with whatever was next."""
        return self.send(RESUME_PROMPT, kind="resume", display=RESUME_DISPLAY)

    # ---- auth slash commands ----------------------------------------------
    # The headless `claude -p` stream-json process does NOT execute interactive
    # slash commands typed as input, and /login needs a browser OAuth round-trip
    # a piped process can't drive on its own. So when the user types /login (or
    # /logout, /auth) in the Console we DON'T forward it to stdin — we shell out
    # to `claude auth ...`, stream its output into the chat as notices, and
    # restart this session on a successful (re-)login so the live process picks
    # up the fresh credentials. Without this, /login silently does nothing.
    AUTH_PATH_PREFIX = (CLAUDE_BIN_DIR
                        + ":" + os.path.expanduser("~/.npm-global/bin")
                        + ":/opt/homebrew/bin:/usr/local/bin:")

    def _notify_activity(self):
        """Tell the registry feed (/events) that this chat started or ended a
        turn. Its meta carries `busy`, which is how a page that closed this
        chat's stream (the phone) knows to reopen it."""
        if on_activity:
            try:
                on_activity(self)
            except Exception:  # noqa: BLE001, S110 -- the feed is advisory; the turn goes on without it
                pass

    def maybe_auth_command(self, text):
        """If `text` is an auth slash command the headless process can't run,
        handle it out of band and return True (consumed). Else return False."""
        t = (text or "").strip()
        low = t.lower()
        if low in ("/login", "/signin") or low.startswith(("/login ", "/signin ")):
            rest = t.split(None, 1)[1].strip() if " " in t else ""
            if rest.lower() == "status":
                self._dispatch_auth(t, "status", [])
            else:
                args = ["--claudeai"]
                if rest.lower() == "console":
                    args = ["--console"]
                elif "@" in rest:
                    args += ["--email", rest]
                self._dispatch_auth(t, "login", args)
            return True
        if low == "/logout":
            self._dispatch_auth(t, "logout", [])
            return True
        if low in ("/auth", "/auth status", "/whoami"):
            self._dispatch_auth(t, "status", [])
            return True
        return False

    def _dispatch_auth(self, echo, action, args):
        self._broadcast({"type": "user_text", "text": echo})
        if action == "login":
            self._broadcast({"type": "notice",
                             "text": "Signing in… a browser window will open to "
                                     "finish authentication."})
        threading.Thread(target=self._run_auth, args=(action, args), daemon=True).start()

    def _run_auth(self, action, args):
        cmd = [CLAUDE, "auth", action] + list(args)
        env = dict(os.environ)
        env["PATH"] = self.AUTH_PATH_PREFIX + env.get("PATH", "")
        try:
            p = subprocess.Popen(cmd, cwd=self.cwd, env=env,
                                 stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 text=True, bufsize=1)
        except Exception as e:
            self._broadcast({"type": "notice", "text": f"Couldn't start auth: {e}",
                             "err": True})
            self._broadcast({"type": "status_idle"})
            return
        for line in p.stdout:
            line = line.rstrip()
            if line:
                self._broadcast({"type": "notice", "text": line})
        code = p.wait()
        if action == "login" and code == 0:
            # Restart the live process so it loads the fresh credentials. Clearing
            # _resume_tried lets it --resume the same conversation under new auth.
            if self.alive:
                self._resume_tried = False
                self.stop()
            self._broadcast({"type": "notice",
                             "text": "Signed in. Send your message again to continue."})
        elif action == "logout" and code == 0:
            self._broadcast({"type": "notice", "text": "Signed out."})
        elif code != 0:
            self._broadcast({"type": "notice",
                             "text": f"`claude auth {action}` exited with code {code}.",
                             "err": True})
        self._broadcast({"type": "status_idle"})

    def stop(self):
        with self._lock:
            self._stop_locked()

    def _stop_locked(self):
        """Terminate the backend. Caller holds self._lock."""
        self._intentional_stop = True
        try:
            if self.proc and self.alive:
                if self.proc.stdin:
                    self.proc.stdin.close()
                self.proc.terminate()
        except Exception:
            pass
        self.alive = False

    def delete_data(self):
        try:
            if self._jsonl and os.path.exists(self._jsonl):
                os.remove(self._jsonl)
        except Exception:
            pass
