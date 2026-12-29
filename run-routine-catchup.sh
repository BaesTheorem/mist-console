#!/bin/bash
# run-routine-catchup.sh <routine-dir> <HH:MM> [cutoff-HH:MM]
# run-routine-catchup.sh <routine-dir> <HH:MM> weekly:<weekday>:<grace-hours>
# Wrapper around run-routine.sh for routines that SHOULD catch up on wake if the
# machine was asleep at their scheduled time (e.g. the morning briefing: a late
# briefing beats no briefing). Runs at most once per calendar day, and only the
# latest slot, so a multi-day sleep produces exactly ONE run, not a backlog.
#
# launchd fires a missed StartCalendarInterval job once when the machine wakes
# (and RunAtLoad fires it on login/boot). This wrapper decides whether that fire
# should actually run:
#   - skip if it already ran today (per-day marker)      -> no double runs
#   - skip if we are before today's scheduled time       -> no overnight/dark-wake runs
#   - skip if we are past the optional cutoff time        -> too stale to bother
#   - skip if today's incomplete attempts reached the limit -> no run-all-day loop
#   - otherwise run, and stamp the marker with today
#
# A run that ends incomplete (exit 75 from run-routine.sh) or that the budget
# stopped (exit 124) leaves the marker unstamped, so the next fire of the plist
# tries again. Give the plist some later slots for that. ROUTINE_DAY_ATTEMPTS
# (default 3) limits the attempts in one day, and one banner says when the
# limit is reached.
#
# Weekly form, for a routine with one run each week: the slot is the last
# <weekday> (0 = Sunday, as in launchd) at <HH:MM>. A fire runs the routine when
# no run completed on or after the slot's day and the slot is not older than
# <grace-hours>. So the plist can hold retry slots on the slot's day and on the
# next day, and a fire on a different day does not run a second review. A fire
# after the window sends one banner for that week, so that a week with no run is
# not silent. Added 2026-12-29: the weekly review had one slot and no wrapper,
# and a 5-minute network outage at that slot on 2026-12-27 lost the week.
set -e
DIR="$1"
SCHED="$2"                 # e.g. "08:00"
CUTOFF="$3"                # optional: latest run time ("18:00"), or weekly:<weekday>:<grace-hours>
[ -n "$DIR" ] && [ -n "$SCHED" ] || { echo "usage: run-routine-catchup.sh <dir> <HH:MM> [cutoff-HH:MM | weekly:<weekday>:<grace-hours>]"; exit 2; }

today=$(date +%Y-%m-%d)
now_epoch=$(date +%s)
sched_epoch=$(date -j -f "%Y-%m-%d %H:%M" "$today $SCHED" +%s)

# Weekly form: move the slot from today to the last <weekday> at SCHED.
slot_day=""
if [[ "$CUTOFF" =~ ^weekly:([0-6]):([0-9]+)$ ]]; then
	weekday="${BASH_REMATCH[1]}"
	grace_h="${BASH_REMATCH[2]}"
	back=$(( ( $(date +%w) - weekday + 7 ) % 7 ))
	slot_day=$(date -v-"${back}"d +%Y-%m-%d)
	sched_epoch=$(date -j -f "%Y-%m-%d %H:%M" "$slot_day $SCHED" +%s)
	if [ "$now_epoch" -lt "$sched_epoch" ]; then
		# Today is the weekday, but SCHED has not come: the last slot was 7 days ago.
		slot_day=$(date -v-"$(( back + 7 ))"d +%Y-%m-%d)
		sched_epoch=$(date -j -f "%Y-%m-%d %H:%M" "$slot_day $SCHED" +%s)
	fi
	CUTOFF=""
elif [[ "$CUTOFF" == weekly:* ]]; then
	echo "usage: weekly:<weekday 0-6>:<grace-hours>, got '$CUTOFF'"; exit 2
fi

marker_dir="${ROUTINE_MARKER_DIR:-$HOME/.mist/routine-markers}"
marker="$marker_dir/$DIR.lastrun"
mkdir -p "$marker_dir"
notify="${ROUTINE_NOTIFY:-$HOME/Documents/Exobrain harness/mist-voice/bin/mist-notify}"

