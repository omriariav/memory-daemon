"""Read-only health reporting for the scheduler and its routines."""
import datetime
import hashlib
import os
import re
import subprocess
import time
from pathlib import Path

from . import claude_bridge, config, invalid_routines, sleepclock, state


DEFAULT_LAUNCHD_LABEL = "com.memory-daemon"
MAINTENANCE_LAUNCHD_LABEL = "com.memory-daemon-maintenance"
CALENDAR_LAUNCHD_LABEL = "com.memory-daemon-calendar"
LEGACY_LAUNCHD_LABEL = "com.workspace-daemon"
TICK_STALE_INTERVALS = 2
# Two ticks further apart than this mean the machine slept in between: the
# gap adds nothing to a routine's awake time.
AWAKE_GAP_CAP_SECONDS = 30 * 60
# Memory-sink failures older than this no longer count as an open issue.
MEMORY_ERROR_WINDOW_SECONDS = 24 * 3600
# Consecutive failed memory adds (no success between them) that make an
# explicit store-health alert, see memory_add_streaks.
ADD_FAILURE_STREAK = 5
# A rejected calendar match counts as a review item for this long.
MEETING_MATCH_WINDOW_SECONDS = 24 * 3600
_LOG_LINE = re.compile(r"^(?P<at>\S+)\s+(?P<message>.*)$")
_TICK_PREFIX = (
    r"^tick(?:\[(?P<id>[^\]]+)\])?"
    r"(?:\((?P<group>capture|maintenance|calendar|all)\))?"
)
_TICK_DUE = re.compile(
    _TICK_PREFIX + r": due=(?P<ids>.*?)"
    r"(?P<dry> \(dry-run\))?$"
)
_TICK_DONE = re.compile(_TICK_PREFIX + r" done:")
_TICK_SKIPPED = re.compile(
    _TICK_PREFIX + r" skipped(?: routines=(?P<ids>.*?))?(?: —|$)"
)
_TICK_NOOP = re.compile(
    _TICK_PREFIX + r": (?:no routines due(?P<dry> \(dry-run\))?|paused: .*)$"
)
# Written by the tick preflight (lid closed / dark wake / offline): nothing ran.
_TICK_PREFLIGHT = re.compile(
    _TICK_PREFIX + r" skipped: (?P<why>lid closed|dark wake|offline)$"
)
_TICK_TOTALS = re.compile(r"(?P<errors>\d+) error\(s\)")
# Routines a budget cap held: written by the daemon after the totals.
_TICK_HELD = re.compile(r" held=(\S+)")
_ROUTINE_ERROR = re.compile(
    r"^routine=(?P<id>\S+)\b.*\b(?:ERROR|FATAL)\b"
)


def _empty_history():
    return {"latest": None, "latest_by_group": {}, "routines": {},
            "skipping_since": {}, "streaks": {}, "interrupted": {},
            "tick_epochs": []}
_LEGACY_TICK_KEY = "<legacy>"


def _routine_role(routine):
    """Explicit semantic purpose label; never infer intent from transport."""
    role = routine.get("role")
    return (
        role
        if isinstance(role, str) and role in config.VALID_ROUTINE_ROLES
        else "-"
    )


def _routine_sources(routine):
    """Declared connector kinds, in first-seen order."""
    kinds = list(dict.fromkeys(
        source.get("kind")
        for source in config.sources(routine)
        if source.get("kind")
    ))
    return "+".join(kinds) or "-"


def probe_launchd(label=DEFAULT_LAUNCHD_LABEL, uid=None):
    """Return selected launchd state without exposing the job environment."""
    uid = os.getuid() if uid is None else uid
    target = f"gui/{uid}/{label}"
    try:
        result = subprocess.run(
            ["launchctl", "print", target],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "loaded": False,
            "label": label,
            "detail": (
                "launchctl unavailable"
                if isinstance(exc, OSError)
                else "launchctl timed out"
            ),
        }
    if result.returncode != 0:
        return {"loaded": False, "label": label, "detail": "not loaded"}

    output = result.stdout

    def text_field(name):
        match = re.search(
            rf"^\s*{re.escape(name)} = (?P<value>.+?)\s*$",
            output,
            re.MULTILINE,
        )
        return match.group("value") if match else None

    def int_field(name):
        value = text_field(name)
        try:
            return int(value) if value is not None else None
        except ValueError:
            return None

    interval = re.search(r"^\s*run interval = (\d+) seconds\s*$", output, re.MULTILINE)
    return {
        "loaded": True,
        "label": label,
        "state": text_field("state") or "loaded",
        "pid": int_field("pid"),
        "runs": int_field("runs"),
        "last_exit": int_field("last exit code"),
        "interval_seconds": int(interval.group(1)) if interval else None,
    }


