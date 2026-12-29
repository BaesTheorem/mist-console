"""run-routine.sh and run-routine-catchup.sh, run against a planted tree.

Nothing here reaches the real CLI, the network, the real routine files or the
real notifier: HOME is a temp folder, the CLI is a script that follows a plan
file, and the network wait and the notifier are stubs that record their
arguments. ROUTINE_SCRIPTS_DIR points the tests at another copy of the two
scripts (default: the repo root).
"""

import os
import stat
import subprocess
import time
from pathlib import Path

import pytest

SCRIPTS = Path(os.environ.get("ROUTINE_SCRIPTS_DIR") or Path(__file__).resolve().parent.parent)
RUNNER = SCRIPTS / "run-routine.sh"
CATCHUP = SCRIPTS / "run-routine-catchup.sh"

FAKE_CLAUDE = """#!/bin/bash
# Follows plan.txt: one line for each call, "<rc> <seconds> <text>". The last line repeats.
here="$(cd "$(dirname "$0")" && pwd)"
n=$(( $(cat "$here/calls.count" 2>/dev/null || echo 0) + 1 ))
echo "$n" > "$here/calls.count"
printf '%s\\n' "$*" >> "$here/calls.args"
line="$(sed -n "${n}p" "$here/plan.txt")"
[ -n "$line" ] || line="$(tail -1 "$here/plan.txt")"
rc="${line%% *}"; rest="${line#* }"; secs="${rest%% *}"; text="${rest#* }"
[ "$secs" = "0" ] || sleep "$secs"
echo "$text"
exit "$rc"
"""

RECORDER = """#!/bin/bash
here="$(cd "$(dirname "$0")" && pwd)"
printf '%s\\n' "$*" >> "$here/$(basename "$0").args"
exit 0
"""


