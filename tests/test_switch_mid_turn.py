"""A model or thinking-depth switch never cuts a turn off.

On 2026-12-10 a thinking-depth switch in the middle of a turn stopped the
backend, and nothing started the turn again: the chat stayed dead for an hour.

- A thinking-depth switch on a live backend goes over the control channel
  (`apply_flag_settings`), and `get_settings` confirms the level. No restart.
- When that call fails, the backend must start again. An idle backend stops at
  once. With a turn in flight the stop waits, and the next send that starts a
  turn does it. A message in the middle of the turn does not.
- The same holds for a model switch that needs a new backend, and for a
  backend restart.
- A turn that the CLI starts by itself (its `init` came, its `result` did not)
  counts as a turn, for a restart and for the idle reaper.
"""
# ruff: noqa: SLF001  (white-box tests of bridge.py and app.py internals)
import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["MIST_CONSOLE_DATA_DIR"] = tempfile.mkdtemp(prefix="mist-switch-test-")

import pytest  # noqa: E402

import app  # noqa: E402  (needs the env var above first)
import bridge  # noqa: E402

client = app.app.test_client()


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
    def __init__(self, stdout=()):
        self.stdin = FakeStdin()
        self.stdout = list(stdout)
        self.waited = False
        self.terminated = False

    def wait(self, timeout=None):  # noqa: ARG002
        self.waited = True
        return 0

    def terminate(self):
        self.terminated = True


def _session(alive=True, busy=False, cli_turn=False, effort=None, answers=None):
    """A session with no CLI behind it. `calls` holds each control request,
    `answers` maps a request subtype to its (ok, response); a subtype with no
    answer fails as a CLI that does not know it. `stops` holds each stopped
    process, `events` what the page was told."""
    s = bridge.ClaudeSession(id="switch-test", autostart=False, effort=effort)
    s._record = lambda obj: None          # no jsonl writes from a unit test
    s.events, s.calls, s.stops = [], [], []
    s._broadcast = lambda obj, record=True: s.events.append(obj)   # noqa: ARG005
    s.answers = dict(answers or {})

    def control_call(subtype, payload=None, timeout=20.0):  # noqa: ARG001
        s.calls.append((subtype, payload))
        return s.answers.get(subtype, (False, "unknown request"))
    s.control_call = control_call
    s.alive = alive
    s.proc = FakeProc() if alive else None
    s._started_at = time.time()
    s._turn_active = busy
    s._cli_turn = cli_turn

    def stop_locked():
        s.stops.append(s.proc)
        s._intentional_stop = True
        s.alive = False
    s._stop_locked = stop_locked
    return s


def _live(level):
    """Answers of a CLI that takes the switch and then holds `level`."""
    return {"apply_flag_settings": (True, None),
            "get_settings": (True, {"applied": {"model": "claude-x", "effort": level}})}


# ---- thinking depth: the live path ------------------------------------------

@pytest.mark.parametrize("busy", [False, True])
def test_effort_switch_is_live_and_stops_nothing(busy):
    s = _session(busy=busy, effort="low", answers=_live("max"))
    out = s.set_effort("max")
    assert out == {"changed": True, "live": True, "deferred": False, "busy": busy}
    assert s.calls == [("apply_flag_settings", {"settings": {"effortLevel": "max"}}),
                       ("get_settings", None)]
    assert s.stops == [] and s.alive and s.effort == "max"
    assert s.restart_pending is None


def test_effort_default_sends_null_and_needs_no_check():
    s = _session(effort="high", answers={"apply_flag_settings": (True, None)})
    out = s.set_effort("")
    assert out["live"] and s.effort is None
    assert s.calls == [("apply_flag_settings", {"settings": {"effortLevel": None}})]
    assert s.stops == []


def test_same_effort_is_no_switch():
    s = _session(effort="high", answers=_live("high"))
    out = s.set_effort("high")
    assert out == {"changed": False, "live": False, "deferred": False, "busy": False}
    assert s.calls == [] and s.stops == []


def test_effort_on_a_dormant_chat_is_recorded_for_the_next_spawn():
    s = _session(alive=False, effort="low")
    out = s.set_effort("xhigh")
    assert out == {"changed": True, "live": False, "deferred": False, "busy": False}
    assert s.calls == [] and s.effort == "xhigh"
    assert s._build_cmd()[s._build_cmd().index("--effort") + 1] == "xhigh"