def read_tick_history(path, max_bytes=32 * 1024 * 1024):
    """Summarize coordinator ticks and the last result for every routine.

    `streaks[routine]` describes the current run of failed ticks: `errors`
    (ticks that ended in error; interrupted ticks neither count nor break
    it, a clean tick ends it), `first_error_at` (when that tick finished),
    `started_at` (when it started: its error lines are stamped from here on),
    and `awake` (seconds of
    awake time since that first error: the gaps between consecutive ticks of
    any group, each counted only when at most AWAKE_GAP_CAP_SECONDS).
    """
    path = Path(path)
    if not path.exists():
        return _empty_history()
    try:
        # Status is interactive and must stay bounded even after years of
        # unattended operation. Rotation normally keeps this small; tailing is
        # a second line of defence for legacy/unrotated logs.
        with path.open("rb") as handle:
            size = path.stat().st_size
            if size > max_bytes:
                handle.seek(-max_bytes, 2)
                handle.readline()  # discard a partial first line
            lines = handle.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return _empty_history()

    routine_results = {}
    # group -> time of the first of an unbroken run of preflight skips.
    skipping_since = {}
    active = {}
    latest = None
    latest_by_group = {}
    streaks = {}
    # routine -> ticks cut short by an outage since its last clean or failed
    # tick (see alerts: a safety net for a routine that never gets to run).
    outage_runs = {}
    last_tick = [None]
    tick_epochs = []

    def note_tick(at):
        """Add the gap since the previous tick to every open streak."""
        epoch = _iso_epoch(at)
        if epoch is None:
            return
        tick_epochs.append(epoch)
        gap = epoch - last_tick[0] if last_tick[0] is not None else 0
        # An out-of-order stamp must not make the next gap look longer.
        last_tick[0] = max(epoch, last_tick[0] or epoch)
        if 0 < gap <= AWAKE_GAP_CAP_SECONDS:
            for streak in (*streaks.values(), *outage_runs.values()):
                streak["awake"] += gap

    def note_outcome(routine_id, at, outcome, started=None):
        if outcome in ("ok", "error"):
            outage_runs.pop(routine_id, None)
        if outcome == "interrupted":
            run = outage_runs.setdefault(
                routine_id, {"first_at": at, "awake": 0.0, "ticks": 0})
            run["ticks"] += 1
        if outcome == "ok":
            streaks.pop(routine_id, None)
        elif outcome == "error":
            streak = streaks.setdefault(
                routine_id,
                {"errors": 0, "first_error_at": at, "awake": 0.0,
                 "started_at": started or at},
            )
            streak["errors"] += 1

    def tick_group(match):
        return match.group("group") or "all"

    def tick_key(match):
        return (tick_group(match), match.group("id") or _LEGACY_TICK_KEY)

    def record_latest(group, result):
        nonlocal latest
        latest = result
        latest_by_group[group] = result
        if result["state"] == "preflight_skipped":
            skipping_since.setdefault(group, result["at"])
        else:
            # Any tick that got past the preflight ends the streak.
            skipping_since.pop(group, None)

    def close_incomplete(block):
        if not block:
            return
        if block["dry_run"]:
            return
        for routine_id in block["due_ids"]:
            # A tick that died without a "done" line (crash, kill, token
            # expiry) stays in `active` forever. Its routines may have run
            # fine in every later tick; never let the abandoned block clobber
            # a newer result.
            existing = routine_results.get(routine_id)
            if existing and str(existing.get("at") or "") > block["at"]:
                continue
            routine_results[routine_id] = {
                "state": "incomplete",
                "at": block["at"],
                "group": block["group"],
            }

    for line in lines:
        match = _LOG_LINE.match(line)
        if not match:
            continue
        at = match.group("at")
        message = match.group("message")

        due = _TICK_DUE.match(message)
        if due:
            group = tick_group(due)
            key = tick_key(due)
            close_incomplete(active.pop(key, None))
            dry_run = bool(due.group("dry"))
            due_ids = {
                value.strip()
                for value in due.group("ids").split(",")
                if value.strip()
            }
            active[key] = {
                "at": at,
                "due_ids": due_ids,
                "dry_run": dry_run,
                "group": group,
                "routine_errors": {},
                "routine_interrupted": {},
            }
            if not dry_run:
                note_tick(at)
                record_latest(group, {
                    "state": "incomplete",
                    "at": at,
                    "message": message,
                    "group": group,
                })
            continue

        done = _TICK_DONE.match(message)
        if done:
            group = tick_group(done)
            key = tick_key(done)
            block = active.pop(key, None)
            dry_run = message.endswith(" (dry-run)") or bool(
                block and block["dry_run"]
            )
            totals = _TICK_TOTALS.search(message)
            error_count = int(totals.group("errors")) if totals else None
            if not dry_run:
                note_tick(at)
                if block:
                    routine_errors = block.get("routine_errors", {})
                    interrupted = block.get("routine_interrupted", {})
                    attributed_count = (
                        sum(routine_errors.values()) + sum(interrupted.values())
                    )
                    attribution_complete = (
                        error_count is not None
                        and error_count > 0
                        and attributed_count >= error_count
                    )
                    paused = " (paused)" in message
                    held = _TICK_HELD.search(message)
                    held_ids = set(held.group(1).split(",")) if held else set()
                    for routine_id in block["due_ids"]:
                        if (routine_id in held_ids
                                and not routine_errors.get(routine_id, 0)):
                            continue  # held by a cap: it did not run
                        routine_error_count = routine_errors.get(
                            routine_id, 0
                        )
                        failed = bool(error_count) and (
                            not attribution_complete
                            or routine_error_count > 0
                        )
                        # Only sleep/offline lines: the laptop, not the
                        # routine, failed; neither an error nor a success.
                        cut_short = (
                            not failed and attribution_complete
                            and interrupted.get(routine_id, 0) > 0
                        )
                        outcome = (
                            "error" if failed
                            else "interrupted" if cut_short
                            else "paused" if paused else "ok"
                        )
                        routine_results[routine_id] = {
                            "state": outcome,
                            "at": at,
                            "group": block["group"],
                        }
                        note_outcome(routine_id, at, outcome, block["at"])
                        if failed and attribution_complete:
                            routine_results[routine_id]["errors"] = (
                                routine_error_count
                            )
                record_latest(group, {
                    "state": "error" if error_count else "done",
                    "at": at,
                    "message": message,
                    "group": group,
                })
            continue

        gated = _TICK_PREFLIGHT.match(message)
        if gated:
            # Nothing ran: the machine was not really awake for these.
            group = tick_group(gated)
            record_latest(group, {
                "state": "preflight_skipped",
                "reason": gated.group("why"),
                "at": at,
                "message": message,
                "group": group,
            })
            continue

        routine_error = _ROUTINE_ERROR.match(message)
        if routine_error:
            routine_id = routine_error.group("id")
            for block in active.values():
                if block["dry_run"] or routine_id not in block["due_ids"]:
                    continue
                counts = block[
                    "routine_interrupted"
                    if sleepclock.text_is_outage(message)
                    else "routine_errors"
                ]
                counts[routine_id] = counts.get(routine_id, 0) + 1

        skipped = _TICK_SKIPPED.match(message)
        if skipped:
            group = tick_group(skipped)
            key = tick_key(skipped)
            block = active.get(key)
            dry_run = message.endswith(" (dry-run)") or bool(
                block and block["dry_run"]
            )
            if not dry_run:
                note_tick(at)
                if block:
                    explicit_ids = {
                        value.strip()
                        for value in (skipped.group("ids") or "").split(",")
                        if value.strip()
                    }
                    skipped_ids = (
                        block["due_ids"] & explicit_ids
                        if explicit_ids else set(block["due_ids"])
                    )
                    for routine_id in skipped_ids:
                        routine_results[routine_id] = {
                            "state": "skipped",
                            "at": at,
                            "group": block["group"],
                        }
                    block["due_ids"].difference_update(skipped_ids)
                    if not block["due_ids"]:
                        active.pop(key, None)
                record_latest(group, {
                    "state": "skipped",
                    "at": at,
                    "message": message,
                    "group": group,
                })
            continue

        noop = _TICK_NOOP.match(message)
        if noop:
            group = tick_group(noop)
            key = tick_key(noop)
            close_incomplete(active.pop(key, None))
            if not noop.group("dry"):
                note_tick(at)
                record_latest(group, {
                    "state": "idle", "at": at, "message": message,
                    "group": group,
                })

    for block in active.values():
        close_incomplete(block)
    return {
        "latest": latest,
        "latest_by_group": latest_by_group,
        "routines": routine_results,
        "skipping_since": skipping_since,
        "streaks": streaks,
        "interrupted": outage_runs,
        "tick_epochs": tick_epochs,
    }


