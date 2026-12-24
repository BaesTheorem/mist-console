"""The Sketch pane's server side: the store, the send route, the pen hub.

- A sketch in a send lands in the sketch store with its strokes file; MIST's
  copy of the message names both files; the chat text does not change.
- Images of the same send that are not sketches stay pastes.
- Request data never picks a file name, and stroke data is bounded.
- The hub fans one engine out to every page, answers a grab, drops a slow
  page's backlog, restarts a child that fell over, and stops an idle one.
- No line that reaches a page holds a network address or a serial number.
- No test starts the real engine (conftest sets MIST_SNPEN_DIR empty).
"""
# ruff: noqa: SLF001  (white-box tests of sketch.py and app.py internals)
import base64
import json
import os
import queue
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("MIST_CONSOLE_DATA_DIR", tempfile.mkdtemp(prefix="mist-sketch-test-"))
os.environ["MIST_SNPEN_DIR"] = ""

import pytest  # noqa: E402

import app  # noqa: E402  (needs the env vars above first)
import embeds  # noqa: E402
import sketch  # noqa: E402

client = app.app.test_client()
RAW_PNG = b"\x89PNG\r\n\x1a\n" + b"s" * 64
PNG = "data:image/png;base64," + base64.b64encode(RAW_PNG).decode()
FAKE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_snpen.py")
STROKES = [{"src": "pen", "pts": [[0.1, 0.2, 0.5, 0], [0.11, 0.21, 0.61, 8]]},
           {"src": "pointer", "pts": [[0.5, 0.5, 0.5, 900]]}]


class StubSession:
    def __init__(self):
        self.calls = []
        self.title = ""

    def maybe_auth_command(self, _text):
        return False

    def context_gate(self):
        return None

    def send(self, text, **kw):
        self.calls.append((text, kw))
        return True


@pytest.fixture
def sess(monkeypatch, tmp_path):
    s = StubSession()
    monkeypatch.setattr(app, "_PASTE_DIR", str(tmp_path / "pastes"))
    monkeypatch.setattr(sketch, "SKETCH_DIR", str(tmp_path / "sketches"))
    monkeypatch.setattr(app, "_sessions", {"s1": s})
    monkeypatch.setattr(app, "_touch", lambda _s: None)
    monkeypatch.setattr(app, "_save_meta", lambda: None)
    return s


# ---- the store and the send route ----------------------------------------------

def test_a_sketch_send_stores_the_picture_and_its_strokes(sess, tmp_path):
    body = {"text": "what is this?", "images": [PNG],
            "sketches": [{"i": 0, "strokes": STROKES, "page": {"aspect": 0.75, "w_mm": 157.25, "h_mm": 209.67},
                          "background": "none", "device": "Supernote A5 X"}]}
    j = client.post("/send/s1", json=body).get_json()
    assert j["ok"] and len(j["sketches"]) == 1 and sketch.ID_RE.match(j["sketches"][0])
    (text, kw), = sess.calls
    path, = kw["image_paths"]
    assert os.path.dirname(path) == str(tmp_path / "sketches") and path.endswith(j["sketches"][0] + ".png")
    with open(path, "rb") as f:
        assert f.read() == RAW_PNG
    rec = json.load(open(path[:-4] + ".strokes.json"))
    assert rec["format"] == "mist-sketch/1" and rec["id"] == j["sketches"][0]
    assert rec["strokes"] == [{"src": "pen", "pts": [[0.1, 0.2, 0.5, 0], [0.11, 0.21, 0.61, 8]]},
                              {"src": "pointer", "pts": [[0.5, 0.5, 0.5, 900]]}]
    assert rec["page"] == {"aspect": 0.75, "w_mm": 157.25, "h_mm": 209.67} and rec["device"] == "Supernote A5 X"
    # The chat text is what was typed. The file paths ride in the note, for MIST only.
    assert text == "what is this?" and "display" not in kw
    assert path in kw["note"] and path[:-4] + ".strokes.json" in kw["note"]
    assert not os.path.exists(str(tmp_path / "pastes"))          # nothing was saved as a paste