# ---- thinking depth: the restart path ---------------------------------------

def test_failed_live_call_mid_turn_holds_the_restart():
    s = _session(busy=True, effort="low")          # the CLI knows no apply_flag_settings
    out = s.set_effort("max")
    assert out == {"changed": True, "live": False, "deferred": True, "busy": True}
    assert s.stops == [] and s.alive               # the turn goes on
    assert s.restart_pending == "effort" and s.effort == "max"


def test_failed_live_call_on_an_idle_backend_stops_it_at_once():
    s = _session(effort="low")
    old = s.proc
    out = s.set_effort("max")
    assert out == {"changed": True, "live": False, "deferred": False, "busy": False}
    assert s.stops == [old] and not s.alive
    assert s.restart_pending is None and s._resume_tried is False


def test_a_level_the_cli_did_not_take_goes_to_the_restart_path():
    # The CLI answers "success" to a level it does not know, and changes nothing.
    s = _session(busy=True, effort="low", answers=_live("low"))
    out = s.set_effort("max")
    assert out["live"] is False and out["deferred"] is True
    assert s.stops == [] and s.restart_pending == "effort"


def test_no_settings_answer_goes_to_the_restart_path():
    s = _session(busy=True, effort="low", answers={"apply_flag_settings": (True, None)})
    out = s.set_effort("max")
    assert out["live"] is False and out["deferred"] is True and s.stops == []


def test_a_turn_the_cli_started_by_itself_is_not_cut_off():
    s = _session(cli_turn=True, effort="low")      # no send in flight, but the CLI is in a turn
    out = s.set_effort("max")
    assert out["busy"] and out["deferred"] and s.stops == []


# ---- the held restart -------------------------------------------------------

def _wire_send(s):
    """Let send() run against fakes: a spawn puts a new FakeProc in place."""
    s.spawned = []

    def ensure_started():
        if not s.alive:
            s.proc = FakeProc()
            s.alive = True
            s._restart_pending = None
            s.spawned.append(s.proc)
    s.ensure_started = ensure_started
    s._load_history = lambda: None
    s._notify_activity = lambda: None


def _sent_text(proc):
    return [json.loads(line)["message"]["content"][0]["text"] for line in proc.stdin.lines]


def test_the_next_message_after_the_turn_does_the_held_restart():
    s = _session(busy=True, effort="low")
    _wire_send(s)
    old = s.proc
    s.set_effort("max")
    s._turn_active = False                          # the turn ended
    assert s.send("next")
    assert s.stops == [old] and old.waited          # stopped, and its exit awaited
    assert len(s.spawned) == 1 and s.proc is not old
    assert _sent_text(s.proc) == ["next"] and old.stdin.lines == []
    assert s.restart_pending is None


def test_a_message_in_the_middle_of_the_turn_goes_to_the_running_backend():
    s = _session(busy=True, effort="low")
    _wire_send(s)
    old = s.proc
    s.set_effort("max")
    assert s.send("one more thing")
    assert s.stops == [] and s.spawned == [] and s.proc is old
    assert _sent_text(old) == ["one more thing"]
    assert s.restart_pending == "effort"            # still held


def test_no_held_restart_means_send_stops_nothing():
    s = _session()
    _wire_send(s)
    old = s.proc
    assert s.send("hello")
    assert s.stops == [] and s.proc is old


def test_a_new_backend_drops_the_held_restart():
    s = _session(busy=True, effort="low")
    s.set_effort("max")
    assert s.restart_pending == "effort"
    s.alive = False                                 # the backend went away (a crash, a reap)
    assert s._apply_pending_restart() is False and s.stops == []


# ---- model ------------------------------------------------------------------

def test_model_switch_is_live():
    s = _session(busy=True, answers={"set_model": (True, {})})
    assert s.set_model("fable") is True
    assert s.calls == [("set_model", {"model": "fable"})] and s.stops == []


def test_failed_model_call_mid_turn_holds_the_restart():
    s = _session(busy=True)
    assert s.set_model("fable") is False
    assert s.stops == [] and s.restart_pending == "model" and s.model == "fable"


def test_failed_model_call_on_an_idle_backend_stops_it():
    s = _session()
    old = s.proc
    assert s.set_model("fable") is False
    assert s.stops == [old] and s.restart_pending is None


