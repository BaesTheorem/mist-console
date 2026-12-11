"""A chat that waits on Alex says so in its meta (`waiting`), which the rail
marker of each page shows.

- An open card and a mode ask count at once. A decision banner (mist-ask) and
  a question at the end of a turn count from the end of the turn.
- His next message clears the decision and the question. A look at the chat
  clears the question only.
- Each change reaches the registry feed one time, and the state outlives a
  restart.
"""
# ruff: noqa: SLF001  (white-box tests of bridge.py and app.py internals)
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app  # noqa: E402  (conftest.py sets the data folder first)
import bridge  # noqa: E402

client = app.app.test_client()


def _session(monkeypatch):
    s = bridge.ClaudeSession(id="waiting-test", autostart=False)
    s.pushed = []
    monkeypatch.setattr(bridge, "on_activity", lambda x: s.pushed.append(x.waiting()))
    return s


def test_last_line_decides_a_question():
    yes = ["Which one?", "Done.\n\nShip it now?", "**Approve the push?**", "Go on (y/n)?\n\n", '"Ready?"', "好吗？"]
    no = ["", None, "Done.", "Is it? Yes, it is.", "Why?\n\nBecause of the lock.", "```\nwhat?\n```\nAll set."]
    assert all(bridge.ends_with_question(t) for t in yes)
    assert not any(bridge.ends_with_question(t) for t in no)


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


def test_a_decision_counts_from_the_end_of_the_turn(monkeypatch):
    s = _session(monkeypatch)
    s._turn_active = True
    s.await_answer()
    assert s.waiting() == "" and s.pushed == []     # the turn still runs
    s._turn_active = False
    assert s.waiting() == "ask"
    s.seen()
    assert s.waiting() == "ask"                     # a look is not an answer


def test_a_look_clears_a_question_only(monkeypatch):
    s = _session(monkeypatch)
    s.question_at = 1.0
    assert s.waiting() == "question"
    s._sync_waiting()
    s.seen()
    assert s.waiting() == "" and s.pushed == ["question", ""]


def test_a_card_outranks_the_rest(monkeypatch):
    s = _session(monkeypatch)
    s.question_at = s.ask_at = s.mode_ask = 1.0
    assert s.waiting() == "mode"
    s._pending_perms["r"] = {}
    assert s.waiting() == "card"


def test_meta_and_routes(monkeypatch):
    s = bridge.ClaudeSession(id="s1", autostart=False)
    monkeypatch.setattr(app, "_sessions", {"s1": s})
    monkeypatch.setattr(app, "_save_meta", lambda: None)
    assert app._session_meta("s1", s)["waiting"] == ""
    assert client.post("/sessions/s1/ask").get_json() == {"ok": True}
    assert client.post("/sessions/nope/ask").status_code == 404
    assert app._session_meta("s1", s)["waiting"] == "ask"
    s.ask_at, s.question_at = None, 5.0
    # On screen with the window behind another app: not read yet.
    client.post("/active-chat", json={"sid": "s1", "focused": False})
    assert s.waiting() == "question"
    client.post("/active-chat", json={"sid": "s1", "focused": True})
    assert s.waiting() == ""


def test_the_state_outlives_a_restart(monkeypatch, tmp_path):
    meta = tmp_path / "sessions.json"
    meta.write_text(json.dumps([
        {"id": "s1", "title": "asked", "ask_at": 1764958200.0, "claude_session_id": "c1"},
        {"id": "s2", "title": "question", "question_at": 1764958300.0, "claude_session_id": "c2"},
        {"id": "s3", "title": "bad value", "ask_at": "yes", "claude_session_id": "c3"},
    ]))
    monkeypatch.setattr(app, "SESSIONS_META", str(meta))
    monkeypatch.setattr(app, "_sessions", {})
    monkeypatch.setattr(app, "_order", [])
    app._load_meta()
    assert app._sessions["s1"].waiting() == "ask"
    assert app._sessions["s2"].waiting() == "question"
    assert app._sessions["s3"].waiting() == ""
    app._save_meta()
    rows = {r["id"]: r for r in json.loads(meta.read_text())}
    assert rows["s1"]["ask_at"] == 1764958200.0 and rows["s2"]["question_at"] == 1764958300.0
