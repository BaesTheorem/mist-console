# MIST Console

A terminal-style desktop app for talking to Claude, built **from the ground up** so we own the entire UI. Instead of skinning the closed-source `claude` TUI, the Console runs the official `claude` binary **headlessly** and renders every pixel of the interface ourselves.

## Why this architecture

`claude`'s interactive TUI is a compiled binary we can't restyle. But the CLI exposes a full bidirectional streaming protocol:

```
claude -p --input-format stream-json --output-format stream-json --include-partial-messages --verbose
```

So we run Claude as a long-lived subprocess that emits structured JSON events (init/capabilities, token-level text + thinking deltas, tool calls, tool results, usage, rate limits) and we render them however we want. The **brain stays Anthropic's** (we never reimplement it), so capability and correctness come for free, and we get total control of the surface.

This hits the design criteria:
- **Fewest catastrophic errors**: leans on the official engine; one runtime; pure Python + web.
- **All the CLI capabilities**: tools, MCP servers, skills, slash commands, `/resume`, persona, all flow through the subprocess.
- **Easy to bolt features on**: Flask + plain web UI.
- **Low RAM**: one Python process + the system WebView (WKWebView). No Chromium, no Node. ~60–100MB vs Electron's 250MB+.

## Architecture

```
┌────────────────────┐     POST /send      ┌──────────┐   stdin (stream-json)   ┌────────────┐
│  WKWebView UI       │ ──────────────────▶ │  Flask   │ ─────────────────────▶ │  claude    │
│  (static/, app.js)  │ ◀── SSE /stream ─── │  app.py  │ ◀── stdout (events) ─── │  (headless)│
└────────────────────┘                      │ bridge.py│                         └────────────┘
                                            └──────────┘
```

- `bridge.py`, holding `ClaudeSession`: spawns and owns one headless `claude` process (cwd = Exobrain harness, MIST persona appended via `--append-system-prompt-file`), parses its stdout JSON, fans events out to subscribers. Owns the subprocess lifecycle and fails loudly.
- `app.py`: Flask. `POST /send` writes a user turn to claude's stdin; `GET /stream` is Server-Sent Events of the live event stream; `POST /new` restarts the session.
- `static/`: the UI we fully control: `index.html`, `style.css` (flat/sharp MIST Cloud theme), `app.js` (renders streaming text, collapsible thinking, tool cards + results, capabilities panel, usage).
- `desktop.py`: native macOS window via pywebview/WKWebView. `uv run --script desktop.py`.
- `make-app.sh`: builds `~/Desktop/Apps/MIST Console.app`.

## Run

```sh
# native window
uv run --script desktop.py
# or browser dev mode
uv run --with flask python app.py   # http://127.0.0.1:5014
```

Port: **5014**.

**Watchdog.** `launchd/com.exobrain.mist-console-watch.plist` runs `bin/console-watch` every minute and at login: if nothing answers on :5014 it runs `open -a "MIST Console"`, so a crash or a reboot never leaves the phone without a Mac to reach. A deliberate quit (red button or Cmd+Q) sticks: `desktop.py` drops `/tmp/mist-console-quit.last` from pywebview's `closing` event, the watcher stays out while that file exists, and every launch of the app removes it. A marker older than the last boot is treated as stale, so login recovery is unaffected.

## Install on Windows (no build needed)

A self-contained Windows build lives at [`releases/MIST Console.exe`](releases/)
(~35 MB, produced by [the Windows workflow](.github/workflows/windows-exe.yml)).
Download it and run it: a first-run wizard installs Claude Code, signs you in
with your Claude subscription, and sets up a workspace; when it finishes, MIST
introduces herself out loud and demos the Ctrl+Alt+Space quick-entry overlay.
Windows SmartScreen warns on unsigned exes: choose "More info", then
"Run anyway". Port details and gotchas in [`windows/README.md`](windows/README.md).

## Auth: subscription, not API

The Console spawns the official `claude` binary, which authenticates with the **Claude subscription via OAuth** (`apiKeySource: none`, no `ANTHROPIC_API_KEY`, API overage disabled). No Anthropic API key, no per-token API billing. The usage numbers below are the subscription's own rate-limit windows, the same data the statusline shows, so displaying them costs nothing.

## Tabs (multi-session) + persistence

The left rail is a stacked list of independent conversations, each backed by its own headless `claude` process. `+ new chat` spawns one; `×` closes it (deletes its data); the `◆/◇` toggle pins it; clicking switches. Typing **`/new`** in the composer (and Enter) does the same as `+ new chat` from the keyboard; `/new <text>` opens a fresh chat and seeds it with that first message. It's a Console-local command, intercepted in `sendActive()` and never forwarded to Claude (distinct from the harness `slash_commands`, which do reach claude).

- **Sorted newest-first**, pinned conversations on top (with a divider).
- **Archive.** The hover `archive` icon on a row (or `/archive` in the composer) hides a finished chat in a collapsed **archived** section at the very bottom of the rail, below the paging fold, so it never reaches the fold's page limit. The chat keeps its transcript, search hits and resume link; `unarchive` (or `/archive` again from inside it) puts it back in its date bucket. Archiving unpins, pinning unarchives, and the section starts collapsed on every launch. Archiving the chat on screen moves you to the top of the rail. Backend: `POST /sessions/<id>/archive` (no body toggles, `{"archived": bool}` sets), persisted as `archived` + `archived_at` in `sessions.json`. The server-side condense tier below used to save its flag under the same `archived` key; rows written before the split migrate to `condensed` on load.
- **Persistent.** Every event is recorded to `data/<id>.jsonl`; metadata (title, pinned, last_activity, claude session id) to `data/sessions.json`. On connect, `/stream/<id>` replays the full transcript, so reload / tab-switch / app-restart all show history. The in-memory replay window is the newest `bridge.HISTORY_CAP` (8000) raw events; everything older is condensed on load (`bridge.fold_history`, same shape as the archive tier below) rather than dropped, so a long chat still replays from its first message. Before this, a chat over the cap opened part-way through and could not scroll to its start (the FRI work trial chat: 38,893 events for 9 turns; 138 chats in `data/` were over the cap).
- **Dormant revival.** On restart, conversations load as dormant (transcript visible, *no* process). The claude process spawns lazily on the first send, with `--resume <claude_session_id>` so the model's context is restored too (verified: a revived chat still remembers earlier turns). A watchdog retries fresh if a resumed session fails to start.
- The user bubble is rendered from a broadcast `user_text` event (not optimistically), so live and replayed transcripts are identical.

Backend: `/sessions` GET/POST, `/sessions/<id>` DELETE, `/sessions/<id>/pin` POST, `/sessions/<id>/archive` POST, `/stream/<id>`, `/send/<id>`. `data/` is gitignored (personal conversation history).

## Load speed

Measured on 2026-10-14 on 1996 chats with `bin/console-bench` (below). The traps that make WebKit slow on long chats are in the comments at `.session-log` in `style.css` and at `foldOlder` in `app.js`.

- **Launch.** The server opens its port approximately 0.25 s after it starts (before: 1.75 s). `_import_existing()` read each recent CLI transcript before the port opened. The import now starts on a thread 5 s after the server starts. It skips each transcript that the registry knows. `data/import-scan.json` keeps one summary for each file, keyed by mtime and size.
- **First open of a long chat.** `bridge._iter_jsonl_for_fold` does not parse a line that the condenser drops by its type and that no other step reads. These lines are stream deltas and system ticks, approximately 98% of the lines of a long chat. The fold result is the same (`tests/test_history_window.py`). The first open of a 257 MB chat takes 1.2 s of server time (before: 2.8 s).
- **Chat list.** `index.html` starts the `/sessions` and `/config` requests in its head, so they run while the scripts load. `boot()` waits for DOMContentLoaded and one frame. Thus the empty shell paints and requests its fonts before the rail is built. The boot chat opens its stream one frame after the switch, so the rail paints before the replay starts.
- **Folded log.** After a replay, a chat keeps its newest 150 entries in the live log (`LOG_WINDOW`). The older entries stay in a detached element (`Session._older`). When the reader scrolls near the top, or clicks the "N earlier messages" row, 150 more entries come back. The message on screen stays in its position. A bookmark jump unfolds to its message. The artifacts drawer, the share snapshot, the bookmarks and the task boxes also read the folded entries. When you leave a chat, it folds again. In WebKit, the display of a 2450-message chat (84k elements) took 350 ms. With the newest 200 entries live, it took 11 ms.
- **New chat.** The page holds one chat id that the server reserved (`POST /sessions/reserve`), with the defaults of a new chat. A click on **New chat** builds the chat and shows it in the same task. `POST /sessions` then sends the id and makes the chat on the server. Before, the button waited for that response: a few ms on the Mac, one network round trip on the phone. `connect()`, `send()` and `closeSession()` wait on `Session._creating`. If the id is taken (a restarted server gave the number to a different chat), the server gives a new id and the page moves the reader and the draft to it. If there is no reserved id, the button waits for the server as before. Each click records a `newchat` beacon in `data/metrics.jsonl`: the time from the click to the first frame, the path (`fast` or `post`), and `in=`, the time the click waited for the main thread.
- **Message hover bar.** The buttons of a message are built when the pointer or the focus first reaches the message (`ensureMsgActions`). On a phone, the long-press sheet builds them. Before, these buttons were a third of the elements of a long chat.
- **Phone.** Text responses to a client that is not local are gzipped (`_gzip_remote` in `app.py`). The chat list is approximately 560 KB of JSON and `app.js` is approximately 370 KB. Loopback requests from the Mac window are not compressed.

Median of 3 runs. The server row is a test instance on this Mac. The page rows are from the system WKWebView (`--engine wk`).

| Mark | Before | After |
| --- | --- | --- |
| Server start to open port | 1750 ms | 250 ms |
| Page start to chat list in the DOM | 296 ms | 274 ms |
| Page start to a 2450-message chat on screen | 1673 ms | 1035 ms |

`bin/console-bench [--engine wk] [--chat SID] [--origin URL] [--runs N]` loads the page in Playwright's WebKit or in an off-screen WKWebView, and prints the median time of each mark and the main-thread stalls. It drops all requests other than GET requests, so it cannot change the live Console. To compare two versions, start each version as a test instance on its own port. Set `MIST_CONSOLE_DATA_DIR` of each instance to a copy of `data/`, then use `--origin`.

## Usage metrics (top bar)

