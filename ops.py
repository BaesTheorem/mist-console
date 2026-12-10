"""ops: back end of the operations dashboard (launchd jobs and Discord alerts).

The dashboard page (static/ops.html) reads one overview document for the job
table and one detail document for each job, and it posts actions. This module
builds those documents from primary sources each time:

- launchd itself: `launchctl list`, `launchctl print`, `launchctl print-disabled`
- the installed plists in ~/Library/LaunchAgents and their sources in the repos
- the run history that the harness records from launchd's own log
  (bin/launchd-history, fed every 15 minutes by com.exobrain.ops-tick)
- the banner history (notifications-history.jsonl), the Discord send ledger
  (discord-dm.jsonl), and the notify policy that bin/discord-dm obeys

INVARIANTS
- Text from a plist, a log, or an alert is data. It leaves this module only as
  a JSON string, and the page shows it with textContent.
- An action runs only for a label that passes LABEL_RE and that the inventory
  knows. A job that is not ours gets enable, disable, run and stop, and nothing
  that writes its plist.
- A plist edit leaves the new valid file or the previous file, never a partial
  one: lint a temporary file, back up, rename, reload, restore on failure.
- Removal moves a file to the Trash. Nothing here unlinks or rmtrees user data.
- A job that holds this server's own process is never stopped from here.
"""
from __future__ import annotations

import itertools
import json
import os
import plistlib
import re
import shutil
import stat
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone

HOME = os.path.expanduser("~")
DATA_DIR = None                      # set by register(); the test tripwire reads it
OURS = ("com.exobrain.", "com.mist.", "com.alexhedtke.", "com.baestheorem.",
        "com.nightwatch.", "com.trawl.")
LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,127}$")
SOURCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._:-]{0,127}$")
ASSOC = "com.exobrain.mist-console"
ROUTINE_PREFIX = "com.mist.routine."
INTERPRETERS = {"bash", "sh", "zsh", "node", "ruby", "perl", "osascript", "env",
                "caffeinate", "nice", "uv", "arch"}
WALK_SKIP = {".git", "node_modules", ".venv", "venv", "build", "dist", "Pods", ".build",
             "DerivedData", "vendor", "__pycache__", "examples", "templates", "site-packages"}
PLIST_NAME = re.compile(r"^(com|org|net|io|us|dev|app)\.[A-Za-z0-9._-]+\.plist$")
LEVELS = {"off": -1, "good": 0, "warning": 1, "serious": 2, "critical": 3}
LOUD_PER_WEEK = 25                   # banners in 7 days that put a job in the Loud lane
DETAIL_ROWS = 60                     # banners, and Discord sends, in the detail pane
CAL_GRACE = 600                      # seconds a calendar slot can be overdue
PLIST_MAX = 200_000
# Jobs that never send to Discord, by a standing decision. The switch has no effect on them.
DISCORD_EXEMPT = {
    "com.exobrain.mem-watchdog": "Banner only by design (standing exception, 2026-10-12).",
}
DAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]


# ---- cron and calendar math ---------------------------------------------------

def _cron_field(expr, lo, hi):
    """Expand one cron field (supports *, n, a-b, a,b, */step, a-b/step)."""
    vals = set()
    weekday = (lo, hi) == (0, 6)
    for part in expr.split(","):
        step = 1
        rng = part
        if "/" in part:
            rng, s = part.split("/", 1)
            step = int(s)
        if rng.strip() == "*":
            a, b = lo, hi
        elif "-" in rng:
            a, b = rng.split("-", 1)
            a, b = int(a), int(b)
        else:
            a = b = int(rng)
        for v in range(a, b + 1, step):
            if weekday:
                v %= 7   # standard cron allows 7 for Sunday; "0 9 * * 7" is valid
            if lo <= v <= hi:
                vals.add(v)
    return sorted(vals)


def cron_to_calendar(cron):
    """Translate a 5-field cron to launchd StartCalendarInterval dict(s).
    Raises ValueError on a bad or too-granular expression."""
    f = (cron or "").split()
    if len(f) != 5:
        raise ValueError("Schedule must be a 5-field cron: minute hour day month weekday")
    specs = [("Minute", f[0], 0, 59), ("Hour", f[1], 0, 23),
             ("Day", f[2], 1, 31), ("Month", f[3], 1, 12), ("Weekday", f[4], 0, 6)]
    axes = []
    for key, expr, lo, hi in specs:
        if expr.strip() == "*":
            axes.append([(key, None)])
        else:
            try:
                axes.append([(key, v) for v in _cron_field(expr, lo, hi)])
            except ValueError as err:
                raise ValueError("Could not parse cron field %r" % expr) from err
    out = []
    for combo in itertools.product(*axes):
        d = {k: v for (k, v) in combo if v is not None}
        if d:
            out.append(d)
    if not out:
        raise ValueError("Schedule is too frequent to represent (pin a minute or hour)")
    if len(out) > 200:
        raise ValueError("Schedule expands to %d run times, and the limit is 200" % len(out))
    return out


CAL_KEYS = ("Minute", "Hour", "Day", "Month", "Weekday")
CAL_RANGE = {"Minute": (0, 59), "Hour": (0, 23), "Day": (1, 31), "Month": (1, 12), "Weekday": (0, 7)}


def calendar_to_cron(slots):
    """The 5-field cron that equals these slots, or None when no cron does."""
    if not slots:
        return None
    sets = []
    for k in CAL_KEYS:
        have = [k in s for s in slots]
        if any(have) and not all(have):
            return None
        sets.append(sorted({s[k] for s in slots}) if all(have) else None)
    if all(v is None for v in sets):
        return None
    axes = [v if v is not None else [None] for v in sets]
    if {tuple(c) for c in itertools.product(*axes)} != {tuple(s.get(k) for k in CAL_KEYS) for s in slots}:
        return None
    return " ".join("*" if v is None else ",".join(str(x) for x in v) for v in sets)


def slots_of(spec):
    """StartCalendarInterval as a list of dicts with only the calendar keys."""
    v = spec.get("StartCalendarInterval")
    if isinstance(v, dict):
        v = [v]
    if not isinstance(v, list):
        return []
    out = []
    for d in v:
        if isinstance(d, dict):
            s = {}
            for k in CAL_KEYS:
                if isinstance(d.get(k), int) and not isinstance(d.get(k), bool):
                    s[k] = d[k] % 7 if k == "Weekday" else d[k]
            out.append(s)
    return out


def parse_slots(text):
    """Read what the schedule editor sends: a 5-field cron or JSON slots."""
    text = (text or "").strip()
    if not text:
        raise ValueError("Give a cron line or a JSON list of calendar slots")
    if text[0] in "[{":
        try:
            v = json.loads(text)
        except ValueError as err:
            raise ValueError("The JSON does not parse: %s" % err) from err
        if isinstance(v, dict):
            v = [v]
        if not isinstance(v, list) or not v:
            raise ValueError("Give at least one slot")
        out = []
        for d in v:
            if not isinstance(d, dict):
                raise ValueError("Each slot is an object such as {\"Hour\": 7, \"Minute\": 0}")
            s = {}
            for k, val in d.items():
                if k not in CAL_RANGE:
                    raise ValueError("Unknown key %r (use Minute, Hour, Day, Month, Weekday)" % k)
                lo, hi = CAL_RANGE[k]
                if not isinstance(val, int) or isinstance(val, bool) or not lo <= val <= hi:
                    raise ValueError("%s must be a whole number from %d to %d" % (k, lo, hi))
                s[k] = val % 7 if k == "Weekday" else val
            out.append(s)
        if len(out) > 200:
            raise ValueError("More than 200 slots")
        return out
    return cron_to_calendar(text)


def _day_matches(s, d):
    if "Month" in s and s["Month"] != d.month:
        return False
    wd = (d.weekday() + 1) % 7            # launchd: 0 = Sunday
    has_day, has_wd = "Day" in s, "Weekday" in s
    if has_day and has_wd:                # launchd, like cron: either one
        return s["Day"] == d.day or s["Weekday"] == wd
    if has_day:
        return s["Day"] == d.day
    if has_wd:
        return s["Weekday"] == wd
    return True


def _day_times(s):
    hours = [s["Hour"]] if "Hour" in s else list(range(24))
    mins = [s["Minute"]] if "Minute" in s else list(range(60))
    return hours, mins


def prev_fire(slots, now):
    """The latest scheduled time at or before `now` (epoch seconds), or None."""
    t = datetime.fromtimestamp(now)
    best = None
    for s in slots:
        hours, mins = _day_times(s)
        for back in range(0, 400):
            d = (t - timedelta(days=back)).date()
            if not _day_matches(s, d):
                continue
            cand = None
            for h in reversed(hours):
                for m in reversed(mins):
                    c = datetime(d.year, d.month, d.day, h, m)
                    if c <= t:
                        cand = c
                        break
                if cand:
                    break
            if cand:
                ts = cand.timestamp()
                if best is None or ts > best:
                    best = ts
                break
    return best


def next_fire(slots, now):
    """The first scheduled time after `now` (epoch seconds), or None."""
    t = datetime.fromtimestamp(now)
    best = None
    for s in slots:
        hours, mins = _day_times(s)
        for fwd in range(0, 400):
            d = (t + timedelta(days=fwd)).date()
            if not _day_matches(s, d):
                continue
            cand = None
            for h in hours:
                for m in mins:
                    c = datetime(d.year, d.month, d.day, h, m)
                    if c > t:
                        cand = c
                        break
                if cand:
                    break
            if cand:
                ts = cand.timestamp()
                if best is None or ts < best:
                    best = ts
                break
    return best


def _free_name(folder, base):
    """A path in `folder` that no file has: the name, then the name with the
    time, then with a count. Two files of one name that go there in the same
    second (the installed plist and its source) thus both stay."""
    dst = os.path.join(folder, base)
    if not os.path.lexists(dst):
        return dst
    stem, ext = os.path.splitext(base)
    stamp = time.strftime("%Y-%m-%d %H.%M.%S")
    n = 1
    while True:
        dst = os.path.join(folder, "%s %s%s%s" % (stem, stamp, "" if n == 1 else " %d" % n, ext))
        if not os.path.lexists(dst):
            return dst
        n += 1