def awake_seconds(since, now, tick_epochs):
    """Awake time between `since` and `now` (epoch seconds), judged as the
    alert streaks judge it: the gaps between consecutive ticks (and the last
    tick and `now`) of at most AWAKE_GAP_CAP_SECONDS count, a longer gap is
    sleep (or a scheduler that is not ticking) and adds nothing."""
    import bisect
    points = sorted(tick_epochs)
    start = bisect.bisect_right(points, since)
    total, previous = 0.0, since
    for epoch in [*(e for e in points[start:] if e < now), now]:
        gap = epoch - previous
        if 0 < gap <= AWAKE_GAP_CAP_SECONDS:
            total += gap
        previous = max(previous, epoch)
    return total


def routine_rows(
    base_dir, routines, tick_history, now=None, scheduler_running=False,
    scheduler_running_groups=None,
):
    """Build privacy-safe status rows from durable state and operational logs."""
    now = time.time() if now is None else float(now)
    schedule = state.ScheduleStore(base_dir)
    ledger = state.load(base_dir)
    tick_results = tick_history.get("routines", {})
    latest_tick = tick_history.get("latest") or {}
    latest_by_group = tick_history.get("latest_by_group", {})
    if scheduler_running_groups is None:
        scheduler_running_groups = {"all"} if scheduler_running else set()
    else:
        scheduler_running_groups = set(scheduler_running_groups)
    rows = []

    for routine in routines:
        routine_id = routine["id"]
        enabled = routine.get("enabled", True)
        schedule_record = schedule.entries.get(routine_id) or {}
        last_epoch = schedule_record.get("last_attempted_epoch")
        if not isinstance(last_epoch, (int, float)):
            last_epoch = None

        entries = [
            entry for entry in ledger.values()
            if entry.get("rule_id") == routine_id
        ]
        captures = [
            entry["processed_at"]
            for entry in entries
            if entry.get("processed_at")
        ]
        # A sink failure is retried while its source still lists the item,
        # which refreshes processed_at; an item the source dropped keeps its
        # old row forever. Count only recent failures so one transient
        # rejection does not flag the routine indefinitely.
        # A row `retry-parked` reset is waiting for its next retry, not a
        # fresh failure: counted apart below, whatever its age.
        memory_errors = sum(
            bool(entry.get("memory_error"))
            and not entry.get("memory_retry_requested_at")
            and _within(entry.get("processed_at"), now, MEMORY_ERROR_WINDOW_SECONDS)
            for entry in entries
        )
        retry_pending = sum(
            bool(entry.get("memory_error"))
            and bool(entry.get("memory_retry_requested_at"))
            for entry in entries
        )
        # A model call the CLI stopped on its own limit leaves an
        # `analyze_error` row that the next run tries again (see
        # runner._analyze_stop). Counted apart: one that waits for another
        # try, and one no run has counted because every call of its runs
        # stopped, which points at the setting and not at the item. A row
        # with a counted stop is the first kind whatever else it carries: the
        # runner counts its next stop too (_settle_analyze_stops).
        def stopped(entry):
            return "analyze_error" in entry and _within(
                entry.get("processed_at"), now, MEMORY_ERROR_WINDOW_SECONDS)

        stop_setting = sum(
            stopped(entry) and bool(entry.get("analyze_exempt_runs"))
            and not entry.get("analyze_attempts")
            for entry in entries
        )
        stop_waiting = sum(stopped(entry) for entry in entries) - stop_setting
        # The same stop in the memory step's own model call (see
        # runner._settle_sink_stops): a `memory_error` row whose error is a
        # limit stop, or one no run has judged yet. Still
        # counted above as a memory error; named here so it is not read as a
        # plain sink failure.
        def sink_stopped(entry):
            # Only when the latest error is the stop itself (the CLI's
            # "result subtype error_max_...") or the run has not judged it
            # yet: counters left by an earlier stop do not make a later,
            # different failure (a store outage) one.
            error = entry.get("memory_error")
            return (
                bool(error)
                and not entry.get("memory_retry_requested_at")
                and (entry.get("memory_stop_unsettled") is True
                     or (isinstance(error, str)
                         and "result subtype error_max" in error))
                and _within(entry.get("processed_at"), now,
                            MEMORY_ERROR_WINDOW_SECONDS))

        sink_stop_setting = sum(
            sink_stopped(entry) and not entry.get("memory_attempts")
            and entry.get("memory_stop_unsettled") is not True
            for entry in entries
        )
        sink_stop_waiting = (
            sum(sink_stopped(entry) for entry in entries) - sink_stop_setting)
        # Seen-but-judged-non-durable is a distinct outcome from "never
        # fetched"; expose it here so the distinction does not require
        # reading raw daemon logs.
        skipped_not_worthy = sum(
            entry.get("memory") in ("skipped_not_worthy", "skipped_trivial")
            for entry in entries
        )
        extract_failed = sum(
            entry.get("memory") == "skipped_extract_failed"
            and _within(entry.get("processed_at"), now,
                        MEMORY_ERROR_WINDOW_SECONDS)
            for entry in entries
        )
        near_duplicates = sum(
            entry.get("memory") == "duplicate_skipped"
            and _within(entry.get("processed_at"), now,
                        MEMORY_ERROR_WINDOW_SECONDS)
            for entry in entries
        )
        # Failures the runner did not count toward its cap because they look
        # like an outage (see runner._exempt_run), piling up: 3 or more runs.
        outage_retries = sum(
            bool(entry.get("memory_error"))
            and isinstance(entry.get("memory_outage_runs"), int)
            and entry["memory_outage_runs"] >= 3
            and not entry.get("memory_retry_requested_at")
            and _within(entry.get("processed_at"), now,
                        MEMORY_ERROR_WINDOW_SECONDS)
            for entry in entries
        )
        # Parked after repeated or deterministic memory refusals: settled in
        # the ledger (never retried), but not captured, so it stays visible.
        memory_parked = sum(
            entry.get("memory") == "memory_error_parked"
            and _within(entry.get("processed_at"), now,
                        MEMORY_ERROR_WINDOW_SECONDS)
            for entry in entries
        )
        expansion_fallbacks = sum(
            bool(entry.get("expand_fallback")) for entry in entries
        )
        pending_actions = sum(bool(entry.get("actions_pending")) for entry in entries)
        calendar_reviews = sum(
            bool(entry.get("calendar_match_rejected"))
            and _within(entry.get("processed_at"), now,
                        MEETING_MATCH_WINDOW_SECONDS)
            for entry in entries
        )
        issues = []
        if memory_errors:
            issues.append(f"{memory_errors} memory sink")
        if outage_retries:
            issues.append(f"{outage_retries} memory outage retries")
        if memory_parked:
            issues.append(f"{memory_parked} memory parked")
        if expansion_fallbacks:
            issues.append(f"{expansion_fallbacks} source expansion")
        if pending_actions:
            issues.append(f"{pending_actions} Gmail triage")
        if calendar_reviews:
            issues.append(f"{calendar_reviews} meeting match")

        tick_result = tick_results.get(routine_id) or {}
        tick_state = tick_result.get("state")
        tick_group = tick_result.get("group", "all")
        latest_for_group = latest_by_group.get(tick_group) or (
            latest_tick if tick_group == "all" else {}
        )
        matching_scheduler_running = (
            tick_group in scheduler_running_groups
            or (
                tick_group == "all"
                and bool(scheduler_running_groups)
            )
        )
        current_tick = (
            matching_scheduler_running
            and tick_state == "incomplete"
            and latest_for_group.get("state") == "incomplete"
            and tick_result.get("at") == latest_for_group.get("at")
        )
        if tick_state == "error":
            error_count = tick_result.get("errors")
            if isinstance(error_count, int) and error_count > 0:
                suffix = "error" if error_count == 1 else "errors"
                issues.append(f"{error_count} last-run {suffix}")
            else:
                issues.append("last run")
        elif tick_state == "interrupted":
            issues.append("interrupted")
        elif tick_state == "skipped":
            issues.append("overlap")
        elif tick_state == "incomplete" and not current_tick:
            issues.append("incomplete")

        if not enabled:
            status_name = "disabled"
        elif current_tick:
            # The tick selects a batch. Its routines may be fetching,
            # processing, already finished, or still waiting their turn, so
            # membership alone is not proof of active execution.
            status_name = "in-tick"
        elif issues:
            status_name = "attention"
        elif schedule.due(routine, now=now):
            status_name = "due"
        else:
            status_name = "waiting"

        if enabled and last_epoch is not None:
            remaining = (
                config.next_due_epoch(routine, last_epoch, now) - now
            )
            next_run = "due" if remaining <= 0 else f"in {_duration(remaining)}"
        elif enabled:
            next_run = "due"
        else:
            next_run = "-"

        every = config.schedule_label(routine)
        last_capture = (
            "N/A"
            if config.is_maintenance(routine)
            else _iso_age(max(captures) if captures else None, now)
        )
        rows.append({
            "routine": routine_id,
            "role": _routine_role(routine),
            "sources": _routine_sources(routine),
            "armed": "yes" if enabled else "no",
            "status": status_name,
            "every": every,
            "last_attempt": _age(last_epoch, now),
            "next": next_run,
            "last_capture": last_capture,
            "skipped_not_worthy": (
                "N/A"
                if config.is_maintenance(routine)
                else str(skipped_not_worthy)
            ),
            "issues": ", ".join(issues) or "-",
            "extract_failed": extract_failed,
            "near_duplicates": near_duplicates,
            "retry_pending": retry_pending,
            "stop_waiting": stop_waiting,
            "stop_setting": stop_setting,
            "sink_stop_waiting": sink_stop_waiting,
            "sink_stop_setting": sink_stop_setting,
        })
    return rows