def test_a_sketch_only_send_titles_the_chat_sketch(sess):
    assert client.post("/send/s1", json={"images": [PNG], "sketches": [{"i": 0, "strokes": STROKES}]}).get_json()["ok"]
    assert sess.title == "Sketch" and sess.calls[0][0] == ""


def test_pastes_and_sketches_of_one_send_go_to_their_own_folders(sess, tmp_path):
    j = client.post("/send/s1", json={"text": "two", "images": [PNG, PNG, PNG],
                                      "sketches": [{"i": 1, "strokes": STROKES}]}).get_json()
    assert j["ok"] and len(j["sketches"]) == 1
    paths = sess.calls[0][1]["image_paths"]
    assert [os.path.basename(os.path.dirname(p)) for p in paths] == ["pastes", "sketches", "pastes"]
    assert sess.calls[0][1]["note"].count("[Sketch") == 1


def test_a_send_with_no_sketch_is_unchanged(sess):
    j = client.post("/send/s1", json={"text": "plain", "images": [PNG]}).get_json()
    assert j["ok"] and j["sketches"] is None
    assert sess.calls[0][1]["note"] is None


def test_the_legacy_image_field_shifts_the_sketch_index(sess):
    # `image` goes in front of `images`; "i" still counts inside `images`.
    client.post("/send/s1", json={"text": "x", "image": PNG, "images": [PNG],
                                  "sketches": [{"i": 0, "strokes": STROKES}]})
    paths = sess.calls[0][1]["image_paths"]
    assert [os.path.basename(os.path.dirname(p)) for p in paths] == ["pastes", "sketches"]


def test_a_bad_sketch_picture_refuses_the_send(sess, tmp_path):
    j = client.post("/send/s1", json={"text": "hi", "images": ["data:text/plain;base64,eA=="],
                                      "sketches": [{"i": 0, "strokes": STROKES}]}).get_json()
    assert j == {"ok": False, "error": "image"} and sess.calls == []
    assert not os.path.exists(str(tmp_path / "sketches"))


@pytest.mark.parametrize("field", [None, "x", [{"i": 5}], [{"i": -1}], [{"i": "0"}], [{"i": True}], [7], [{"strokes": []}]])
def test_a_sketch_field_that_names_no_image_is_ignored(sess, field):
    j = client.post("/send/s1", json={"text": "t", "images": [PNG], "sketches": field}).get_json()
    assert j["ok"] and j["sketches"] is None
    assert os.path.basename(os.path.dirname(sess.calls[0][1]["image_paths"][0])) == "pastes"


def test_request_data_never_reaches_a_file_name(sess, tmp_path):
    evil = {"i": 0, "id": "../../evil", "path": "/tmp/evil.png", "image": "../x.png", "strokes": STROKES,
            "device": "../../etc/passwd<script>"}
    client.post("/send/s1", json={"text": "t", "images": [PNG], "sketches": [evil]})
    names = sorted(os.listdir(tmp_path / "sketches"))
    assert len(names) == 2 and all(sketch.ID_RE.match(n.split(".")[0]) for n in names)
    rec = json.load(open(tmp_path / "sketches" / names[1]))
    assert rec["device"] == "....etcpasswdscript" and "path" not in rec and rec["image"] == names[0]


def test_stroke_data_is_bounded_and_shaped():
    assert sketch.clean_strokes("nope") == [] and sketch.clean_strokes([{"pts": "x"}, 3, None]) == []
    wild = [{"src": "<b>", "pts": [[9, -9, 7, -5], ["a", 1], [0.25], [float("nan"), 0.1], [0.3, 0.4]], "junk": 1}]
    assert sketch.clean_strokes(wild) == [{"src": "pointer", "pts": [[1.5, -0.5, 1.0, 0], [0.3, 0.4, 0.5, 0]]}]
    many = [{"src": "pen", "pts": [[0.1, 0.1, 0.5, 0]]}] * (sketch.MAX_STROKES + 50)
    assert len(sketch.clean_strokes(many)) == sketch.MAX_STROKES


