"""The CLI's title generator names a chat after its first message.

- The first send gives the chat a provisional title (the cut of the message)
  and asks the CLI for a short one (`generate_session_title`). The answer
  replaces the title, goes to the CLI as the session name, and reaches the app.
- A title that Alex set is never replaced, also when he renames the chat while
  the generator works.
- A failed ask keeps the provisional title, and the next send asks again.
- A send with no text, a control chip, and a chat with no backend ask nothing.
- The flag for a provisional title outlives a restart, and a rename clears it.
"""

import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# setdefault: in a run of the whole suite conftest.py set the folder already.
os.environ.setdefault("MIST_CONSOLE_DATA_DIR", tempfile.mkdtemp(prefix="mist-ai-title-test-"))

import pytest

# This file must sort after test_archive_flag.py, which writes seed rows that
# the first import of app loads.
import app
import bridge

client = app.app.test_client()
LONG = "my flipper zero will not read the garage door remote, what frequency should I try"


class FakeStdin:
    def write(self, line):
        pass

    def flush(self):
        pass


class FakeProc:
    stdin = FakeStdin()


def _session(answer=("Flipper garage remote",), alive=True):
    """A session with no CLI behind it. `calls` holds the control calls. The
    generator answers with the next item of `answer` (None: the call fails)."""
    s = bridge.ClaudeSession(id="ai-title-test", autostart=False)
    s._record = lambda obj: None          # no jsonl writes from a unit test
    s._broadcast = lambda obj, record=True: obj.setdefault("seq", 1)
    s.alive = alive
    s.proc = FakeProc() if alive else None
    s._saw_init = alive
    s.calls = []
    answers = list(answer)

    def control_call(subtype, payload=None, timeout=20.0):
        s.calls.append((subtype, payload))
        if subtype != "generate_session_title":
            return True, {}
        a = answers.pop(0) if answers else None
        return (False, "timed out") if a is None else (True, {"title": a})
    s.control_call = control_call
    return s


def _settle(s):
    deadline = time.time() + 5
    while s._titling and time.time() < deadline:
        time.sleep(0.01)
    assert not s._titling


def _asks(s):
    return [p for sub, p in s.calls if sub == "generate_session_title"]


@pytest.fixture
def named(monkeypatch):
    got = []
    monkeypatch.setattr(bridge, "on_title", got.append)
    return got


def test_the_first_send_gets_a_generated_title(named):
    s = _session()
    assert s.send(LONG)
    assert s.title_auto or s.title == "Flipper garage remote"   # provisional until the answer
    _settle(s)
    assert s.title == "Flipper garage remote" and not s.title_auto
    assert _asks(s) == [{"description": LONG, "persist": False}]
    assert ("rename_session", {"title": "Flipper garage remote", "source": "host"}) in s.calls
    assert named == [s]


def test_the_title_is_one_line_of_at_most_80_characters(named):
    s = _session(answer=("  Two\nlines   " + "x" * 200,))
    s.send(LONG)
    _settle(s)
    assert s.title.startswith("Two lines x") and len(s.title) == 80


def test_a_failed_ask_keeps_the_cut_and_the_next_send_asks_again(named):
    s = _session(answer=(None, "Flipper garage remote"))
    s.send(LONG)
    _settle(s)
    assert s.title == LONG[:40] + "…" and s.title_auto and named == []
    s.send("it is a LiftMaster from 2015")
    _settle(s)
    assert s.title == "Flipper garage remote" and not s.title_auto
    # The later try describes the chat with its first words and the new message.
    assert _asks(s)[1]["description"] == LONG[:40] + "…\nit is a LiftMaster from 2015"
    s.send("thanks")
    _settle(s)
    assert len(_asks(s)) == 2             # a named chat asks no more


def test_a_rename_during_the_ask_wins(named):
    s = _session()
    real = s.control_call

    def slow(subtype, payload=None, timeout=20.0):
        if subtype == "generate_session_title":
            s.title, s.title_auto = "Garage project", False    # Alex renames it now
        return real(subtype, payload, timeout)
    s.control_call = slow
    s.send(LONG)
    _settle(s)
    assert s.title == "Garage project" and named == []
    assert not [c for c in s.calls if c[0] == "rename_session"]


def test_a_title_set_before_the_send_stays(named):
    s = _session()
    s.title = "Gatorade watch: restock"   # a seeded chat (notification, mail, ops)
    s.send(LONG)
    _settle(s)
    assert s.title == "Gatorade watch: restock" and s.calls == []


def test_no_text_and_control_chips_ask_nothing(named):
    s = _session()
    s.send("", url="https://example.com/a")
    _settle(s)
    assert s.title == "https://example.com/a" and not s.title_auto and s.calls == []
    s = _session()
    s.send("Permission mode: Bypass · go ahead", kind="mode")
    _settle(s)
    assert not s.title and s.calls == []


def test_no_backend_means_no_ask(named, monkeypatch):
    monkeypatch.setattr(bridge, "TITLE_INIT_WAIT", 0.3)
    s = _session()
    s._saw_init = False                   # the backend never finished its start
    s.send(LONG)
    _settle(s)
    assert s.calls == [] and s.title_auto and named == []   # the next send tries again


def test_the_flag_outlives_a_restart_and_a_rename_clears_it(monkeypatch):
    s = bridge.ClaudeSession(id="t1", title="my flipper zero…", autostart=False)
    s.title_auto = True
    monkeypatch.setattr(app, "_sessions", {"t1": s})
    monkeypatch.setattr(app, "_order", ["t1"])
    app._save_meta_now()
    monkeypatch.setattr(app, "_sessions", {})
    monkeypatch.setattr(app, "_order", [])
    app._load_meta()
    loaded = app._sessions["t1"]
    assert loaded.title_auto and loaded.title == "my flipper zero…"
    r = client.post("/sessions/t1/title", json={"title": "Garage project"})
    assert r.get_json() == {"ok": True, "title": "Garage project"}
    assert not loaded.title_auto