def invalid_rows(base_dir, skipped, now):
    """Status rows (the `routine_rows` keys) for the routines the scheduler
    skipped for an invalid config. Their config is not trusted, not even to
    be turned into a row, so only the schedule record is read."""
    try:
        attempts = state.ScheduleStore(base_dir, dry_run=True).entries
    except state.StateError:
        attempts = {}
    rows = []
    for rid in sorted(skipped):
        epoch = (attempts.get(rid) or {}).get("last_attempted_epoch")
        rows.append({
            "routine": rid, "role": "-", "sources": "-", "armed": "yes",
            "status": "invalid", "every": "-",
            "last_attempt": _age(
                epoch if isinstance(epoch, (int, float)) else None, now),
            "next": "-", "last_capture": "-", "skipped_not_worthy": "-",
            "issues": "not running", "extract_failed": 0,
            "near_duplicates": 0, "retry_pending": 0,
        })
    return rows


def render(base_dir, routines, label=DEFAULT_LAUNCHD_LABEL, now=None):
    """Return ``(text, healthy)`` for the complete local daemon.

    A routine the scheduler skipped for an invalid config (see
    `invalid_routines`) is a row with the issue `not running`, an
    `ATTENTION: <id> is not running: <reason>` line, and makes the result
    unhealthy, so the exit code of `daemon.py status` shows it."""
    now = time.time() if now is None else float(now)
    launchd = probe_launchd(label)
    maintenance = (
        probe_launchd(MAINTENANCE_LAUNCHD_LABEL)
        if label == DEFAULT_LAUNCHD_LABEL else None
    )
    legacy = None
    if label == DEFAULT_LAUNCHD_LABEL:
        legacy = probe_launchd(LEGACY_LAUNCHD_LABEL)
    # The calendar job is optional: it only shows up once it is loaded.
    calendar = (
        probe_launchd(CALENDAR_LAUNCHD_LABEL)
        if label == DEFAULT_LAUNCHD_LABEL else None
    )
    if calendar is not None and not calendar.get("loaded"):
        calendar = None
    history = read_tick_history(Path(base_dir) / "logs" / "run.log")
    scheduler_running_groups = set()
    if launchd.get("state") == "running":
        scheduler_running_groups.add("capture")
    if maintenance and maintenance.get("state") == "running":
        scheduler_running_groups.add("maintenance")
    if calendar and calendar.get("state") == "running":
        scheduler_running_groups.add("calendar")
    skipped = invalid_routines.skipped(base_dir, routines)
    rows = routine_rows(
        base_dir,
        [r for r in routines if r.get("id") not in skipped],
        history,
        now=now,
        scheduler_running_groups=scheduler_running_groups,
    )
    order = {r.get("id"): n for n, r in enumerate(routines)}
    rows = sorted(rows + invalid_rows(base_dir, skipped, now),
                  key=lambda row: order.get(row["routine"], 0))
    pause = state.paused(base_dir)
    by_id = {routine.get("id"): routine for routine in routines}
    for row in rows:
        if row["status"] in ("disabled", "in-tick", "invalid"):
            continue
        routine = by_id.get(row["routine"]) or {}
        if pause:
            label = "paused"
        elif claude_bridge.budget_exhausted(
            base_dir, row["routine"], config.budget_cap(routine), now=now,
            include_global=config.uses_claude_bridge(routine),
        ):
            label = "budget held"
        else:
            continue
        row["status"] = (
            f"{label} (attention)" if row["issues"] != "-" else label
        )

    if launchd["loaded"]:
        state_name = launchd.get("state") or "loaded"
        if state_name == "not running":
            # StartInterval jobs exit between checks; that is healthy idle
            # behavior, not a stopped persistent service.
            state_name = "idle"
        # Arming (loaded in launchd) and active execution are separate facts.
        # StartInterval jobs are normally idle between their short-lived ticks.
        scheduler_bits = ["armed"]
        scheduler_bits.append(
            "tick running" if state_name == "running" else state_name
        )
        if launchd.get("pid") is not None:
            scheduler_bits.append(f"pid {launchd['pid']}")
        if launchd.get("interval_seconds") is not None:
            scheduler_bits.append(
                f"checks every {_duration(launchd['interval_seconds'])}"
            )
        if launchd.get("runs") is not None:
            scheduler_bits.append(f"{launchd['runs']} launches")
        if launchd.get("last_exit") is not None:
            scheduler_bits.append(f"last exit {launchd['last_exit']}")
        if legacy and legacy["loaded"]:
            scheduler_bits.append(
                f"legacy {LEGACY_LAUNCHD_LABEL} is also loaded; migrate it"
            )
    else:
        scheduler_bits = [f"not armed ({launchd['detail']})", label]
        if legacy and legacy["loaded"]:
            scheduler_bits.append(
                f"legacy {LEGACY_LAUNCHD_LABEL} is still loaded; migrate it"
            )

    latest_by_group = history.get("latest_by_group", {})
    grouped_history = any(
        group in latest_by_group for group in ("capture", "maintenance")
    )
    legacy_latest = latest_by_group.get("all") or (
        history.get("latest") if not grouped_history else None
    )
    capture_latest = latest_by_group.get("capture") or (
        legacy_latest if not grouped_history else None
    )
    maintenance_latest = (
        latest_by_group.get("maintenance")
        or (legacy_latest if not grouped_history else None)
        if maintenance is not None else None
    )
    # A paused daemon is expected to be quiet; staleness would be a false alarm.
    capture_tick_issue = (
        None if pause else _tick_issue(launchd, capture_latest, now)
    )
    maintenance_tick_issue = (
        _tick_issue(maintenance, maintenance_latest, now)
        if maintenance is not None and not pause else None
    )

    lines = [
        "Memory Daemon",
    ]
    if pause:
        lines.append(f"*** PAUSED: {pause} (remove state/PAUSED to resume) ***")
    lines.extend([
        f"Scheduler: {' · '.join(scheduler_bits)}",
        f"Next coordinator run: {_next_coordinator_run(launchd, legacy)}",
    ])
    if maintenance is not None:
        maintenance_bits = _scheduler_bits(maintenance)
        lines.extend([
            f"Maintenance scheduler: {' · '.join(maintenance_bits)}",
            f"Next maintenance run: {_next_coordinator_run(maintenance)}",
        ])
    if calendar is not None:
        calendar_bits = _scheduler_bits(calendar)
        lines.append(f"Calendar scheduler: {' · '.join(calendar_bits)}")
    lines.append(
        "Last capture tick: "
        f"{_tick_text(capture_latest, capture_tick_issue, now)}"
    )
    if maintenance is not None:
        lines.append(
            "Last maintenance tick: "
            f"{_tick_text(maintenance_latest, maintenance_tick_issue, now)}"
        )
    lines.append("")
    headers = (
        "ROUTINE", "ROLE", "SOURCES", "ARMED", "STATUS", "EVERY",
        "LAST ATTEMPT", "NEXT", "LAST CAPTURE", "NOT WORTHY", "ISSUES",
    )
    values = [
        (
            row["routine"], row["role"], row["sources"], row["armed"],
            row["status"], row["every"], row["last_attempt"],
            row["next"], row["last_capture"], row["skipped_not_worthy"],
            row["issues"],
        )
        for row in rows
    ]
    lines.extend(_table(headers, values))
    for row in rows:
        if row.get("extract_failed"):
            lines.append(
                f"Info: {row['routine']}: {row['extract_failed']} item(s) "
                "not stored after extraction failed twice (last 24h)"
            )
    for row in rows:
        if row.get("retry_pending"):
            lines.append(
                f"Info: {row['routine']}: {row['retry_pending']} item(s) "
                "retry pending (reset by `daemon.py retry-parked`, not "
                "tried again yet)"
            )
    for row in rows:
        if row.get("stop_waiting"):
            lines.append(
                f"Info: {row['routine']}: {row['stop_waiting']} item(s) "
                "whose model call was stopped by its limit, tried again on "
                "the next run (parked at its second counted stop)"
            )
        if row.get("stop_setting"):
            lines.append(
                f"Info: {row['routine']}: {row['stop_setting']} item(s) "
                "not captured because every model call of the run was "
                "stopped by its limit; check the limit the run's errors name "
                "(usually analyze.max_budget_usd). Each is tried again on "
                "every run and parked once its stops have cost about 1 USD "
                "(two runs at least) or have gone on for a day"
            )
    for row in rows:
        if row.get("sink_stop_waiting"):
            lines.append(
                f"Info: {row['routine']}: {row['sink_stop_waiting']} item(s) "
                "whose memory step's model call was stopped by its limit, "
                "tried again on the next run (parked at its second counted "
                "stop)"
            )
        if row.get("sink_stop_setting"):
            lines.append(
                f"Info: {row['routine']}: {row['sink_stop_setting']} item(s) "
                "not stored because every model call of the memory step of "
                "the run was stopped by its limit; check the routine's "
                "memory settings (see the run's errors). Each is tried "
                "again on every run and parked once its stops have cost "
                "about 1 USD (two runs at least) or have gone on for a day"
            )
    for row in rows:
        if row.get("near_duplicates"):
            lines.append(
                f"Info: {row['routine']}: {row['near_duplicates']} item(s) "
                "skipped as near-duplicates of existing entries, not "
                "written (last 24h; see the duplicate events)"
            )
    bridge_text, bridge_problems = bridge_lines(base_dir, now)
    lines.extend(bridge_text)
    skip_problems = skip_streak_problems(base_dir, history, now)
    lines.extend(f"ATTENTION: {problem}" for problem in skip_problems)
    add_problems = [
        add_streak_text(streak)
        for streak in memory_add_streaks(base_dir, routines, now)
    ]
    lines.extend(f"ATTENTION: {problem}" for problem in add_problems)
    invalid_problems = invalid_routines.lines(skipped)
    lines.extend(f"ATTENTION: {problem}" for problem in invalid_problems)
    lines.extend([
        "",
        "Logs: logs/run.log (rotated, owner-only)",
    ])

    scheduler_healthy = (
        launchd["loaded"]
        and launchd.get("last_exit") in (None, 0)
        and (
            maintenance is None
            or (
                maintenance.get("loaded")
                and maintenance.get("last_exit") in (None, 0)
            )
        )
        and (calendar is None or calendar.get("last_exit") in (None, 0))
        and capture_tick_issue is None
        and maintenance_tick_issue is None
        and not (legacy and legacy["loaded"])
    )
    routines_healthy = all(row["issues"] == "-" for row in rows)
    latest_healthy = all(
        _latest_tick_healthy(
            result,
            group in scheduler_running_groups,
        )
        for group, result in (
            ("capture", capture_latest),
            ("maintenance", maintenance_latest),
        )
        if result is not None
    )
    return "\n".join(lines), (
        scheduler_healthy and routines_healthy and latest_healthy
        and not bridge_problems and not skip_problems and not add_problems
        and not invalid_problems
    )