def script(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class Tree:
    def __init__(self, root: Path):
        self.root = root
        self.home = root / "home"
        self.sched = root / "sched"
        self.harness = root / "harness tree"          # a space, as in the real path
        self.stubs = root / "stubs"
        self.markers = root / "markers"
        for d in (self.home, self.sched, self.harness, self.stubs, self.markers):
            d.mkdir(parents=True)
        self.claude = script(self.stubs / "claude", FAKE_CLAUDE)
        self.net = script(self.stubs / "netwait", RECORDER)
        self.notify = script(self.stubs / "notify", RECORDER)
        self.plan("0 0 done")

    def plan(self, *lines: str):
        (self.stubs / "plan.txt").write_text("\n".join(lines) + "\n")

    def routine(self, name: str = "demo", frontmatter: str = "", body: str = "Do the work."):
        d = self.sched / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: test\n{frontmatter}---\n\n{body}\n")

    def postcheck(self, name: str, text: str) -> str:
        script(self.harness / "bin" / name, "#!/bin/bash\n" + text + "\n")
        return f"bin/{name}"

    def env(self, **extra: str) -> dict:
        e = {
            "HOME": str(self.home),
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "TMPDIR": str(self.root),
            "ROUTINE_SCHED_DIR": str(self.sched),
            "ROUTINE_HARNESS": str(self.harness),
            "ROUTINE_CLAUDE": str(self.claude),
            "ROUTINE_NET_WAIT": str(self.net),
            "ROUTINE_NOTIFY": str(self.notify),
            "ROUTINE_MARKER_DIR": str(self.markers),
        }
        e.update(extra)
        return e

    def run(self, name: str = "demo", **extra: str):
        return subprocess.run(["/bin/bash", str(RUNNER), name], env=self.env(**extra),
                              capture_output=True, text=True, timeout=60)

    def catchup(self, name: str = "demo", sched: str = "00:00", cutoff: str = "", **extra: str):
        args = ["/bin/bash", str(CATCHUP), name, sched] + ([cutoff] if cutoff else [])
        return subprocess.run(args, env=self.env(**extra), capture_output=True, text=True, timeout=60)

    def calls(self) -> int:
        f = self.stubs / "calls.count"
        return int(f.read_text()) if f.exists() else 0

    def recorded(self, stub: str) -> list[str]:
        f = self.stubs / f"{stub}.args"
        return f.read_text().splitlines() if f.exists() else []


@pytest.fixture
def tree(tmp_path):
    return Tree(tmp_path)


# ---- run-routine.sh -----------------------------------------------------------------

def test_plain_routine_runs_once_and_probes_both_hosts(tree):
    tree.routine()
    r = tree.run()
    assert r.returncode == 0, r.stdout + r.stderr
    assert tree.calls() == 1
    assert [a.split()[0] for a in tree.recorded("netwait")] == ["api.anthropic.com", "calendarmcp.googleapis.com"]
    assert "Do the work." in (tree.stubs / "calls.args").read_text()
    assert tree.recorded("notify") == []


def test_probe_hosts_key_replaces_the_default_and_drops_bad_values(tree):
    tree.routine(frontmatter="probe_hosts: api.anthropic.com, bad;host $(id)\n")
    r = tree.run()
    assert r.returncode == 0, r.stdout + r.stderr
    assert [a.split()[0] for a in tree.recorded("netwait")] == ["api.anthropic.com"]


def test_model_key_still_reaches_the_cli(tree):
    tree.routine(frontmatter="model: some-model[1m]\npostcheck: bin/ok\n")
    tree.postcheck("ok", "exit 0")
    assert tree.run().returncode == 0
    assert "--model some-model[1m]" in (tree.stubs / "calls.args").read_text()


def test_postcheck_pass_means_one_run(tree):
    tree.routine(frontmatter="postcheck: " + tree.postcheck("ok", "exit 0") + "\n")
    r = tree.run()
    assert r.returncode == 0
    assert tree.calls() == 1
    assert "rc=0" in r.stdout


def test_postcheck_gets_its_arguments_and_the_harness_cwd(tree):
    rel = tree.postcheck("args", 'printf "%s|%s|%s\\n" "$1" "$2" "$PWD" > "$(dirname "$0")/seen"; exit 0')
    tree.routine(frontmatter=f"postcheck: {rel} ensure --day=2026-01-02\n")
    assert tree.run().returncode == 0
    seen = (tree.harness / "bin" / "seen").read_text().strip().split("|")
    assert seen[:2] == ["ensure", "--day=2026-01-02"]
    assert os.path.realpath(seen[2]) == os.path.realpath(tree.harness)


def test_missing_output_runs_the_session_one_more_time(tree):
    # The postcheck fails until the session ran twice.
    rel = tree.postcheck("second", '[ "$(cat "' + str(tree.stubs) + '/calls.count")" -ge 2 ]')
    tree.routine(frontmatter=f"postcheck: {rel}\n")
    r = tree.run()
    assert r.returncode == 0, r.stdout
    assert tree.calls() == 2
    assert "output is missing" in r.stdout


def test_output_still_missing_is_incomplete_not_success(tree):
    tree.routine(frontmatter="postcheck: " + tree.postcheck("never", "exit 1") + "\n")
    r = tree.run(ROUTINE_SIGNAL_TRANSIENT="1")
    assert r.returncode == 75
    assert tree.calls() == 2            # one rerun, never an endless loop
    quiet = Tree(tree.root / "second")
    quiet.routine(frontmatter="postcheck: " + quiet.postcheck("never", "exit 1") + "\n")
    assert quiet.run().returncode == 0   # without a wrapper the job stays quiet


def test_postcheck_that_cannot_tell_does_not_rerun(tree):
    tree.routine(frontmatter="postcheck: " + tree.postcheck("offline", "exit 75") + "\n")
    r = tree.run(ROUTINE_SIGNAL_TRANSIENT="1")
    assert r.returncode == 75
    assert tree.calls() == 1


@pytest.mark.parametrize("value", [
    "bin/ok; touch {flag}",
    "bin/ok $(touch {flag})",
    "bin/ok `touch {flag}`",
    "bin/ok && touch {flag}",
    "bin/ok > {flag}",
])
def test_postcheck_is_not_shell_text(tree, value):
    flag = tree.root / "pwned"
    tree.postcheck("ok", "exit 1")       # would fail the run if it ran
    tree.routine(frontmatter="postcheck: " + value.format(flag=flag) + "\n")
    r = tree.run(ROUTINE_SIGNAL_TRANSIENT="1")
    assert not flag.exists()
    assert "postcheck refused" in r.stdout
    assert r.returncode == 0 and tree.calls() == 1


@pytest.mark.parametrize("value", ["/bin/echo hello", "../outside/tool", "bin/../../outside", "bin/absent"])
def test_postcheck_must_be_an_executable_inside_the_harness(tree, value):
    script(tree.root / "outside" / "tool", "#!/bin/bash\ntouch \"$(dirname \"$0\")/ran\"\n")
    tree.routine(frontmatter=f"postcheck: {value}\n")
    r = tree.run()
    assert "postcheck refused" in r.stdout
    assert not (tree.root / "outside" / "ran").exists()
    assert r.returncode == 0


def test_stopped_run_with_its_output_is_complete(tree):
    tree.plan("0 6 slow")
    tree.routine(frontmatter="postcheck: " + tree.postcheck("ok", "exit 0") + "\n")
    t0 = time.time()
    r = tree.run(ROUTINE_TIMEOUT_SEC="1")
    assert r.returncode == 0, r.stdout
    assert "in spite of the timeout" in r.stdout
    assert time.time() - t0 < 6
    assert tree.recorded("notify") == []


def test_stopped_run_without_its_output_keeps_the_timeout_code(tree):
    tree.plan("0 6 slow")
    tree.routine(frontmatter="postcheck: " + tree.postcheck("never", "exit 1") + "\n")
    r = tree.run(ROUTINE_TIMEOUT_SEC="1", ROUTINE_SIGNAL_TRANSIENT="1")
    assert r.returncode == 124
    assert len(tree.recorded("notify")) == 1 and "hung" in tree.recorded("notify")[0]


def test_connector_abort_still_wins_over_exit_zero(tree):
    tree.plan("0 0 ROUTINE_ABORT_CONNECTORS_MISSING")
    tree.routine(frontmatter="postcheck: " + tree.postcheck("ok", "exit 0") + "\n")
    r = tree.run(ROUTINE_SIGNAL_TRANSIENT="1", ROUTINE_MAX_ATTEMPTS="1")
    assert r.returncode == 75


# ---- run-routine-catchup.sh ---------------------------------------------------------

def stub_runner(tree: Tree, *codes: int) -> dict:
    """A runner that exits with the next code of the list on each call."""
    (tree.stubs / "runner.codes").write_text("\n".join(str(c) for c in codes) + "\n")
    script(tree.stubs / "runner", """#!/bin/bash
here="$(cd "$(dirname "$0")" && pwd)"
n=$(( $(cat "$here/runner.count" 2>/dev/null || echo 0) + 1 ))
echo "$n" > "$here/runner.count"
[ "$ROUTINE_SIGNAL_TRANSIENT" = "1" ] || exit 99
code="$(sed -n "${n}p" "$here/runner.codes")"
exit "${code:-0}"
""")
    return {"ROUTINE_RUNNER": str(tree.stubs / "runner")}


def runner_calls(tree: Tree) -> int:
    f = tree.stubs / "runner.count"
    return int(f.read_text()) if f.exists() else 0


def test_catchup_stamps_the_day_after_a_complete_run(tree):
    env = stub_runner(tree, 0)
    assert tree.catchup(**env).returncode == 0
    assert (tree.markers / "demo.lastrun").read_text().strip() == time.strftime("%Y-%m-%d")
    assert tree.catchup(**env).returncode == 0
    assert runner_calls(tree) == 1                       # second fire skips
    assert not (tree.markers / "demo.lock").exists()


def test_catchup_retries_an_incomplete_run_up_to_the_limit(tree):
    env = stub_runner(tree, 75, 75, 75, 0)
    for n in (1, 2, 3):
        r = tree.catchup(**env)
        assert r.returncode == 0
        assert not (tree.markers / "demo.lastrun").exists()
        assert runner_calls(tree) == n
    assert len(tree.recorded("notify")) == 1             # one banner, at the limit
    assert "3 attempts" in tree.recorded("notify")[0] and "--discord" in tree.recorded("notify")[0]
    r = tree.catchup(**env)                              # the fourth fire does not run
    assert runner_calls(tree) == 3 and "limit is 3" in r.stdout
    assert len(tree.recorded("notify")) == 1


def test_catchup_second_fire_can_finish_the_day(tree):
    env = stub_runner(tree, 75, 0)
    tree.catchup(**env)
    assert tree.catchup(**env).returncode == 0
    assert (tree.markers / "demo.lastrun").exists()
    assert tree.recorded("notify") == []


def test_catchup_stopped_run_is_retried_and_keeps_its_code(tree):
    env = stub_runner(tree, 124, 0)
    assert tree.catchup(**env).returncode == 124
    assert not (tree.markers / "demo.lastrun").exists()
    assert tree.catchup(**env).returncode == 0
    assert (tree.markers / "demo.lastrun").exists()


def test_catchup_real_failure_stamps_the_day(tree):
    env = stub_runner(tree, 78)
    assert tree.catchup(**env).returncode == 78
    assert (tree.markers / "demo.lastrun").exists()
    tree.catchup(**env)
    assert runner_calls(tree) == 1


def test_catchup_attempt_count_starts_again_each_day(tree):
    (tree.markers / "demo.attempts").write_text("2001-01-01 3\n")
    env = stub_runner(tree, 0)
    assert tree.catchup(**env).returncode == 0
    assert runner_calls(tree) == 1
    assert (tree.markers / "demo.attempts").read_text().split() == [time.strftime("%Y-%m-%d"), "1"]


def test_catchup_bad_attempt_file_does_not_block_the_run(tree):
    (tree.markers / "demo.attempts").write_text(time.strftime("%Y-%m-%d") + " many\n")
    env = stub_runner(tree, 0)
    assert tree.catchup(**env).returncode == 0
    assert runner_calls(tree) == 1


def test_catchup_live_lock_blocks_a_second_run(tree):
    env = stub_runner(tree, 0)
    (tree.markers / "demo.lock").mkdir()
    r = tree.catchup(**env)
    assert r.returncode == 0 and runner_calls(tree) == 0
    assert (tree.markers / "demo.lock").exists()          # not ours to remove
    assert not (tree.markers / "demo.attempts").exists()  # a skipped fire is not an attempt


def test_catchup_old_lock_with_a_live_pid_blocks_a_second_run(tree):
    """2026-12-19: the Mac slept through a news run, so it lasted 3 h of wall time. Age alone called the lock dead."""
    env = stub_runner(tree, 0)
    lock = tree.markers / "demo.lock"
    lock.mkdir()
    (lock / "pid").write_text(f"{os.getpid()}\n")
    old = time.time() - 3 * 3600
    os.utime(lock, (old, old))
    r = tree.catchup(**env)
    assert r.returncode == 0 and runner_calls(tree) == 0 and "holds the lock" in r.stdout
    assert (lock / "pid").exists()


def test_catchup_lock_with_a_dead_pid_is_reclaimed(tree):
    env = stub_runner(tree, 0)
    dead = subprocess.Popen(["true"])
    dead.wait()
    lock = tree.markers / "demo.lock"
    lock.mkdir()
    (lock / "pid").write_text(f"{dead.pid}\n")
    r = tree.catchup(**env)
    assert r.returncode == 0 and runner_calls(tree) == 1 and "reclaiming" in r.stdout
    assert not lock.exists()


def test_catchup_before_the_slot_and_after_the_cutoff_do_not_run(tree):
    env = stub_runner(tree, 0)
    hour = int(time.strftime("%H"))
    if hour < 23:
        tree.catchup(sched="23:59", **env)
        assert runner_calls(tree) == 0
    if hour >= 1:
        tree.catchup(sched="00:00", cutoff="00:01", **env)
        assert runner_calls(tree) == 0


# ---- run-routine-catchup.sh, weekly form ---------------------------------------------

def weekly(tree: Tree, days_back: int, grace_hours: int, sched: str = "00:00", **env: str):
    """A fire for a weekly slot whose weekday was `days_back` days ago."""
    weekday = (int(time.strftime("%w")) - days_back) % 7
    return tree.catchup(sched=sched, cutoff=f"weekly:{weekday}:{grace_hours}", **env)


def day(days_back: int) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(time.time() - days_back * 86400))


