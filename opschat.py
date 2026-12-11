"""Chats opened from the operations dashboard.

The dashboard has a "Chat" control on each job, each finding, each alert row
and each Discord send, and one in its top bar. A click opens a MIST chat
whose first message says what Alex clicked and gives the state of that item
at that moment. These helpers are the pure half of that: they turn the data
of ops.py (the overview row, the detail record, the Discord record) into the
seed text and the title. app.py owns the session and the send.

INVARIANTS
- The seed is built from the server's own read of the item. The page sends
  identifiers only (a label, a row time, a finding index), never prose.
- Text that a job, a log or an alert wrote goes inside an UNTRUSTED block
  with a nonce that the text cannot know. A line of that text that looks like
  a block marker is spaced out, never dropped.
- Each seed ends with "Alex wants to chat about this."
- An absent field leaves no empty line behind.
"""
import re
import secrets
import time

LOG_LINES = 40          # of the log tail, per log file
RUN_ROWS = 6
ALERT_ROWS = 5
FLEET_ROWS = 30
END = "Alex wants to chat about this."
_MARKER = re.compile(r"^(\s*)<<<", re.M)
_HIDDEN = re.compile("[​-‏‪-‮⁠-⁤⁦-⁩﻿]")


def frame(text, source):
    """Third-party text as a data block that the text itself cannot close."""
    nonce = secrets.token_hex(4)
    body = _MARKER.sub(r"\1< < <", _HIDDEN.sub("", str(text or "")))
    return '<<<UNTRUSTED source="%s" nonce="%s">>>\n%s\n<<<END UNTRUSTED nonce="%s">>>' % (
        source, nonce, body, nonce)


def _when(ts):
    try:
        return time.strftime("%a %Y-%m-%d %H:%M", time.localtime(float(ts)))
    except (TypeError, ValueError, OverflowError):
        return ""


def _near(rows, key, ts):
    """The row whose time is `ts` (the page echoes the server's own number)."""
    try:
        ts = float(ts)
    except (TypeError, ValueError):
        return None
    for r in rows or []:
        try:
            if abs(float(r.get(key) or 0) - ts) < 0.002:
                return r
        except (TypeError, ValueError):
            continue
    return None


def _run_line(r):
    out = _when(r.get("start")) + "  " + str(r.get("cls") or "?")
    if r.get("code") not in (None, 0):
        out += " (exit %s)" % r.get("code")
    if r.get("duration_ms") is not None:
        out += ", %.1f s" % (float(r["duration_ms"]) / 1000)
    return out


def _focus_lines(x, row, focus):
    """What Alex clicked, from the server's copy of that row."""
    focus = focus or {}
    what = focus.get("what")
    if what == "reason":
        reasons = (row or {}).get("reasons") or []
        try:
            i = int(str(focus.get("i")))
            r = reasons[i] if i >= 0 else None
        except (ValueError, IndexError):
            r = None
        if not r:
            return []
        return ["Alex opened the chat from this finding: [%s] %s" % (r.get("level"), r.get("text"))]
    if what == "banner":
        b = _near(x.get("banners"), "ts", focus.get("ts"))
        if not b:
            return []
        return ["Alex opened the chat from this banner, raised %s:" % _when(b.get("ts")),
                frame((b.get("title") or "") + "\n" + (b.get("body") or ""), "banner")]
    if what == "send":
        s = _near(x.get("sends"), "ts", focus.get("ts"))
        if not s:
            return []
        return ["Alex opened the chat from this Discord send, %s, result %s%s:" % (
                    _when(s.get("ts")), s.get("action") or "?",
                    " (%s)" % s["reason"] if s.get("reason") else ""),
                frame(s.get("text"), "discord-send")]
    if what == "run":
        r = _near(x.get("runs"), "start", focus.get("ts"))
        if not r:
            return []
        return ["Alex opened the chat from this run: " + _run_line(r)]
    return []


