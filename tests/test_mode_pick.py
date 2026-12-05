"""A permission-mode pick keeps the chat moving, from every surface.

- A pick through bypass in the middle of a turn restarts the backend, and the
  turn gets a message to continue (before: the turn died and nothing woke it).
- While mist-ask-mode waits on Alex, a pick in the badge card answers the ask
  the same way a banner button does.
- A pick that needs no restart answers the open card for the mist-ask-mode
  call itself, and leaves every other card alone.
- A message from Alex withdraws the ask, and the ask outlives a restart.
"""
# ruff: noqa: SLF001  (white-box tests of bridge.py and app.py internals)
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["MIST_CONSOLE_DATA_DIR"] = tempfile.mkdtemp(prefix="mist-mode-pick-test-")

import pytest  # noqa: E402

import app  # noqa: E402  (needs the env var above first)
import bridge  # noqa: E402

client = app.app.test_client()
BYPASS = "bypassPermissions"


class FakeStdin:
    def __init__(self):
        self.lines = []

    def write(self, line):
        self.lines.append(line)

    def flush(self):
        pass

    def close(self):
        pass


class FakeProc:
    def __init__(self):
        self.stdin = FakeStdin()
        self.waited = False

    def wait(self, timeout=None):  # noqa: ARG002
        self.waited = True
        return 0

    def terminate(self):
        pass


def _session(mode="default", alive=True, busy=False):
    """A session with no CLI behind it. `said` holds what went to the model as
    a message, `sent` what went to the CLI as a control response, `events`
    what the page was told."""
    s = bridge.ClaudeSession(id="mode-pick-test", autostart=False, permission_mode=mode)
    s._record = lambda obj: None          # no jsonl writes from a unit test
    s.events, s.sent, s.said, s.stops = [], [], [], []
    s._broadcast = lambda obj, record=True: s.events.append(obj)   # noqa: ARG005
    s._write_stdin = lambda obj: s.sent.append(obj) or True
    s.send = lambda text, **kw: s.said.append((text, kw)) or True
    s.alive = alive
    s.proc = FakeProc() if alive else None
    s._turn_active = busy

    def stop():
        s.stops.append(s.proc)
        s.alive = False
    s.stop = stop
    return s


def _card(s, rid, command, tool="Bash"):
    s._pending_perms[rid] = {"tool_name": tool, "input": {"command": command}, "suggestions": []}


# ---- a pick that restarts the backend ---------------------------------------

def test_pick_through_bypass_mid_turn_continues_the_turn():
    s = _session(busy=True)
    old = s.proc
    _card(s, "r1", "mist-voice/bin/mist-ask-mode")
    assert s.pick_permission(BYPASS) == (False, True)
    assert s.stops == [old] and old.waited      # stopped, and its exit awaited
    (text, kw), = s.said
    assert text == bridge.MODE_CONTINUE_PROMPT.format(mode=BYPASS)
    assert kw == {"kind": "mode", "display": "Permission mode: Bypass · continue"}
    # The card belonged to the stopped process: no answer goes to the CLI, the
    # page is told to drop its buttons.
    assert s.sent == [] and s._pending_perms == {}
    assert {"type": "perm_resolved", "request_ids": ["r1"]} in s.events


def test_pick_out_of_bypass_mid_turn_continues_too():
    s = _session(mode=BYPASS, busy=True)
    assert s.pick_permission("acceptEdits") == (False, True)
    assert s.said[0][0] == bridge.MODE_CONTINUE_PROMPT.format(mode="acceptEdits")


def test_idle_pick_with_no_ask_only_sets_the_mode():
    s = _session()
    assert s.pick_permission(BYPASS) == (False, False)
    assert len(s.stops) == 1 and s.said == [] and s.permission_mode == BYPASS


def test_pick_on_a_dormant_chat_with_no_ask_sends_nothing():
    s = _session(alive=False)
    assert s.pick_permission(BYPASS) == (False, False)
    assert s.stops == [] and s.said == [] and s.permission_mode == BYPASS


# ---- a pick that answers mist-ask-mode --------------------------------------

