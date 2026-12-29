"""A chat that waits on Alex says so in its meta (`waiting`), which the rail
marker of each page shows.

- An open card and a mode ask count at once.
- A finished turn does not count, whatever its last line asks.
- Each change reaches the registry feed one time, and the state outlives a
  restart.
"""
# ruff: noqa: SLF001  (white-box tests of bridge.py and app.py internals)
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app  # noqa: E402  (conftest.py sets the data folder first)
import bridge


def _session(monkeypatch):
    s = bridge.ClaudeSession(id="waiting-test", autostart=False)
    s.pushed = []
    monkeypatch.setattr(bridge, "on_activity", lambda x: s.pushed.append(x.waiting()))
    return s


def test_a_card_counts_at_once_and_each_change_is_pushed_once(monkeypatch):
    s = _session(monkeypatch)
    assert s.waiting() == ""
    s._turn_active = True
    s._pending_perms["r1"] = {"tool_name": "Bash"}
    s._pending_perms["r2"] = {"tool_name": "Bash"}
    assert s.waiting() == "card" and s.pushed == ["card"]
    s._pending_perms.pop("r1", None)
    s._pending_perms.pop("missing", None)
    assert s.pushed == ["card"]
    s._pending_perms.clear()
    assert s.waiting() == "" and s.pushed == ["card", ""]


def test_a_mode_ask_counts_until_the_pick(monkeypatch):
    s = _session(monkeypatch)
    s.await_mode_pick()
    assert s.waiting() == "mode"
    s.mode_ask = None
    s._sync_waiting()
    assert s.pushed == ["mode", ""]


def test_a_card_outranks_a_mode_ask(monkeypatch):
    s = _session(monkeypatch)
    s.mode_ask = 1.0
    assert s.waiting() == "mode"
    s._pending_perms["r"] = {}
    assert s.waiting() == "card"


def test_a_finished_turn_that_asks_does_not_call(monkeypatch):
    """2026-12-29: 12 chats called at the same time, each with an optional next
    step in a mist-ask banner or a closing question, and none was blocked."""
    s = _session(monkeypatch)
    s._turn_active = True
    s._broadcast = lambda ev: None
    out = json.dumps({"type": "result", "is_error": False, "result": "Done.\n\nShip it now?"})
    s.proc = type("P", (), {"stdout": iter([out + "\n"])})()
    s._read_stdout(s.proc)
    assert s._turn_active is False      # the result was handled
    assert s.waiting() == "" and not any(s.pushed)


def test_old_question_marks_in_the_saved_meta_do_not_call(monkeypatch, tmp_path):
    meta = tmp_path / "sessions.json"
    meta.write_text(json.dumps([
        {"id": "s1", "title": "asked", "ask_at": 1764958200.0, "question_at": 1764958300.0, "claude_session_id": "c1"},
        {"id": "s2", "title": "mode", "mode_ask": 1764958300.0, "claude_session_id": "c2"},
    ]))
    monkeypatch.setattr(app, "SESSIONS_META", str(meta))
    monkeypatch.setattr(app, "_sessions", {})
    monkeypatch.setattr(app, "_order", [])
    app._load_meta()
    assert app._session_meta("s1", app._sessions["s1"])["waiting"] == ""
    assert app._session_meta("s2", app._sessions["s2"])["waiting"] == "mode"
    app._save_meta_now()
    rows = {r["id"]: r for r in json.loads(meta.read_text())}
    assert "ask_at" not in rows["s1"] and rows["s2"]["mode_ask"] == 1764958300.0