def spend_by_routine(entries, day_start):
    """USD per usage_scope tag since day_start; untagged calls are "(unattributed)"."""
    spent = {}
    for epoch, entry in entries:
        if epoch >= day_start:
            tag = entry.get("routine") or "(unattributed)"
            spent[tag] = spent.get(tag, 0.0) + claude_bridge.entry_cost(entry)
    return spent


def connector_times(entries):
    """Per-connector last ok / last error / last failed call, from usage entries.

    "first_error" is the first error after the connector's last ok, so a
    reader can tell how long it has been failing. "latest_error" is
    (epoch, outcome) of the newest failed call, or None.
    """
    last_ok, last_error, last_in_failed, first_error = {}, {}, {}, {}
    latest_error = None
    # Concurrent writers can append out of time order; first_error needs it.
    # Within one second an ok counts as the later event.
    def failed_call(entry):
        outcome = str(entry.get("outcome", ""))
        return outcome == "missing_results" or outcome.startswith("error")

    for epoch, entry in sorted(
        entries, key=lambda pair: (pair[0], not failed_call(pair[1]))
    ):
        outcome = str(entry.get("outcome", ""))
        failed = failed_call(entry)
        servers = {
            name.split("__")[1] for name in entry.get("tools") or []
            if isinstance(name, str) and name.startswith("mcp__")
            and len(name.split("__")) > 2
        }
        for server in servers:
            if not failed:
                target = last_ok
                first_error.pop(server, None)
            elif f"mcp__{server}__" in outcome:
                target = last_error  # the failure names this connector
                first_error.setdefault(server, epoch)
            else:
                target = last_in_failed  # it was merely part of a failed call
            target[server] = max(target.get(server, 0), epoch)
        if failed and (latest_error is None or epoch >= latest_error[0]):
            latest_error = (epoch, outcome)
    return {"ok": last_ok, "error": last_error, "in_failed": last_in_failed,
            "first_error": first_error, "latest_error": latest_error}