def test_pick_answers_an_open_mode_ask():
    s = _session()
    s.await_mode_pick()
    assert s.pick_permission(BYPASS) == (False, True)
    (text, kw), = s.said
    assert text == "Permission mode set to bypassPermissions. Go ahead."
    assert kw == {"kind": "mode", "display": "Permission mode: Bypass · go ahead"}
    assert s.mode_ask is None


def test_the_ask_is_answered_one_time():
    s = _session()
    s.await_mode_pick()
    s.pick_permission(BYPASS)
    assert s.pick_permission("default") == (False, False)
    assert len(s.said) == 1


def test_a_pick_of_the_current_mode_still_answers_the_ask():
    s = _session(mode=BYPASS)
    s.await_mode_pick()
    assert s.pick_permission(BYPASS) == (False, True)
    assert s.stops == []                         # nothing to switch
    assert s.said[0][0] == bridge.MODE_GO_PROMPT.format(mode=BYPASS)


def test_pick_answers_an_ask_on_a_dormant_chat():
    s = _session(alive=False)
    s.await_mode_pick()
    assert s.pick_permission("acceptEdits") == (False, True)
    assert s.said[0][0] == bridge.MODE_GO_PROMPT.format(mode="acceptEdits")


def test_banner_button_go_needs_no_open_ask():
    s = _session()
    assert s.pick_permission(BYPASS, go=True) == (False, True)
    assert s.said[0][0] == bridge.MODE_GO_PROMPT.format(mode=BYPASS)


def test_live_pick_answers_an_open_ask():
    s = _session()
    s.control_call = lambda sub, payload=None, timeout=20.0: (True, {})   # noqa: ARG005
    s.await_mode_pick()
    assert s.pick_permission("acceptEdits") == (True, True)
    assert s.stops == [] and s.said[0][0] == bridge.MODE_GO_PROMPT.format(mode="acceptEdits")


# ---- a pick while the card for the mist-ask-mode call waits ------------------

def test_live_pick_answers_the_card_for_the_ask_itself():
    s = _session(busy=True)
    s.control_call = lambda sub, payload=None, timeout=20.0: (True, {})   # noqa: ARG005
    _card(s, "ask", '"/x/Exobrain harness/mist-voice/bin/mist-ask-mode" "Plan approved."')
    _card(s, "other", "rm -rf build")
    assert s.pick_permission("acceptEdits") == (True, True)
    assert s.stops == [] and s.said == []        # the turn goes on by itself
    (resp,) = s.sent
    assert resp["response"]["request_id"] == "ask"
    answer = resp["response"]["response"]
    assert answer["behavior"] == "deny" and answer["interrupt"] is False
    assert answer["message"] == bridge.MODE_CARD_ANSWER.format(mode="acceptEdits")
    assert list(s._pending_perms) == ["other"]   # not ours to answer
    assert {"type": "perm_resolved", "request_ids": ["ask"]} in s.events


def test_pick_of_the_current_mode_answers_the_card_too():
    s = _session(busy=True)
    _card(s, "ask", "mist-voice/bin/mist-ask-mode")
    assert s.pick_permission("default") == (False, True)
    assert s.sent[0]["response"]["response"]["message"] == bridge.MODE_CARD_ANSWER.format(mode="default")


def test_live_pick_mid_turn_with_no_ask_changes_nothing_else():
    s = _session(busy=True)
    s.control_call = lambda sub, payload=None, timeout=20.0: (True, {})   # noqa: ARG005
    _card(s, "other", "rm -rf build")
    assert s.pick_permission("acceptEdits") == (True, False)
    assert s.said == [] and s.sent == [] and list(s._pending_perms) == ["other"]


# ---- the real send path ------------------------------------------------------

def _wired(mode="default"):
    """Like _session, but with the real send() writing to a fake CLI."""
    s = _session(mode=mode)
    del s.send, s._broadcast
    s._history_loaded = True
    s.starts = []

    def ensure_started():
        if not s.alive:
            s.alive, s.proc = True, FakeProc()
            s.starts.append(s.proc)
    s.ensure_started = ensure_started
    return s