def test_the_point_cap_holds_across_strokes(monkeypatch):
    monkeypatch.setattr(sketch, "MAX_POINTS", 25)
    out = sketch.clean_strokes([{"src": "pen", "pts": [[0.1, 0.1, 0.5, i] for i in range(10)]}] * 9)
    assert sum(len(s["pts"]) for s in out) == 25


def test_the_store_is_a_served_root_and_leaves_no_partial_files(tmp_path, monkeypatch):
    assert os.path.realpath(embeds.SKETCH_DIR) in embeds.ROOTS and sketch.SKETCH_DIR == embeds.SKETCH_DIR
    monkeypatch.setattr(sketch, "SKETCH_DIR", str(tmp_path))
    saved = sketch.store(RAW_PNG, "png", {"strokes": STROKES}, now=1_800_000_000)
    assert sketch.ID_RE.match(saved["id"]) and saved["strokes"] == 2
    assert sorted(os.listdir(tmp_path)) == [saved["id"] + ".png", saved["id"] + ".strokes.json"]


def test_a_stored_sketch_is_served_like_any_chat_image(sess, monkeypatch):
    monkeypatch.setattr(embeds, "ROOTS", [*embeds.ROOTS, os.path.realpath(sketch.SKETCH_DIR)])
    client.post("/send/s1", json={"images": [PNG], "sketches": [{"i": 0, "strokes": STROKES}]})
    path = sess.calls[0][1]["image_paths"][0]
    r = client.get("/file", query_string={"path": path})
    assert r.status_code == 200 and r.data == RAW_PNG and r.mimetype == "image/png"


# ---- the hub ---------------------------------------------------------------------

def take(q, kind, timeout=4.0):
    """The next line of `kind` from a subscriber queue; fails after `timeout`."""
    deadline = time.monotonic() + timeout
    seen = []
    while time.monotonic() < deadline:
        try:
            obj = q.get(timeout=0.05)
        except queue.Empty:
            continue
        seen.append(obj)
        if obj.get("k") == kind:
            return obj
    raise AssertionError(f"no {kind!r} line; got {seen}")


def wait_for(cond, timeout=4.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.02)
    return False


@pytest.fixture
def hub(tmp_path, monkeypatch):
    monkeypatch.setattr(sketch, "SKETCH_DIR", str(tmp_path / "sketches"))
    hubs = []

    def make(*flags):
        h = sketch.PenHub(argv=[sys.executable, FAKE, *flags])
        h.IDLE_STOP, h.RESTART_MIN, h.RESTART_MAX = 0.15, 0.05, 0.2
        hubs.append(h)
        return h
    yield make
    for h in hubs:
        h._subs.clear()
        h.stop()


def test_no_engine_is_reported_and_nothing_is_started():
    assert sketch.engine_dir() is None
    h = sketch.PenHub()
    q = h.subscribe()
    assert q.get_nowait() == {"k": "engine", "state": "missing"}
    assert h._proc is None and h.snapshot()["engine"] is False
    assert h.set_tablet(True) is False
    with pytest.raises(RuntimeError):
        h.grab()
    assert sketch.device_info(max_age=0) == {}


def test_one_engine_feeds_every_page_and_a_late_page_gets_the_state(hub):
    h = hub()
    a = h.subscribe()
    assert take(a, "hello")["model"] == "Supernote A5 X"
    pid = h._proc.pid
    assert h.command({"emit": [{"k": "d", "u": 0.1, "v": 0.2, "p": 0.5, "t": 0}, {"k": "u"}]})
    assert take(a, "d")["u"] == 0.1 and take(a, "u")
    b = h.subscribe()                                   # a second pane, later
    assert h._proc.pid == pid                           # the same child
    assert take(b, "engine")["state"] == "running" and take(b, "hello")["transport"] == "usb"
    h.command({"emit": [{"k": "h", "u": 0.3, "v": 0.3}]})
    assert take(a, "h") and take(b, "h")
    snap = h.snapshot()
    assert snap["linked"] and snap["link"] == "usb" and snap["subscribers"] == 2