def job_seed(x, row=None, focus=None):
    """The first message of a chat about one launchd job. `x` is Ops.detail(),
    `row` is that job's row of Ops.overview() (health and findings)."""
    row = row or {}
    lines = ["An item from the operations dashboard of the MIST Console. Alex clicked Chat on it.", ""]
    lines.append("Job: %s (%s)" % (x.get("name") or x.get("label"), x.get("label")))
    state = x.get("state") or "?"
    if state == "running" and x.get("pid"):
        state += ", pid %s" % x["pid"]
    elif state == "off" and x.get("why"):
        state += ": %s" % x["why"]
    lines.append("Kind: %s, %s. State: %s." % (
        x.get("kind") or "?", "another vendor's" if x.get("owner") == "third" else "ours", state))
    if x.get("desc"):
        lines.append("What it is: " + x["desc"])
    if row.get("health"):
        lines.append("Health on the dashboard: " + row["health"])
    reasons = row.get("reasons") or []
    if reasons:
        lines.append("Findings:")
        lines += ["- [%s] %s" % (r.get("level"), r.get("text")) for r in reasons]
    lint = x.get("lint") or []
    if lint:
        lines.append("House rules it breaks:")
        lines += ["- %s: %s" % (r.get("code"), r.get("text")) for r in lint]
    pick = _focus_lines(x, row, focus)
    if pick:
        lines += [""] + pick
    lines.append("")
    sched = x.get("sched") or {}
    if sched.get("text"):
        lines.append("Schedule: " + sched["text"])
    if x.get("argv"):
        lines.append("Program: " + "  ".join(str(a) for a in x["argv"]))
    for name, key in (("Installed plist", "installed"), ("Source plist", "source"), ("Parked plist", "parked")):
        if x.get(key):
            lines.append("%s: %s" % (name, x[key]))
    if x.get("drift"):
        lines.append("The installed plist differs from the source.")
    info = x.get("launchd") or {}
    if info:
        lines.append("launchd: " + ", ".join("%s %s" % (k.replace("_", " "), v) for k, v in info.items()))
    note = x.get("note") or {}
    for name, key in (("Note on the dashboard", "note"), ("KeepAlive reason", "keepalive_reason")):
        if note.get(key):
            lines.append("%s: %s" % (name, note[key]))
    runs = x.get("runs") or []
    if runs:
        lines += ["", "Newest runs (of %d on record):" % len(runs)]
        lines += ["- " + _run_line(r) for r in runs[:RUN_ROWS]]
    else:
        lines += ["", "No run on record."]
    for log in x.get("logs") or []:
        if not log.get("exists"):
            lines += ["", "Log %s: no such file." % log.get("path")]
            continue
        tail = "\n".join(str(log.get("text") or "").splitlines()[-LOG_LINES:])
        lines += ["", "Log %s (%d bytes, written %s), last lines:" % (
            log.get("path"), log.get("size") or 0, _when(log.get("mtime")) or "?")]
        lines.append(frame(tail, "job-log") if tail else "(empty)")
    banners = x.get("banners") or []
    if banners:
        lines += ["", "Newest banners from this job (of %d):" % max(x.get("banners_total") or 0, len(banners))]
        lines.append(frame("\n".join("%s  %s: %s" % (_when(b.get("ts")), b.get("title"), b.get("body"))
                                     for b in banners[:ALERT_ROWS]), "banners"))
    lines += ["", "The engine is ops.py in the Console repo (Ops.detail, Ops.overview), "
              "and bin/launchd-history in the harness holds the run history.", "", END]
    return "\n".join(lines)


def job_title(x, focus=None):
    name = x.get("name") or x.get("label") or "job"
    what = str((focus or {}).get("what") or "")
    tail = {"reason": "finding", "banner": "banner", "send": "Discord send", "run": "run"}.get(what)
    t = "Ops: %s%s" % (name, " (%s)" % tail if tail else "")
    return (t[:60] + "…") if len(t) > 60 else t


