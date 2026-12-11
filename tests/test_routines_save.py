"""A save from the routine editor keeps the frontmatter keys that the editor does not show."""
# ruff: noqa: SLF001
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import app  # noqa: E402

client = app.app.test_client()

OLD = """---
name: "news-briefing"
description: "Writes today's note."
model: claude-opus-5-5[1m]
fallback_model: none
postcheck: news/bin/news-gate ensure
probe_hosts: api.anthropic.com
notes:
  - kept line
---

Old prompt.
"""


def _world(tmp_path, monkeypatch):
    sched = tmp_path / "scheduled-tasks"
    (sched / "news-briefing").mkdir(parents=True)
    (sched / "news-briefing" / "SKILL.md").write_text(OLD)
    calls = []
    monkeypatch.setattr(app, "SCHED_DIR", str(sched))
    monkeypatch.setattr(app, "ROUTINES_META", str(tmp_path / "meta"))
    monkeypatch.setattr(app, "LAUNCH_AGENTS", str(tmp_path / "LaunchAgents"))
    # No test may reach launchctl: the schedule step is a stub that records its call.
    monkeypatch.setattr(app, "_apply_schedule", lambda d, cron, enabled: (calls.append((d, cron, enabled)) or (True, None)))
    monkeypatch.setattr(app, "_launchctl", lambda args: (_ for _ in ()).throw(AssertionError("launchctl called from a test")))
    return sched / "news-briefing" / "SKILL.md", calls


def test_a_save_keeps_the_keys_that_the_runner_reads(tmp_path, monkeypatch):
    sk, calls = _world(tmp_path, monkeypatch)
    r = client.post("/routines/save", json={"dir": "news-briefing", "name": "news-briefing", "description": "New text: with a colon.",
                                            "prompt": "New prompt.", "cron": "", "enabled": False})
    assert r.status_code == 200 and r.get_json()["ok"] is True
    text = sk.read_text()
    head, body = text[3:].split("\n---", 1)
    assert "model: claude-opus-5-5[1m]" in head
    assert "fallback_model: none" in head
    assert "postcheck: news/bin/news-gate ensure" in head
    assert "probe_hosts: api.anthropic.com" in head
    assert "notes:\n  - kept line" in head, "an indented continuation line stays with its key"
    assert head.count("name:") == 1 and head.count("description:") == 1 and head.count("model:") == 2  # model + fallback_model
    assert 'description: "New text: with a colon."' in head
    assert body.strip() == "New prompt."
    assert calls == [("news-briefing", "", False)]
    assert not os.path.exists(str(sk) + ".tmp")


def test_a_new_routine_gets_only_the_editor_s_keys(tmp_path, monkeypatch):
    _sk, _calls = _world(tmp_path, monkeypatch)
    r = client.post("/routines/save", json={"name": "Fresh one", "description": "d", "prompt": "p", "cron": "", "enabled": False})
    assert r.get_json()["dir"] == "fresh-one"
    text = open(os.path.join(app.SCHED_DIR, "fresh-one", "SKILL.md")).read()
    assert text == '---\nname: "Fresh one"\ndescription: "d"\n---\n\np\n'


def test_other_keys_reader_skips_the_editor_s_own_keys_and_their_continuations():
    fm = 'name: "x"\ndescription: >\n  folded text\n  more text\nmodel: m\npostcheck: a b\n\nprobe_hosts: h\n'
    assert app._rt_other_keys(fm) == "postcheck: a b\nprobe_hosts: h\n"
    assert app._rt_other_keys("") == ""