def test_a_grab_returns_the_page_and_does_not_reach_the_other_pages(hub, tmp_path):
    h = hub()
    q = h.subscribe()
    take(q, "hello")
    data, info = h.grab()
    assert data.startswith(b"\x89PNG") and info["w"] == 1404
    assert os.listdir(tmp_path / "sketches") == []      # the temp file is gone
    h.command({"emit": [{"k": "l"}]})
    assert take(q, "l")                                  # and no "grabbed" line came first


def test_a_grab_that_fails_or_gets_no_answer_says_so(hub, tmp_path):
    h = hub()
    take(h.subscribe(), "hello")
    assert h.request({"grab": str(tmp_path / "x.png"), "fail": True})["detail"] == "RuntimeError: no device link"
    h.command({"silent": True})
    with pytest.raises(RuntimeError, match="did not answer"):
        h.grab(timeout=0.3)
    assert h._waiters == {} and os.listdir(tmp_path / "sketches") == []


def test_lines_for_a_page_carry_no_address_and_no_serial(hub):
    h = hub("--no-hello")
    line = take(h.subscribe(), "status")
    assert line["detail"] == "no answer from the device (the device)"
    assert "192.168" not in json.dumps(h.snapshot())


def test_a_slow_page_loses_hover_first_and_then_its_backlog(hub):
    h = hub()
    q = h.subscribe()
    take(q, "hello")
    h.QUEUE_MAX = 50                                     # the queue itself keeps its real bound
    slow = queue.Queue(maxsize=40)
    h._subs.append(slow)
    h.HOVER_SHED = 10
    for i in range(30):
        h._offer(slow, {"k": "h", "u": i})
    assert slow.qsize() == 11                            # hover stops once the backlog passes the mark
    for i in range(40):
        h._offer(slow, {"k": "m", "u": i})
    kinds = []
    while not slow.empty():
        kinds.append(slow.get_nowait().get("k"))
    assert kinds[0] == "lag" and "hello" in kinds and len(kinds) < 20


def test_the_child_stops_when_the_last_page_leaves_but_not_in_tablet_mode(hub):
    h = hub()
    q = h.subscribe()
    take(q, "hello")
    proc = h._proc
    assert h.set_tablet(True, "portrait") and take(q, "tablet")["on"] is True
    h.unsubscribe(q)
    time.sleep(0.5)
    assert proc.poll() is None                           # tablet mode holds the child
    assert h.set_tablet(False)
    assert wait_for(lambda: proc.poll() is not None)     # now nobody needs it
    assert h.snapshot()["running"] is False


def test_a_child_that_falls_over_is_started_again_while_a_page_listens(hub):
    h = hub()
    q = h.subscribe()
    take(q, "hello")
    first = h._proc.pid
    h.command({"crash": 3})
    assert take(q, "status")["state"] == "stopped"
    assert take(q, "hello") and h._proc.pid != first     # a new child, the same subscriber


def test_a_child_that_cannot_start_reports_its_reason_without_the_address(hub):
    h = hub("--die")
    line = take(h.subscribe(), "status")
    assert line["state"] == "stopped" and line["detail"] == "could not reach the device"


# ---- the routes ------------------------------------------------------------------

def test_status_route_with_no_engine():
    j = client.get("/sketch/status").get_json()
    assert j["engine"] is False and j["running"] is False and j["tablet"] == {"on": False} and j["local"] is True
    assert client.get("/sketch/status?device=1").get_json()["device"] == {}


def test_page_route_without_an_engine_is_a_503_with_a_reason():
    r = client.get("/sketch/page")
    assert r.status_code == 503 and "not installed" in r.get_json()["error"]