def test_weekly_runs_one_time_for_a_slot(tree):
    env = stub_runner(tree, 0)
    assert weekly(tree, 0, 30, **env).returncode == 0
    assert (tree.markers / "demo.lastrun").read_text().strip() == day(0)
    weekly(tree, 0, 30, **env)                           # a retry slot later the same day
    assert runner_calls(tree) == 1


def test_weekly_retries_an_incomplete_run_at_the_next_slot(tree):
    env = stub_runner(tree, 75, 0)                       # the network is down at the first slot
    assert weekly(tree, 0, 30, **env).returncode == 0
    assert not (tree.markers / "demo.lastrun").exists()
    weekly(tree, 0, 30, **env)
    assert runner_calls(tree) == 2 and (tree.markers / "demo.lastrun").exists()


def test_weekly_catches_up_on_the_next_day_inside_the_window(tree):
    env = stub_runner(tree, 0)
    weekly(tree, 1, 48, **env)                           # the slot was yesterday 00:00
    assert runner_calls(tree) == 1
    weekly(tree, 1, 48, **env)
    assert runner_calls(tree) == 1                       # the catch-up run covers the slot


def test_weekly_run_on_the_slot_day_blocks_the_next_day(tree):
    env = stub_runner(tree, 0)
    (tree.markers / "demo.lastrun").write_text(day(1) + "\n")
    weekly(tree, 1, 48, **env)
    assert runner_calls(tree) == 0
    assert tree.recorded("notify") == []