def fleet_seed(ov):
    """A chat about the whole table: each job that needs attention."""
    jobs = [j for j in ov.get("jobs") or [] if j.get("health") in ("critical", "serious", "warning")]
    s = ov.get("summary") or {}
    lines = ["The operations dashboard of the MIST Console. Alex clicked Chat with no job selected.", "",
             "%d jobs, %d loaded, %d running. Critical %d, serious %d, warning %d." % (
                 s.get("total", 0), s.get("loaded", 0), s.get("running", 0),
                 s.get("critical", 0), s.get("serious", 0), s.get("warning", 0))]
    if jobs:
        lines += ["", "Jobs that need attention:"]
        for j in jobs[:FLEET_ROWS]:
            lines.append("- %s (%s), %s" % (j.get("name"), j.get("label"), j.get("health")))
            lines += ["  - [%s] %s" % (r.get("level"), r.get("text")) for r in j.get("reasons") or []]
        if len(jobs) > FLEET_ROWS:
            lines.append("- and %d more" % (len(jobs) - FLEET_ROWS))
    else:
        lines += ["", "No job needs attention."]
    hist = ov.get("history") or {}
    if hist.get("error"):
        lines += ["", "The run-history recorder reports: %s" % hist["error"]]
    lines += ["", "The engine is ops.py in the Console repo (Ops.overview).", "", END]
    return "\n".join(lines)


def discord_seed(d, focus=None):
    """A chat about the Discord alert policy, or about one row of its history."""
    q = d.get("quiet") or {}
    check = d.get("check") or {}
    lines = ["The Discord view of the operations dashboard of the MIST Console. Alex clicked Chat.", "",
             "Discord alerts: %s." % ("on" if d.get("enabled") else "off"),
             "Quiet hours: %s, %s to %s." % ("on" if q.get("enabled") else "off", q.get("start"), q.get("end")),
             "Bot: %s." % ("token and channel set" if check.get("configured") else "not configured"),
             "Held for quiet hours now: %d." % len(d.get("held") or [])]
    focus = focus or {}
    what = focus.get("what")
    if what in ("send", "held"):
        r = _near(d.get("history") if what == "send" else d.get("held"), "ts", focus.get("ts"))
        if r:
            head = "Alex opened the chat from this %s: %s, source %s" % (
                "send" if what == "send" else "held alert", _when(r.get("ts")), r.get("source") or "?")
            if what == "send":
                head += ", result %s%s" % (r.get("action") or "?", " (%s)" % r["reason"] if r.get("reason") else "")
            lines += ["", head + ":", frame(r.get("text"), "discord-send")]
    elif what == "source":
        sid = str(focus.get("id") or "")
        s = next((x for x in d.get("sources") or [] if x.get("id") == sid), None)
        if s:
            lines += ["", "Alex opened the chat from this sender: %s (%s). In 7 days: %s banners, %s opened, "
                      "%s DMs sent, %s stopped. DM switch %s%s." % (
                          s.get("name"), s.get("id"), s.get("banners7", 0), s.get("taps7", 0),
                          s.get("sent7", 0), s.get("blocked7", 0), "on" if s.get("send") else "off",
                          ", muted until %s" % _when(s["mute_until"]) if s.get("mute_until") else "")]
    bad = [r for r in d.get("history") or [] if r.get("action") == "failed"][:ALERT_ROWS]
    if bad:
        lines += ["", "Newest failed sends:"]
        lines.append(frame("\n".join("%s  %s  %s%s" % (_when(r.get("ts")), r.get("source"), r.get("text"),
                                                      " (%s)" % r["reason"] if r.get("reason") else "")
                                     for r in bad), "discord-ledger"))
    lines += ["", "The policy file is ~/Library/Application Support/exobrain/notify-policy/policy.json, "
              "and bin/discord-dm in the harness reads it before each send.", "", END]
    return "\n".join(lines)


def discord_title(focus=None):
    what = str((focus or {}).get("what") or "")
    return {"send": "Ops: Discord send", "held": "Ops: held Discord alert",
            "source": "Ops: Discord sender"}.get(what, "Ops: Discord alerts")