def test_routes_use_the_hub(hub, monkeypatch):
    h = hub()
    monkeypatch.setattr(sketch, "HUB", h)
    r = client.get("/sketch/stream", buffered=False)
    chunks = r.response
    assert next(chunks).startswith(b"retry:")
    batch = json.loads(next(chunks).decode().split("data: ", 1)[1])
    assert batch[0] == {"k": "engine", "state": "running"}
    page = client.get("/sketch/page")
    assert page.status_code == 200 and page.mimetype == "image/png" and page.headers["Cache-Control"] == "no-store"
    assert client.post("/sketch/tablet", json={"on": True, "orient": "portrait", "fit": "nope"}).get_json() == {"ok": True}
    assert wait_for(lambda: h.snapshot()["tablet"].get("on") is True)
    assert h.snapshot()["tablet"]["orient"] == "portrait"
    assert client.post("/sketch/tablet", json={"on": False}).get_json() == {"ok": True}
    r.close()
    assert wait_for(lambda: h.snapshot()["subscribers"] == 0)


def test_tablet_mode_is_refused_from_another_machine(hub, monkeypatch):
    h = hub()
    monkeypatch.setattr(sketch, "HUB", h)
    monkeypatch.setattr(app.remote, "is_local", lambda _req: False)
    monkeypatch.setattr(app.remote, "enabled", lambda: True)
    monkeypatch.setattr(app.remote, "authorized", lambda _req: True)
    r = client.post("/sketch/tablet", json={"on": True})
    assert r.status_code == 403 and h._proc is None


# ---- the page wiring ---------------------------------------------------------------

STATIC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static")


def _read(name):
    with open(os.path.join(STATIC, name), encoding="utf-8", errors="replace") as f:
        return f.read()


def test_the_page_loads_the_pane_after_the_script_it_calls_into():
    html = _read("index.html")
    assert 'id="sketchPane"' in html and 'id="sketchBtn"' in html
    assert html.index('src="app.js"') < html.index('src="sketch.js"')


def test_a_send_asks_the_pane_for_the_strokes_of_its_sketches():
    js = _read("app.js")
    assert "SKETCH.sendExtra(images)" in js
    # The pane answers with the field the send route reads.
    assert "{ sketches: out }" in _read("sketch.js")


def test_a_tap_on_the_toolbar_of_the_supernote_is_not_ink_in_the_pane():
    js = _read("sketch.js")
    down = js[js.index('case "d":'):js.index('case "m":')]
    # The engine marks a contact that starts on a control of the device's app.
    # The pane leaves the branch before it opens a stroke, so the tap draws nothing.
    assert "if (o.ui) {" in down
    marked = down[down.index("if (o.ui) {"):]
    assert marked.index("return;") < marked.index('begin("pen"')
    # With no open stroke, the moves of that contact only move the cursor.
    move = js[js.index('case "m":'):js.index('case "u":')]
    assert move.index("if (!st.pen)") < move.index("extend(st.pen")


def test_the_phone_gets_the_pane_from_the_chat_sheet_and_not_from_the_composer():
    css, js = _read("style.css"), _read("app.js")
    assert "#bookmarksBtn, #sketchBtn { display: none; }" in css
    assert 'R("draw", "Sketch", () => SKETCH.open()' in js
    # A stroke that starts at a screen edge must not open the chat list or the artifacts drawer.
    assert js.count("#sketchPane") >= 1 and "#sketchPane" in _read("artifacts.js")


def test_the_artifacts_drawer_takes_a_stored_sketch_and_no_other_user_image():
    import re
    m = re.search(r"const SKETCH_PATH = /(.+)/i;", _read("artifacts.js"))
    assert m
    pattern = re.compile(m.group(1).replace("\\/", "/"), re.I)
    stored = os.path.join("/x/data/sketches", sketch.new_id(1_800_000_000) + ".png")
    assert pattern.search(stored)
    assert not pattern.search("/x/tmp/images/paste-1766000000000-abc123.png")
    assert not pattern.search("/x/data/sketches/notes.png")