def test_weekly_run_before_the_slot_does_not_cover_it(tree):
    env = stub_runner(tree, 0)
    (tree.markers / "demo.lastrun").write_text(day(2) + "\n")   # a late run of the week before
    weekly(tree, 1, 48, **env)
    assert runner_calls(tree) == 1


def test_weekly_past_the_window_does_not_run_and_says_so_one_time(tree):
    env = stub_runner(tree, 0)
    weekly(tree, 2, 24, **env)                           # the slot was 2 days ago, the window is 24 h
    r = weekly(tree, 2, 24, **env)
    assert runner_calls(tree) == 0
    assert "older than 24 h" in r.stdout
    sent = tree.recorded("notify")
    assert len(sent) == 1 and "did not run for the week of " + day(2) in sent[0]
    assert "--discord" in sent[0]


def test_weekly_slot_later_today_means_the_slot_of_last_week(tree):
    if int(time.strftime("%H")) >= 23:
        pytest.skip("needs a time of day before 23:59")
    env = stub_runner(tree, 0)
    r = weekly(tree, 0, 30, sched="23:59", **env)        # 7 days and some hours ago
    assert runner_calls(tree) == 0
    assert day(7) in r.stdout


def test_weekly_bad_argument_is_refused(tree):
    env = stub_runner(tree, 0)
    r = tree.catchup(cutoff="weekly:7:30", **env)
    assert r.returncode == 2 and runner_calls(tree) == 0


def test_a_marker_that_is_not_a_date_does_not_block_the_run(tree):
    env = stub_runner(tree, 0)
    (tree.markers / "demo.lastrun").write_text("garbage\n")
    weekly(tree, 0, 30, **env)
    assert tree.catchup(name="demo2", **env).returncode == 0
    assert runner_calls(tree) == 2


def test_catchup_and_runner_together(tree):
    """The two real scripts in one chain: a session with no output, then one with it."""
    rel = tree.postcheck("second", '[ "$(cat "' + str(tree.stubs) + '/calls.count")" -ge 3 ]')
    tree.routine(frontmatter=f"postcheck: {rel}\nprobe_hosts: api.anthropic.com\n")
    env = {"ROUTINE_RUNNER": str(RUNNER)}
    assert tree.catchup(**env).returncode == 0            # two sessions, no output: incomplete
    assert tree.calls() == 2 and not (tree.markers / "demo.lastrun").exists()
    assert tree.catchup(**env).returncode == 0            # the next fire finishes
    assert tree.calls() == 3 and (tree.markers / "demo.lastrun").exists()