def bridge_lines(base_dir, now):
    """Claude bridge block, plus problems that make the daemon unhealthy.

    Spend and per-connector last ok / last error come from the metadata-only
    usage log (last 7 days). Empty when the bridge has never run, so installs
    without it see no change. Returns (lines, problems).
    """
    problems = []
    try:
        entries = claude_bridge.recent_usage(base_dir, now=now)
    except claude_bridge.BridgeError as exc:
        entries = []
        problems.append(str(exc))
    try:
        cap, tz = claude_bridge.load_budget(base_dir)
    except claude_bridge.BridgeError as exc:
        cap, tz = None, None
        problems.append(str(exc))
    write_failed = claude_bridge.usage_write_failed(base_dir)
    if write_failed:
        problems.append(
            f"usage log write failed at {write_failed}; spend is undercounted"
        )
    if not entries and cap is None and not problems:
        return [], []
    spent = spend_by_routine(entries, claude_bridge.day_start_epoch(now, tz))
    connectors = connector_times(entries)
    last_ok, last_error, last_in_failed = (
        connectors["ok"], connectors["error"], connectors["in_failed"]
    )
    latest_error = connectors["latest_error"]
    total = sum(spent.values())
    cap_text = f" of ${cap:g} cap" if cap is not None else ""
    lines = ["", "Claude bridge", f"Spend today: ${total:.2f}{cap_text}"]
    for tag in sorted(spent):
        lines.append(f"  {tag}: ${spent[tag]:.2f}")
    servers = sorted(set(last_ok) | set(last_error) | set(last_in_failed))
    if servers:
        lines.extend(_table(
            ("CONNECTOR", "LAST OK", "LAST ERROR", "IN FAILED CALL"),
            [
                (
                    server,
                    _age(last_ok.get(server), now),
                    _age(last_error.get(server), now),
                    _age(last_in_failed.get(server), now),
                )
                for server in servers
            ],
        ))
    if latest_error:
        lines.append(
            f"Last error: {_age(latest_error[0], now)} — {latest_error[1][:120]}"
        )
    lines.extend(f"ATTENTION: {problem}" for problem in problems)
    return lines, problems