def test_updated_cli_mid_turn_holds_the_restart_and_switches_for_the_turn():
    s = _session(busy=True, answers={"set_model": (True, {})})
    s._binary_newer_than_backend = lambda: True
    assert s.set_model("fable") is True             # live for the rest of the turn
    assert s.stops == [] and s.restart_pending == "model"
    assert s.calls == [("set_model", {"model": "fable"})]


def test_updated_cli_on_an_idle_backend_restarts_with_no_live_call():
    s = _session(answers={"set_model": (True, {})})
    s._binary_newer_than_backend = lambda: True
    old = s.proc
    assert s.set_model("fable") is False
    assert s.stops == [old] and s.calls == []


# ---- backend restart --------------------------------------------------------

def test_restart_mid_turn_waits_and_force_does_not():
    s = _session(busy=True)
    s.stop = lambda: s._stop_locked()
    old = s.proc
    assert s.restart_backend() is True
    assert s.stops == [] and s.restart_pending == "config"
    assert s.restart_backend(force=True) is True
    assert s.stops == [old] and s.restart_pending is None


def test_restart_of_an_idle_backend_stops_it_and_a_dormant_one_does_nothing():
    s = _session()
    old = s.proc
    assert s.restart_backend() is True and s.stops == [old]
    assert s.restart_backend() is False             # dormant now


# ---- the CLI's own turn, and the reaper -------------------------------------

def test_init_opens_the_cli_turn_and_result_closes_it():
    s = _session(alive=False)
    s._emit_context = lambda obj: None
    s._api_after_result = lambda obj: None
    s._notify_activity = lambda: None
    s._ui_attach_async = lambda: None
    seen = []
    real = s._broadcast

    def spy(obj, record=True):
        seen.append((obj.get("type"), s._cli_turn))
        real(obj, record=record)
    s._broadcast = spy
    proc = FakeProc(stdout=[
        json.dumps({"type": "system", "subtype": "init", "session_id": "abc"}) + "\n",
        json.dumps({"type": "assistant", "message": {"content": []}}) + "\n",
        json.dumps({"type": "result", "subtype": "success"}) + "\n",
    ])
    s.proc, s.alive = proc, True
    s._read_stdout(proc)
    assert seen == [("system", True), ("assistant", True), ("result", False)]
    assert s._turn_running() is False


def test_the_reaper_leaves_a_turn_the_cli_started_by_itself():
    s = _session(cli_turn=True)
    s.last_activity = time.time() - 3600            # as old as the previous result
    assert s.reap_if_idle(900) is False and s.stops == []
    s._cli_turn = False
    assert s.reap_if_idle(900) is True and len(s.stops) == 1


# ---- routes -----------------------------------------------------------------

@pytest.fixture
def chat():
    s = _session(busy=True, effort="low", answers=_live("max"))
    app._sessions[s.id] = s
    saved, app._save_meta = app._save_meta, lambda: None
    yield s
    app._save_meta = saved
    app._sessions.pop(s.id, None)


def test_effort_route_reports_a_live_switch(chat):
    j = client.post(f"/sessions/{chat.id}/effort", json={"effort": "max"}).get_json()
    assert j == {"ok": True, "effort": "max", "live": True, "deferred": False, "busy": True}
    assert chat.stops == []


def test_effort_route_reports_a_held_restart(chat):
    chat.answers = {}
    j = client.post(f"/sessions/{chat.id}/effort", json={"effort": "max"}).get_json()
    assert j == {"ok": True, "effort": "max", "live": False, "deferred": True, "busy": True}
    assert chat.stops == []


def test_effort_route_refuses_an_unknown_level(chat):
    r = client.post(f"/sessions/{chat.id}/effort", json={"effort": "ultra"})
    assert r.status_code == 400 and chat.calls == [] and chat.effort == "low"


def test_model_route_reports_a_held_restart(chat):
    j = client.post(f"/sessions/{chat.id}/model", json={"model": "fable"}).get_json()
    assert j == {"ok": True, "model": "fable", "live": False, "deferred": True}
    assert chat.stops == []


def test_restart_route_waits_for_the_turn_unless_forced(chat):
    chat.stop = lambda: chat._stop_locked()
    j = client.post(f"/sessions/{chat.id}/restart").get_json()
    assert j == {"ok": True, "stopped": False, "deferred": True} and chat.stops == []
    j = client.post(f"/sessions/{chat.id}/restart", json={"force": True}).get_json()
    assert j == {"ok": True, "stopped": True, "deferred": False} and len(chat.stops) == 1