def _user_lines(proc):
    return [json.loads(line)["message"]["content"][0]["text"] for line in proc.stdin.lines]


def test_the_go_message_reaches_a_restarted_backend_as_a_chip():
    s = _wired()
    q = s.subscribe()
    s.await_mode_pick()
    assert s.pick_permission(BYPASS) == (False, True)
    (new,) = s.starts                             # stopped, then started again
    assert _user_lines(new) == ["Permission mode set to bypassPermissions. Go ahead."]
    assert s._turn_active
    events = [q.get_nowait() for _ in range(q.qsize())]
    (chip,) = [e for e in events if e["type"] == "user_text"]
    assert chip["kind"] == "mode" and chip["text"] == "Permission mode: Bypass · go ahead"
    assert not s.title                            # a control chip never titles the chat


def test_a_message_from_alex_withdraws_the_ask():
    s = _wired(mode=BYPASS)
    s.await_mode_pick()
    assert s.send("stay in bypass and start")
    assert s.mode_ask is None
    s._turn_active = False                        # that turn ended
    assert s.pick_permission("default") == (False, False)   # a later pick is only a pick


def test_a_control_message_does_not_withdraw_the_ask():
    s = _wired(mode=BYPASS)
    s.await_mode_pick()
    assert s.send(bridge.RESUME_PROMPT, kind="resume", display=bridge.RESUME_DISPLAY)
    assert s.mode_ask is not None


# ---- routes -------------------------------------------------------------------

class StubSession:
    def __init__(self):
        self.picks, self.asks = [], 0

    def pick_permission(self, mode, go=False):
        self.picks.append((mode, go))
        return False, True

    def await_mode_pick(self):
        self.asks += 1


@pytest.fixture
def sess(monkeypatch):
    s = StubSession()
    monkeypatch.setattr(app, "_sessions", {"s1": s})
    monkeypatch.setattr(app, "_save_meta", lambda: None)
    return s


def test_permission_route_reports_the_resume(sess):
    j = client.post("/sessions/s1/permission", json={"mode": BYPASS}).get_json()
    assert j == {"ok": True, "mode": BYPASS, "live": False, "resumed": True}
    assert client.post("/sessions/s1/permission", json={"mode": "default", "go": True}).get_json()["ok"]
    assert sess.picks == [(BYPASS, False), ("default", True)]


def test_permission_route_refuses_bad_input(sess):
    assert client.post("/sessions/s1/permission", json={"mode": "root"}).status_code == 400
    assert client.post("/sessions/nope/permission", json={"mode": BYPASS}).status_code == 404
    assert sess.picks == []


def test_mode_ask_route_marks_the_chat(sess):
    assert client.post("/sessions/s1/mode-ask").get_json() == {"ok": True}
    assert sess.asks == 1
    assert client.post("/sessions/nope/mode-ask").status_code == 404


def test_an_open_ask_outlives_a_restart(monkeypatch, tmp_path):
    meta = tmp_path / "sessions.json"
    meta.write_text(json.dumps([
        {"id": "s1", "title": "waits on a mode", "mode_ask": 1764958200.0, "claude_session_id": "c1"},
        {"id": "s2", "title": "does not", "claude_session_id": "c2"},
        {"id": "s3", "title": "bad value", "mode_ask": "yes", "claude_session_id": "c3"},
    ]))
    monkeypatch.setattr(app, "SESSIONS_META", str(meta))
    monkeypatch.setattr(app, "_sessions", {})
    monkeypatch.setattr(app, "_order", [])
    app._load_meta()
    assert app._sessions["s1"].mode_ask == 1764958200.0
    assert app._sessions["s2"].mode_ask is None and app._sessions["s3"].mode_ask is None
    app._sessions["s2"].await_mode_pick()
    app._save_meta_now()
    rows = {m["id"]: m for m in json.loads(meta.read_text())}
    assert rows["s1"]["mode_ask"] == 1764958200.0 and rows["s2"]["mode_ask"] and rows["s3"]["mode_ask"] is None