def _span(n):
    """A duration in words: 900 -> '15 min'."""
    n = int(n)
    if n >= 86400 and n % 86400 == 0:
        return "%d d" % (n // 86400)
    if n >= 3600 and n % 3600 == 0:
        return "%d h" % (n // 3600)
    if n >= 3600:
        return "%.1f h" % (n / 3600.0)
    if n >= 60 and n % 60 == 0:
        return "%d min" % (n // 60)
    if n >= 120:
        return "%.1f min" % (n / 60.0)
    return "%d s" % n


def _days_text(wd):
    order = [1, 2, 3, 4, 5, 6, 0]         # Monday first
    have = [d for d in order if d in wd]
    if len(have) == 7:
        return "daily"
    idx = [order.index(d) for d in have]
    if len(have) >= 3 and idx == list(range(idx[0], idx[0] + len(idx))):
        return "%s-%s" % (DAYS[have[0]], DAYS[have[-1]])
    return ", ".join(DAYS[d] for d in have)


def _times_text(times):
    times = sorted(times)
    if len(times) <= 4:
        return ", ".join("%02d:%02d" % t for t in times)
    return "%d times (%02d:%02d to %02d:%02d)" % ((len(times),) + times[0] + times[-1])


def describe_calendar(slots):
    if not slots:
        return ""
    keys = [frozenset(s) for s in slots]
    if all(k == {"Hour", "Minute"} for k in keys):
        return "daily " + _times_text({(s["Hour"], s["Minute"]) for s in slots})
    if all(k == {"Minute"} for k in keys):
        ms = sorted({s["Minute"] for s in slots})
        return "hourly at " + ", ".join(":%02d" % m for m in ms[:6]) + (" ..." if len(ms) > 6 else "")
    if all(k == {"Weekday", "Hour", "Minute"} for k in keys):
        times = {(s["Hour"], s["Minute"]) for s in slots}
        wd = {s["Weekday"] for s in slots}
        if len(times) * len(wd) == len({(s["Weekday"], s["Hour"], s["Minute"]) for s in slots}):
            text = _days_text(wd)
            return ("daily " if text == "daily" else text + " ") + _times_text(times)
    if all(k == {"Day", "Hour", "Minute"} for k in keys):
        days = sorted({s["Day"] for s in slots})
        times = {(s["Hour"], s["Minute"]) for s in slots}
        if len(times) * len(days) == len(slots):
            return "monthly, day %s at %s" % (", ".join(str(d) for d in days), _times_text(times))
    return "%d calendar slots" % len(slots)


def describe_schedule(spec):
    """What starts this job, in words and as data."""
    n = spec.get("StartInterval")
    n = n if isinstance(n, int) and not isinstance(n, bool) and n > 0 else None
    slots = slots_of(spec)
    watch = [p for k in ("WatchPaths", "QueueDirectories") for p in (spec.get(k) or []) if isinstance(p, str)]
    keep = spec.get("KeepAlive")
    parts = []
    kind = "manual"
    if watch:
        kind = "watch"
        parts.append("on change: %s%s" % (os.path.basename(watch[0].rstrip("/")) or watch[0],
                                          " +%d" % (len(watch) - 1) if len(watch) > 1 else ""))
    if slots:
        kind = "calendar"
        parts.insert(0, describe_calendar(slots))
    if n:
        kind = "interval"
        parts.insert(0, "every " + _span(n))
    if keep:
        kind = "keepalive"
        parts.insert(0, "always on" if keep is True else "restarts on a condition")
    if not parts:
        if spec.get("RunAtLoad"):
            kind = "login"
            parts.append("at login")
        else:
            parts.append("on demand")
    return {"kind": kind, "text": " + ".join(parts), "seconds": n, "slots": slots or None,
            "cron": calendar_to_cron(slots) if slots else None,
            "run_at_load": bool(spec.get("RunAtLoad")), "keep_alive": bool(keep),
            "keep_alive_always": keep is True, "watch": watch}


# ---- plist text edits ---------------------------------------------------------

_TOK = re.compile(r"<!--.*?-->|<\?.*?\?>|<!DOCTYPE[^>]*>|<(/?)([A-Za-z]+)[^<>]*?(/?)>", re.S)


def top_level_spans(text):
    """Each top-level key of an XML plist -> (key_start, value_start, value_end).
    "__end__" holds the position of the root dict's closing tag."""
    spans = {}
    toks = [m for m in _TOK.finditer(text)]
    n = len(toks)
    in_root = False
    j = 0
    while j < n:
        m = toks[j]
        close, name, selfc = m.group(1), m.group(2), m.group(3)
        if name is None or name == "plist":
            j += 1
            continue
        if not in_root:
            if name == "dict" and not close and not selfc:
                in_root = True
            j += 1
            continue
        if name == "key" and not close:
            k = j + 1
            while k < n and not (toks[k].group(2) == "key" and toks[k].group(1)):
                k += 1
            v = k + 1
            while v < n and toks[v].group(2) is None:
                v += 1
            if k >= n or v >= n:
                break
            key = (text[m.end():toks[k].start()].replace("&lt;", "<").replace("&gt;", ">")
                   .replace("&amp;", "&"))
            vm = toks[v]
            if vm.group(3):
                vend, nxt = vm.end(), v + 1
            else:
                depth, w = 1, v + 1
                while w < n and depth:
                    t = toks[w]
                    if t.group(2) == vm.group(2) and not t.group(3):
                        depth += -1 if t.group(1) else 1
                    w += 1
                if depth:
                    break
                vend, nxt = toks[w - 1].end(), w
            spans[key] = (m.start(), vm.start(), vend)
            j = nxt
            continue
        if name == "dict" and close:
            spans["__end__"] = (m.start(), m.start(), m.start())
            break
        j += 1
    return spans


def value_xml(v):
    """One plist value as an XML fragment, indented from column 0."""
    raw = plistlib.dumps(v, fmt=plistlib.FMT_XML, sort_keys=False).decode()
    m = re.search(r"<plist[^>]*>\n(.*)\n</plist>", raw, re.S)
    if not m:
        raise ValueError("cannot serialize the value")
    return m.group(1)


def _line_indent(text, pos):
    ls = text.rfind("\n", 0, pos) + 1
    lead = text[ls:pos]
    return (lead if lead.strip() == "" else None), ls


def edit_top_key(text, key, xml):
    """Set one top-level key of an XML plist to the fragment `xml`, or remove
    the key when `xml` is None. Everything else in the text stays as it is,
    comments included."""
    spans = top_level_spans(text)
    if key in spans:
        ks, vs, ve = spans[key]
        lead, ls = _line_indent(text, ks)
        if xml is None:
            start = ls if lead is not None else ks
            end = ve
            if lead is not None and text[end:end + 1] == "\n":
                end += 1
            return text[:start] + text[end:]
        ind = _line_indent(text, vs)[0]
        ind = ind if ind is not None else (lead or "\t")
        return text[:vs] + xml.replace("\n", "\n" + ind) + text[ve:]
    if xml is None:
        return text
    if "__end__" not in spans:
        raise ValueError("the plist has no root dictionary")
    ind = "\t"
    for k, (ks, _vs, _ve) in spans.items():
        if k != "__end__":
            lead = _line_indent(text, ks)[0]
            if lead is not None:
                ind = lead
            break
    pos = spans["__end__"][0]
    lead, ls = _line_indent(text, pos)
    at = ls if lead is not None else pos
    block = "%s<key>%s</key>\n%s%s\n" % (ind, key, ind, xml.replace("\n", "\n" + ind))
    return text[:at] + block + text[at:]


# ---- small helpers ------------------------------------------------------------

def _default_run(argv, timeout=15, input=None, env=None, binary=False):
    try:
        return subprocess.run(argv, capture_output=True, text=not binary, timeout=timeout,
                              input=input, env=env, check=False)
    except Exception:
        return None


def read_plist(path, run=_default_run):
    """Return (spec, error, text). Python's expat refuses a comment that
    contains "--", which plutil and launchd accept. Thus plutil gets the
    second opinion, and only its refusal makes a plist "broken"."""
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError as e:
        return None, "cannot read the file: %s" % (e.strerror or e), ""
    text = "" if raw.startswith(b"bplist") else raw.decode("utf-8", "replace")
    try:
        spec = plistlib.loads(raw)
    except Exception:
        r = run(["/usr/bin/plutil", "-convert", "xml1", "-o", "-", path], binary=True)
        if r is None or r.returncode != 0:
            msg = (r.stdout or b"").decode("utf-8", "replace").strip()[:300] if r is not None else ""
            return None, msg or "plutil cannot read this plist", text
        try:
            spec = plistlib.loads(r.stdout)
        except Exception as e:
            return None, "unreadable plist: %s" % e, text
    if not isinstance(spec, dict):
        return None, "the plist root is not a dictionary", text
    return spec, None, text


def program_paths(argv):
    """The files that must exist for the job to start: the launcher, the
    interpreter, and the script the interpreter runs."""
    if not argv or not isinstance(argv[0], str):
        return []
    out = [argv[0]]
    i = 1
    if os.path.basename(argv[0]) == "mist-launch" and len(argv) > 1 and isinstance(argv[1], str):
        out.append(argv[1])
        i = 2
    head = os.path.basename(out[-1])
    if head in INTERPRETERS or head.startswith("python"):
        for a in argv[i:]:
            if not isinstance(a, str):
                break
            if a.startswith("-"):
                if a in ("-c", "-lc", "-m", "-e", "-ic"):
                    break                 # inline code or a module: no file to check
                continue
            if a.startswith("/"):
                out.append(a)
            break
    return [p for p in out if p.startswith("/")]


def tail_file(path, max_bytes=65536, max_lines=200):
    info = {"path": path, "exists": False, "size": 0, "mtime": None, "text": ""}
    try:
        st = os.stat(path)
    except OSError:
        return info
    if not stat.S_ISREG(st.st_mode):
        return info
    info.update(exists=True, size=st.st_size, mtime=st.st_mtime)
    try:
        with open(path, "rb") as f:
            if st.st_size > max_bytes:
                f.seek(-max_bytes, os.SEEK_END)
            data = f.read()
    except OSError as e:
        info["text"] = "(cannot read: %s)" % (e.strerror or e)
        return info
    info["text"] = "\n".join(data.decode("utf-8", "replace").splitlines()[-max_lines:])
    return info


def _jsonl(path, max_bytes=None):
    rows = []
    try:
        with open(path, "rb") as f:
            if max_bytes:
                size = os.fstat(f.fileno()).st_size
                if size > max_bytes:
                    f.seek(-max_bytes, os.SEEK_END)
                    f.readline()
            for line in f:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    rows.append(row)
    except OSError:
        pass
    return rows


TAP_LINE = re.compile(r"^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\] target: console:notif\.([0-9A-Za-z._-]{4,80})\s*$")


def read_taps(path, max_bytes=2_000_000):
    """{nid: time} for each banner that someone opened on the Mac. MIST Notifier
    writes a `target:` line only when it handles a click, and the click on a
    banner from a headless sender has the target console:notif.<nid>. A click
    on an action button that opens some other link, and a banner that was read
    and not clicked, leave no nid: the count is a floor, not the full use."""
    taps = {}
    try:
        with open(path, "rb") as f:
            if os.fstat(f.fileno()).st_size > max_bytes:
                f.seek(-max_bytes, os.SEEK_END)
                f.readline()
            for raw in f:
                m = TAP_LINE.match(raw.decode("utf-8", "replace"))
                if not m:
                    continue
                try:
                    taps[m.group(2)] = time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"))
                except (ValueError, OverflowError):
                    continue
    except OSError:
        pass
    return taps


def _d(v):
    """`v` when it is a dict, else an empty dict."""
    return v if isinstance(v, dict) else {}


def _f(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _atomic_write(path, data, mode=None):
    """Write bytes or text to a temporary file beside `path`, then rename."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.tmp-%d-%d" % (path, os.getpid(), threading.get_ident())
    flag = "wb" if isinstance(data, bytes) else "w"
    with open(tmp, flag) as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    if mode is not None:
        os.chmod(tmp, mode)
    os.replace(tmp, path)


class OpsError(Exception):
    """A refusal with a message for the page and an HTTP status."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


# ---- the engine ---------------------------------------------------------------

class Ops:
    def __init__(self, harness, data_dir, home=None, runner=None, policy_dir=None,
                 source_roots=None, sleep=None, trash=None, readonly=None):
        self.home = home or HOME
        # MIST_OPS_READONLY=1 (set by tests/conftest.py): this instance reads the
        # machine and refuses each change. An app under test then cannot start,
        # stop or edit a real launchd job, or write the real notify policy.
        self.readonly = (os.environ.get("MIST_OPS_READONLY") == "1") if readonly is None else bool(readonly)
        self.harness = harness
        self.agents = os.path.join(self.home, "Library", "LaunchAgents")
        self.parked = os.path.join(self.agents, "disabled-jobs")
        self.data = os.path.join(data_dir, "ops")
        logs = os.path.join(self.home, "Library", "Logs", "exobrain")
        self.banner_log = os.path.join(logs, "notifications-history.jsonl")
        self.notifier_log = os.path.join(logs, "mist-notifier.log")
        self.ledger_path = os.environ.get("DISCORD_DM_LEDGER") or os.path.join(logs, "discord-dm.jsonl")
        self.policy_dir = (policy_dir or os.environ.get("MIST_NOTIFY_POLICY_DIR")
                           or os.path.join(self.home, "Library", "Application Support", "exobrain",
                                           "notify-policy"))
        self.trash_dir = trash or os.path.join(self.home, ".Trash")
        self.launcher = os.path.join(self.home, ".local", "bin", "mist-launch")
        self.uid = os.getuid()
        self.domain = "gui/%d" % self.uid
        self._run = runner or _default_run
        self._sleep = sleep or time.sleep
        self._roots = source_roots
        self._cache = {}
        self._locks = {}
        self._guard = threading.Lock()
        self._last_ingest = 0.0

    def _writable(self):
        if self.readonly:
            raise OpsError("This Console instance is read-only (MIST_OPS_READONLY). It makes no change.", 403)

    # -- primitives --

    def launchctl(self, args, timeout=15):
        return self._run(["/bin/launchctl"] + list(args), timeout=timeout)

    def _target(self, label):
        return "%s/%s" % (self.domain, label)

    def _lock(self, label):
        with self._guard:
            return self._locks.setdefault(label, threading.Lock())

    def _cached(self, key, ttl, fn):
        hit = self._cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        val = fn()
        self._cache[key] = (time.time(), val)
        return val

    def _file_cached(self, key, path, fn):
        try:
            st = os.stat(path)
            sig = (st.st_mtime, st.st_size)
        except OSError:
            sig = None
        hit = self._cache.get(key)
        if hit and hit[0] == sig:
            return hit[1]
        val = fn()
        self._cache[key] = (sig, val)
        return val

    def forget(self):
        """Drop every cached reading, so the next document is built fresh."""
        self._cache.clear()

    def short(self, path):
        if path and path.startswith(self.home + os.sep):
            return "~" + path[len(self.home):]
        return path

    # -- launchd and host state --

    def launchd(self):
        """({label: (pid or None, last status)}, set of disabled labels)."""
        loaded = {}
        r = self.launchctl(["list"])
        if r is not None and r.returncode == 0:
            for line in r.stdout.splitlines()[1:]:
                p = line.split("\t")
                if len(p) != 3:
                    continue
                pid = int(p[0]) if p[0].isdigit() else None
                try:
                    status = int(p[1])
                except ValueError:
                    status = None
                loaded[p[2]] = (pid, status)
        disabled = set()
        r = self.launchctl(["print-disabled", self.domain])
        if r is not None and r.returncode == 0:
            disabled = set(re.findall(r'"([^"]+)" => (?:disabled|true)', r.stdout))
        return loaded, disabled

    def host_times(self):
        def read():
            out = {"wake": 0.0, "boot": 0.0}
            r = self._run(["/usr/sbin/sysctl", "-n", "kern.waketime", "kern.boottime"])
            if r is not None and r.returncode == 0:
                secs = re.findall(r"sec = (\d+)", r.stdout)
                if len(secs) >= 2:
                    out = {"wake": float(secs[0]), "boot": float(secs[1])}
            return out
        return self._cached("host", 20, read)

    def print_info(self, label):
        r = self.launchctl(["print", self._target(label)])
        if r is None or r.returncode != 0:
            return None
        out = {}
        for key in ("state", "runs", "last exit code", "pid", "program", "stdout path",
                    "stderr path", "run interval", "last terminating signal",
                    "immediate reason", "minimum runtime", "exit timeout", "spawn type"):
            m = re.search(r"^\t%s = (.*)$" % re.escape(key), r.stdout, re.M)
            if m:
                out[key.replace(" ", "_")] = m.group(1).strip()
        return out

    # -- sources --

    def source_roots(self):
        if self._roots is not None:
            return self._roots
        roots = [(self.harness, 4)]
        docs = os.path.join(self.home, "Documents")
        try:
            for name in sorted(os.listdir(docs)):
                p = os.path.join(docs, name)
                if name.startswith(".") or not os.path.isdir(p):
                    continue
                if os.path.realpath(p) != os.path.realpath(self.harness):
                    roots.append((p, 3))
        except OSError:
            pass
        return roots

    def source_index(self):
        """{label: [paths of plists in the repos that declare this label]}."""
        def build():
            idx = {}
            for root, depth in self.source_roots():
                base = root.rstrip(os.sep).count(os.sep)
                for dirpath, dirs, files in os.walk(root):
                    level = dirpath.count(os.sep) - base
                    dirs[:] = [] if level >= depth else [d for d in dirs if d not in WALK_SKIP
                                                         and not d.startswith(".")]
                    for fn in files:
                        if not PLIST_NAME.match(fn):
                            continue
                        path = os.path.join(dirpath, fn)
                        spec, _err, _text = read_plist(path, self._run)
                        spec = spec or {}
                        label = spec.get("Label")
                        if isinstance(label, str) and LABEL_RE.match(label) and (
                                spec.get("ProgramArguments") or spec.get("Program")):
                            idx.setdefault(label, []).append(path)
            return idx
        return self._cached("sources", 60, build)

    def pick_source(self, label, installed):
        """The source plist of a job and the other candidates. The copy that
        equals the installed file wins, then the harness, then the shortest path."""
        cands = list(self.source_index().get(label, []))
        if not cands:
            return None, []
        want = None
        if installed:
            try:
                with open(installed, "rb") as f:
                    want = f.read()
            except OSError:
                want = None

        def rank(p):
            same = 1
            if want is not None:
                try:
                    with open(p, "rb") as f:
                        same = 0 if f.read() == want else 1
                except OSError:
                    same = 1
            return (same, 0 if p.startswith(self.harness + os.sep) else 1, len(p), p)
        cands.sort(key=rank)
        return cands[0], cands[1:]

    def watcher_of(self, source):
        root = os.path.join(self.harness, "watchers") + os.sep
        if source and source.startswith(root):
            name = source[len(root):].split(os.sep)[0]
            d = os.path.join(root, name)
            if os.path.isdir(d) and re.fullmatch(r"[a-z0-9-]+", name):
                return name, d
        return None, None

    def watcher_info(self, source):
        name, d = self.watcher_of(source)
        if not d:
            return None
        cfg = {}
        try:
            with open(os.path.join(d, "config.json")) as f:
                cfg = json.load(f) or {}
        except (OSError, ValueError):
            cfg = {}
        if not isinstance(cfg, dict):
            cfg = {}
        expires = cfg.get("expires_utc") or ""
        expired = False
        if isinstance(expires, str) and expires:
            try:
                expired = datetime.fromisoformat(expires.replace("Z", "+00:00")) <= datetime.now(timezone.utc)
            except ValueError:
                expired = False
        subject = cfg.get("product") or cfg.get("artist") or cfg.get("host") or cfg.get("event_url") or ""
        return {"name": name, "dir": d, "expires": str(expires)[:10], "expired": expired,
                "subject": str(subject)[:200]}

    # -- stores owned by the Console --

    def _load(self, name):
        try:
            with open(os.path.join(self.data, name)) as f:
                v = json.load(f)
            return v if isinstance(v, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, name, value):
        _atomic_write(os.path.join(self.data, name), json.dumps(value, indent=2, sort_keys=True) + "\n")

    def notes(self):
        return self._load("notes.json")

    def _mark(self, label):
        state = self._load("state.json")
        state[label] = time.time()
        self._save("state.json", state)

    def _audit(self, label, action, ok, detail=""):
        os.makedirs(self.data, exist_ok=True)
        row = {"ts": round(time.time(), 3), "label": label, "action": action, "ok": bool(ok),
               "detail": str(detail)[:400]}
        with open(os.path.join(self.data, "actions.jsonl"), "a") as f:
            f.write(json.dumps(row) + "\n")

    # -- harness data --

    def registry(self):
        path = os.path.join(self.harness, "tools-registry", "tool-descriptions.json")

        def read():
            try:
                with open(path) as f:
                    v = json.load(f)
                return v if isinstance(v, dict) else {}
            except (OSError, ValueError):
                return {}
        return self._file_cached("registry", path, read)

    def history(self, hours=24, bins=48):
        """Run strips from the harness recorder. An empty document, with the
        reason, when the recorder is missing or fails."""
        def read():
            script = os.path.join(self.harness, "bin", "launchd-history")
            argv = ["/usr/bin/python3", script, "bins", "--hours", str(hours), "--bins", str(bins)]
            # A read-only instance does not make the recorder write its store.
            if not self.readonly and time.time() - self._last_ingest > 60:
                argv.append("--ingest")
                self._last_ingest = time.time()
            r = self._run(argv, timeout=40)
            if r is None or r.returncode != 0:
                err = ((r.stderr or "").strip().splitlines() or ["no answer"])[-1] if r is not None else "no answer"
                return {"labels": {}, "blank": "?" * bins, "hours": hours, "bins": bins,
                        "coverage_start": time.time(), "error": err[:200]}
            try:
                return json.loads(r.stdout)
            except ValueError:
                return {"labels": {}, "blank": "?" * bins, "hours": hours, "bins": bins,
                        "coverage_start": time.time(), "error": "the recorder gave no JSON"}
        return self._cached(("hist", hours, bins), 12, read)

    def runs(self, label, limit=200):
        script = os.path.join(self.harness, "bin", "launchd-history")
        r = self._run(["/usr/bin/python3", script, "runs", label, "--limit", str(limit)], timeout=20)
        if r is None or r.returncode != 0:
            return []
        try:
            v = json.loads(r.stdout)
        except ValueError:
            return []
        return v if isinstance(v, list) else v.get("runs", []) if isinstance(v, dict) else []

    def banners(self):
        return self._file_cached("banners", self.banner_log, lambda: _jsonl(self.banner_log))

    def taps(self):
        return self._file_cached("taps", self.notifier_log, lambda: read_taps(self.notifier_log))

    def ledger(self):
        return self._file_cached("ledger", self.ledger_path, lambda: _jsonl(self.ledger_path))

    @staticmethod
    def attribute(row, labels):
        """The job that raised a banner, when the line says so. A line from
        before 2026-12-10 has no job field: the routine origin or a group that
        equals a label's tail are the only other accepted evidence."""
        job = row.get("job")
        if isinstance(job, str) and job in labels:
            return job
        origin = row.get("origin")
        if isinstance(origin, str) and origin.startswith("routine "):
            d = origin[8:].strip()
            for cand in (ROUTINE_PREFIX + d, "com.exobrain." + d):
                if cand in labels:
                    return cand
        group = row.get("group")
        if isinstance(group, str) and group:
            for prefix in OURS:
                if prefix + group in labels:
                    return prefix + group
        return None

    # -- policy --

    def policy(self):
        try:
            with open(os.path.join(self.policy_dir, "policy.json")) as f:
                v = json.load(f)
        except (OSError, ValueError):
            v = {}
        v = _d(v)
        d = _d(v.get("discord"))
        quiet = _d(d.get("quiet"))
        sources = _d(d.get("sources"))
        v["discord"] = {
            "enabled": d.get("enabled") is not False,
            "quiet": {"enabled": bool(quiet.get("enabled")), "start": str(quiet.get("start") or "23:00"),
                      "end": str(quiet.get("end") or "07:00")},
            "sources": {k: s for k, s in sources.items() if isinstance(k, str) and isinstance(s, dict)},
        }
        return v

    def set_policy(self, patch):
        self._writable()
        pol = self.policy()
        d = pol["discord"]
        if "enabled" in patch:
            d["enabled"] = bool(patch["enabled"])
        if isinstance(patch.get("quiet"), dict):
            q = patch["quiet"]
            for k in ("start", "end"):
                if k in q:
                    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(q[k])):
                        raise OpsError("Quiet hours use HH:MM, 00:00 to 23:59")
                    d["quiet"][k] = str(q[k])
            if "enabled" in q:
                d["quiet"]["enabled"] = bool(q["enabled"])
        if isinstance(patch.get("source"), dict):
            s = patch["source"]
            sid = str(s.get("id") or "")
            if not SOURCE_RE.match(sid):
                raise OpsError("That source name is not valid")
            cur = dict(d["sources"].get(sid) or {})
            if "send" in s:
                if s["send"]:
                    cur.pop("send", None)
                else:
                    cur["send"] = False
            if "mute_until" in s:
                until = s["mute_until"]
                if until in (None, 0, ""):
                    cur.pop("mute_until", None)
                else:
                    until = _f(until, -1)
                    if until <= time.time():
                        raise OpsError("The mute must end in the future")
                    cur["mute_until"] = int(until)
            if cur:
                d["sources"][sid] = cur
            else:
                d["sources"].pop(sid, None)
        _atomic_write(os.path.join(self.policy_dir, "policy.json"),
                      json.dumps(pol, indent=2, sort_keys=True) + "\n")
        return pol

    def source_rule(self, pol, sid, now=None):
        now = now or time.time()
        s = pol["discord"]["sources"].get(sid) or {}
        until = _f(s.get("mute_until"), 0)
        return {"send": s.get("send") is not False, "mute_until": int(until) if until > now else None}

    # -- inventory --

    def _record(self, label, installed, parked, spec, err, text, loaded, disabled):
        ours = label.startswith(OURS)
        source, alts = self.pick_source(label, installed)
        if not ours:
            source, alts = None, []
        if spec is None and not installed and not parked and source:
            spec, err, text = read_plist(source, self._run)
        spec_ok = spec is not None
        spec = spec or {}
        argv = spec.get("ProgramArguments")
        if not isinstance(argv, list):
            argv = [spec["Program"]] if isinstance(spec.get("Program"), str) else []
        argv = [a for a in argv if isinstance(a, str)]
        watcher = self.watcher_info(source) if source else None
        pid, status = loaded.get(label, (None, None))
        is_loaded = label in loaded
        if installed and not spec_ok and not ours:
            state, why = "off", "unusable plist"
        elif installed and not spec_ok:
            state, why = "broken", "unreadable plist"
        elif is_loaded:
            state, why = ("running" if pid else "idle"), ""
        elif installed and label in disabled:
            state, why = "off", "disabled"
        elif installed:
            state, why = "off", ("expired" if watcher and watcher["expired"] else "not loaded")
        elif parked:
            state, why = "off", "parked"
        else:
            state, why = "off", ("expired" if watcher and watcher["expired"] else "not installed")
        if label.startswith(ROUTINE_PREFIX) or any("run-routine" in a for a in argv):
            kind = "routine"
        elif watcher or re.search(r"-(watch|watcher|monitor|alert|alerts)$", label):
            kind = "watcher"
        elif spec.get("KeepAlive"):
            kind = "server"
        else:
            kind = "task"
        name = label
        for prefix in OURS:
            if label.startswith(prefix):
                name = label[len(prefix):]
                break
        out_path = spec.get("StandardOutPath") if isinstance(spec.get("StandardOutPath"), str) else None
        err_path = spec.get("StandardErrorPath") if isinstance(spec.get("StandardErrorPath"), str) else None
        log_mtime = 0.0
        for p in {out_path, err_path}:
            if p:
                try:
                    log_mtime = max(log_mtime, os.stat(p).st_mtime)
                except OSError:
                    pass
        try:
            plist_mtime = os.stat(installed).st_mtime if installed else 0.0
        except OSError:
            plist_mtime = 0.0
        return {
            "label": label, "name": name, "owner": "ours" if ours else "third", "kind": kind,
            "state": state, "why": why, "pid": pid, "status": status, "loaded": is_loaded,
            "installed": bool(installed), "error": err or "",
            "sched": describe_schedule(spec),
            "managed": "routines" if label.startswith(ROUTINE_PREFIX) else None,
            "watcher": watcher,
            "_installed": installed, "_parked": parked, "_source": source, "_alts": alts,
            "_spec": spec, "_text": text, "_argv": argv, "_out": out_path, "_err": err_path,
            "_log_mtime": log_mtime, "_plist_mtime": plist_mtime, "_disabled": label in disabled,
        }

    def inventory(self):
        """Every job we can name: installed, parked, and source-only (ours)."""
        loaded, disabled = self.launchd()
        jobs = {}
        try:
            names = sorted(os.listdir(self.agents))
        except OSError:
            names = []
        for fn in names:
            if not fn.endswith(".plist"):
                continue
            path = os.path.join(self.agents, fn)
            if os.path.isdir(path):
                continue
            spec, err, text = read_plist(path, self._run)
            label = (spec or {}).get("Label")
            if not isinstance(label, str) or not LABEL_RE.match(label):
                label = fn[:-6]
                if spec is not None:
                    spec, err = None, "the plist has no valid Label"
            if not LABEL_RE.match(label) or label in jobs:
                continue
            jobs[label] = self._record(label, path, None, spec, err, text, loaded, disabled)
        try:
            names = sorted(os.listdir(self.parked))
        except OSError:
            names = []
        for fn in names:
            if not fn.endswith(".plist"):
                continue
            path = os.path.join(self.parked, fn)
            spec, err, text = read_plist(path, self._run)
            label = (spec or {}).get("Label")
            if isinstance(label, str) and LABEL_RE.match(label) and label not in jobs:
                jobs[label] = self._record(label, None, path, spec, err, text, loaded, disabled)
        for label in sorted(self.source_index()):
            if label not in jobs and label.startswith(OURS):
                jobs[label] = self._record(label, None, None, None, None, "", loaded, disabled)
        return jobs

    # -- judgment --

    def lint(self, job, note):
        """House rules a job breaks. Only for our jobs with a readable plist."""
        out = []
        if job["owner"] != "ours" or job["state"] == "broken":
            return out
        spec, argv = job["_spec"], job["_argv"]

        def add(code, text):
            out.append({"code": code, "text": text})
        installed = job["_installed"]
        launched = bool(argv) and os.path.basename(argv[0]) == "mist-launch"
        if not launched:
            add("no-launcher", "Does not start through mist-launch, so it has no Full Disk Access "
                               "and Login Items shows it under its interpreter's name.")
        assoc = spec.get("AssociatedBundleIdentifiers")
        assoc = [assoc] if isinstance(assoc, str) else (assoc if isinstance(assoc, list) else [])
        if ASSOC not in assoc:
            add("no-association", "No AssociatedBundleIdentifiers entry for MIST Console.")
        if installed and os.path.islink(installed):
            add("symlink", "The installed plist is a symlink. launchd needs a real copy.")
        if installed and not job["_source"]:
            add("no-source", "No source plist in a repo. This job is not under version control.")
        if installed and job["_source"]:
            try:
                with open(installed, "rb") as a, open(job["_source"], "rb") as b:
                    if a.read() != b.read():
                        add("drift", "The installed copy differs from its source in the repo.")
            except OSError:
                pass
        outs = [p for p in (job["_out"], job["_err"]) if p]
        if not outs:
            add("no-log", "No StandardOutPath or StandardErrorPath. A failure leaves no trace.")
        for p in outs:
            if p.startswith(("/tmp/", "/private/tmp/")):
                add("log-in-tmp", "The log is in /tmp, which a reboot clears.")
                break
            if p.startswith(os.path.join(self.home, "Documents") + os.sep) and not launched:
                add("log-in-documents", "The log is in ~/Documents and the job has no launcher: "
                                        "TCC can keep launchd out of the file (exit 78).")
                break
        if spec.get("KeepAlive"):
            reason = (note or {}).get("keepalive_reason")
            in_text = re.search(r"<!--(?:(?!-->).)*keep\s?alive", job["_text"] or "", re.I | re.S)
            if not reason and not in_text:
                add("keepalive-no-reason", "KeepAlive with no reason on record. Add a comment in "
                                           "the plist or a reason in the notes.")
        return out

    def assess(self, job, hist, now, host, coverage, note, acted, seen=None):
        """(health, reasons) from the state, the last result, the schedule and
        the run history. `hist` is this job's entry of the 24-hour history."""
        reasons = []

        def add(level, text):
            reasons.append({"level": level, "text": text})
        ours = job["owner"] == "ours"
        watcher = job.get("watcher") or {}
        if job["state"] == "broken":
            add("critical", "launchd cannot read the plist: %s" % (job["error"] or "parse error"))
            return "critical", reasons
        if job["state"] == "off":
            if ours and job["why"] == "not loaded":
                add("warning", "Installed and not disabled, but launchd does not hold it. "
                               "It loads again at the next login.")
            elif ours and job["why"] == "expired" and job["installed"]:
                add("warning", "The watcher expired on %s and its plist is still installed."
                    % (watcher.get("expires") or "its end date"))
            return ("warning" if reasons else "off"), reasons
        hist = hist or {}
        last = hist.get("last") or {}
        cls = last.get("cls")
        streak = int(hist.get("streak") or 0)
        runs_n, bad = int(hist.get("runs") or 0), int(hist.get("bad") or 0)
        sched = job["sched"]
        running = job["pid"] is not None
        for p in program_paths(job["_argv"]):
            if not os.path.exists(p):
                add("critical", "Program not found: %s" % self.short(p))
        again = " (%d in a row)" % streak if streak > 1 else ""
        if cls == "fail":
            add("serious", "The last run failed with exit %s%s." % (last.get("code"), again))
        elif cls == "kill":
            add("warning", "The last run was killed%s. %s" % (
                again, last.get("detail") or "Sleep and memory pressure are the usual causes."))
        elif cls == "defer" and streak >= 3:
            add("warning", "Deferred %d runs in a row (exit 75): a network or a mount it needs "
                           "is not there." % streak)
        elif cls in (None, "gone"):
            st = job["status"]
            if st == 78:
                add("serious", "Exit 78: launchd could not set the job up. Check the log path "
                               "and the program path.")
            elif st == -9:
                add("warning", "The last run was killed (SIGKILL).")
            elif st not in (None, 0, 75, -15, -2):
                add("serious", "The last exit status was %d." % st)
        if cls not in ("fail", "kill") and bad >= 3 and runs_n and bad / float(runs_n) >= 0.2:
            add("warning", "%d of %d runs failed in the last 24 h." % (bad, runs_n))
        if sched["keep_alive_always"] and not running:
            add("serious", "KeepAlive job, but no process runs.")
        if sched["keep_alive"] and runs_n >= 6 and bad >= 3:
            add("serious", "Restarted %d times in the last 24 h." % runs_n)
        # Lateness. A timer does not advance in sleep, and a calendar slot that
        # falls in sleep fires at wake. Thus the reference time is never
        # earlier than the last wake, and a job gets its full interval again.
        # An action from this page or a write of the installed plist starts
        # the count again: a job that someone loaded after its slot did not
        # miss that slot.
        evidence = max(_f(last.get("start")), job["_log_mtime"])
        awake = max(host.get("wake", 0), host.get("boot", 0))
        floor = max(acted, job.get("_plist_mtime") or 0.0)
        # `seen` is the time the run store last read launchd's log. A run
        # after that time is not on record yet, so no rule below says that a
        # job is late for the span from `seen` to now.
        seen = now if seen is None else min(now, seen)
        if running and sched["kind"] == "interval" and sched["seconds"] and cls == "run":
            # launchd starts no second copy, so a run that hangs stops the
            # schedule while the job shows as alive. A write to the log counts
            # as a sign of life.
            n = sched["seconds"]
            started = _f(last.get("start"))
            if started and seen - max(started, job["_log_mtime"], awake) > max(3 * n, n + 600):
                add("warning", "A run started %s ago and it is not complete (expected every %s)."
                    % (_span(int((now - started) // 60 * 60)), _span(n)))
        elif not running and sched["kind"] == "interval" and sched["seconds"]:
            n = sched["seconds"]
            limit = max(2 * n, n + 600)
            ref = max(evidence, awake, floor, coverage if not evidence else 0)
            if seen - ref > limit:
                gone = "No run for %s" % _span(int((seen - evidence) // 60 * 60)) if evidence else "No run on record"
                add("warning", "%s (expected every %s)." % (gone, _span(n)))
        elif not running and sched["kind"] == "calendar" and sched["slots"]:
            prev = prev_fire(sched["slots"], seen)
            if prev and prev >= max(coverage, floor) and seen - max(prev, awake) > CAL_GRACE \
                    and evidence < prev - 60:
                add("warning", "Missed the %s slot: no run since then."
                    % datetime.fromtimestamp(prev).strftime("%a %H:%M"))
        fresh = (note or {}).get("freshness")
        if isinstance(fresh, dict) and fresh.get("path"):
            path = os.path.expanduser(str(fresh["path"]))
            limit_h = _f(fresh.get("max_age_h"), 24.0)
            try:
                age_h = (now - os.stat(path).st_mtime) / 3600.0
                if age_h > limit_h:
                    add("warning", "Its output %s is %.0f h old (limit %.0f h)."
                        % (self.short(path), age_h, limit_h))
            except OSError:
                add("serious", "Its output %s does not exist." % self.short(path))
        if watcher.get("expired"):
            add("warning", "The watcher expired on %s but launchd still runs it." % watcher.get("expires"))
        health = "good"
        for r in reasons:
            if LEVELS[r["level"]] > LEVELS[health]:
                health = r["level"]
        return health, reasons

    def abilities(self, job):
        """The actions the page can offer for this job."""
        can = []
        loaded, installed = job["loaded"], job["installed"]
        ours = job["owner"] == "ours"
        managed = job["managed"]
        if loaded:
            can += ["run"]
            if job["pid"]:
                can += ["stop", "restart"]
        if not managed:
            if loaded:
                can.append("disable")
            elif installed or (ours and (job["_source"] or job["_parked"])):
                can.append("enable")
        if ours and not managed and job["state"] != "broken" and (job["_text"] or not installed):
            can += ["edit", "schedule"]
        if ours and job["state"] == "broken":
            can.append("edit")
        if ours and not managed:
            if installed:
                can.append("uninstall")
            if job["_source"] or job["_parked"] or installed:
                can.append("delete")
        if ours:
            can.append("notes")
        if job.get("watcher"):
            can.append("expiry")
        return can

    # -- documents --

    def overview(self, hours=24, bins=48):
        now = time.time()
        jobs = self.inventory()
        labels = set(jobs)
        h24 = self.history(24, 48)
        strip = h24 if (hours, bins) == (24, 48) else self.history(hours, bins)
        coverage = _f(h24.get("coverage_start"), now)
        seen = _f(h24.get("last_ingest"), now) or now
        host = self.host_times()
        notes = self.notes()
        acted = self._load("state.json")
        pol = self.policy()
        week = now - 7 * 86400
        banners, tapped = {}, {}
        unattributed = 0
        taps = self.taps()
        for row in self.banners():
            if _f(row.get("ts")) < week:
                continue
            lab = self.attribute(row, labels)
            if lab:
                banners[lab] = banners.get(lab, 0) + 1
                if str(row.get("nid") or "") in taps:
                    tapped[lab] = tapped.get(lab, 0) + 1
            else:
                unattributed += 1
        sent, blocked = {}, {}
        for row in self.ledger():
            if _f(row.get("ts")) < week:
                continue
            src = row.get("source")
            if row.get("action") in ("sent", "passed"):
                sent[src] = sent.get(src, 0) + 1
            elif row.get("action") in ("off", "muted", "held"):
                blocked[src] = blocked.get(src, 0) + 1
        reg = self.registry()
        blank = strip.get("blank") or "?" * bins
        rows = []
        for label, job in jobs.items():
            note = _d(notes.get(label))
            hist = (h24.get("labels") or {}).get(label) or {}
            health, reasons = self.assess(job, hist, now, host, coverage, note, _f(acted.get(label)), seen)
            lint = self.lint(job, note)
            sh = (strip.get("labels") or {}).get(label) or {}
            last = hist.get("last") or {}
            sched = job["sched"]
            nxt, approx = None, False
            if job["loaded"]:
                if sched["kind"] == "calendar" and sched["slots"]:
                    nxt = next_fire(sched["slots"], now)
                elif sched["kind"] == "interval" and sched["seconds"] and last.get("start"):
                    nxt, approx = _f(last["start"]) + sched["seconds"], True
                    if nxt < now:
                        nxt = None
            desc = reg.get(label)
            rule = self.source_rule(pol, label, now)
            n_alerts = banners.get(label, 0)
            rows.append({
                "label": label, "name": job["name"], "owner": job["owner"], "kind": job["kind"],
                "state": job["state"], "why": job["why"], "pid": job["pid"],
                "health": health, "reasons": reasons, "lint": lint,
                "sched": {"kind": sched["kind"], "text": sched["text"], "seconds": sched["seconds"],
                          "next": nxt, "approx": approx},
                "cells": sh.get("cells") or blank,
                "runs": int(hist.get("runs") or 0), "bad": int(hist.get("bad") or 0),
                "last": {"start": last.get("start"), "end": last.get("end"), "cls": last.get("cls"),
                         "code": last.get("code"), "ms": last.get("duration_ms")} if last else None,
                "last_ok": hist.get("last_ok"),
                "alerts7": n_alerts, "taps7": tapped.get(label, 0), "loud": n_alerts >= LOUD_PER_WEEK,
                "dm": {"send": rule["send"], "mute_until": rule["mute_until"],
                       "sent7": sent.get(label, 0), "blocked7": blocked.get(label, 0),
                       "exempt": DISCORD_EXEMPT.get(label)},
                "desc": desc if isinstance(desc, str) else "",
                "managed": job["managed"], "installed": job["installed"],
                "source": self.short(job["_source"]) if job["_source"] else None,
                "can": self.abilities(job),
            })
        rows.sort(key=lambda r: (-LEVELS[r["health"]], r["name"]))
        count = {k: 0 for k in ("critical", "serious", "warning", "good", "off")}
        for r in rows:
            count[r["health"]] += 1
        loaded_n = sum(1 for r in rows if r["state"] in ("running", "idle"))
        d = pol["discord"]
        return {
            "ok": True, "now": now, "host": host, "loud_per_week": LOUD_PER_WEEK,
            "history": {"hours": strip.get("hours", hours), "bins": strip.get("bins", bins),
                        "start": strip.get("start"), "bin_s": strip.get("bin_s"),
                        "coverage_start": strip.get("coverage_start"),
                        "last_ingest": strip.get("last_ingest"), "error": strip.get("error")},
            "jobs": rows,
            "summary": dict(count, total=len(rows),
                            installed=sum(1 for r in rows if r["installed"]),
                            loaded=loaded_n,
                            running=sum(1 for r in rows if r["state"] == "running"),
                            attention=count["critical"] + count["serious"] + count["warning"],
                            loud=sum(1 for r in rows if r["loud"]),
                            lint=sum(1 for r in rows if r["lint"]),
                            unattributed_alerts=unattributed),
            "discord": {"enabled": d["enabled"], "quiet": d["quiet"], "held": len(self.held())},
        }

    def find(self, label):
        if not isinstance(label, str) or not LABEL_RE.match(label):
            raise OpsError("That label is not valid")
        job = self.inventory().get(label)
        if not job:
            raise OpsError("No such job", 404)
        return job

    def detail(self, label):
        job = self.find(label)
        now = time.time()
        labels = {label}
        note = _d(self.notes().get(label))
        source = job["_source"]
        source_text, drift = None, False
        if source and job["_installed"]:
            try:
                with open(source, "rb") as f:
                    raw = f.read()
                with open(job["_installed"], "rb") as f:
                    drift = raw != f.read()
                if drift:
                    source_text = raw.decode("utf-8", "replace")
            except OSError:
                pass
        logs = []
        for p in dict.fromkeys(x for x in (job["_out"], job["_err"]) if x):
            info = tail_file(p)
            info["path"] = self.short(p)
            logs.append(info)
        # The page lists the newest DETAIL_ROWS of each kind and shows the full count.
        mine = [r for r in self.banners() if self.attribute(r, labels) == label]
        taps = self.taps()
        banners = [{"ts": _f(r.get("ts")), "title": str(r.get("title") or "")[:200],
                    "body": str(r.get("body") or "")[:600], "discord": bool(r.get("discord")),
                    "tapped": str(r.get("nid") or "") in taps}
                   for r in reversed(mine[-DETAIL_ROWS:])]
        sent = [r for r in self.ledger() if r.get("source") == label]
        sends = [{"ts": _f(r.get("ts")), "action": str(r.get("action") or ""),
                  "chars": r.get("chars"), "text": str(r.get("text") or "")[:400],
                  "reason": str(r.get("reason") or "")}
                 for r in reversed(sent[-DETAIL_ROWS:])]
        actions = [r for r in _jsonl(os.path.join(self.data, "actions.jsonl"), 400_000)
                   if r.get("label") == label][-20:]
        pol = self.policy()
        rule = self.source_rule(pol, label, now)
        sched = job["sched"]
        upcoming = []
        if sched["slots"]:
            t = now
            for _ in range(3):
                t = next_fire(sched["slots"], t)
                if not t:
                    break
                upcoming.append(t)
        backups = []
        bdir = os.path.join(self.data, "backups", label)
        try:
            backups = sorted(os.listdir(bdir), reverse=True)[:10]
        except OSError:
            backups = []
        return {
            "ok": True, "now": now, "label": label, "name": job["name"], "owner": job["owner"],
            "kind": job["kind"], "state": job["state"], "why": job["why"], "pid": job["pid"],
            "status": job["status"], "error": job["error"], "managed": job["managed"],
            "installed": self.short(job["_installed"]) if job["_installed"] else None,
            "parked": self.short(job["_parked"]) if job["_parked"] else None,
            "source": self.short(source) if source else None,
            "alt_sources": [self.short(p) for p in job["_alts"]],
            "drift": drift, "text": job["_text"], "source_text": source_text,
            "binary": bool(job["_spec"]) and not job["_text"],
            "argv": job["_argv"], "sched": dict(sched, upcoming=upcoming),
            "launchd": self.print_info(label) if job["loaded"] else None,
            "runs": self.runs(label, 200), "logs": logs, "banners": banners, "sends": sends,
            "banners_total": len(mine), "sends_total": len(sent),
            "actions": list(reversed(actions)), "note": note, "watcher": job["watcher"],
            "dm": dict(rule, exempt=DISCORD_EXEMPT.get(label)),
            "lint": self.lint(job, note), "can": self.abilities(job), "backups": backups,
            "desc": self.registry().get(label) if isinstance(self.registry().get(label), str) else "",
        }

    # -- Discord --

    def held(self):
        return _jsonl(os.path.join(self.policy_dir, "held.jsonl"))

    def discord_check(self):
        def read():
            r = self._run(["/usr/bin/python3", os.path.join(self.harness, "bin", "discord-dm"), "--check"],
                          timeout=15)
            return {"configured": bool(r is not None and r.returncode == 0),
                    "detail": ((r.stdout or "").strip()[:120] if r is not None else "no answer")}
        return self._cached("dmcheck", 300, read)

    def discord(self):
        now = time.time()
        jobs = self.inventory()
        labels = set(jobs)
        pol = self.policy()
        d = pol["discord"]
        week, day = now - 7 * 86400, now - 86400
        stats = {}

        def slot(sid):
            return stats.setdefault(sid, {"sent7": 0, "blocked7": 0, "failed7": 0, "banners7": 0,
                                          "taps7": 0, "sent24": 0, "last": 0.0})
        for row in self.ledger():
            ts = _f(row.get("ts"))
            sid = row.get("source")
            if ts < week or not isinstance(sid, str):
                continue
            s = slot(sid)
            act = row.get("action")
            if act in ("sent", "passed"):
                s["sent7"] += 1
                s["sent24"] += 1 if ts >= day else 0
                s["last"] = max(s["last"], ts)
            elif act in ("off", "muted", "held"):
                s["blocked7"] += 1
            elif act == "failed":
                s["failed7"] += 1
        unattributed = {}
        taps = self.taps()
        for row in self.banners():
            ts = _f(row.get("ts"))
            if ts < week:
                continue
            lab = self.attribute(row, labels)
            if lab:
                slot(lab)["banners7"] += 1
                if str(row.get("nid") or "") in taps:
                    slot(lab)["taps7"] += 1
            else:
                g = str(row.get("group") or "")
                if g.startswith("perm-"):
                    g = "permission cards"
                elif not g:
                    g = "chat sessions" if str(row.get("link") or "").startswith("console:") else "no group"
                unattributed[g] = unattributed.get(g, 0) + 1
        sources = []
        for sid in sorted(set(stats) | set(d["sources"]) | set(DISCORD_EXEMPT)):
            if not isinstance(sid, str) or not SOURCE_RE.match(sid):
                continue
            s = stats.get(sid) or slot(sid)
            job = jobs.get(sid)
            rule = self.source_rule(pol, sid, now)
            sources.append(dict(s, id=sid, name=job["name"] if job else sid,
                                kind=job["kind"] if job else "other", is_job=bool(job),
                                send=rule["send"], mute_until=rule["mute_until"],
                                exempt=DISCORD_EXEMPT.get(sid)))
        sources.sort(key=lambda s: (-(s["sent7"] + s["blocked7"] + s["banners7"]), s["name"]))
        held = [{"ts": _f(r.get("ts")), "source": str(r.get("source") or ""),
                 "text": str(r.get("text") or "")[:300]} for r in self.held()]
        hist = [{"ts": _f(r.get("ts")), "source": str(r.get("source") or ""),
                 "action": str(r.get("action") or ""), "chars": r.get("chars"),
                 "text": str(r.get("text") or "")[:300], "reason": str(r.get("reason") or ""),
                 "count": r.get("count")}
                for r in reversed(self.ledger()[-200:])]
        per_day = [0] * 14
        blocked_day = [0] * 14
        start = now - 14 * 86400
        for row in self.ledger():
            ts = _f(row.get("ts"))
            if ts >= start:
                i = min(13, int((ts - start) // 86400))
                if row.get("action") in ("sent", "passed", "digest"):
                    per_day[i] += 1
                elif row.get("action") in ("off", "muted", "held"):
                    blocked_day[i] += 1
        return {
            "ok": True, "now": now, "enabled": d["enabled"], "quiet": d["quiet"],
            "sources": sources, "held": held, "history": hist,
            "unattributed": sorted(unattributed.items(), key=lambda kv: -kv[1])[:12],
            "ledger_start": _f(self.ledger()[0].get("ts")) if self.ledger() else None,
            "per_day": {"start": start, "sent": per_day, "blocked": blocked_day},
            "check": self.discord_check(),
            "jobs": [{"id": j["label"], "name": j["name"]} for j in jobs.values()
                     if j["owner"] == "ours" and j["label"] not in stats and j["label"] not in d["sources"]],
        }

    def _dm(self, args, source=None, text=None):
        env = dict(os.environ)
        if source:
            env["DISCORD_SEND_SOURCE"] = source
        env.pop("DISCORD_URGENT", None)
        r = self._run(["/usr/bin/python3", os.path.join(self.harness, "bin", "discord-dm")] + args,
                      timeout=40, input=text, env=env)
        if r is None:
            return False, "discord-dm did not answer"
        tail = ((r.stderr or "") + (r.stdout or "")).strip().splitlines()
        return r.returncode == 0, (tail[-1][:200] if tail else "")

    def held_action(self, action):
        self._writable()
        if action == "send":
            ok, msg = self._dm(["--flush-now"])
        elif action == "discard":
            ok, msg = self._dm(["--discard-held"])
        else:
            raise OpsError("Unknown action")
        self._cache.pop("ledger", None)
        self._audit("discord", "held-" + action, ok, msg)
        if not ok:
            raise OpsError(msg or "discord-dm failed", 502)
        return {"ok": True, "message": msg}

    def discord_test(self):
        self._writable()
        text = "Test from the MIST Console operations dashboard, %s." % time.strftime("%H:%M:%S")
        ok, msg = self._dm(["-"], source="ops-dashboard-test", text=text)
        self._cache.pop("ledger", None)
        self._audit("discord", "test", ok, msg)
        if not ok:
            raise OpsError(msg or "The send failed", 502)
        rows = [r for r in _jsonl(self.ledger_path, 200_000) if r.get("source") == "ops-dashboard-test"]
        return {"ok": True, "result": (rows[-1].get("action") if rows else "sent"), "message": msg}

    # -- actions --

    def _is_self(self, job):
        pids = {os.getpid(), os.getppid()}
        return job["pid"] in pids

    def _wait_gone(self, label, secs=6.0):
        end = time.time() + secs
        while True:
            r = self.launchctl(["print", self._target(label)])
            if r is None or r.returncode != 0:
                return True
            if time.time() >= end:
                return False
            self._sleep(0.25)

    def _bootout(self, label):
        self.launchctl(["bootout", self._target(label)])
        return self._wait_gone(label)

    def _bootstrap(self, label, path):
        """Load a plist. `enable` goes first: a label in the disabled table
        makes bootstrap fail with an input/output error."""
        self.launchctl(["enable", self._target(label)])
        r = self.launchctl(["bootstrap", self.domain, path])
        if r is not None and r.returncode != 0:
            self._sleep(2.0)                # the old instance can still be in teardown
            r = self.launchctl(["bootstrap", self.domain, path])
        if r is None:
            return False, "launchctl did not answer"
        if r.returncode != 0:
            chk = self.launchctl(["print", self._target(label)])
            if chk is not None and chk.returncode == 0:
                return True, ""
            return False, (r.stderr or r.stdout or "").strip()[:300] or "bootstrap failed (%d)" % r.returncode
        return True, ""

    def _to_trash(self, path):
        """Move a file or a folder to the Trash and return where it went."""
        os.makedirs(self.trash_dir, exist_ok=True)
        base = os.path.basename(path.rstrip(os.sep))
        dst = _free_name(self.trash_dir, base)
        try:
            shutil.move(path, dst)
        except OSError:
            fallback = os.path.join(self.data, "removed")
            os.makedirs(fallback, exist_ok=True)
            dst = _free_name(fallback, base)
            shutil.move(path, dst)
        return dst

    def _install(self, job):
        """Make sure a real copy of the plist is in LaunchAgents. Returns its path."""
        if job["_installed"]:
            return job["_installed"]
        src = job["_source"] or job["_parked"]
        if not src:
            raise OpsError("There is no plist to install for this job")
        dst = os.path.join(self.agents, job["label"] + ".plist")
        with open(src, "rb") as f:
            _atomic_write(dst, f.read(), 0o644)
        return dst

    def act(self, label, action, also_source=False):
        self._writable()
        job = self.find(label)
        if action not in ("run", "stop", "restart", "enable", "disable", "uninstall", "delete"):
            raise OpsError("Unknown action")
        if action not in self.abilities(job):
            raise OpsError("This job does not permit '%s' in its present state" % action)
        if action in ("stop", "restart", "disable", "uninstall", "delete") and self._is_self(job):
            raise OpsError("This job holds the Console server. Use bin/restart-server-when-idle.")
        with self._lock(label):
            try:
                msg = self._act(job, action, also_source)
            except OpsError as e:
                self._audit(label, action, False, str(e))
                raise
            except OSError as e:
                self._audit(label, action, False, str(e))
                raise OpsError("%s failed: %s" % (action, e.strerror or e), 500) from e
        self._audit(label, action, True, msg)
        self._cache.pop("sources", None)
        return {"ok": True, "message": msg}

    def _act(self, job, action, also_source):
        label = job["label"]
        target = self._target(label)

        def check(r, what):
            if r is None:
                raise OpsError("launchctl did not answer", 502)
            if r.returncode != 0:
                raise OpsError("%s failed: %s" % (what, (r.stderr or r.stdout or "").strip()[:300]
                                                  or "status %d" % r.returncode), 502)
        if action == "run":
            if job["pid"]:
                return "Already running (pid %d)." % job["pid"]
            check(self.launchctl(["kickstart", target]), "kickstart")
            return "Started."
        if action == "stop":
            check(self.launchctl(["kill", "SIGTERM", target]), "kill")
            return "Sent SIGTERM." + (" launchd starts a KeepAlive job again." if job["sched"]["keep_alive"] else "")
        if action == "restart":
            check(self.launchctl(["kickstart", "-k", target]), "kickstart")
            return "Restarted."
        if action == "enable":
            path = self._install(job)
            ok, err = self._bootstrap(label, path)
            if not ok:
                raise OpsError("launchd did not load it: %s" % err, 502)
            self._mark(label)
            return "Enabled and loaded."
        if action == "disable":
            gone = self._bootout(label)
            self.launchctl(["disable", target])
            return "Disabled. The plist stays in place." if gone else \
                "Disabled, but the old process did not stop in 6 s."
        # uninstall / delete
        if job["loaded"]:
            self._bootout(label)
        self.launchctl(["enable", target])       # leave no stale entry in the disabled table
        moved = []
        if job["_installed"]:
            moved.append(self._to_trash(job["_installed"]))
        if action == "delete":
            if job["_parked"]:
                moved.append(self._to_trash(job["_parked"]))
            if also_source and job["_source"]:
                _name, wdir = self.watcher_of(job["_source"])
                moved.append(self._to_trash(wdir if wdir else job["_source"]))
        if not moved:
            return "Nothing was installed. No file moved."
        return "Moved to the Trash: " + ", ".join(self.short(p) for p in moved)

    # -- edits --

    def _lint_text(self, text, label):
        """Validate plist text for `label`. Returns the parsed spec."""
        if not isinstance(text, str) or not text.strip():
            raise OpsError("The plist is empty")
        if len(text.encode("utf-8")) > PLIST_MAX:
            raise OpsError("The plist is larger than %d bytes" % PLIST_MAX)
        os.makedirs(self.data, exist_ok=True)
        tmp = os.path.join(self.data, "lint-%d-%d.plist" % (os.getpid(), threading.get_ident()))
        try:
            with open(tmp, "w") as f:
                f.write(text)
            r = self._run(["/usr/bin/plutil", "-lint", tmp])
            if r is None:
                raise OpsError("plutil did not answer", 502)
            if r.returncode != 0:
                raise OpsError("plutil refuses it: %s" % (r.stdout or r.stderr or "").replace(tmp, "plist").strip()[:300])
            spec, err, _ = read_plist(tmp, self._run)
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
        if spec is None:
            raise OpsError("The plist does not parse: %s" % err)
        if spec.get("Label") != label:
            raise OpsError("The Label must stay %s" % label)
        if not (spec.get("ProgramArguments") or spec.get("Program")):
            raise OpsError("The plist needs ProgramArguments or Program")
        return spec

    def _backup(self, label, path, tag):
        if not path or not os.path.exists(path):
            return None
        bdir = os.path.join(self.data, "backups", label)
        os.makedirs(bdir, exist_ok=True)
        dst = os.path.join(bdir, "%s-%s.plist" % (time.strftime("%Y%m%d-%H%M%S"), tag))
        shutil.copyfile(path, dst)
        for old in sorted(os.listdir(bdir))[:-20]:
            self._to_trash(os.path.join(bdir, old))
        return dst

    def _write_plist(self, job, text):
        """Put new plist text in the source and in the installed copy, and
        reload the job when launchd holds it. On a failed load the previous
        files go back and the previous job loads again."""
        label = job["label"]
        targets = [(p, tag) for p, tag in ((job["_source"], "source"), (job["_installed"], "installed")) if p]
        if not targets and job["_parked"]:
            targets = [(job["_parked"], "parked")]
        if not targets:
            raise OpsError("This job has no plist file to write")
        backups = [(p, self._backup(label, p, tag)) for p, tag in targets]
        for p, _tag in targets:
            _atomic_write(p, text, 0o644)
        if not job["loaded"]:
            self._mark(label)
            return "Saved. The job is not loaded, so nothing was reloaded."
        self._bootout(label)
        ok, err = self._bootstrap(label, job["_installed"])
        if ok:
            self._mark(label)
            return "Saved and reloaded."
        for p, b in backups:
            if b:
                with open(b, "rb") as f:
                    _atomic_write(p, f.read(), 0o644)
        self._bootout(label)
        back, err2 = self._bootstrap(label, job["_installed"])
        raise OpsError("launchd refused the new plist (%s). The previous version is back%s."
                       % (err, "" if back else ", but it did not load: " + err2), 502)

    def _editable(self, job):
        if job["owner"] != "ours":
            raise OpsError("The dashboard does not edit a job it does not own")
        if job["managed"]:
            raise OpsError("Settings > routines owns this job's plist")

    def save_plist(self, label, text):
        self._writable()
        job = self.find(label)
        self._editable(job)
        self._lint_text(text, label)
        with self._lock(label):
            try:
                msg = self._write_plist(job, text)
            except OpsError as e:
                self._audit(label, "edit", False, str(e))
                raise
        self._audit(label, "edit", True, msg)
        self._cache.pop("sources", None)
        return {"ok": True, "message": msg}

    def schedule_spec(self, kind, value):
        """Validate a schedule from the editor -> (StartInterval, slots)."""
        if kind == "interval":
            try:
                n = int(value)
            except (TypeError, ValueError) as err:
                raise OpsError("The interval is a whole number of seconds") from err
            if not 10 <= n <= 60 * 86400:
                raise OpsError("The interval must be from 10 seconds to 60 days")
            return n, None
        if kind == "calendar":
            try:
                return None, parse_slots(value if isinstance(value, str) else json.dumps(value))
            except ValueError as err:
                raise OpsError(str(err)) from err
        if kind == "none":
            return None, None
        raise OpsError("Unknown schedule kind")

    def preview_schedule(self, kind, value):
        n, slots = self.schedule_spec(kind, value)
        now = time.time()
        upcoming = []
        if slots:
            t = now
            for _ in range(3):
                t = next_fire(slots, t)
                if not t:
                    break
                upcoming.append(t)
        text = ("every " + _span(n)) if n else (describe_calendar(slots) if slots else "no timer")
        return {"ok": True, "text": text, "upcoming": upcoming, "slots": len(slots) if slots else 0}

    def save_schedule(self, label, kind, value):
        self._writable()
        job = self.find(label)
        self._editable(job)
        if not job["_text"]:
            raise OpsError("This plist is not XML text. Edit it by hand.")
        n, slots = self.schedule_spec(kind, value)
        old = job["_spec"]
        want = {k: v for k, v in old.items() if k not in ("StartInterval", "StartCalendarInterval")}
        if n:
            want["StartInterval"] = n
        if slots:
            ordered = [{k: s[k] for k in ("Month", "Day", "Weekday", "Hour", "Minute") if k in s} for s in slots]
            want["StartCalendarInterval"] = ordered[0] if len(ordered) == 1 else ordered
        lost = False
        try:
            text = edit_top_key(job["_text"], "StartInterval", value_xml(n) if n else None)
            text = edit_top_key(text, "StartCalendarInterval",
                                value_xml(want["StartCalendarInterval"]) if slots else None)
            got = self._lint_text(text, label)
            if got != want:
                raise ValueError("the text edit changed something else")
        except (ValueError, OpsError):
            text = plistlib.dumps(want, fmt=plistlib.FMT_XML, sort_keys=False).decode()
            self._lint_text(text, label)
            lost = True
        with self._lock(label):
            try:
                msg = self._write_plist(job, text)
            except OpsError as e:
                self._audit(label, "schedule", False, str(e))
                raise
        if lost:
            msg += " The comments in the plist did not survive this edit."
        self._audit(label, "schedule", True, msg)
        self._cache.pop("sources", None)
        return {"ok": True, "message": msg}

    def save_note(self, label, patch):
        self._writable()
        self.find(label)
        notes = self.notes()
        cur = dict(_d(notes.get(label)))
        if "note" in patch:
            cur["note"] = str(patch["note"] or "")[:2000]
        if "keepalive_reason" in patch:
            cur["keepalive_reason"] = str(patch["keepalive_reason"] or "")[:500]
        if "freshness" in patch:
            fr = patch["freshness"]
            if isinstance(fr, dict) and str(fr.get("path") or "").strip():
                hours = _f(fr.get("max_age_h"), 0)
                if not 0 < hours <= 24 * 366:
                    raise OpsError("The age limit is a number of hours above 0")
                cur["freshness"] = {"path": str(fr["path"]).strip()[:500], "max_age_h": hours}
            else:
                cur.pop("freshness", None)
        cur = {k: v for k, v in cur.items() if v}
        if cur:
            notes[label] = cur
        else:
            notes.pop(label, None)
        self._save("notes.json", notes)
        return {"ok": True, "message": "Saved."}

    def set_expiry(self, label, raw):
        """Set or clear a watcher's end date (config.json expires_utc). The
        watcher reads its config on each poll, so no reload is necessary."""
        self._writable()
        job = self.find(label)
        w = job.get("watcher")
        if not w:
            raise OpsError("Only a watcher has an end date")
        raw = (raw or "").strip()
        if raw and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
            raise OpsError("The date must be YYYY-MM-DD (blank = never)")
        path = os.path.join(w["dir"], "config.json")
        try:
            with open(path) as f:
                cfg = json.load(f) or {}
        except (OSError, ValueError) as err:
            raise OpsError("Cannot read the watcher's config.json", 500) from err
        cfg["expires_utc"] = (raw + "T00:00:00+00:00") if raw else None
        _atomic_write(path, json.dumps(cfg, indent=2) + "\n")
        self._audit(label, "expiry", True, raw or "never")
        return {"ok": True, "message": "End date set to %s." % (raw or "never")}


# ---- routes -------------------------------------------------------------------

def register(app, ops):
    """Attach the /ops/api routes to the Flask app."""
    from flask import jsonify, request

    global DATA_DIR
    DATA_DIR = os.path.dirname(ops.data)

    def guarded(fn):
        def run(*a, **kw):
            try:
                return jsonify(fn(*a, **kw))
            except OpsError as e:
                return jsonify({"ok": False, "error": str(e)}), e.status
            except Exception as e:  # the page shows the reason; a stack trace helps nobody there
                app.logger.exception("ops route failed")
                return jsonify({"ok": False, "error": "%s: %s" % (type(e).__name__, e)}), 500
        run.__name__ = "ops_" + fn.__name__
        return run

    def body():
        # A JSON body and nothing else: a form post from another page (which a
        # browser sends with no preflight) thus never reaches an action.
        if not request.is_json:
            raise OpsError("The request must carry a JSON body.", 415)
        b = request.get_json(silent=True)
        return b if isinstance(b, dict) else {}

    @app.route("/ops/api/overview")
    @guarded
    def overview():
        week = request.args.get("window") == "7d"
        return ops.overview(168, 56) if week else ops.overview(24, 48)

    @app.route("/ops/api/job/<label>")
    @guarded
    def job(label):
        return ops.detail(label)

    @app.route("/ops/api/job/<label>/action", methods=["POST"])
    @guarded
    def job_action(label):
        b = body()
        return ops.act(label, str(b.get("action") or ""), also_source=bool(b.get("also_source")))

    @app.route("/ops/api/job/<label>/plist", methods=["POST"])
    @guarded
    def job_plist(label):
        return ops.save_plist(label, body().get("text"))

    @app.route("/ops/api/job/<label>/schedule", methods=["POST"])
    @guarded
    def job_schedule(label):
        b = body()
        return ops.save_schedule(label, str(b.get("kind") or ""), b.get("value"))

    @app.route("/ops/api/job/<label>/note", methods=["POST"])
    @guarded
    def job_note(label):
        return ops.save_note(label, body())

    @app.route("/ops/api/job/<label>/expiry", methods=["POST"])
    @guarded
    def job_expiry(label):
        return ops.set_expiry(label, body().get("expires"))

    @app.route("/ops/api/schedule/preview", methods=["POST"])
    @guarded
    def schedule_preview():
        b = body()
        return ops.preview_schedule(str(b.get("kind") or ""), b.get("value"))

    @app.route("/ops/api/discord")
    @guarded
    def discord():
        return ops.discord()

    @app.route("/ops/api/discord/policy", methods=["POST"])
    @guarded
    def discord_policy():
        pol = ops.set_policy(body())
        return {"ok": True, "discord": pol["discord"]}

    @app.route("/ops/api/discord/held", methods=["POST"])
    @guarded
    def discord_held():
        return ops.held_action(str(body().get("action") or ""))

    @app.route("/ops/api/discord/test", methods=["POST"])
    @guarded
    def discord_test():
        body()
        return ops.discord_test()