def _memory_add_failed(entry):
    """True for a ledger row whose memory add failed (or was parked).

    A row parked at the analyze step (runner.PARKED_AT_ANALYZE) never reached
    an add: it says nothing about the store.
    """
    if entry.get("memory") == "memory_error_parked":
        return entry.get("memory_parked_stage") != "analyze"
    return (bool(entry.get("memory_error"))
            and not entry.get("memory_retry_requested_at"))


def _memory_add_ok(entry):
    """True for a ledger row whose memory add went through."""
    return (entry.get("memory") in ("created", "updated", "unchanged",
                                    "verified")
            and not entry.get("memory_error"))


def memory_add_streaks(base_dir, routines, now, threshold=None):
    """Stores whose newest memory adds all failed: one dict per store.

    The ledger rows of the routines that write to one store are put in time
    order; the streak is the run of failed adds after the newest successful
    one. Rows that never reached an add (not worthy, skipped, a benign
    near-duplicate) neither extend nor end it. A store is reported when its
    streak has `threshold` (ADD_FAILURE_STREAK) failures and the newest one
    is within MEMORY_ERROR_WINDOW_SECONDS, so an old, abandoned streak goes
    quiet. Each dict has `store` (the folder's name, never its path),
    `id` (that name plus a short hash of the real path), `failures`, `since`
    (the first failure's stamp, ISO 8601) and `routines`. Stores are grouped
    by realpath(expanduser(store)).
    An unreadable ledger reports nothing (routine_rows says why).
    """
    threshold = ADD_FAILURE_STREAK if threshold is None else threshold
    stores = {}
    for routine in routines:
        cfg = routine.get("memory")
        store = cfg.get("store") if isinstance(cfg, dict) else None
        if store:
            # One store, however its path is spelled (~, .., a symlink).
            real = os.path.realpath(os.path.expanduser(str(store)))
            stores.setdefault(real, set()).add(routine.get("id"))
    if not stores:
        return []
    try:
        ledger = state.load(base_dir)
    except Exception:  # noqa: BLE001 - routine_rows reports it
        return []
    found = []
    for store, ids in sorted(stores.items()):
        rows = sorted(
            ((epoch, entry) for entry in ledger.values()
             if entry.get("rule_id") in ids
             and (epoch := _iso_epoch(entry.get("processed_at"))) is not None
             and (_memory_add_failed(entry) or _memory_add_ok(entry))),
            key=lambda row: row[0],
        )
        failures = []
        for epoch, entry in rows:
            if _memory_add_ok(entry):
                failures = []
            else:
                failures.append((epoch, entry))
        if (len(failures) >= threshold
                and now - failures[-1][0] <= MEMORY_ERROR_WINDOW_SECONDS):
            name = os.path.basename(store.rstrip("/")) or "store"
            found.append({
                "store": name,
                # Unique per real path, without showing it: two stores that
                # share a folder name stay two alerts.
                "id": f"{name}-"
                      f"{hashlib.sha1(store.encode()).hexdigest()[:6]}",
                "failures": len(failures),
                "since": failures[0][1].get("processed_at"),
                "routines": sorted(
                    {str(e.get("rule_id")) for _, e in failures}),
            })
    return found


def add_streak_text(streak):
    """One-line text for a memory_add_streaks dict."""
    return (f"memory sink: {streak['failures']} consecutive add failures "
            f"since {streak['since']}; no add has succeeded since")