- **ctx %**: context window used for the *active* tab, computed live in `bridge.py` from the latest assistant message's usage (`input + cache_read + cache_creation`) ÷ the model's `contextWindow`, broadcast as a `context` event. Uses the per-message usage (a single API call = current context occupancy), not the `result` event's turn-cumulative total, which sums every internal tool-call round trip and reads past 100%. Subagent (sidechain) messages, those with a `parent_tool_use_id`, are skipped: they carry the subagent's context, not the session's.
- **ctx %** is clickable: the card shows the CLI's own context breakdown (`get_context_usage` over the control channel: system prompt, tools, MCP tools, memory, skills, messages) with a **compact now** button. The "used" line is the CLI's `totalTokens`. Deferred tool schemas and the autocompact buffer show as rows marked "not counted", because they do not occupy the window.
- **Resets chip.** The same usage read asks for `cedar_ember=1` with the CLI's own `x-app: cli` and `claude-cli/<version>` User-Agent (the server only answers a CLI surface), and `bridge._write_limit_resets` keeps the grants with a count left in `data/limit-resets.json`. `/usage` carries them as `limit_resets`, and `app.js` `renderLimitResets` shows a **Resets · N** chip in the top bar only while one exists. Its card (`#resetsCard`, anchored like the other badge cards) lists each grant: kind, count, use-by date (red inside 24 h), whether it works any time or only at a limit, and a **Use now** button (**Try now** for a limit-only grant with capacity left). The button posts to `POST /limit-reset/claim` `{grant_id, force}`, which runs the harness's `bin/limit-reset claim <id>`; the tool reads the account first and refuses an id the server did not offer. The harness's hourly `com.exobrain.limit-reset` job is the unattended path (it spends one at the wall or before it expires, and `claude-api-gate` spends one before the API key).
- **7d %** (the only plan window: Anthropic removed the 5-hour window on 2026-11-01, so the 5h badge is gone): the **%** comes live from `GET api.anthropic.com/api/oauth/usage` — a free, read-only account endpoint (authenticated with Claude Code's own subscription OAuth token from Keychain) that reports per-window utilization and reset times without sending a message, consuming tokens, or opening a rate-limit window (verified: consecutive reads return identical numbers). `bridge.start_rate_poller` reads it every 60s while any Console window is open (600s idle), plus immediately after each turn's `rate_limit_event`, so the badge is at most ~1 minute behind even when the usage is being spent elsewhere (interactive CLI, phone, a background routine). The **blocked status** still arrives live from `rate_limit_event`s in the stream; the old statusline cache (`~/.claude/usage-cache.json`) remains as a last-resort fallback. The badge tooltip says which source the % came from and how old it is. (This replaces the old probe, which paid a real 1-token haiku call and could only fire right after a turn.) The endpoint rate-limits its readers, so the poll interval is adaptive: a 429 doubles it and a success walks it back down, never below a step above the spacing that last 429'd (a fixed 60s poll failed every other call).

## Composer & boot

- **Full text editing**: a native macOS Edit menu (built in `desktop.py` via pyobjc) wires Cmd+X/C/V/A/Z and the right-click menu to the web view. Click-drag selection works natively. (WKWebView has no clipboard shortcuts without this menu.)
- **File picker**: the `file` button opens the native open dialog (`window.pywebview.api.pick_file`) and inserts the chosen absolute path(s) into the input, so MIST can `Read` them. Browser dev mode falls back to a hidden file input (filenames only).
- **Spoken boot greeting**: on launch MIST speaks one of several in-character greetings (`GREETINGS` in `app.py`) in her cloned voice, and shows it in the log. The greetings are **pre-rendered** to `greetings/greet_N.wav` so playback is instant (no ~28s TTS cold start). To change them: edit `GREETINGS`, start the voice service, and re-render the WAVs (index-aligned).

## Permissions (interactive cards)

New chats default to **bypassPermissions** (`--dangerously-skip-permissions`), so MIST runs unprompted. The autonomous routines and quick-entry flows depend on that, and it stays byte-for-byte the old behavior.

Switch a chat to **default / acceptEdits / plan** via the perm badge and the Console now renders real **Allow / Allow-for-session / Deny** cards, just like the TUI. Mechanism (all confirmed against the live `claude` binary):

- Every session spawns with `--permission-prompt-tool stdio` and sends an `initialize` control_request at start. In bypass mode the CLI itself does not ask, but a PreToolUse hook that returns "ask" (the harness identity guard) does, and this flag sends that ask to the Console as a card. Without the flag the ask became a deny with no card. The flag makes the CLI send every "ask" decision back over the control protocol as a `can_use_tool` control_request.
- `bridge.py` catches it (`_handle_control_request`), re-broadcasts it as a `permission_request` event, and the UI renders a card showing **what** the tool will do: a red/green **diff** for Edit/Write/MultiEdit, the **plan** for ExitPlanMode, the **command** for Bash, a **checklist** for TodoWrite. Above that, a **Why MIST asks** line gives the reason in plain language (`bridge._perm_reason`, built from the CLI's `decision_reason` and `decision_reason_type`), with the CLI's exact words under it. The banner subtitle carries the short form. In bypass mode the reasons are the built-in safety check (an `rm -r` on the shell's working folder or a parent of it) and a hook that returned "ask".
- The answer is relayed via `POST /sessions/<id>/permission-response` → `respond_permission()` → a `control_response` (`{behavior:"allow", updatedInput}` or `{behavior:"deny"}`). "Allow, don't ask again" returns the CLI's own `permission_suggestions` as `updatedPermissions` (e.g. auto-accept edits for the session). **Chat about this** (card and banner) sends `{behavior:"deny", interrupt:false}` with `bridge.CHAT_ABOUT_THIS` as the message: the call does not run, the turn continues, MIST explains the call and stops, and the composer takes focus for the reply. If Alex then approves in chat, the retried call raises a new card.
- **Clarifying questions work in these modes too.** `AskUserQuestion` arrives over the same channel (a `can_use_tool` with `requires_user_interaction`), and the bridge re-broadcasts it as a `question_request`. The UI renders a form card: option buttons (radio or checkbox per `multiSelect`) with an "Other" box, a textarea for `kind:"text"`, a number field for `kind:"number"`. "Send answers" POSTs `{answers: {question text: label or typed text}}` to the same `permission-response` route and it goes back as `updatedInput.answers` (multi-select joined with `", "`); "Dismiss" denies without interrupting the turn. The banner offers the options as buttons when there is one plain choice question with two or three options, and otherwise just raises the Console. Confirmed end to end against claude 2.1.261.
- **bypassPermissions still spawns with `--disallowed-tools AskUserQuestion`.** This kept the model asking in plain text when bypass had no prompt tool. Bypass has the prompt tool since 2026-10-22, so the picker could now work there, but this is not tested.

### Live switching

The **model** badge switches a running chat over the control channel (`set_model`, what the TUI's `/model` sends): no restart, no cold MCP boot, prompt cache kept. **Permission mode** switches live between default / acceptEdits / plan (`set_permission_mode`); any switch into or out of bypass still restarts the backend, because the CLI refuses to enter bypass on a process that was not started with `--dangerously-skip-permissions`. **Thinking depth** switches live too. `apply_flag_settings` with the `effortLevel` key puts the level in the flag settings of the CLI (null gives the default of the CLI). `get_settings` then confirms the level. The notice under the badge says which happened.

**No switch stops a turn in progress** (`ClaudeSession._restart_or_defer`, 2026-12-10). Some switches make a new backend necessary: a control call that fails, a model switch after a CLI update, `POST /sessions/<id>/restart`. An idle backend stops immediately. With a turn in flight the stop waits, and the next message that starts a turn does it. A message sent in the middle of the turn goes to the live backend, and the restart stays pending. `POST /sessions/<id>/restart` with `{"force": true}` stops a backend that hangs. Before this rule, a thinking-depth switch in the middle of a turn stopped the backend and nothing started the turn again: one chat stayed dead for an hour.

- A turn is in flight from the `init` of the CLI to its `result` (`_cli_turn`). The CLI sends one `init` for each turn and none at a bare spawn. Thus the flag also covers a turn that the CLI starts by itself when a background agent ends, which `_turn_active` does not see. The idle reaper obeys the same flag.
- The CLI holds one effort level for a full turn. A switch in the middle of a turn applies from the next turn. A fake Messages endpoint recorded `output_config.effort` for each request of claude 2.1.341: `low`, then `low` again after a switch to `high` during a tool call, then `high` on the next turn.
- The CLI answers `success` to an effort level that it does not know, and to an empty string, and changes nothing. Thus the bridge reads `applied.effort` from `get_settings` before it reports a live switch.
- The restart waits for the next message. The end of the turn is too early: a backend that finished its turn can have agents and shells at work, and a stop kills them.

Tests: `tests/test_switch_mid_turn.py`. On 2026-12-10 the same cases passed against a live CLI in a temp data folder: a switch of depth and of model during a tool call, then a held restart. The bridge from before the change did not pass. Its backend exited with 143 and the turn got no result.

`bin/switch-probe` repeats both measurements after a CLI update. `bin/switch-probe wire` uses no API quota: a fake Messages endpoint on localhost records the model and effort of each request. `bin/switch-probe live` runs the bridge on the real CLI with a small model in a temp data folder, and exits 0 when each check passes.

A mode pick also keeps the chat moving (`ClaudeSession.pick_permission`, behind `POST /sessions/<id>/permission`). The badge card, the phone sheet and the `mist-ask-mode` banner buttons all call that route.

- A switch through bypass in the middle of a turn stops the backend. The server starts it again and sends `MODE_CONTINUE_PROMPT`, so the turn continues in the new mode. Before 2026-12-05 the turn stopped there: a pick in the badge card, made while a card for the `mist-ask-mode` call waited, left the chat with no activity for 7 minutes.
- `mist-ask-mode` calls `POST /sessions/<id>/mode-ask` when it asks for a mode. While that ask is open, a pick from any surface sends `MODE_GO_PROMPT` ("Permission mode set to <mode>. Go ahead."), so a missed banner does not stall the chat. A message from Alex withdraws the ask. The ask is saved in `sessions.json` and is still open after a restart. A banner button posts `{"mode": ..., "go": true}`, which asks for the same message and does not need the saved ask.
- In default mode the `mist-ask-mode` call waits behind a permission card of its own. A pick that needs no restart answers that card with `MODE_CARD_ANSWER`: the call does not run and the turn continues.

The message shows in the chat as a control chip (`kind: "mode"`), like pause and resume. Cards that lost their process, or that the pick answered, get a `perm_resolved` event, and the page removes their buttons. Tests: `tests/test_mode_pick.py`. The same cases ran against real backends on a second server (port 5099, temp data) on 2026-12-05.

### A chat that waits on you

The rail marker of a chat calls when the chat cannot continue without you. The marker plays the alert clip, hops, and sends out a ring in the warn color. The row gets a warn edge and a bold title, and it shows inside a collapsed section and past the page limit. The server decides the state (`ClaudeSession.waiting` in `bridge.py`), and each page gets it as `waiting` in the chat's meta:

| State | Cause | It ends when |
| --- | --- | --- |
| `card` | a permission, question, elicitation or dialog card is open | the card has an answer |
| `mode` | `mist-ask-mode` asked for a permission mode | you pick a mode or send a message |

A finished turn that leaves an open question does not call. The `mist-ask` banner and the bell panel carry that question. (Until 2026-12-29 it called, and 12 chats called at the same time with none of them blocked.) The mode ask is in `sessions.json`, so a restart keeps it. `prefers-reduced-motion` stops the hop and the ring. Tests: `tests/test_waiting.py`.

### MCP panel

Settings → **mcp servers** lists the active chat's servers with their live state (`mcp_status`) and the actions the TUI's `/mcp` screen has: **reconnect**, **disable/enable** for this chat (`mcp_toggle`), and **auth** for an OAuth connector (`mcp_authenticate`). A dormant chat shows its last-known set; an action wakes it (a resume, no tokens). **MCP elicitation** (a server asking the user for input) renders as a schema-driven form card instead of being auto-declined.

### Compaction

The CLI's auto-compact does run headlessly, and `/compact` typed as input works over stream-json, so the context-cost notices (60% warn, 80% soft gate) now offer **compact now** next to **new chat**. The boundary renders as a divider with the before/after token counts, and the ctx badge is restated from the boundary's `post_tokens`.

### Message actions (edit / regenerate / branch)

Hover a message (or right-click it) for **edit & resend**, **regenerate**, **branch from here** and **copy**. Edit and regenerate rewind THIS chat in place: the transcript is truncated at that user message and the next spawn resumes the CLI session truncated at the same point (`--resume-session-at <uuid of the last assistant entry before it> --fork-session`, confirmed against claude 2.1.278). The tail is gone for good, so the message shows a confirm strip first. Branch creates a new chat holding the conversation up to that point (through a MIST reply, or up to a user message with its text pre-filled in the composer) and leaves the original untouched; a branch at the end is a plain `--fork-session`. Limits, all reported inline: the CLI only addresses entries after the last compaction (a compaction summary is a valid anchor, so "regenerate the first reply after compacting" works), and the CLI's session file must still hold the anchor.

### Time stamps (every turn, not only every message)

Each bubble's header carries the date and time it began (`Sat Dec 19 · 8:50 PM`, with the year added outside the current year; `fmtDate` in app.js). A MIST bubble is one reply but many API turns (an agentic run can take an hour), so every text block, step group and step card after the bubble's first element also carries the date and time it began, with seconds (`stampTurn` in app.js). The stamp is a `data-ts` attribute that CSS draws, because a streaming text block's innerHTML is rebuilt on every delta and the step labels are rewritten as cards arrive. Condensed history already has one `mist_msg` bubble per API turn, so it needs nothing extra.

### Bookmarks

Hover a message (or right-click it) and hit the **bookmark** icon; the message gets a small marker in its header and lands in the **bookmarks** panel (the bookmark button in the composer, count badge included). The panel has two scopes: **this chat**, in transcript order, and **all chats**, newest first and grouped by chat. Clicking a bookmark jumps to the message, switching chats first if it lives elsewhere and waiting for that chat's replay to finish, then flashes it; the × on a row removes it.

A message is addressed by `<role>:<seq>`: a user message's own `user_text` seq, or the seq of the first top-level `assistant` event rendered into a MIST bubble. That is the one address that survives everything a chat goes through (`bookmarks.py` explains why: the condenser keeps `user_text` verbatim and gives each `mist_msg` the seq of the assistant event it came from). A rewind prunes the bookmarks on the discarded tail; deleting a chat drops its bookmarks. Store: `data/bookmarks.json`. Routes: `GET /bookmarks`, `GET|POST /sessions/<id>/bookmarks`, `DELETE /sessions/<id>/bookmarks/<role>/<seq>`.

### Task checkboxes

Markdown task lines (`- [ ] item`, `- [x] done`) render as real checkboxes, and a tick is saved per message (`data/checks.json`, `GET|POST /sessions/<id>/checks`, keyed by the same address and the box's position among that message's checkboxes). Boxes the user never touched keep whatever the markdown said. `bridge.CHECKLIST_PROMPT` tells MIST when a list should be one: things for Alex to do (recommended edits, a to-do list, manual steps, items to review), never her own work, never pre-ticked. A message with no address yet (a reply still streaming) can't save a tick; the box reverts with a notice.

### Interrupt

Press **Esc** (or click the send button, which becomes **stop** while a turn runs and the composer is empty) to cancel an in-flight turn. This sends an `interrupt` control_request. The process is **not** killed, so context is preserved and the next message just continues (unlike the old kill/restart).

**Pause** (the ⏸ button left of send while a turn runs, **Shift+Esc**, or `/pause`) is the graceful cousin of stop. Nothing is interrupted: the bridge sends a mid-turn user message (`bridge.PAUSE_PROMPT`) asking MIST to finish the tool call in flight, write a short checkpoint (done / in progress / next step) and end the turn, so it lands at the model's next step rather than instantly. The echo shows as a small control chip (a `user_text` event with `kind: "pause"`), the status reads *pausing…*, and when the result arrives the bridge broadcasts `paused`: the status turns amber, the same button becomes **▶ resume** (`/resume` too), which sends `RESUME_PROMPT`. Any other message also clears the pause. If a minute passes without the turn ending, a notice points at stop, which is still one Esc away. Routes: `POST /sessions/<id>/pause` (`state`: `ok` / `idle`), `POST /sessions/<id>/resume`.

### Background tasks (the "running in background" panel)

The CLI reports subagents and backgrounded shells as `system` events (`task_started`, `task_progress`, `task_notification`). The panel lists them and the rail dot goes amber while any run. A task's **✕** sends a `stop_task` control request; the bridge turns the ack into a synthesized `task_updated(status=killed)`, so the row resolves even when the CLI never emits its own terminal event.

The bridge also keeps a ledger of every open task id per backend (`_open_tasks`). When the process exits, for any reason (crash, idle reap, model or mode switch, window close), it broadcasts the same synthesized `killed` event for each one still open, and records it, so a replay agrees. Without this, three agents killed by a session restart sat in the panel as "running" for an hour: no process was alive, but nothing had ever said so. The frontend does the same prune on `process_exit` as a fallback, and `replay_done` still drops any task with no terminal event in the log. `tests/test_bg_task_ledger.py` covers the ledger.

The idle reaper reads the same ledger. A turn can end while its agents or shells still run inside the process, so `reap_if_idle` skips a backend that has an open task. Before this guard, the reaper stopped the backend `IDLE_REAP_SEC` (15 min) after the turn ended and killed the agents with it: on 2026-10-15 the backend exited 15 min 37 s after the turn ended, and three research agents died with it (their transcripts stop within 4 s of each other, with no API error). If a terminal event never arrives, the guard expires `BG_TASK_REAP_SEC` (4 h, `MIST_CONSOLE_BG_TASK_REAP_SEC`) after the newest task event, so a lost notification cannot keep a backend alive forever.

### Fleet panel (everything running, across chats)

`GET /fleet` answers every chat that has an open turn or background tasks, plus the headless routines `run-routine.sh` is running (read from `ps`). The bridge keeps `_task_info` beside the `_open_tasks` ledger (type, start time, background flag, newest progress line) and `fleet_snapshot()` reads it. The top-bar **N running** chip counts open turns, background tasks and routines; it is hidden at zero. The card lists each chat (click to open it), its tasks with a stop button (`/sessions/<sid>/tasks/<id>/stop`), and the routines. The page polls every 5 s while visible, once a minute when hidden. Tests: `tests/test_fleet_and_health.py`.

### Health report and front-end beacons

`bin/console-health [--days N] [--json] [--no-npm]` reads the stamped events in `data/*.jsonl` and the beacons in `data/metrics.jsonl`, prints p50/p90 for time to first token (warm and cold), whole turns, boot and chat switch per client, stream reconnects per day, nonzero process exits, and whether the local CLI is behind npm `latest`. It exits 1 when a target in its `TARGETS` dict fails. A cold turn is one with a SessionStart hook in the gap; the CLI emits `init` on every stream-json turn, so `init` does not mark a spawn. Messages sent during a running turn are queued and not timed.

The page sends beacons to `POST /metrics` (kinds `boot`, `switch`, `reconnect`, `stale`), batched every 15 s and on hide, with `client` = `mac` or `phone`. Baseline on 2026-11-09 over 14 days and 802 turns: first token p50 1.9 s / p90 4.2 s warm, 5.3 s / 11.4 s cold; whole turn p50 62 s. The beacons start with this change, so boot and switch have no baseline yet.

### Freshness rule

A live number carries its age. `markStale(el, ageS, limitS, what)` dims a badge past its limit, adds a dashed border and an age tag (`· 3h old`), says so in the title, and sends one `stale` beacon per item per hour. The 7-day usage badge goes stale at 30 min, the fleet chip at 60 s. New live indicators must use it.

### Model list after a CLI update

The model card refetches `/config` on every open, so a model the CLI update added shows without a page reload. A live chat lists its backend's own catalog; models from the binary scan that the catalog lacks are added with the note "new in the updated CLI". `set_model` on a backend that started before the binary changed restarts it under the new CLI (`--resume` keeps the context) instead of a live switch. When a turn runs, that restart waits for the next message, and the old process switches by its own catalog for the remainder of the turn (see Live switching). `/sessions/<sid>/models` reports `outdated` for that case.

The card shows only the newest version of each model family. The other versions go in a collapsed **older models** section (`splitOlderModels` in app.js). The family and version come from the resolved model id (`claude-<family>-<major>[-<minor>]`), so a new family or version needs no code change. Rows with no id that the rule can parse (Default, for example) stay at the top. When the chat runs an older model, the section opens so that its check mark shows.

## Look: theme, font, text size

Settings carries three appearance controls, all persisted **twice** — localStorage
so they apply before first paint, and server-side (`data/*.json`) so a wiped
WebView store still opens the way you left it.

- **Text size** scales the whole window via `zoom` on the root, 70–200% in steps
  of 5. `⌘+` / `⌘−` / `⌘0` work too; a WebView has no browser chrome, so nothing
  binds those unless we do. Scaling only the message text would leave tiny chrome
  around big text, which is worse than either.
- **Font**: system faces plus ten vendored OFL families (see
  [`static/fonts/README.md`](static/fonts/README.md)). Each row previews itself.
- **Terminal wallpaper** is MIST's mark on black. The asset is `mist-wall.png`,
  the logo with its blown-out white core compressed back into its own blue: the
  core is what capped brightness, since at high opacity it drowned the dim
  timestamp text long before body text suffered. With no hotspot the mark runs 4×
  brighter (`--wp-opacity: .40`) and still measures 12:1 for body text and 4.9:1
  for the dimmest chrome text. To brighten further, regenerate the asset with a
  lower cap rather than raising the opacity.

## Recipe cards + cooking mode

A ```` ```recipe ```` fence (JSON — schema in `bridge.RECIPE_PROMPT`, which teaches
the model to emit one whenever it gives a real recipe) renders as an interactive
card: title/serves/times, a tap-to-check ingredient list (grouped or flat), and
numbered steps with **inline clickable timers** — claude.ai style — wherever a
step declares `"timer": seconds` or its text mentions a duration ("simmer 10
minutes"; ranges start at the lower bound). Click a chip to start; click again to
pause; ✕ resets; done turns red, pulses, and plays a short WebAudio chime (user-
started, so it's asked-for sound; the context is unlocked on the starting click,
which WebKit requires).

**cooking mode** opens a full-screen step-at-a-time view: arm's-length type, the
step's timer front and center, an ingredients drawer, ←/→/space to step, Esc to
exit (captured before the composer's interrupt Esc), and a best-effort screen
wake lock. Timer and checklist state live in registries keyed by recipe slug +
index — not in the DOM — so they survive the transcript's per-delta re-renders
and are shared between the card and the overlay (a timer started in one is
already ticking in the other). A parse failure falls back to a plain code block;
a still-streaming recipe shows a "plating…" stub instead of raw JSON.

**list / table toggle (Cooking for Engineers).** A recipe with a `cfe` field
gets a two-button toggle in the card header. **table** swaps the body for a
Cooking for Engineers table (Michael Chu's format): ingredients down the left,
each operation in the column after its inputs, spanning the rows it combines,
and setup steps ("preheat the oven") as full-width rows on top. The contract is
the harness's `recipes/recipekit/model.py`: `"cfe": {"before": [str], "ops":
[{"op", "in", "timer", "name"}]}`, where an int input is an ingredient index and
`"@k"` is the result of op k. `static/cfe.js` lays the table out with the same
rules as recipe_grid, which draws the vault's tables, and
`tests/test_cfe_layout.py` checks the two cell for cell. Ingredient cells are
the list view's checkbox rows (same keys, so a check shows in both views), and
an operation with a timer or a duration gets a chip. The card remembers the
last view picked (`localStorage` `mist.recipeView`). The vault's recipe notes
make the fence: `recipes/bin/recipe card "<title>"` in the harness.

## Progress bars (in-place, not a scroll of ticks)

A download, upload, or install renders as **one element that updates in place**: a
label, a filling bar, and a line of "1.2 GB / 2.9 GB · 12.4 MB/s · ~3m left · 1m12s
elapsed". A long silent wait is indistinguishable from a hang, and that was the
thing to fix.

- **Driving it**: `bin/mist-progress`, on PATH inside every session.
  `mist-progress run --label "Downloading model" -- curl -L -O <url>` runs the
  command, passes its output through byte-for-byte, and parses the command's own
  meter (curl, wget, pip, git, rsync, anything printing a percentage or a byte
  pair) into the bar. It gives the command a **pty** by default, since most tools
  only print a meter when they think a human is watching. `start` / `set` / `done`
  drive a bar you compute yourself; `pipe` reads a stream you already have.
- **Wiring**: `POST /progress/<sid>` with `{id, label, pct, current, total, unit,
  detail, rate, eta, status}`. `id` is the caller's key — post the same id again
  and the SAME element moves. Every session's shell gets `$MIST_CONSOLE_SESSION`
  and `$MIST_CONSOLE_URL`, so a script started from a chat reports back into that
  chat with nothing to configure. Outside the Console the CLI stays silent and
  still runs the command, so wrapping something in it never breaks it.
- **No percentage, still no dead end**: a bar with nothing but a label renders
  indeterminate, with an elapsed clock and whatever detail line it's given.
- **Cost**: ticks are broadcast live but only a bar's first and last frames are
  persisted (`bridge.PROGRESS_MIN_INTERVAL` coalesces the rest), so a 10-minute
  install doesn't bury the replayed transcript in thousands of dead updates. A bar
  whose process died mid-run replays as **interrupted** rather than as one that
  still looks live.
- **The dock**: scroll away from a running bar and it re-appears as a one-line
  echo at the bottom-left of the conversation; click it to jump back. It hides
  whenever the real bar is on screen.
- Reduce Motion is respected: the indeterminate sweep becomes a static hatched
  fill and jump-to-bar scrolling is instant.

## Notifications (settings section + inline reply)

The Console is the receiving end of the full-featured notification pipeline
(`mist-notifier/` in the harness repo builds `/Applications/MIST Notifier.app`,
which posts native banners for `mist-notify`):

- **A tap lands in a chat, always.** A banner sent from inside a chat links
  `console:<sid>` and `/focus?sid=` stashes that chat for the window to claim.
  A banner from a headless sender (a launchd watcher, a scheduled routine)
  links `console:notif.<nid>`: `/focus` then opens a NEW chat (or reuses the
  one a previous tap opened) whose first message is the whole notification,
  the sender's `context`, and "Alex wants to chat about this" (`notifchat.py`
  builds it from the history line; `_open_notification_chat` in app.py owns
  the session). Nothing is created until the tap, so an ignored banner costs
  nothing. The source link the sender passed rides along as an "Open link"
  button and in the seed.
- **`POST /notify-reply`** `{sid?, text}`: inline reply typed into a macOS
  banner. Lands in the target chat like a composer send (sid → active chat →
  newest chat). A `notif.<nid>` sid opens the notification's chat with the
  reply as the seed's last line. No context gate: there's no composer to
  restore held text into.
- **`POST /notifications/chat`** `{nid}`: the bell panel's version of the tap
  on a `console:notif.<nid>` entry; answers `{sid}` and the page switches there.
- **`POST /mail/chat`** `{threadId, subject?, sender?, snippet?, focus?}`: the
  Inbox mail app's **Send to MIST** button. Opens a new chat whose first
  message names one Gmail thread and tells MIST to read it with the Gmail
  connector (`mailchat.py`). The seed holds no mail body. Subject, sender and
  snippet go inside an `UNTRUSTED` block, and a thread id that is not a plain
  Gmail id gets a 400. With `focus`, the Mac window shows the chat the next
  time it comes to the front. Tests: `tests/test_mailchat.py`.
- **`GET /notifications`**: tail of `~/Library/Logs/exobrain/notifications-history.jsonl`
  (mist-notify appends every banner it sends, whichever route delivered it).
- **`POST /notifications/open`** `{link}`: re-fires a click target from the
  bell panel (URLs/paths/`cmd:`; `console:*` targets are handled client-side by
  switching chats).
- **The feed** lives as the top section of the settings panel (the dedicated
  top-bar bell was crowding the actions row), newest first; unread state tints
  the settings gear instead (`notifSeen` timestamp in localStorage).

Why the Console doesn't post banners itself: usernoted validates a UN-API
caller's main executable against its bundle record, and the Console's
script→python launch chain can never pass (UNErrorDomain Code=1). Details and
the other macOS 26 landmines live in the harness `mist-notifier/README.md`.

## Operations dashboard (launchd jobs and Discord alerts)

A full-screen layer that shows, edits and controls each launchd job on the Mac and each Discord alert rule. Three controls open it: the monitor button in the top bar, **Settings > operations**, and **Ops** in the phone drawer. Esc or the close button goes back to the chat. On 2026-12-10 it replaced the watchers section of Settings, which showed only the jobs of the harness `watchers/` folder.

The page is `static/ops.html` (with `ops.css` and `ops.js`) in an iframe. The engine is `ops.py`: one `Ops` class and the routes under `/ops/api/`. The look is locked in [`DESIGN.md`](DESIGN.md). A link can open a view: `/ops.html?view=discord`, `?lane=all`, `?win=7d`, or `?job=<label>&tab=runs|log|plist|alerts`.

**What it reads.** The engine keeps no state of its own about a job. Each document comes from these sources:

- `launchctl list` and `launchctl print-disabled`
- each plist in `~/Library/LaunchAgents` and in its `disabled-jobs/` folder
- the source plists in the harness and in each `~/Documents` project
- the write time of each log file
- the run store of the harness `bin/launchd-history` (launchd keeps no run history, so `com.exobrain.ops-tick` records it every 15 minutes)
- `notifications-history.jsonl` for banners, and `mist-notifier.log` for the banners that were clicked
- the Discord ledger and the policy file of the harness `bin/discord-dm`

**Jobs view.** Six tiles, then the lanes: Attention (the default), Loud (25 or more banners in 7 days), Rules, Healthy, Off, All. A row shows these items:

- the state and the reason for it
- the schedule, the last run and the next run
- a strip of the runs in the last 24 hours or 7 days
- the banners in 7 days, with the count that was opened
- the Discord switch

`/` searches, `j` and `k` move, and Enter opens the detail pane. The pane has five tabs:

- Overview: reasons, schedule editor, Discord switch and mute, house rules, notes
- Runs: a duration chart and a table
- Log: the tail of the log file
- Plist: the raw text, with edit
- Alerts: the last 60 banners and the last 60 Discord sends, with the count of all on record

**What puts a job in Attention.**

| Level | Condition |
| --- | --- |
| critical | launchd cannot read the plist, or a program in its arguments does not exist |
| serious | the last run failed, launchd could not set the job up (exit 78), or a KeepAlive job has no process |
| serious | a KeepAlive job with 6 or more runs in 24 hours, 3 or more of them failed |
| serious | an output file from the notes that does not exist |
| warning | the last run was killed |
| warning | 3 deferrals in a row (exit 75) |
| warning | 3 or more failed runs in 24 hours that are 20% or more of the runs |
| warning | no run for longer than `max(2 x interval, interval + 10 min)`, or a calendar slot with no run 10 minutes later |
| warning | a run that is not complete after `max(3 x interval, interval + 10 min)`, with no write to its log |
| warning | an output file older than the limit in the notes |
| warning | an expired watcher that is still installed |
| warning | a job that is installed, not disabled and not loaded |

Sleep does not make a job late. The count starts again at the last wake, at an action from this page, and at a write of the installed plist. The count stops at the last read of launchd's log, because a run after that read is not on record yet. The page reads the log before each check. A read-only instance does not, and its record can be 15 minutes old.

**House rules (the Rules lane).** A job is in this lane when one of these conditions is true:

- no `mist-launch` launcher, or no `AssociatedBundleIdentifiers` entry
- a symlink in LaunchAgents
- no source in a repo, or an installed copy that differs from its source
- no log path, a log in `/tmp`, or a log in `~/Documents` with no launcher
- `KeepAlive` with no reason on record

**Actions.** Run now, restart, stop, enable, disable, uninstall, delete, schedule edit, raw plist edit, and the end date of a watcher. Enable installs a real copy when the job has only a source. The engine holds these rules:

- A job of another vendor gets run now, stop, restart, enable and disable only.
- A routine gets run now, stop and restart. Its schedule, its plist and its removal stay with Settings > routines.
- A plist write goes to a temporary file and then a rename. It writes the installed copy and the source, and it keeps the previous version in `data/ops/backups/<label>/`.
- The new text must pass `plutil -lint`, and then launchd loads the job again. If launchd refuses the new plist, the previous version goes back.
- A schedule edit changes only `StartInterval` or `StartCalendarInterval` and keeps the comments in the file.
- Uninstall and delete move files to the Trash. Nothing is removed for good.
- Each action is one line in `data/ops/actions.jsonl`.

**Discord view.** The primary switch, quiet hours, the held queue (send now or discard), a test DM, and one row for each source. A source row shows banners, opened, DMs, stopped, last DM, a switch and a mute. The switches write `~/Library/Application Support/exobrain/notify-policy/policy.json`. The harness `bin/discord-dm` reads that file before each send, so a switch stops the DM and keeps the banner. Each decision is a line in `~/Library/Logs/exobrain/discord-dm.jsonl`.

**Chat about an item.** A Chat control opens a MIST chat about the item you clicked, and the dashboard closes to show it. The controls are: **Ask MIST** in the top bar (the selected job, the Discord view, or each job that needs attention), **Chat** in the head of the detail pane, and a small chat icon on each table row, each finding, each failed run, each banner, each Discord send, each held alert and each sender. The key `c` does the same as **Ask MIST**. The page sends identifiers only (a label, a row time, a finding index) to `POST /ops/chat`. The server reads the item again and writes the first message (`opschat.py`): the state, the findings, the schedule, the newest runs and the last 40 lines of each log. Text that a job, a log or an alert wrote goes inside an `UNTRUSTED` block with a nonce. Tests: `tests/test_opschat.py`.

**Safety.** The request guard of the Console covers the page and its routes. A POST must carry a JSON body (415 if not), so a form on another page cannot reach an action. Text from a log, a plist, a banner or Discord goes into the page with `textContent`. With `MIST_OPS_READONLY=1` the engine reads the machine and refuses each change. The test suite sets that variable, and `tests/conftest.py` stops the run if the engine is not read-only.

**Limits.**

- The gate covers the DMs that go through `bin/discord-dm`. A Cloudflare Worker and a channel post from `discord/discord-send.py` do not go through it.
- A banner from before 2026-12-10 has no job name, so most older banners count for no job.
- "Opened" counts a click on a Mac banner from a job. A banner that was read and not clicked is not in that count, and a DM read on the phone is not in it.

**Checks.** `tests/test_ops.py` has 30 tests, all against a fake launchd in a temporary home. On 2026-12-10 four throwaway jobs on the real launchd confirmed the page:

- A job that exits 3 showed serious.
- A run that hangs showed good at 8 minutes and a warning at 15 minutes. Its limit was 11 minutes.
- A job that launchd held back showed the same two results at the same times.
- The installed and loaded counts were equal to the counts from `plutil` and `launchctl`.
- Each action (enable, run, schedule edit, plist edit, disable, uninstall, delete) was checked with `launchctl` after the call.
- For Discord, the channel history of Discord's API did not contain the DM of a source that was off, of a muted source, or of a held DM. It contained the DM of an open source.

## Routines (scheduled headless runs)

A routine is a `SKILL.md` file in `~/.claude/scheduled-tasks/<name>/`. `run-routine.sh <name>` gives the body of the file to `claude -p` in the harness folder, with `MIST_UNATTENDED=1` set. `run-routine-catchup.sh <name> <HH:MM> [cutoff]` puts a day marker around that run. A job that launchd starts after sleep then runs one time for the day, and not before its hour.

For a routine with one run each week, the third argument is `weekly:<weekday>:<grace-hours>` (0 is Sunday). The slot is then the last such weekday at `<HH:MM>`. A fire runs the routine only when no run covers that slot and the slot is not older than the grace time. Thus the plist can hold retry fires on the slot's day and on the next day. A fire after the window runs nothing and sends one banner for that week. The weekly review uses `weekly:0:30`.

The frontmatter of the file tells the runner how to treat the routine:

| Key | Effect |
| --- | --- |
| `model` | The model for the session. |
| `fallback_model` | The model to use when the first one has no usage credit left. `none` makes the run fail instead. |
| `probe_hosts` | The hosts that must answer before the session starts. With no key, the runner probes the Anthropic API and the Calendar connector. A routine that uses no connector names only `api.anthropic.com`, so a connector outage does not stop it. |
| `postcheck` | A harness script that tests if the routine left its output: exit 0 means present, 75 means that it cannot tell now, and each other code means missing. A session that ends with no output runs one more time. A second miss makes the run incomplete. |

After an incomplete run (exit 75), or a run that the time limit stopped (exit 124), the runner does not stamp the day marker. The next start of the job thus tries again, and the plist of such a routine has subsequent time slots for that. `ROUTINE_DAY_ATTEMPTS` (default 3) limits the attempts of one day, and one banner tells you when the limit is reached.

The routine editor writes `name`, `description` and `model`. It keeps each other key of the frontmatter as it was written (`_rt_other_keys` in `app.py`).

`tests/test_routine_runner.py` runs the two scripts with a temporary home folder and stub programs. `tests/test_routines_save.py` tests the save of the editor with launchd replaced by a stub.

## Inline media (versioned embeds)

A reply embeds a local file as `![alt](/abs/path.png)`. A `.pdf` embed renders in the WebView's own PDF viewer inside the bubble, with the attachment card under it as the caption and save button; the page loads it through
`GET /file?path=...` (allowlisted roots and extension rules in `embeds.py`).
Two kinds of root: full roots (Downloads, the vault's Attachments, the harness)
serve any non-hidden, non-credential file, and media-only roots (`~/Documents`,
the vault, Desktop, Pictures, Movies) serve only what a bubble or the
artifacts drawer can show: images, audio, video, 3D models, PDF, HTML, SVG. So
a render saved in any project folder embeds as is, and a private document
there stays unreachable. The phone loads the same route, so it gets the same
rule.
Because that lookup happens when the bubble renders, a file overwritten in a
later turn (the same image edited five times, always saved to one name) used to
rewrite every earlier bubble and lightbox on reload, and the phone always loads
fresh. So `bridge._record` snapshots every media file an assistant message
embeds into `data/embeds/<sha1[:12]>-<name>` (content-addressed, so an
unchanged file is stored once) and appends `{path, ts, snap}` to
`data/embeds/index.jsonl`. Each text block renders with `md(text, ts)` and the
image URL carries that stamp (`&at=<ts>`); `/file` and `/save-to-downloads`
serve the first snapshot taken at or after it, which is the one made for that
message, and fall back to the live file when there is none (chats older than
this, files over 64 MB).

### Gapless loops (`#loop`)

An audio embed plays as a seamless loop when its path ends in a loop fragment:

- `![Title](/abs/path/song.mp3#loop)` loops the full decoded file.
- `![Title](/abs/path/song.mp3#loop=START,END)` loops the window from START to END, in seconds (decimals are permitted). Playback starts at START. The loop does not include the sample at END.

The `#loop=START,END` embed is for MP3. An MP3 decoder adds samples at the start and the end of the file (encoder delay and padding). Thus the file edges are not part of the period. The author puts periodic pre-roll and post-roll around one complete period and sets the window on a period in the middle. Then the decoder offset has no effect on the loop.

The player uses the Web Audio API, not `<audio loop>`. The `<audio>` element does not loop MP3 continuously: each time it starts the file again, the sound stops for a short time. The first click on play downloads the file through `/file`, decodes it into an `AudioBuffer` and plays it through an `AudioBufferSourceNode` with `loop = true`. The wrap is where the loop goes from END back to START. At the wrap, the audio engine plays the first sample of the window directly after the last sample. The decode uses the sample rate in the file header (WAV, FLAC, MP3), thus no resampler changes the file edges. A resampled whole-file loop makes a click at each wrap.

When playback starts, the `GainNode` value goes from 0 to 1 in 30 ms. Before playback stops, the value goes from 1 to 0 in 30 ms. This occurs at each start, pause and stop, and at each change of position, thus these controls do not make a click. The wrap has no ramp.

The row shows play and pause, a loop glyph and a bar that shows and sets the position in the window. It also shows the time and a "pass" counter. "pass 1" is the first time through the loop, and the counter increases by one at each wrap. When a loop starts, the loop that plays stops. A loop that plays counts as audio for the crystal, which then shows its "speaking" animation.

The player keeps its data in a registry (`loopPlayers` in `app.js`) and not in the DOM. The registry identifies each player by its file and its window. Thus a player continues through the stream re-renders and the history replays. The embed changes to a plain `<audio controls loop>` in three conditions: Web Audio is not available, the file does not decode, or the file is larger than 64 MB. A share snapshot replaces the player with a stub.

`embeds.py` does not make a snapshot of a `#loop` embed, because its extension test sees the fragment. Thus a loop embed always plays the live file.

### 3D models

`![name](/abs/path.stl)` renders an inline 3D viewer. The extensions are `.stl`, `.3mf`, `.obj`, `.glb` and `.gltf` (`MODEL_EXTS` in `embeds.py`). `static/model.js` finds each `.genmodel-wrap` the markdown pass emits, loads `static/vendor/three.js` on first use, and draws the part as a slow turntable. Drag orbits, the wheel zooms, a double-click resets the view, and two buttons on the frame reset the view and toggle wireframe. The caption shows the measured size in mm and the triangle count.

Each viewer renders straight into its own WebGL canvas. WebKit permits approximately 16 live contexts and a long chat can hold more embeds than that, so at most four viewers hold a context at one time. A viewer takes a context when it enters the viewport and gives it back when it leaves, when the pool is full, or after 20 seconds without a frame. A parked viewer shows a PNG still of its last frame. The turntable runs at 30 frames per second for 8 seconds after load or a reset, at pixel ratio 1 while it moves, then stops and draws one frame at full device resolution. An idle page draws nothing. Units are read as millimetres. STL and 3MF are Z-up; OBJ and glTF are Y-up and are rotated onto the same floor. A share snapshot replaces the viewer with a PNG of its current view (`window.MistModel.snapshotPNG`).

### Artifacts drawer

The `perm_media` button in the top bar opens a drawer of everything MIST made in the active chat, and of each sketch that Alex sent from the Sketch pane: every image, audio clip, video, 3D model, HTML page and other file she embedded with `![name](/abs/path)`. `static/artifacts.js` reads the chat's own bubbles (the `.genimg-wrap`, `.genaudio-wrap`, `.genvideo-wrap`, `.genmodel-wrap` and `.genfile` elements the markdown pass emits), so the drawer needs no server state, follows the active chat, and stays correct through stream re-renders and replays (a `MutationObserver` on the transcript schedules a rescan). One tile per distinct file, newest first, with a filter row by kind and a count on the button.

A tile's thumbnail opens the artifact: a lightbox for an image, a preview for an HTML page, the message itself for the rest. Its buttons jump to the message and save the file. A 3D tile shows the viewer's current frame (`MistModel.snapshotPNG`).

HTML previews go through `GET /preview?path=...&at=...`, which serves `.html`, `.htm` and `.svg` with a CSP `sandbox` header (no `allow-same-origin`), inside an iframe that carries its own `sandbox` attribute. The page thus runs in an opaque origin: no Console cookies, no localStorage, and its requests arrive with `Origin: null`, which `_remote_guard` in `app.py` refuses for any state-changing method, from loopback too. `/file` keeps serving these types as attachments. Tests: `tests/test_preview.py`.

On a phone the same panel is full width. It opens from the chat-details sheet (tap the title, then **Artifacts**) or with a swipe in from the right edge; a save there goes to the phone (see the iPhone section).

## Conversation mode (talk to MIST, hear her answer)

The sound-wave button in the composer opens a column beside the chat (design:
`design/handoff/2026-10-03`, layout 1c) with the live crystal, a one-word
state, a caption and the controls. The chat stays the record: each spoken turn
is a normal message, and MIST's reply is read aloud sentence by sentence as it
streams. Typing still works at any time, and a typed send cuts her off the same
way speech does.

- **Listening.** `static/vendor/vad/` holds Silero VAD on onnxruntime-web; the
  page finds the end of each utterance itself. `hands-free` keeps the mic open,
  `hold` is push-to-talk (Space with an empty composer, or the mic button held).
  Real speech while she talks is a barge-in: her audio stops and the rest of
  that reply's queue is dropped (the text still lands in the chat). Esc does the
  same from the keyboard.
- **Speech to text** runs on this Mac: `POST /voice/stt` (voice.py) feeds a 16 kHz
  WAV to whisper.cpp. The first call starts a resident `whisper-server` on
  :8089; until it is up, `whisper-cli` answers. The model is the best one in
  `models/` (gitignored): `ggml-large-v3-turbo.bin` (1.6 GB, about 1.8 s per
  utterance) over `ggml-small.en.bin` (0.5 GB, about 0.5 s), or
  `MIST_WHISPER_MODEL` pins one. `bin/fetch-whisper-model [name]` downloads a
  model and `brew install whisper-cpp` provides the binaries. Every request
  carries a vocabulary prompt (MIST, Plaud, Supernote and other words whisper
  has not met; "Hi MIST" came back as "I missed" without it). Add private terms
  such as people's names to `models/stt-vocab.txt`, one per line, gitignored.
  The prompt is capped at 12 terms: past about a dozen, extra terms dilute the
  others and stopped helping in tests. The last 20 utterances and their
  transcripts are kept in `data/stt/` (local, gitignored; `MIST_STT_KEEP=0`
  turns it off) so models and prompts can be tested on the real microphone.
- **Voice.** `Live voice` is the web view's own speechSynthesis (instant, with
  word boundaries for the caption); when it has no voices the server's `say`
  stands in. `MIST voice` is her XTTS clone from the harness voice service
  (`mist-voice/scripts/serve.py`, :8087): slower than real time, so the pane
  shows `rendering` while the next sentence is not ready, and the first pick
  starts the service (about 80 s cold) and uses the live voice until it answers.
- **The model hears the difference.** A spoken turn is sent with `voice: true`;
  `app.py` appends `voice.VOICE_HINT` for the model and shows only what was said.
- **Microphone.** WKWebView asks its UI delegate before `getUserMedia` resolves;
  `desktop.py` `_grant_microphone()` adds that answer to pywebview's delegate
  (mic only, local page only). macOS also needs `NSMicrophoneUsageDescription`
  in the .app, which `make-app.sh` writes, so a rebuild is required once
  (`bin/rebuild-app-when-quit` does it the next time the Console is closed).
- **System audio.** Tools MIST runs from a chat (the harness `govee-music`, which
  taps one app's audio through a Core Audio process tap) are attributed to the
  Console, so the .app also carries `NSAudioCaptureUsageDescription`. Without it
  macOS never prompts and the tap records silence. The first run after a rebuild
  asks once (System Settings > Privacy & Security > Screen & System Audio Recording).
  Nothing plays until the mode is switched on.
- **Bluetooth.** Tools MIST runs from a chat (bleak scripts such as the harness
  `bin/ble-run` scan, `flipper_ble.py`, the NIU scooter CLI) are attributed to the
  Console too, so the .app carries `NSBluetoothAlwaysUsageDescription`. Without it
  macOS kills the process with exit 134 and no message. The first Bluetooth call
  after a rebuild asks once (System Settings > Privacy & Security > Bluetooth).

## Sketch pane (the Supernote's pen as an input for MIST)

The **draw** button in the composer opens a page adjacent to the chat. Three sources put ink on the page:

- The Supernote's pen. The server starts the [supernote-pen](https://github.com/BaesTheorem/supernote-pen) engine (`python -m snpen stream`) when the first pane opens. It sends the lines of the engine to the page on `GET /sketch/stream` (SSE). Each message is a JSON array of the lines that waited. A stroke on the device shows at the same position on the page, with its pressure. A ring shows where the pen is when it does not touch the screen.
- A mouse or a finger on the page itself. This needs no Supernote.
- The screen of the Supernote, with the **Device page** button. `GET /sketch/page` returns it as a PNG (approximately 1 s), and the pane puts it behind the ink. Use it to send a page that you wrote on the device, with the ink, the eraser and the template of the device.

**Attach** puts the page in the composer as an image. **Send** attaches the page and sends the message. A picture that you drop on the pane goes behind the ink, so that you can put marks on it.

The ink that you did not send is only in the page. A reload of the page discards it, and this includes the reload that the memory watchdog requests (`POST /ui/reload`).

A send carries the strokes of each sketch (`sketches` in `POST /send`). The server writes two files to `data/sketches/` for each sketch: `sk-<date>-<time>-<id>.png`, and `sk-<date>-<time>-<id>.strokes.json` in the format `mist-sketch/1`. Each point in the second file is `[u, v, pressure, t]`. `u` and `v` are fractions of the page, and `t` is in milliseconds. The copy of the message that MIST gets gives the paths of the two files. The chat shows only the text and the picture. The artifacts drawer shows each sketch that was sent.

**Tablet mode** gives the pointer of the Mac to the pen, with pressure. Use it for drawing apps other than the Console. Only a request from this Mac can change the mode (`POST /sketch/tablet`). The page takes no pen ink while tablet mode is on. The engine stops tablet mode after 10 minutes with no pen. A mark on the composer button shows that the mode is on while the pane is closed.

The pen also operates the app that the Supernote shows. Thus, when the device shows an app that is not for ink, the pane tells you to open an empty page in the Notes app.

A tap on the toolbar of the Notes app is a command for that app, and the device makes no ink from it. The engine reads the position of the toolbar from the device and marks a contact that starts there (`"ui":1` on its `d` line). The pane moves the cursor for such a contact and draws no ink. A tap in a menu of the toolbar has no mark, so it shows as ink. The **Undo** button removes it.

`sketch.py` writes the sketch files and contains the hub (`PenHub`). The hub operates one engine for all open panes. It stops the engine 20 s after the last pane closes, and starts it again if it stops while a pane is open. A page that reads too slowly loses the hover lines first. Then it gets one `lag` line as a replacement for the lines that waited. No line that goes to a page contains a network address or a serial number.

`MIST_SNPEN_DIR` gives the engine folder. The default is `~/Documents/supernote-pen`. An empty value means that there is no engine. `tests/conftest.py` sets it empty, so no test starts the engine. Without the engine, the pointer is the only source of ink. Tests: `tests/test_sketch.py`, with `tests/fake_snpen.py` as the engine.

The pane has the look of the chat. The page is white in each theme, because the page is the picture that MIST gets.

## Share links (public read-only snapshots)

The **share** button in the top bar emulates claude.ai's "share chat": it
publishes a read-only snapshot of the active conversation at an unguessable,
revocable URL. Capture is client-side (`buildShareSnapshot` in app.js): the
transcript DOM is cloned, everything interactive is stripped (buttons become
inert spans, audio/video become labeled stubs), local images are inlined as
data URIs (3 MB cap each), and the stylesheet + wallpaper ride along inline, so
the result is one self-contained HTML file. Thinking and tool cards stay
collapsible for free — they're native `<details>` elements. The icon font
doesn't ship; a small override swaps the chevron/check glyphs for plain
characters.

- **Storage**: `share.py`. Canonical copy at `data/shares/<token>.html`
  (`token` = 24 url-safe random chars, minted once per chat — updating a share
  keeps its URL). Served locally at `/share/<token>` with a
  scripts-forbidden CSP.
- **Publishing**: a read-only Cloudflare Worker (`mist-share`) serving the
  snapshot out of Workers KV at
  `https://mist-share.<subdomain>.workers.dev/s/<token>`, plus the preview card
  at `/s/<token>/card.png`. `noindex` rides in the `X-Robots-Tag` header rather
  than a `<meta>` so search engines stay out while unfurlers still build a
  preview; `no-store` on the HTML keeps revocation instant. The Worker accepts
  only GET/HEAD; publish and revoke go from `share.py` straight to the KV REST
  API. Deploy is lazy and
  idempotent (first publish, or when the embedded worker source changes) and
  needs a token with **Workers Scripts:Edit + Workers KV Storage:Edit** saved
  as `CF_SHARE_API_TOKEN` in the harness `.env` (the mist-image token is
  Workers AI-only). Without it, sharing still works local-only and the share
  panel says exactly what to mint.
- **Link previews**: every snapshot carries Open Graph + Twitter-card tags, so
  the link unfurls in Discord, Slack, iMessage and the rest with the chat's
  title, its opening prompt as the description, and a 1200x630 card. The card
  is drawn in the live page (`shareCardPNG` in app.js) on a canvas that reads
  the current theme's CSS variables, so it matches the skin the chat was read
  in; it's posted as base64 alongside the HTML and stored at
  `data/shares/<token>.png`. `og:url`/`og:image` are absolute or absent, which
  means the Worker is deployed *before* the snapshot bytes are assembled. A
  local-only share still gets title and description tags. The share panel shows
  the card back to you, so you see what a recipient will see before you paste.
- **UI states**: create (with a plain-language "anyone with the link" warning),
  manage (copy / open / update snapshot / stop sharing), and
  unpublished-with-reason. New messages are never auto-published; "update
  snapshot" re-captures explicitly.

## MCP parity with the CLI

The session loads **all** MCP scopes (no `--strict-mcp-config`), exactly like the interactive `claude` CLI: things3, fitbit, withings, linkedin, and the claude.ai connectors (Gmail/Calendar/Drive/MyChart). 8 servers, ~90 MCP tools.

**Important:** `init` (with the server/tool list) doesn't fire until the **first user message**, because claude's stream-json mode is request-driven. So a brand-new chat shows `—` for model/MCP until you send something; after the first message everything populates (and the settings panel caches the last-known set). This is normal, not a hang.

## Claude Mods (plugins of function hooks)

Claude Code 2.1.287 added **mods**: plugins whose `hooks/hooks.json` names a TypeScript module exporting `register(on, options)`. A hook can intercept tool calls and prompts, add commands and tools, run timers, and draw UI. The Console loads them and draws them.

- **Loading.** `bridge.py` puts the repo's `mods/` folder (or `MIST_CONSOLE_MODS_DIR`) in `CLAUDE_CODE_PLUGIN_DIRS` for every backend it spawns, which the CLI loads exactly as `--plugin-dir` would, headless included, and sets `CLAUDE_CODE_PLUGIN_DIR_WATCH=1` so a saved edit reloads the module in live chats. The in-chat "Enable hot reloading?" flow is off under `-p` (nobody can be asked), so mods for the Console are written from a terminal session or straight into `mods/`. `mods/console-pulse` is the starter: a status line, a toast, a `/pulse` pane with buttons and a text field.
- **Status lines, toasts, log lines** (`$.ui.status`, `$.ui.toast`, `$.ui.log`) arrive on stdout as `system` messages with subtypes `ui_status` / `ui_toast` / `ui_log` (verified against 2.1.287). Status lines draw as chips in a strip above the composer, per chat; toasts stack under the top bar; log lines are dim transcript lines. Status and toasts are live only, never recorded.
- **Panes, the band, and trees over rows** need a drawing surface. The CLI accepts a remote surface named `desktop`, `mobile` or `vscode`; after each `init` the bridge sends `ui_attach` (surface `desktop`, client id `mist-console`, the viewport in character cells, and the asks it answers) and the page asks `ui_render` for each site: a `Pane` per entry in the pane roster (`ui_panes` pushes), `AbovePrompt` for the band, and `ToolUse` / `UserMessage` / `AssistantMessage` for live transcript rows. `static/mods.js` turns the tree the hooks answer (Box, Text, Button, Input, Select, Link, Code, Markdown, Svg; `engine` nodes stand for the Console's own row) into DOM and relays presses, typed text and picks back as `ui_press` / `ui_input` / `ui_select`. `hooked: false` on a render answer stops further asks for that component until the next `ui_invalidate`. `Client` elements (plugin-side React modules) are not drawn yet; the spec allows a surface to draw nothing for them.
- **Asks from the engine** (`$.ui.copy`, `$.prompt.read` / `fill` / `suggest`) reach the page as `ui_ask` events; it answers over `POST /sessions/<id>/ui/answer`, and the bridge answers the default shape itself when no page replies within 4.5 s (the CLI waits 5 s).
- **Settings → mods** lists the loaded plugins (from `init.plugins`), their status lines and load errors, with **reload mods** (`reload_plugins`) and **open mods folder**. The pane dock on the right is resizable; a pane tab closes with its ×, Escape returns the keyboard to the composer, a Button's hotkey works while the pane holds focus.

Routes: `POST /sessions/<id>/ui/attach|render|press|input|select|panes|pane-show|pane-focus|pane-close|answer`, `GET /sessions/<id>/mods`, `POST /sessions/<id>/mods/reload`, `POST /mods/reveal`.

## Other CLI features wired in alongside mods

- **Dialogs** (`request_user_dialog`). `initialize` now declares `supportedDialogKinds: ["refusal_fallback_prompt"]`, so an API refusal offers **Retry on &lt;fallback&gt; / Edit prompt / Cancel** as a card (and banner buttons) instead of ending in the refusal error. A kind the Console did not declare is deliberately left unanswered, as the protocol requires; the CLI settles it on its own deadline.
- **Prompt suggestions** (`--prompt-suggestions`, on by default under settings → claude flags): the predicted next prompt shows as the composer placeholder while it is empty; **Tab** takes it. On a phone or another touch screen it shows as a row above the field, and a tap takes it. A mod's `$.prompt.suggest` lands in the same slot.
- **Hook events** (`--include-hook-events`): each turn gets one collapsed "N hooks" card listing `hook_response`s; a failed hook (the guard hook's denials, for one) turns it amber and shows the stderr.
- **Subagent text** (`--forward-subagent-text`): a subagent's own messages, which carry `parent_tool_use_id`, no longer touch the main bubble; they collect in a "subagent" fold inside the Agent tool card.
- **Permission modes** `auto` and `dontAsk` join the picker (`manual` is the CLI's alias of default).
- **Usage card**: the 7d badge opens `get_usage`: every plan window the CLI knows (Opus, Sonnet, apps...) with reset times, plus this chat's cost by model.
- **Live model catalog**: the model card reads `list_models` from a live backend (display names, descriptions) and the thinking-depth card hides effort levels the chosen model does not support; the binary-grep list remains the dormant fallback.
- **Workspace diff**: settings → workspace, or `/diff` in the composer, opens `get_workspace_diff` for the chat's folder, files with +/- counts and hunks.
- **Ratings**: thumbs up / down on a reply send `message_rated` with the CLI's own message uuid.
- **Restore files**: the "history" action on a user message runs `rewind_files` (dry run first, then a confirm strip naming the files), the TUI's /rewind "restore code" without touching the chat.
- **Session names**: backends spawn with `--name <chat title>` and a rail rename sends `rename_session`, so `claude --resume` and `claude agents` show the Console's titles.
- **Chat titles**: the first message names a chat with its first 40 characters, then `ClaudeSession._ai_title` asks the CLI's own title generator for a short name (`generate_session_title`, the request behind the TUI's `ai-title` record). The answer arrives in 1 to 3 seconds, also during the turn, and replaces the title in the rail on the Mac and the phone (`session_updated`). `rename_session` then gives the CLI the same name. A title that you typed, and the title of a seeded chat (notification, mail, operations), stays. `title_auto` in `data/sessions.json` marks a title that is still the cut of the message. If the request fails, the next message asks again. Tests: `tests/test_chat_title.py`.
- **Claude flags** (settings section, `data/flags.json`, `bridge.FLAGS`): the three toggles above, `--chrome`, `--fallback-model`, `--autocompact`, `--max-budget-usd`. A change applies when a chat's backend next starts.

Not wired, on purpose: `--bg` background sessions and `claude agents` (the Console's rail already is that list), `--cloud` / `--teleport` / `--remote-control` (cloud sessions), `--brief` (the model's text already reaches the person here), `--replay-user-messages` (the Console renders its own user bubbles).

## Quick access (always-on, even when MIST is closed)

Double-tap the **Option (⌥)** key to summon the glowing quick-entry overlay from anywhere; type + Enter starts a new chat. Attach the current page **URL** (🔗) or a **screenshot** selection (⛶), and use the **conversation picker** (⤷, or press ↓ on an empty input) to drop the message + attachments into an existing chat instead of a new one. The overlay grows upward to show a searchable, pinned-first list, and the main window slides straight into the chosen conversation.

The gesture is owned by a tiny windowless background agent (`mist-hotkey-agent.py`), **not** by MIST herself, so it works even when MIST is fully quit. On the gesture: if MIST is running it POSTs `/show-quick`; if she's closed it `open`s her, waits for her to bind, then summons the overlay. The agent runs as a LaunchAgent (`com.exobrain.mist-hotkey-agent`, RunAtLoad + KeepAlive) installed by `install-agent.sh`: always on, starts at login.

- Needs macOS **Accessibility** permission for the agent (global modifier monitoring). The agent self-requests it on first run.
- The overlay joins all Spaces / floats over fullscreen apps, so it appears on whatever Space you're on.
- Enable/disable + the gesture live in MIST **settings → quick access** (the agent re-reads the config every 10s).
- Uninstall: `launchctl unload ~/Library/LaunchAgents/com.exobrain.mist-hotkey-agent.plist`.
- Every launchd job this repo installs (the hotkey agent, console-watch, autocommit, and the routine plists `app.py` generates) is declared through `~/.local/bin/mist-launch`, the harness's team-signed launcher, with `AssociatedBundleIdentifiers` naming this app: Login Items shows them under MIST Console instead of as rows called "bash" or "uv", and their file access is the launcher's Full Disk Access. Build it with the harness's `maintenance/mist-launch/install.sh`; `sweep.py --repo ~/Documents/mist-console` re-declares existing plists.

## Roadmap (bolt-on order)

- [x] **Interactive permissions**: Allow/Deny/Allow-for-session cards over the control protocol (see above).
- [x] **Slash-command palette**: `/` autocomplete from the init `slash_commands` list.
- [x] **Interrupt / stop**: Esc / stop button cancels an in-flight turn (`interrupt` control_request, no restart).
- [x] **Diff viewer**: Edit/Write/MultiEdit render as red/green diffs; TodoWrite as a checklist.
- [x] **Image paste**: clipboard + drag-drop attachments, several images per message (`images` in `POST /send`; `tests/test_multi_image_send.py`).
- [x] **Session list / resume**: dormant revival via `--resume <session_id>`.
- [ ] **@-file mentions**: `@` path autocomplete in the composer.
- [ ] **MIST voice**: speak responses via `mist-voice`; reactive avatar.
- [x] **Runtime model/mode/effort switch**: `set_model` / `set_permission_mode` / `apply_flag_settings` control_requests instead of kill/restart. A restart that is still necessary waits for the turn to end.
- [x] **MCP panel**: live status + reconnect / toggle / authenticate; elicitation cards.
- [x] **Message actions**: edit & resend, regenerate, branch (truncating fork resume).
- [x] **Compaction**: compact-now on the cost notices and the ctx card; boundary divider.

## Memory relief: web view reload, voice idle reaping

The WebContent process behind the window grows with rendered content (every
viewed chat's log stays in the DOM, hidden) at about 1.5 GB per active chat
hour, and only a page reload gives it back (measured 2026-10-11: 2.5 to 7.1 GB
in three hours, flat while idle). Two routes let the harness memory watchdog
(`mem-watchdog/` in the Exobrain harness) act on that:

- `GET /ui/webview` answers `{app_pid, webview_pid, streaming, pending, last}`.
  `webview_pid` is the WKWebView's process (WebKit's `_webProcessIdentifier`,
  read by desktop.py and cached for a minute), so the watchdog can tell this web
  view from any other app's. `streaming` is true while any chat has a turn in
  flight.
- `POST /ui/reload` (JSON or query: `reason`, `gb`, `pid`, `force`) records the
  request and relays it to every open page over `/events` as a `ui_reload`
  event. The desktop page reloads once no chat is mid-turn and nobody has typed
  for a minute (five seconds with `force`, which the banner button sends),
  stashing the composer draft in localStorage first. After the reload it
  restores the draft, posts a notice in the active chat and reports
  `POST /ui/reloaded`. The phone and any other browser ignore the event: only
  the desktop web view (`window.pywebview` present) is the process that leaks.
  The watchdog measures the footprint three minutes later and, when a reload did
  not help, offers `bin/restart-server-when-idle` on its next banner instead.

**The leak itself (found 2026-10-12).** Growth tracked the crystal animations, not the transcript: `footprint` on the live web view showed the gain landing in the graphics category (`untagged VM_ALLOCATE (graphics)` and ImageIO regions, +620 regions in 27 active minutes) while WebKit's malloc heap barely moved, the web view first tripped the watchdog on 2026-09-30, two days after the animated wallpaper shipped, and footprint was flat for hours while a clip animated steadily at idle. Every thinking-to-working flip of a turn (one per tool call) re-pointed four animated WebPs: the header `<img>` src, the 256 px wallpaper's CSS `background-image`, the live tab dot (recreated outright, because a status change rebuilt the whole rail), and the spinner glyph. Each re-point decoded a new 72 to 120 frame clip and the old frames stayed. The fix: no crystal element changes its source any more. A slot keeps one `<img>` per clip it has shown and toggles display (`slotShow`), the header follows a thinking-to-working flip only after it holds 2.5 s, the dot and spinner use one clip for any live state, a status change no longer rebuilds the rail, and the wallpaper, the largest surface, was off by default from 2026-10-12 to 2026-11-19.

**Animated again (2026-11-19).** The wallpaper is on by default (Settings > crystal turns it off, key `crystalWallOn`), and the rail marker of a chat at work animates again (the thinking clip). A chat at rest keeps the still flat mark. The rules from the leak fix hold. A marker is a slot with one `<img>` per clip, `renderTabs` keeps each chat's marker node across rebuilds, and all markers point at the same small set of URLs. The phone uses the same code path. The watchdog's reload path stays as the backstop and measures the result.

The voice engines are reaped when idle. The cloned voices (Chatterbox, 3.2 GB;
the XTTS voice) and the resident whisper-server (1.7 GB) used to stay up from
first use until the next reboot (five days straight on 2026-10-03..09). voice.py
stops any of them after `MIST_VOICE_IDLE_SEC` (default 1200) without a request,
including engines found running when the Console started, and brings one back
on demand: a request for a stopped engine starts it and answers "warming", which
the page already handles. `MIST_VOICE_IDLE_SEC=0` keeps them resident.

## iPhone app (ios/)

`ios/` is a native iPhone shell (SwiftUI + WKWebView) around this same web UI,
served by the Mac: pair it once, and every chat is there, live, because they
are the same chats. Nothing runs on the phone, so the Mac has to be awake with
the Console open. It ships Lock Screen and Home Screen widgets (open the
Console, or open it in a new chat) and keeps a read-only text copy of every
chat on the phone (`/sessions/<id>/transcript`, `transcript.py`) for when the
Mac is out of reach. Build and pairing steps are in
[`ios/README.md`](ios/README.md).

What changed on the server for it (`remote.py`, the `/remote/*` routes):

- **The server binds every interface**, and a `before_request` guard decides
  each request: a loopback request with no proxy headers and a loopback name
  in `Host` (`127.0.0.1`, `localhost` or `[::1]`, any port) is trusted exactly
  as before (the window, `mist-progress`, notification replies, scripts inside
  a chat); anything else needs **remote access switched on** (settings, phone)
  **and the pairing token**, as the `mist_remote` cookie from `POST
  /remote/login` or a `Bearer` header. Off means every non-local request is
  refused. Only `/remote/ping` and `/remote/login` answer without the token.
  The login is rate-limited per address (eight misses in ten minutes), but a
  correct token always gets in, so a phone that retried a stale token can
  re-pair at once. Cloudflare's `Cf-Connecting-Ip` keys the limiter only on
  `ORIGIN_PORT`; on the LAN port the socket address does. A browser landing
  on `/` without the cookie gets a small login page instead of the app.
- **DNS rebinding**: a web page whose domain an attacker re-points at
  127.0.0.1 reaches the server from loopback, but its browser sends the
  attacker's name in `Host`. A loopback request on the main port whose `Host`
  is neither a loopback name nor an address this Console is known by (LAN
  IPs, `<hostname>.local`, the configured and tunnel URLs) gets a 403 before
  any route, public ones included. `/remote/ping` gives the Mac's name only
  to this Mac and the LAN; through the tunnel it answers `"name": "MIST"`.
- **Forwarders must target `ORIGIN_PORT`, never the main port.** A raw TCP
  forward (`ssh -L`, `socat`, `tailscale serve --tcp`, any port forward that
  adds no proxy header) into `localhost:5014` arrives from loopback, and if
  the client also uses a loopback name in `Host` (as `ssh -L 8080:localhost:5014`
  does) the guard cannot tell it from this Mac: the far end gets full,
  token-free control. Point every forwarder at `127.0.0.1:<ORIGIN_PORT>`
  (6014 on the live Console, port + 1000 in general), where no request is
  ever local and the pairing token is required.
- **Pairing**: the phone section shows a QR (`mist://pair?d=<base64url
  json>`: addresses, token, discovery URL). The token lives in
  `data/remote.json` (mode 600, gitignored with the rest of `data/`); the
  cookie carries an HMAC of it, so rotating the token logs every phone out.
- **Addresses**: every IPv4 address on an up interface (Wi-Fi first, then
  the other `en*` so USB tethering counts, bridges, tunnels) and
  `<hostname>.local` on this port, plus two off-LAN lanes: a supervised
  **cloudflared quick tunnel** (`tunnel: true` keeps one up and restarts it
  after a crash; a process that dies within 30 s doubles the wait before the
  next start, up to 10 minutes, and a healthy run resets it) and a **user-entered address** (Tailscale MagicDNS, a named
  tunnel). The tunnel's origin is a second, loopback-only listener on
  `ORIGIN_PORT` (port + 1000) that the guard treats as never local, so a
  tunneled request can never inherit loopback trust, a VPN's LAN rules never
  touch it, and the public URL survives a network hop. The Mac publishes its
  whole current address list as a tiny JSON document in the share Worker's KV
  (`/s/remote-<discovery id>`, URLs only, never the token) and republishes
  within ~15 s of the list changing; the phone reads it when nothing it
  remembers answers, which is how it finds the Mac on the phone's own hotspot.
  Publishes run one at a time (`publish_async` coalesces requests into one
  worker) and read the list inside the lock, so the last write to KV always
  carries the newest list; the "already published" mark is set only after
  the PUT succeeds.
- **Tunnel health**: the public URL is probed every minute and cloudflared is
  restarted after three misses, but only when this Mac is online (a request
  to www.cloudflare.com answers) and its DNS can judge the tunnel. If
  `trycloudflare.com` itself does not resolve here (a DNS filter), the tunnel
  is left up and the log says so once; the phone, on another network, can
  still use it. If the zone resolves but the tunnel's hostname does not, the
  edge dropped the tunnel and it is restarted.
- **Event streams** (`/stream/<id>`, `/events`) send `retry: 2000` first and a
  `: keepalive` comment every 25 s while idle, so Cloudflare (which drops a
  stream idle for ~100 s) keeps them open, and a stream whose client is gone
  notices on the next write and unsubscribes. A resume (`Last-Event-ID`) whose
  seq falls inside a message the history has condensed replays in full, since
  the condensed event carries the seq of its first part (`seq_end` marks its
  last).
- **macOS firewall**: the first bind on `0.0.0.0` makes macOS ask whether
  "MIST Console" may accept incoming connections. Allow it; Deny blocks the
  phone until the rule is changed in System Settings, Network, Firewall.
- `MIST_CONSOLE_PORT` tells `remote.py` which port a test instance answers
  on, so its tunnel points at itself and not at the live Console.

### Parity with the Mac

The phone is the same page, so a feature is on the phone the moment it ships, unless the phone layout hides it or it depends on a Mac-only affordance (hover, a native window, the Mac's file system). **Every change to the Console ships with its phone path in the same commit**, and this table is where that path is recorded. A row with "gap" is a known hole, not a decision.

| Feature | Mac | Phone (under 760px, or the iOS shell) |
| --- | --- | --- |
| Chat list | rail | drawer (menu button, swipe from the left 20px; not from code, tables or other sideways scrollers, and not while a sheet is up); opens at the top of the list unless the active chat would be below the fold |
| Generated chat title | replaces the cut of the first message in the rail | same event (`session_updated`): the drawer and the header title |
| Model, permissions, thinking, usage, share, diff, rename, pin, delete | top-bar badges and cards | chat-details sheet (tap the title; drag it down or tap outside to close) |
| Message actions | hover icons | long-press sheet (no iOS text selection; **Select text** in the sheet turns it on for that message); code and table Copy buttons always shown (`@media (hover: none)`) |
| Long chats (folded log) | newest 150 entries live; scroll near the top or click **N earlier messages** | same; the long-press sheet builds a message's buttons |
| New chat | rail button, `/new`; the chat shows before the server answers (reserved id) | drawer button and the top-bar button; same path, and the keyboard opens in the tap |
| Crystal animations | header, spinner, rail markers of chats at work, wallpaper behind the chat (Settings > crystal) | same clips: the drawer markers of chats at work and the wallpaper; the setting is local to the phone |
| Bookmarks | composer button | drawer footer, **Saved** |
| Send to MIST (from the Inbox mail app) | the Inbox server calls `POST /mail/chat` with `focus` and raises the Console | Inbox opens `mist://mail?threadId=…`; the iOS shell runs `openMailChat()` in the page, which calls the same route and shows the chat |
| Settings | gear | drawer footer, **Settings** |
| Text size | `textSize`, saved to the server so a wiped store keeps it | `textSizePhone`, local to the phone, default 100%; the Mac's size never reaches the phone; a window that crosses 760px switches lanes live |
| Artifacts drawer | top-bar button | chat-details sheet, **Artifacts**, or swipe from the right edge |
| Permission cards (Allow, Deny, Chat about this) and their **Why MIST asks** line | inline, plus a banner with the same buttons and the short reason in its subtitle | inline; the reason wraps (long paths break anywhere) and the button row wraps to a second line on a narrow screen |
| A mode pick that keeps the chat moving (a pick in the middle of a turn continues the turn; a pick answers an open `mist-ask-mode` ask) | badge card, and the banner buttons | chat-details sheet, permissions row: the same route, and the same chip in the chat |
| A model or thinking-depth switch in the middle of a turn (the turn continues; the notice in the chat says when the switch applies) | model and think badge cards | chat-details sheet, model and thinking rows: the same routes, and the same notice |
| Image attachments | paste or drop one or more images; each paste adds to the row of thumbnails above the composer, each thumbnail has its own remove button, up to 20 per message | the + picker takes several photos in one pick and adds them to the same row |
| Inline images, audio, video, recipe cards, task checkboxes, progress bars, per-turn time stamps | inline | inline, same markup |
| Recipe card table view (Cooking for Engineers) | toggle in the card header | same toggle; the header wraps to a second line, and the table scrolls sideways with the ingredient column pinned (`position: sticky`) |
| 3D models | drag orbits, wheel zooms, double-click resets, tools on hover | a sideways drag orbits, a vertical drag scrolls the chat (`touch-action: pan-y`), pinch zooms, double-tap resets, tools always shown at 44px (`@media (hover: none)`) |
| PDFs | inline viewer in the bubble, 520px tall, attachment card under it; drawer tile opens a full-size preview | same viewer at 60vh; scrolling inside the frame scrolls the PDF, outside it scrolls the chat |
| Save a file | copies into the Mac's `~/Downloads` | the shell downloads it over the pairing token and opens the share sheet (`ArtifactSaver.swift`, `shellSave` in app.js) |
| Links to other sites | open in the default browser from every frame: the transcript, a PDF embed, an HTML preview (`navpolicy.py`, applied in the navigation delegate by `_route_foreign_links` in desktop.py; `link:` lines in desktop.log) | the shell sends a clicked link to Safari (`ConsoleWebView.swift`); a link inside a PDF frame is not yet checked on the phone |
| HTML preview | sandboxed frame, plus "Open in browser" | sandboxed frame only (Safari has no cookie) |
| Bluetooth from chat tools | the Mac's radio, granted to the Console | same: a phone chat's tools run on the Mac, so they reach devices near the Mac, not the phone |
| Prompt suggestion | placeholder in the empty field, Tab takes it | a row above the field, a tap takes it (`#suggestChip`) |
| Long draft | the field grows to 200px between the buttons | the same limit, and a draft that wraps gets the full row with the buttons below it (`#composer.wide`) |
| Conversation mode | column beside the chat | gap: the pane is hidden on phones |
| Mod panes | dock beside the chat | gap: the dock is hidden on phones |
| Repo switching | repo badge | gap: needs a folder picker |
| Quick access (double-tap Option) | always-on agent | widgets and the icon's long-press menu |
| Resets (the plan's /limit-reset grants, with Use now) | **Resets · N** chip in the top bar, only while a grant is held; click for the card | chat-details sheet, **Resets** row, same card |
| Running now (fleet: open turns, background agents/shells/monitors in every chat, headless routines) | **N running** chip in the top bar, only while something runs; click for the card, a row opens its chat, a task has a stop button | chat-details sheet, **Running** row, same card at full width |
| Stale live numbers (freshness rule) | a badge past its age limit dims, gets a dashed border and shows its age (`· 3h old`) | same on the 7-day meter in the chat-details sheet (it reads the badge text) |
| Operations dashboard (launchd jobs, Discord alerts) | top-bar button, or Settings > operations. A table with a detail pane on the right. Keys: `/`, `j`, `k`, Enter and Esc | drawer footer, **Ops**. One column: the tiles are two for each row, and each job is a card (state, last run, name and reason, run strip, schedule, banners). A tap opens the detail as a full-screen sheet with each action. The next-run, Discord and run-now columns are not in the card. In the Discord view each source is a card too: the name and the switch, the counts with their labels, then the mute control |
| A chat that waits on you | its rail marker calls (alert clip, hop, ring), and the header crystal shows alert for the active chat | the same marker in the drawer, and a warn dot on the menu button while a chat other than the active one waits |
| Chat about an Operations item | **Ask MIST** in the top bar (key `c`), **Chat** in the detail pane, a chat icon on each row and finding | the same controls. **Ask MIST** is an icon in the top bar, and the row icon is in the job's sheet, not on its card |
| Chat streams | every visited chat keeps its stream open, so the rail sees a turn another client starts | the active chat and busy chats stream; an idle chat closes its stream a few seconds after you leave it (six-connection limit) and resumes on return, so its rail dot does not show a turn started elsewhere until you open it |
| Phone numbers in replies | a North American number with separators (816-994-7380, (816) 994-7380) is a `tel:` link. A click opens the Phone app, which places the call through the iPhone. Right-click gives **Call** and **Copy number**. Numbers in code stay plain | a tap opens the dialer (the iOS shell hands `tel:` to the system); the long-press sheet is unchanged |
| Sketch pane | **draw** button in the composer. The pane is a column beside the chat, with the Supernote's pen, pointer drawing, the device page and tablet mode | **Sketch** row in the chat-details sheet. The pane fills the screen, and a finger puts ink on the page (a stroke that starts at an edge does not open a drawer). **Attach** closes the pane, so that the composer shows. No pen link, no device page and no tablet mode |

## Archive tier (data/ growth)

`data/` reached 2.9 GB across 1374 chats (14 files over 20 MB). Chats that are unpinned, dormant, unwatched and untouched for `archive.ARCHIVE_AFTER_DAYS` (30 since 2026-11-06, 90 before) are **condensed** by a daily server thread (`archive.py`): stream deltas, tool-result sidecars, task and progress ticks go; every assistant API message becomes one `mist_msg` event (text / thinking / tool blocks, the same shape imported chats use), `user_text` and the last `context` event stay, `seq`/`ts` stamps and the CLI `uuid` are preserved so ordering, timestamps, search and rewind anchors still work. Measured: a 41 MB chat condenses to 2.5 MB in about a second. Condensed chats fold into a collapsed **long ago** section near the bottom of the rail (above Alex's own **archived** section) and stay fully searchable and resumable. Their flag is `condensed` in `sessions.json`. Pinned chats are never touched. `compact_boundary` dividers are kept too. The same `Condenser` bounds the in-memory replay window of every chat (see Persistent above). `MIST_CONSOLE_DATA_DIR` points a test instance at its own data dir.

## Expired CLI transcripts (replay) and pinned chats

Claude Code deletes a session transcript (`~/.claude/projects/<slug>/<id>.jsonl`) when its mtime is older than `cleanupPeriodDays` (default 30, set to 60 on this machine in `~/.claude/settings.json`). The Console keeps its own log of each chat, so the text survives, but a `--resume` of a deleted id fails with "No conversation found with session ID". Before 2026-10-02 the Console then started an empty session, and the window continued to show the full chat.

Replay (`replay.py`). Before a spawn, `ClaudeSession._transcript_gone()` looks for the CLI file in all project folders. If it is gone, the backend starts a new session and the next send carries the earlier conversation as one text block in front of the message: Alex's messages and MIST's replies, a one-line marker for each tool call, no tool output or thinking. Above 160k characters, the first message and the newest turns stay. A notice in the chat says that the context came from the Console log. If the CLI reports a missing session after this check (a race with its own sweep), `_watch` reseeds and sends the message again. The replay is in the new CLI transcript, so all subsequent `--resume` starts keep it.

Pinned chats (`retention.py`). A pinned chat's countdown is suspended. At 10-minute intervals the server moves the mtime of each file of the chat's CLI session (the transcript, its sidecars, the `<id>/` folder) forward by the time since the last tick. A file written since then keeps its actual time. After an unpin the countdown continues from where it stopped. The server keeps the clocks in `data/retention.json`.

## Tests

`uv run --with flask --with pytest --with pillow --with setproctitle python -m pytest tests -q` runs every file in one process (340 tests, approximately 25 s).

`tests/conftest.py` sets `MIST_CONSOLE_DATA_DIR` to a temp folder before the first import of `bridge`, and stops the run if a module still points at `data/`. `bridge` reads the variable one time for each process, and one test file imports it with nothing set. Before the guard, a run of the whole suite loaded the live `sessions.json` and wrote to it (2026-12-05).

### Page checks with no window on the screen

`bin/console-snap` takes a picture of a page region in the system WKWebView at one or more widths. It can also print a measured value (`CONSOLE_SNAP_EVAL`). `bin/webview-cost` measures the CPU a page uses while it animates.

The two scripts draw in a window with no title bar, left of every display. They stop if any part of that window is on a screen. Do not give that window a title bar. macOS moves a titled window back until part of it shows, and a titled window as tall as the display lands on the display at full size. That behavior was found on 2026-12-10, when test pages covered the screen.

The page in that window counts as visible only because the scripts turn the occlusion check off. Without that switch, no animation frame runs, and a CSS animation stays on its first frame.

## Dependencies

- `claude` CLI (provides the stream-json protocol). The path is resolved at
  import by `bridge._find_claude()`, which checks `~/.local/bin` (native
  installer), the npm-global prefix, then Homebrew, then `PATH`. Do not hardcode
  an install path -- the CLI has migrated homes before and took every pinned
  caller down with it.
- `uv` (self-installs `flask`, `pywebview`/`pyobjc` on first run).
- Optional: the [supernote-pen](https://github.com/BaesTheorem/supernote-pen) engine, for the pen in the Sketch pane. It runs under the Console's own Python and needs `adb` (`brew install android-platform-tools`).
- Reuses `mist-terminal/mist-persona.md` from the harness for MIST's voice.

## Privacy / legibility

No personal data in this project. The session runs in the Exobrain harness (which has its own privacy rules); this app is just transport + UI.
