"""The operations dashboard back end (ops.py), on a fake launchd and temp folders.

No test here talks to the real launchd, the real LaunchAgents folder, the real
notify policy or Discord: the runner is a model of launchctl, and every path
is under tmp_path. plutil is the one real program, because its verdict on a
plist is the thing under test.
"""
import json
import os
import subprocess
import sys
import time
from datetime import datetime

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ops  # noqa: E402

PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<!-- polls every half hour -- keep it cheap -->
	<key>Label</key>
	<string>%(label)s</string>
	<key>ProgramArguments</key>
	<array>
		<string>%(launcher)s</string>
		<string>/bin/bash</string>
		<string>%(script)s</string>
	</array>
	<key>AssociatedBundleIdentifiers</key>
	<string>com.exobrain.mist-console</string>
	<key>StartInterval</key>
	<integer>1800</integer>
	<key>StandardOutPath</key>
	<string>%(log)s</string>
</dict>
</plist>
"""


class Launchd:
    """What the tests need of launchctl, sysctl and the harness scripts."""

    def __init__(self):
        self.loaded = {}          # label -> pid or None
        self.status = {}
        self.disabled = set()
        self.calls = []
        self.history = {"labels": {}, "blank": "." * 48, "hours": 24, "bins": 48,
                        "coverage_start": time.time() - 86400}
        self.refuse_bootstrap = set()
        self.wake = time.time() - 86400
        self.dm = []

    def __call__(self, argv, timeout=15, input=None, env=None, binary=False):  # noqa: A002, ARG002
        def done(rc=0, out="", err=""):
            return subprocess.CompletedProcess(argv, rc, out.encode() if binary else out, err)
        if argv[0] == "/usr/bin/plutil":
            return subprocess.run(argv, capture_output=True, text=not binary, check=False)
        if argv[0] == "/usr/sbin/sysctl":
            return done(out="{ sec = %d, usec = 0 } x\n{ sec = %d, usec = 0 } y\n" % (self.wake, self.wake - 86400))
        if argv[0] == "/usr/bin/python3":
            if argv[1].endswith("launchd-history"):
                return done(out=json.dumps(self.history if argv[2] == "bins" else []))
            self.dm.append((argv[2:], input, (env or {}).get("DISCORD_SEND_SOURCE")))
            return done(out="token: set, channel: set")
        assert argv[0] == "/bin/launchctl", argv
        cmd, rest = argv[1], argv[2:]
        self.calls.append([cmd] + rest)
        label = rest[-1].split("/")[-1] if rest else ""
        if cmd == "list":
            rows = ["PID\tStatus\tLabel"] + ["%s\t%d\t%s" % (pid or "-", self.status.get(lab, 0), lab)
                                             for lab, pid in self.loaded.items()]
            return done(out="\n".join(rows) + "\n")
        if cmd == "print-disabled":
            return done(out="".join('\t"%s" => disabled\n' % lab for lab in self.disabled))
        if cmd == "print":
            return done(out="\tstate = running\n\truns = 3\n") if label in self.loaded else done(113, err="not found")
        if cmd == "bootout":
            return done() if self.loaded.pop(label, "x") != "x" else done(3, err="No such process")
        if cmd == "bootstrap":
            path = rest[-1]
            label = os.path.basename(path)[:-6]
            if label in self.disabled or label in self.refuse_bootstrap:
                return done(5, err="Bootstrap failed: 5: Input/output error")
            self.loaded[label] = None
            return done()
        if cmd == "enable":
            self.disabled.discard(label)
            return done()
        if cmd == "disable":
            self.disabled.add(label)
            return done()
        if cmd in ("kickstart", "kill"):
            return done() if label in self.loaded else done(113, err="not found")
        raise AssertionError("unexpected launchctl call: %r" % (argv,))


@pytest.fixture
def box(tmp_path):
    home, harness = tmp_path / "home", tmp_path / "harness"
    agents = home / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    (harness / "maintenance").mkdir(parents=True)
    (harness / "watchers" / "shoe").mkdir(parents=True)
    script = harness / "maintenance" / "job.sh"
    script.write_text("#!/bin/bash\n")
    launcher = home / ".local" / "bin" / "mist-launch"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("")
    fake = Launchd()
    o = ops.Ops(harness=str(harness), data_dir=str(tmp_path / "data"), home=str(home), runner=fake,
                policy_dir=str(tmp_path / "policy"), source_roots=[(str(harness), 4)],
                sleep=lambda _s: None, trash=str(tmp_path / "trash"), readonly=False)

    class Box:
        ops = o
        launchd = fake
        root = tmp_path

        @staticmethod
        def text(label, script_path=None, launcher_path=None):
            return PLIST % {"label": label, "launcher": launcher_path or str(launcher),
                            "script": script_path or str(script),
                            "log": str(home / "Library" / "Logs" / (label + ".log"))}

        @classmethod
        def job(cls, label, source="maintenance", installed=True, loaded=True, **kw):
            text = cls.text(label, **kw)
            if source:
                (harness / source / (label + ".plist")).write_text(text)
            if installed:
                (agents / (label + ".plist")).write_text(text)
            if loaded:
                fake.loaded[label] = None
            o.forget()
            return label

        @staticmethod
        def installed(label):
            return agents / (label + ".plist")

        @staticmethod
        def aged(label, seconds=2 * 86400):
            """Give the installed plist an old write time: the job was loaded long ago."""
            then = time.time() - seconds
            os.utime(agents / (label + ".plist"), (then, then))
            o.forget()

        @staticmethod
        def source(label, folder="maintenance"):
            return harness / folder / (label + ".plist")
    return Box


# ---- schedule math ------------------------------------------------------------

def ts(*a):
    return datetime(*a).timestamp()


def test_calendar_slots_give_the_previous_and_the_next_fire_time():
    daily = [{"Hour": 7, "Minute": 30}]
    assert ops.prev_fire(daily, ts(2026, 12, 10, 12, 0)) == ts(2026, 12, 10, 7, 30)
    assert ops.prev_fire(daily, ts(2026, 12, 10, 7, 0)) == ts(2026, 12, 9, 7, 30)
    assert ops.next_fire(daily, ts(2026, 12, 10, 12, 0)) == ts(2026, 12, 11, 7, 30)
    sunday = [{"Weekday": 0, "Hour": 16, "Minute": 0}]          # 2026-12-10 is a Thursday
    assert ops.prev_fire(sunday, ts(2026, 12, 10, 12, 0)) == ts(2026, 12, 6, 16, 0)
    assert ops.next_fire(sunday, ts(2026, 12, 10, 12, 0)) == ts(2026, 12, 13, 16, 0)
    assert ops.slots_of({"StartCalendarInterval": {"Weekday": 7, "Hour": 16}}) == [{"Weekday": 0, "Hour": 16}]
    monthly = [{"Day": 1, "Hour": 9, "Minute": 0}]
    assert ops.prev_fire(monthly, ts(2026, 12, 10, 12, 0)) == ts(2026, 12, 1, 9, 0)
    hourly = [{"Minute": 15}]
    assert ops.next_fire(hourly, ts(2026, 12, 10, 12, 20)) == ts(2026, 12, 10, 13, 15)


def test_cron_and_slots_translate_both_ways_where_a_cron_exists():
    slots = ops.cron_to_calendar("0 7,19 * * 1-5")
    assert len(slots) == 10 and ops.calendar_to_cron(slots) == "0 7,19 * * 1,2,3,4,5"
    assert ops.calendar_to_cron([{"Hour": 7, "Minute": 30}, {"Hour": 13, "Minute": 0}]) is None
    assert ops.parse_slots('[{"Hour": 7, "Minute": 30}, {"Hour": 13, "Minute": 0}]')[1] == {"Hour": 13, "Minute": 0}
    for bad in ('[{"Hour": 24}]', '[{"Sec": 1}]', "[]", "7 30", '{"Hour": true}'):
        with pytest.raises(ValueError):
            ops.parse_slots(bad)


def test_a_schedule_reads_as_words():
    def text(spec):
        return ops.describe_schedule(spec)["text"]
    assert text({"StartInterval": 900}) == "every 15 min"
    assert text({"StartInterval": 21600, "RunAtLoad": True}) == "every 6 h"
    assert text({"StartCalendarInterval": {"Hour": 7, "Minute": 5}}) == "daily 07:05"
    assert text({"StartCalendarInterval": ops.cron_to_calendar("0 9 * * 1-5")}) == "Mon-Fri 09:00"
    assert text({"StartCalendarInterval": {"Weekday": 0, "Hour": 16, "Minute": 0}}) == "Sun 16:00"
    assert text({"KeepAlive": True}) == "always on"
    assert text({"RunAtLoad": True}) == "at login"
    assert text({"WatchPaths": ["/x/inbox", "/x/other"]}) == "on change: inbox +1"
    assert ops.describe_schedule({"KeepAlive": {"SuccessfulExit": False}})["keep_alive_always"] is False


# ---- plist text ---------------------------------------------------------------

def test_a_comment_with_two_dashes_still_reads(box):
    path = box.installed(box.job("com.exobrain.dashes"))
    spec, err, text = ops.read_plist(str(path), box.launchd)
    assert err is None and spec["Label"] == "com.exobrain.dashes" and "-- keep it cheap" in text


def test_a_key_edit_leaves_the_comments_and_the_other_keys(box):
    text = box.text("com.exobrain.edit")
    out = ops.edit_top_key(text, "StartInterval", ops.value_xml(300))
    assert "<integer>300</integer>" in out and "<integer>1800</integer>" not in out
    assert "-- keep it cheap" in out and out.count("<key>") == text.count("<key>")
    gone = ops.edit_top_key(out, "StartInterval", None)
    assert "StartInterval" not in gone and "<integer>300</integer>" not in gone
    cal = ops.edit_top_key(gone, "StartCalendarInterval", ops.value_xml({"Hour": 7, "Minute": 0}))
    path = box.root / "edited.plist"
    path.write_text(cal)
    spec, err, _ = ops.read_plist(str(path), box.launchd)
    assert err is None and spec["StartCalendarInterval"] == {"Hour": 7, "Minute": 0}
    assert "StartInterval" not in spec and spec["StandardOutPath"].endswith("com.exobrain.edit.log")
    assert ops.edit_top_key(cal, "Nope", None) == cal


def test_a_nested_key_of_the_same_name_is_not_the_top_level_key():
    text = ("<plist><dict>\n\t<key>KeepAlive</key>\n\t<dict>\n\t\t<key>StartInterval</key>\n\t\t<true/>\n\t</dict>\n"
            "\t<key>StartInterval</key>\n\t<integer>60</integer>\n</dict></plist>\n")
    out = ops.edit_top_key(text, "StartInterval", ops.value_xml(90))
    assert "<key>StartInterval</key>\n\t\t<true/>" in out and "<integer>90</integer>" in out


# ---- inventory and judgment ---------------------------------------------------

def test_the_inventory_names_each_state(box):
    box.job("com.exobrain.idle")
    box.job("com.exobrain.busy")
    box.launchd.loaded["com.exobrain.busy"] = 4242
    box.job("com.exobrain.off", loaded=False)
    box.launchd.disabled.add("com.exobrain.off")
    box.job("com.exobrain.adrift", loaded=False)
    box.job("com.exobrain.shelf", installed=False, loaded=False)
    parked = box.ops.parked
    os.makedirs(parked)
    with open(os.path.join(parked, "com.exobrain.parked.plist"), "w") as f:
        f.write(box.text("com.exobrain.parked"))
    box.installed("com.vendor.empty").write_text('<plist version="1.0"><dict/></plist>')
    box.installed("com.exobrain.bad").write_text("<plist><dict><key>Label</key>")
    box.ops.forget()
    jobs = box.ops.inventory()
    got = {k: (v["state"], v["why"]) for k, v in jobs.items()}
    assert got == {
        "com.exobrain.idle": ("idle", ""), "com.exobrain.busy": ("running", ""),
        "com.exobrain.off": ("off", "disabled"), "com.exobrain.adrift": ("off", "not loaded"),
        "com.exobrain.shelf": ("off", "not installed"), "com.exobrain.parked": ("off", "parked"),
        "com.vendor.empty": ("off", "unusable plist"), "com.exobrain.bad": ("broken", "unreadable plist"),
    }
    doc = box.ops.overview()
    rows = {r["label"]: r for r in doc["jobs"]}
    assert doc["summary"]["total"] == 8 and doc["summary"]["installed"] == 6
    assert rows["com.exobrain.bad"]["health"] == "critical"
    assert rows["com.exobrain.adrift"]["health"] == "warning"        # it loads again at login
    assert rows["com.exobrain.off"]["health"] == "off" and rows["com.vendor.empty"]["health"] == "off"
    assert rows["com.vendor.empty"]["can"] == ["enable"] and "edit" in rows["com.exobrain.idle"]["can"]
    assert doc["jobs"][0]["label"] == "com.exobrain.bad"            # the worst row comes first


def judge(box, label, hist=None, wake_ago=86400.0, coverage_ago=86400.0, note=None, acted=0.0, read_ago=0.0):
    now = time.time()
    job = box.ops.inventory()[label]
    return box.ops.assess(job, hist, now, {"wake": now - wake_ago, "boot": now - 10 * 86400},
                          now - coverage_ago, note or {}, acted, now - read_ago)


def test_a_failed_last_run_is_serious_and_a_deferral_streak_is_a_warning(box):
    box.job("com.exobrain.j")
    now = time.time()
    ok = {"last": {"start": now - 60, "cls": "ok", "code": 0}, "runs": 40, "bad": 0}
    assert judge(box, "com.exobrain.j", ok) == ("good", [])
    health, why = judge(box, "com.exobrain.j", {"last": {"start": now - 60, "cls": "fail", "code": 2}, "streak": 3})
    assert health == "serious" and "exit 2 (3 in a row)" in why[0]["text"]
    assert judge(box, "com.exobrain.j", {"last": {"start": now - 60, "cls": "defer", "code": 75}, "streak": 2})[0] == "good"
    assert judge(box, "com.exobrain.j", {"last": {"start": now - 60, "cls": "defer", "code": 75}, "streak": 3})[0] == "warning"
    flaky = {"last": {"start": now - 60, "cls": "ok"}, "runs": 10, "bad": 4}
    assert judge(box, "com.exobrain.j", flaky)[0] == "warning"


def test_an_interval_job_is_late_only_after_enough_awake_time(box):
    box.job("com.exobrain.j")                               # every 1800 s
    now = time.time()
    stale = {"last": {"start": now - 3 * 3600, "cls": "ok"}}
    assert judge(box, "com.exobrain.j", stale)[0] == "good"                    # the plist is new: the count starts there
    box.aged("com.exobrain.j")
    health, why = judge(box, "com.exobrain.j", stale)
    assert health == "warning" and "No run for 3 h (expected every 30 min)" in why[0]["text"]
    assert judge(box, "com.exobrain.j", stale, wake_ago=600)[0] == "good"      # the Mac just woke
    assert judge(box, "com.exobrain.j", stale, acted=now - 60)[0] == "good"    # it was just enabled
    assert judge(box, "com.exobrain.j", None, coverage_ago=600)[0] == "good"   # no data yet
    assert judge(box, "com.exobrain.j", None)[0] == "warning"                  # a day of data, no run


def test_a_calendar_job_that_did_not_run_at_its_slot_is_flagged(box):
    label = box.job("com.exobrain.cal")
    now = time.time()
    slot = datetime.fromtimestamp(now - 3600)
    text = ops.edit_top_key(ops.edit_top_key(box.text(label), "StartInterval", None), "StartCalendarInterval",
                            ops.value_xml({"Hour": slot.hour, "Minute": slot.minute}))
    box.installed(label).write_text(text)
    box.source(label).write_text(text)
    box.ops.forget()
    assert judge(box, label, {"last": {"start": now - 30 * 3600, "cls": "ok"}})[0] == "good"   # installed after the slot
    box.aged(label)
    health, why = judge(box, label, {"last": {"start": now - 30 * 3600, "cls": "ok"}})
    assert health == "warning" and "Missed the" in why[0]["text"]
    assert judge(box, label, {"last": {"start": now - 3500, "cls": "ok"}})[0] == "good"
    assert judge(box, label, {"last": {"start": now - 30 * 3600, "cls": "ok"}}, wake_ago=120)[0] == "good"
    assert judge(box, label, None, coverage_ago=600)[0] == "good"   # the slot is older than the data


def test_no_job_is_late_for_the_time_the_run_store_did_not_read(box):
    """The store reads launchd's log at intervals. A run after the last read is
    not on record, so the rules must not count that time against a job."""
    label = box.job("com.exobrain.j")                       # every 1800 s: the limit is 1 h
    box.aged(label)
    now = time.time()
    ran = {"last": {"start": now - 4500, "cls": "ok"}}      # 75 min before now
    assert judge(box, label, ran)[0] == "warning"                           # the store read a moment ago
    assert judge(box, label, ran, read_ago=1800)[0] == "good"               # at the last read it was 45 min
    health, why = judge(box, label, {"last": {"start": now - 3 * 3600, "cls": "ok"}}, read_ago=1800)
    assert health == "warning" and "No run for 2.5 h" in why[0]["text"]     # late at the last read too

    cal = box.job("com.exobrain.cal")
    slot = datetime.fromtimestamp(now - 1200)               # a slot 20 min before now
    text = ops.edit_top_key(ops.edit_top_key(box.text(cal), "StartInterval", None), "StartCalendarInterval",
                            ops.value_xml({"Hour": slot.hour, "Minute": slot.minute}))
    box.installed(cal).write_text(text)
    box.source(cal).write_text(text)
    box.ops.forget()
    box.aged(cal)
    old = {"last": {"start": now - 30 * 3600, "cls": "ok"}}
    assert judge(box, cal, old)[0] == "warning"                             # the slot is 20 min old and read
    assert judge(box, cal, old, read_ago=1500)[0] == "good"                 # the last read was before the slot


def test_a_run_that_does_not_end_is_flagged_when_its_log_is_silent(box):
    label = box.job("com.exobrain.j")                       # every 1800 s
    box.launchd.loaded[label] = 4242                        # a live process
    box.aged(label)
    now = time.time()
    hung = {"last": {"start": now - 2 * 3600, "cls": "run"}}
    health, why = judge(box, label, hung)
    assert health == "warning" and "A run started 2 h ago and it is not complete (expected every 30 min)" in why[0]["text"]
    assert judge(box, label, {"last": {"start": now - 3000, "cls": "run"}})[0] == "good"   # 50 min: in the limit
    assert judge(box, label, hung, wake_ago=120)[0] == "good"                              # the Mac just woke
    log = box.root / "home" / "Library" / "Logs" / (label + ".log")
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("still at work\n")                       # a write to the log is a sign of life
    box.ops.forget()
    assert judge(box, label, hung)[0] == "good"


def test_a_missing_program_is_critical_and_a_dead_server_is_serious(box):
    box.job("com.exobrain.ghost", script_path="/nonexistent/ghost.sh")
    health, why = judge(box, "com.exobrain.ghost", {"last": {"start": time.time(), "cls": "ok"}})
    assert health == "critical" and "/nonexistent/ghost.sh" in why[0]["text"]
    label = box.job("com.exobrain.srv")
    text = ops.edit_top_key(ops.edit_top_key(box.text(label), "StartInterval", None), "KeepAlive", "<true/>")
    box.installed(label).write_text(text)
    assert judge(box, label)[0] == "serious"
    box.launchd.loaded[label] = 77
    assert judge(box, label)[0] == "good"


def test_a_stale_output_file_is_a_warning_even_when_the_job_is_green(box):
    box.job("com.exobrain.j")
    out = box.root / "dataset.json"
    out.write_text("{}")
    old = time.time() - 30 * 3600
    os.utime(out, (old, old))
    ok = {"last": {"start": time.time() - 60, "cls": "ok"}}
    note = {"freshness": {"path": str(out), "max_age_h": 24}}
    health, why = judge(box, "com.exobrain.j", ok, note=note)
    assert health == "warning" and "30 h old" in why[0]["text"]
    assert judge(box, "com.exobrain.j", ok, note={"freshness": {"path": str(out), "max_age_h": 48}})[0] == "good"
    assert judge(box, "com.exobrain.j", ok, note={"freshness": {"path": str(out) + ".no"}})[0] == "serious"


def test_lint_names_the_house_rules_a_job_breaks(box):
    box.job("com.exobrain.clean")
    box.job("com.exobrain.rough", source=None, launcher_path="/bin/echo")
    path = box.installed("com.exobrain.rough")
    text = path.read_text().replace("<key>AssociatedBundleIdentifiers</key>\n\t<string>com.exobrain.mist-console</string>\n", "")
    path.write_text(ops.edit_top_key(text, "KeepAlive", "<true/>"))
    box.source("com.exobrain.clean").write_text(box.text("com.exobrain.clean").replace("1800", "900"))
    box.ops.forget()
    rows = {r["label"]: [x["code"] for x in r["lint"]] for r in box.ops.overview()["jobs"]}
    assert rows["com.exobrain.clean"] == ["drift"]
    assert rows["com.exobrain.rough"] == ["no-launcher", "no-association", "no-source", "keepalive-no-reason"]
    box.ops.save_note("com.exobrain.rough", {"keepalive_reason": "serves the phone"})
    assert "keepalive-no-reason" not in [x["code"] for x in box.ops.detail("com.exobrain.rough")["lint"]]


def test_a_banner_is_counted_for_a_job_only_on_real_evidence():
    labels = {"com.exobrain.roster-watch", "com.mist.routine.morning-briefing", "com.exobrain.awair-co2-watcher"}
    assert ops.Ops.attribute({"job": "com.exobrain.roster-watch"}, labels) == "com.exobrain.roster-watch"
    assert ops.Ops.attribute({"origin": "routine morning-briefing"}, labels) == "com.mist.routine.morning-briefing"
    assert ops.Ops.attribute({"group": "roster-watch"}, labels) == "com.exobrain.roster-watch"
    assert ops.Ops.attribute({"group": "awair"}, labels) is None          # a near match is not evidence
    assert ops.Ops.attribute({"job": "com.exobrain.unknown"}, labels) is None


# ---- actions ------------------------------------------------------------------

def test_enable_installs_a_real_copy_and_clears_the_disabled_entry(box):
    label = box.job("com.exobrain.shelf", installed=False, loaded=False)
    box.launchd.disabled.add(label)
    assert box.ops.act(label, "enable")["ok"]
    path = box.installed(label)
    assert path.exists() and not path.is_symlink() and path.read_text() == box.source(label).read_text()
    cmds = [c[0] for c in box.launchd.calls if c[0] in ("enable", "bootstrap")]
    assert cmds == ["enable", "bootstrap"] and label in box.launchd.loaded


def test_disable_keeps_the_plist_and_uninstall_moves_it_to_the_trash(box):
    label = box.job("com.exobrain.j")
    assert box.ops.act(label, "disable")["ok"]
    assert label not in box.launchd.loaded and label in box.launchd.disabled and box.installed(label).exists()
    with pytest.raises(ops.OpsError):
        box.ops.act(label, "run")                             # not loaded: nothing to start
    assert box.ops.act(label, "uninstall")["ok"]
    assert not box.installed(label).exists() and (box.root / "trash" / (label + ".plist")).exists()
    assert label not in box.launchd.disabled and box.source(label).exists()
    assert box.ops.inventory()[label]["why"] == "not installed"


def test_delete_with_the_source_moves_a_watcher_folder_to_the_trash(box):
    label = box.job("com.exobrain.shoe-watch", source="watchers/shoe")
    (box.root / "harness" / "watchers" / "shoe" / "config.json").write_text('{"product": "shoe"}')
    box.ops.forget()
    assert box.ops.inventory()[label]["kind"] == "watcher"
    assert box.ops.set_expiry(label, "2027-01-31")["ok"]
    cfg = json.loads((box.root / "harness" / "watchers" / "shoe" / "config.json").read_text())
    assert cfg["expires_utc"].startswith("2027-01-31") and cfg["product"] == "shoe"
    assert box.ops.act(label, "delete", also_source=True)["ok"]
    assert not (box.root / "harness" / "watchers" / "shoe").exists()
    assert (box.root / "trash" / "shoe" / "config.json").exists() and label not in box.ops.inventory()


def test_delete_keeps_both_copies_in_the_trash_when_they_go_in_the_same_second(box):
    label = box.job("com.exobrain.j")
    box.installed(label).write_text(box.text(label).replace("<integer>1800</integer>", "<integer>900</integer>"))
    box.ops.forget()
    mine, repo = box.installed(label).read_text(), box.source(label).read_text()
    assert mine != repo                                       # the installed copy drifted from the source
    (box.root / "trash").mkdir(exist_ok=True)
    (box.root / "trash" / (label + ".plist")).write_text("an older delete")
    assert box.ops.act(label, "delete", also_source=True)["ok"]
    kept = sorted(f.read_text() for f in (box.root / "trash").iterdir())
    assert kept == sorted(["an older delete", mine, repo])     # three files, none written over


def test_a_job_that_is_not_ours_gets_no_plist_write_and_a_routine_stays_with_settings(box):
    box.job("us.vendor.updater", source=None)
    box.job("com.mist.routine.briefing", source=None)
    assert box.ops.act("us.vendor.updater", "disable")["ok"]
    for call in (lambda: box.ops.save_plist("us.vendor.updater", box.text("us.vendor.updater")),
                 lambda: box.ops.act("us.vendor.updater", "delete"),
                 lambda: box.ops.save_schedule("us.vendor.updater", "interval", 60),
                 lambda: box.ops.act("com.mist.routine.briefing", "disable"),
                 lambda: box.ops.save_plist("com.mist.routine.briefing", box.text("com.mist.routine.briefing")),
                 lambda: box.ops.act("../../etc/passwd", "run"),
                 lambda: box.ops.act("com.exobrain.nope", "run")):
        with pytest.raises(ops.OpsError):
            call()
    assert box.ops.act("com.mist.routine.briefing", "run")["ok"]


def test_a_plist_edit_writes_both_copies_keeps_a_backup_and_reloads(box):
    label = box.job("com.exobrain.j")
    new = box.text(label).replace("1800", "600")
    box.launchd.calls.clear()
    assert box.ops.save_plist(label, new)["message"] == "Saved and reloaded."
    assert box.installed(label).read_text() == new and box.source(label).read_text() == new
    assert [c[0] for c in box.launchd.calls if c[0] in ("bootout", "bootstrap")] == ["bootout", "bootstrap"]
    backups = os.listdir(os.path.join(box.ops.data, "backups", label))
    assert len(backups) == 2 and any("installed" in b for b in backups)
    for bad in (new.replace(label, "com.exobrain.other"), "<plist><dict>", "", new.replace("ProgramArguments", "Args")):
        with pytest.raises(ops.OpsError):
            box.ops.save_plist(label, bad)
    assert box.installed(label).read_text() == new


def test_a_plist_that_launchd_refuses_goes_back_to_the_previous_version(box):
    label = box.job("com.exobrain.j")
    before = box.installed(label).read_text()
    box.launchd.refuse_bootstrap.add(label)
    with pytest.raises(ops.OpsError) as err:
        box.ops.save_plist(label, before.replace("1800", "600"))
    assert "previous version is back" in str(err.value)
    assert box.installed(label).read_text() == before and box.source(label).read_text() == before


def test_a_schedule_edit_changes_only_the_schedule(box):
    label = box.job("com.exobrain.j")
    assert box.ops.save_schedule(label, "calendar", "30 7 * * 1-5")["ok"]
    text = box.installed(label).read_text()
    spec, err, _ = ops.read_plist(str(box.installed(label)), box.launchd)
    assert err is None and "StartInterval" not in spec and len(spec["StartCalendarInterval"]) == 5
    assert "-- keep it cheap" in text and spec["StandardOutPath"].endswith(label + ".log")
    assert box.ops.save_schedule(label, "interval", 900)["ok"]
    spec, _, _ = ops.read_plist(str(box.installed(label)), box.launchd)
    assert spec["StartInterval"] == 900 and "StartCalendarInterval" not in spec
    assert box.ops.preview_schedule("calendar", "0 7 * * *")["text"] == "daily 07:00"
    for kind, value in (("interval", 5), ("interval", "soon"), ("calendar", "61 7 * * *"), ("weekly", 1)):
        with pytest.raises(ops.OpsError):
            box.ops.save_schedule(label, kind, value)


# ---- Discord policy -----------------------------------------------------------

def test_the_policy_file_holds_only_what_differs_from_the_default(box):
    o = box.ops
    assert o.policy()["discord"] == {"enabled": True, "sources": {},
                                     "quiet": {"enabled": False, "start": "23:00", "end": "07:00"}}
    o.set_policy({"source": {"id": "com.exobrain.loud", "send": False}})
    until = int(time.time()) + 3600
    o.set_policy({"source": {"id": "com.exobrain.loud", "mute_until": until}})
    o.set_policy({"quiet": {"enabled": True, "start": "22:30"}, "enabled": False})
    saved = json.loads((box.root / "policy" / "policy.json").read_text())["discord"]
    assert saved["sources"] == {"com.exobrain.loud": {"send": False, "mute_until": until}}
    assert saved["quiet"] == {"enabled": True, "start": "22:30", "end": "07:00"} and saved["enabled"] is False
    assert o.source_rule(o.policy(), "com.exobrain.loud") == {"send": False, "mute_until": until}
    o.set_policy({"source": {"id": "com.exobrain.loud", "send": True, "mute_until": None}})
    assert json.loads((box.root / "policy" / "policy.json").read_text())["discord"]["sources"] == {}
    for bad in ({"quiet": {"start": "25:00"}}, {"source": {"id": "../x", "send": False}},
                {"source": {"id": "ok", "mute_until": 5}}):
        with pytest.raises(ops.OpsError):
            o.set_policy(bad)


def test_the_discord_document_counts_sends_and_blocks_for_each_source(box, monkeypatch):
    label = box.job("com.exobrain.loud")
    now = time.time()
    ledger = box.root / "ledger.jsonl"
    rows = [{"ts": now - 60, "source": label, "action": "sent", "text": "a"},
            {"ts": now - 50, "source": label, "action": "off", "text": "b"},
            {"ts": now - 40, "source": "console", "action": "sent", "text": "c"},
            {"ts": now - 9 * 86400, "source": label, "action": "sent", "text": "old"}]
    ledger.write_text("".join(json.dumps(r) + "\n" for r in rows))
    monkeypatch.setattr(box.ops, "ledger_path", str(ledger))
    banners = box.root / "banners.jsonl"
    banners.write_text(json.dumps({"ts": str(now - 30), "job": label, "title": "t", "body": "b"}) + "\n"
                       + json.dumps({"ts": str(now - 30), "title": "x", "body": "y", "link": "console:s1"}) + "\n")
    monkeypatch.setattr(box.ops, "banner_log", str(banners))
    doc = box.ops.discord()
    src = {s["id"]: s for s in doc["sources"]}
    assert (src[label]["sent7"], src[label]["blocked7"], src[label]["banners7"]) == (1, 1, 1)
    assert src["console"]["sent7"] == 1 and src["console"]["is_job"] is False
    assert doc["unattributed"] == [("chat sessions", 1)] and doc["check"]["configured"] is True
    assert [h["text"] for h in doc["history"]][:2] == ["old", "c"] or doc["history"][0]["text"] == "c"
    row = next(r for r in box.ops.overview()["jobs"] if r["label"] == label)
    assert row["alerts7"] == 1 and row["dm"]["sent7"] == 1 and row["dm"]["blocked7"] == 1
    assert box.ops.held_action("send")["ok"] and box.launchd.dm[-1][0] == ["--flush-now"]
    assert box.ops.discord_test()["ok"] and box.launchd.dm[-1][2] == "ops-dashboard-test"


def test_the_detail_lists_the_newest_banners_and_gives_the_count_of_all(box, monkeypatch):
    label = box.job("com.exobrain.loud")
    now = time.time()
    banners = box.root / "banners.jsonl"
    banners.write_text("".join(json.dumps({"ts": str(now - 1000 + i), "job": label, "title": "b%d" % i}) + "\n"
                               for i in range(ops.DETAIL_ROWS + 10)))
    monkeypatch.setattr(box.ops, "banner_log", str(banners))
    box.ops.forget()
    doc = box.ops.detail(label)
    assert len(doc["banners"]) == ops.DETAIL_ROWS and doc["banners_total"] == ops.DETAIL_ROWS + 10
    assert doc["banners"][0]["title"] == "b%d" % (ops.DETAIL_ROWS + 9)      # newest first
    assert (len(doc["sends"]), doc["sends_total"]) == (0, 0)


def test_a_tap_counts_only_for_the_banner_whose_id_the_notifier_logged(box, monkeypatch):
    label = box.job("com.exobrain.loud")
    now = time.time()
    banners = box.root / "banners.jsonl"
    banners.write_text("".join(json.dumps(r) + "\n" for r in [
        {"ts": str(now - 300), "job": label, "title": "one", "nid": "1700000001-11-22"},
        {"ts": str(now - 200), "job": label, "title": "two", "nid": "1700000002-11-22"},
        {"ts": str(now - 100), "job": label, "title": "three"}]))
    monkeypatch.setattr(box.ops, "banner_log", str(banners))
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now - 150))
    log = box.root / "notifier.log"
    log.write_text("".join("[%s] %s\n" % (stamp, line) for line in [
        "response: com.apple.UNNotificationDefaultActionIdentifier",
        "target: console:notif.1700000002-11-22",
        "target: console:s12",                                      # a banner from a chat: no banner id
        "target: https://example.com/notif.1700000001-11-22",       # some other link that an action opened
        "post=1700000001-11-22 authorized (status 1)"]))            # a post is not a click
    monkeypatch.setattr(box.ops, "notifier_log", str(log))
    box.ops.forget()
    row = next(r for r in box.ops.overview()["jobs"] if r["label"] == label)
    assert (row["alerts7"], row["taps7"]) == (3, 1)
    assert [b["tapped"] for b in box.ops.detail(label)["banners"]] == [False, True, False]   # newest first
    src = {s["id"]: s for s in box.ops.discord()["sources"]}
    assert (src[label]["banners7"], src[label]["taps7"]) == (3, 1)
    monkeypatch.setattr(box.ops, "notifier_log", str(box.root / "absent.log"))
    box.ops.forget()
    assert next(r for r in box.ops.overview()["jobs"] if r["label"] == label)["taps7"] == 0   # no log: no taps, no error


# ---- routes -------------------------------------------------------------------

def test_the_routes_answer_json_and_turn_a_refusal_into_a_status(box):
    import flask
    app = flask.Flask(__name__)
    ops.register(app, box.ops)
    label = box.job("com.exobrain.j")
    c = app.test_client()
    doc = c.get("/ops/api/overview").get_json()
    assert doc["ok"] and [r["label"] for r in doc["jobs"]] == [label]
    assert c.get("/ops/api/job/" + label).get_json()["text"].startswith("<?xml")
    assert c.get("/ops/api/job/com.exobrain.nope").status_code == 404
    r = c.post("/ops/api/job/%s/action" % label, json={"action": "explode"})
    assert r.status_code == 400 and r.get_json()["ok"] is False
    assert c.post("/ops/api/job/%s/action" % label, json={"action": "run"}).get_json()["ok"]
    r = c.post("/ops/api/schedule/preview", json={"kind": "calendar", "value": "0 9 * * 1"})
    assert r.get_json()["text"] == "Mon 09:00" and len(r.get_json()["upcoming"]) == 3
    assert c.post("/ops/api/discord/policy", json={"enabled": False}).get_json()["discord"]["enabled"] is False
    assert ops.DATA_DIR == os.path.dirname(box.ops.data)
    # A form post (what another page can send with no preflight) reaches no action.
    r = c.post("/ops/api/job/%s/action" % label, data='{"action": "run"}', content_type="text/plain")
    assert r.status_code == 415
    assert c.post("/ops/api/discord/test", data="", content_type="text/plain").status_code == 415


def test_a_read_only_instance_reads_the_machine_and_refuses_each_change(box, monkeypatch):
    label = box.job("com.exobrain.j")
    before, sends = len(box.launchd.calls), len(box.launchd.dm)
    box.ops.readonly = True
    assert box.ops.overview()["jobs"][0]["label"] == label           # reads still work
    assert box.ops.detail(label)["label"] == label
    for change in (lambda: box.ops.act(label, "run"), lambda: box.ops.act(label, "delete", True),
                   lambda: box.ops.save_plist(label, box.text(label)),
                   lambda: box.ops.save_schedule(label, "interval", 600),
                   lambda: box.ops.save_note(label, {"note": "x"}),
                   lambda: box.ops.set_expiry(label, "2027-01-01"),
                   lambda: box.ops.set_policy({"enabled": False}),
                   lambda: box.ops.held_action("discard"), box.ops.discord_test):
        with pytest.raises(ops.OpsError) as e:
            change()
        assert e.value.status == 403
    assert box.installed(label).exists() and label in box.launchd.loaded
    assert not os.path.exists(os.path.join(box.ops.policy_dir, "policy.json"))
    changing = ("bootout", "bootstrap", "kickstart", "enable", "disable", "kill")
    assert [c for c in box.launchd.calls[before:] if c[0] in changing] == []
    assert len(box.launchd.dm) == sends                              # no call to discord-dm
    # The environment switch is what tests/conftest.py sets for an app under test.
    monkeypatch.setenv("MIST_OPS_READONLY", "1")
    assert ops.Ops(harness=str(box.root), data_dir=str(box.root / "d2")).readonly is True
    monkeypatch.delenv("MIST_OPS_READONLY")
    assert ops.Ops(harness=str(box.root), data_dir=str(box.root / "d3")).readonly is False