def skip_streak_problems(base_dir, history, now):
    """A group whose newest tick is a skip, after skips only for too long.

    One lid-closed night is normal; skipping for longer than skip_warn_hours
    (default 12) with no tick that ran means the daemon is silently idle, for
    any skip reason.
    """
    from . import preflight

    limit = preflight.load_config(base_dir)["skip_warn_hours"] * 3600
    problems = []
    for group, since in sorted((history.get("skipping_since") or {}).items()):
        latest = (history.get("latest_by_group") or {}).get(group) or {}
        epoch = _iso_epoch(since)
        if (latest.get("state") == "preflight_skipped" and epoch is not None
                and now - epoch > limit):
            problems.append(
                f"{group} ticks only skipped ({latest.get('reason')}) for "
                f"{_duration(now - epoch)}; nothing has run"
            )
    return problems


def _tick_text(latest, issue, now):
    if latest and latest.get("state") == "preflight_skipped":
        text = (
            f"skipped ({latest['reason']}) "
            f"{_iso_age(latest['at'], now)}"
        )
    elif latest:
        text = f"{_iso_age(latest['at'], now)} — {latest['message']}"
    else:
        text = "never recorded"
    if issue:
        text += f" · ATTENTION: {issue}"
    return text


def _latest_tick_healthy(latest, scheduler_running):
    if not latest or latest["state"] not in {"error", "incomplete"}:
        return True
    return latest["state"] == "incomplete" and scheduler_running


def _scheduler_bits(job):
    """Compact state for the independent maintenance LaunchAgent."""
    if not job.get("loaded"):
        return [f"not armed ({job.get('detail', 'not loaded')})", job.get("label", "?")]
    state_name = job.get("state") or "loaded"
    if state_name == "not running":
        state_name = "idle"
    bits = ["armed", "tick running" if state_name == "running" else state_name]
    if job.get("pid") is not None:
        bits.append(f"pid {job['pid']}")
    if job.get("interval_seconds") is not None:
        bits.append(f"checks every {_duration(job['interval_seconds'])}")
    if job.get("runs") is not None:
        bits.append(f"{job['runs']} launches")
    if job.get("last_exit") is not None:
        bits.append(f"last exit {job['last_exit']}")
    return bits


def _next_coordinator_run(launchd, legacy=None):
    """Describe launchd's next opportunity without inventing an exact time."""
    if launchd.get("loaded") and legacy and legacy.get("loaded"):
        return "multiple schedulers loaded; schedule ambiguous"
    if launchd.get("loaded"):
        return _loaded_coordinator_run(launchd)
    if legacy and legacy.get("loaded"):
        return f"legacy scheduler: {_loaded_coordinator_run(legacy)}"

    details = [launchd.get("detail")]
    if legacy is not None:
        details.append(legacy.get("detail"))
    if any(detail != "not loaded" for detail in details):
        return "schedule unavailable"
    return "not scheduled"


def _loaded_coordinator_run(launchd):
    """Describe the next opportunity for one known-loaded launchd job."""

    interval = launchd.get("interval_seconds")
    interval_text = (
        _exact_duration(interval)
        if isinstance(interval, int) and interval > 0
        else None
    )
    if launchd.get("state") == "running":
        if interval_text:
            return (
                "after current tick "
                f"(then within {interval_text})"
            )
        return "current tick running; future schedule unavailable"
    if interval_text:
        return f"within {interval_text}"
    return "schedule unavailable"


def _table(headers, rows):
    all_rows = [headers, *rows]
    widths = [
        max(len(str(row[index])) for row in all_rows)
        for index in range(len(headers))
    ]
    rendered = []
    for row_index, row in enumerate(all_rows):
        rendered.append(
            "  ".join(
                str(value).ljust(widths[index])
                for index, value in enumerate(row)
            ).rstrip()
        )
        if row_index == 0:
            rendered.append(
                "  ".join("-" * width for width in widths).rstrip()
            )
    return rendered


def _iso_age(value, now):
    if not value:
        return "never"
    try:
        parsed = datetime.datetime.fromisoformat(
            str(value).replace("Z", "+00:00")
        ).timestamp()
    except (TypeError, ValueError):
        return str(value)
    return _age(parsed, now)


def _tick_issue(launchd, latest, now):
    if not launchd["loaded"]:
        return None
    launches = launchd.get("runs")
    if latest is None:
        if isinstance(launches, int) and launches > 0:
            return f"no tick log after {launches} launch(es)"
        return None

    interval = launchd.get("interval_seconds")
    if not isinstance(interval, int) or interval <= 0:
        return None
    tick_epoch = _iso_epoch(latest.get("at"))
    if tick_epoch is None:
        return "last tick timestamp is invalid"
    stale_after = interval * TICK_STALE_INTERVALS
    if now - tick_epoch > stale_after:
        return (
            f"last tick is stale (expected within {_duration(stale_after)})"
        )
    return None


def _within(value, now, window):
    epoch = _iso_epoch(value)
    return epoch is not None and now - epoch <= window


def _iso_epoch(value):
    try:
        return datetime.datetime.fromisoformat(
            str(value).replace("Z", "+00:00")
        ).timestamp()
    except (TypeError, ValueError):
        return None


def _age(value, now):
    if value is None:
        return "never"
    delta = now - float(value)
    if delta < -1:
        return f"in {_duration(-delta)}"
    return f"{_duration(max(0, delta))} ago"


def _duration(seconds):
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        hours, remainder = divmod(seconds, 3600)
        minutes = remainder // 60
        return f"{hours}h{minutes}m" if minutes else f"{hours}h"
    days, remainder = divmod(seconds, 86400)
    hours = remainder // 3600
    return f"{days}d{hours}h" if hours else f"{days}d"


def _exact_duration(seconds):
    """Format an interval without rounding down an asserted upper bound."""
    remaining = max(0, int(seconds))
    parts = []
    for suffix, unit in (("d", 86400), ("h", 3600), ("m", 60)):
        value, remaining = divmod(remaining, unit)
        if value:
            parts.append(f"{value}{suffix}")
    if remaining or not parts:
        parts.append(f"{remaining}s")
    return "".join(parts)