last=""
[ -f "$marker" ] && last=$(cat "$marker" 2>/dev/null || true)
[[ "$last" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || last=""

if [ -n "$slot_day" ]; then
	# A run on or after the slot's day is this week's run. (ISO dates sort as text.)
	if [ -n "$last" ] && [ ! "$last" \< "$slot_day" ]; then
		echo "[$(date '+%Y-%m-%d %H:%M:%S')] SKIP $DIR. Ran $last, which covers the slot of $slot_day $SCHED."
		exit 0
	fi
	if [ "$now_epoch" -gt $(( sched_epoch + grace_h * 3600 )) ]; then
		missed="$marker_dir/$DIR.missed"
		if [ "$(cat "$missed" 2>/dev/null)" != "$slot_day" ]; then
			echo "$slot_day" > "$missed.tmp" && mv "$missed.tmp" "$missed"
			if [ -x "$notify" ]; then
				"$notify" "$DIR did not run for the week of $slot_day. Its slot was $SCHED and the ${grace_h}-hour window is closed. Start it from a chat if you want it." \
					"MIST routine missed its week" Basso "$HOME/Library/Logs/mist-routines.log" --discord || true
			fi
		fi
		echo "[$(date '+%Y-%m-%d %H:%M:%S')] SKIP $DIR. The slot of $slot_day $SCHED is older than ${grace_h} h. No run."
		exit 0
	fi
elif [ "$last" = "$today" ]; then
	# Already ran today: no second run.
	echo "[$(date '+%Y-%m-%d %H:%M:%S')] SKIP $DIR — already ran today ($today)."
	exit 0
fi

# Before today's scheduled time (e.g. a 3am dark-wake fire)? Wait for the real slot.
if [ "$now_epoch" -lt "$sched_epoch" ]; then
	echo "[$(date '+%Y-%m-%d %H:%M:%S')] SKIP $DIR — before scheduled $SCHED today; not an on-wake catch-up."
	exit 0
fi

# Past the cutoff? A morning briefing at dinnertime is too stale to be useful.
if [ -n "$CUTOFF" ]; then
	cutoff_epoch=$(date -j -f "%Y-%m-%d %H:%M" "$today $CUTOFF" +%s)
	if [ "$now_epoch" -gt "$cutoff_epoch" ]; then
		echo "[$(date '+%Y-%m-%d %H:%M:%S')] SKIP $DIR — past cutoff $CUTOFF; too stale for a catch-up run."
		exit 0
	fi
fi

# Attempt limit. The count is of runs that started today, and it starts again at
# 0 each day. Added 2026-12-11 with the retry slots: before that, a run that the
# 45-minute budget stopped stamped the day, and no later fire tried again (the
# 2026-11-29 morning had no briefing for that reason).
attempts_file="$marker_dir/$DIR.attempts"
max_day="${ROUTINE_DAY_ATTEMPTS:-3}"
a_day=""; a_n=0
[ -f "$attempts_file" ] && read -r a_day a_n < "$attempts_file" || true
[ "$a_day" = "$today" ] || a_n=0
case "$a_n" in ''|*[!0-9]*) a_n=0 ;; esac
if [ "$a_n" -ge "$max_day" ]; then
	echo "[$(date '+%Y-%m-%d %H:%M:%S')] SKIP $DIR. $a_n attempts today did not finish; the limit is $max_day. Next try: tomorrow."
	exit 0
fi

# Concurrency guard: an atomic mkdir lock, so two near-simultaneous fires (the
# 08:00 StartCalendarInterval tick + a RunAtLoad on login at 08:00:xx) can't both
# run. Held for the whole run, released on any exit. This replaces the old
# "stamp the day-marker BEFORE exec" trick — which prevented double-runs but also
# burned the day on a transient failure (marker said "ran today", so no fire ever
# retried, and a dropped connection meant NO briefing at all: the 2026-07-20
# incident). Now the marker is stamped only AFTER a genuinely complete run.
# The lock dir holds the pid of the run that owns it. A live pid means a live
# run, whatever the lock's age: on a sleeping laptop the watchdog's sleep stops
# too, so a real run can last hours of wall time (07:41 to 10:51 on
# 2026-12-19). A dead pid means a crashed run. Lock age decides only for an
# old lock with no pid file. Readers: news/news_paths.py routine_lock_alive().
lock="$marker_dir/$DIR.lock"
if ! mkdir "$lock" 2>/dev/null; then
	lock_age=$(( now_epoch - $(stat -f %m "$lock" 2>/dev/null || echo "$now_epoch") ))
	lock_pid=$(cat "$lock/pid" 2>/dev/null || true)
	if [ -n "$lock_pid" ] && kill -0 "$lock_pid" 2>/dev/null; then
		echo "[$(date '+%Y-%m-%d %H:%M:%S')] SKIP $DIR — run $lock_pid holds the lock ($lock, ${lock_age}s old); not double-running."
		exit 0
	elif [ -n "$lock_pid" ] || [ "$lock_age" -gt 3600 ]; then
		echo "[$(date '+%Y-%m-%d %H:%M:%S')] $DIR — reclaiming stale lock ($lock, ${lock_age}s old, pid ${lock_pid:-none})."
		rm -f "$lock/pid"; rmdir "$lock" 2>/dev/null
		mkdir "$lock" 2>/dev/null || { echo "[$(date '+%Y-%m-%d %H:%M:%S')] SKIP $DIR — lock race after reclaim; backing off."; exit 0; }
	else
		echo "[$(date '+%Y-%m-%d %H:%M:%S')] SKIP $DIR — another run holds the lock ($lock, ${lock_age}s old); not double-running."
		exit 0
	fi
fi
echo $$ > "$lock/pid"
trap 'rm -f "$lock/pid"; rmdir "$lock" 2>/dev/null' EXIT

# Run (possibly a late catch-up). Signal transient-incomplete via exit 75 so we
# can tell "finished" from "gave up after a network blip".
diff_min=$(( (now_epoch - sched_epoch) / 60 ))
a_n=$((a_n + 1))
printf '%s %s\n' "$today" "$a_n" > "$attempts_file.tmp" && mv "$attempts_file.tmp" "$attempts_file"
echo "[$(date '+%Y-%m-%d %H:%M:%S')] RUN $DIR — scheduled $SCHED, Δ ${diff_min}m (catch-up ok), attempt $a_n/$max_day today."
runner="${ROUTINE_RUNNER:-$(cd "$(dirname "$0")" && pwd)/run-routine.sh}"
set +e
ROUTINE_SIGNAL_TRANSIENT=1 /bin/bash "$runner" "$DIR"
rc=$?
set -e

if [ "$rc" -eq 75 ] || [ "$rc" -eq 124 ]; then
	# Incomplete: a transient failure that outlived the in-process retries (75),
	# or a run that the budget stopped (124). Leave the marker UNSTAMPED so the
	# next launchd fire (a retry slot, a later wake) tries again, as long as we
	# are still inside today's [SCHED, CUTOFF] window and under the attempt limit.
	echo "[$(date '+%Y-%m-%d %H:%M:%S')] $DIR — incomplete (rc=$rc), attempt $a_n/$max_day; marker left unstamped so a later fire retries."
	if [ "$a_n" -ge "$max_day" ] && [ -x "$notify" ]; then
		"$notify" "$DIR did not finish in $a_n attempts today. The next try is tomorrow." \
			"MIST routine gave up" Basso "$HOME/Library/Logs/mist-routines.log" --discord || true
	fi
	# 75 stays quiet (exit 0) so the session-start hook does not light a FAIL
	# for a network blip. A stopped run keeps its 124: it is not a blip.
	[ "$rc" -eq 75 ] && exit 0
	exit "$rc"
fi

# Reaching here means either success or a genuine failure. Either way, stamp the
# day-marker: on success we're done; on a genuine (config/auth/unknown) failure
# we don't want to re-run all day — the nonzero exit surfaces it as a FAIL to fix.
echo "$today" > "$marker"
exit "$rc"
