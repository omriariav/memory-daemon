"""Operational alerts: budget pressure, budget holds and unhealthy routines.

Every scheduler tick that passes the pause and preflight checks and loads the
routine files (a global config error stops the tick first) calls `check` (dry
runs do not). It evaluates a fixed set of conditions,
and each condition that becomes true is announced once: a line in the run log
and an event in `state/events.jsonl` with source "daemon" and kind "alert",
which the notifier (capture-events.py + notify.json) delivers. A condition
stays quiet while it holds and may alert again only after it clears.

Conditions (`key` in the event's details):

- `budget-80:<day>`: today's spend reached 80% of state/budget.yaml daily_usd.
- `budget-hit:<day>`: the global cap is reached, so every Claude routine is
  held. It replaces the 80% condition, so a jump past the cap alerts once.
- `budget-invalid`: state/budget.yaml cannot be read and routines are held
  because of it.
- `usage-unreadable`: the usage log cannot be read. It alerts even when
  nothing is held, since spend and connector health are then unknown.
- `hold:<routine>:<day>`: a routine reached its own budget.daily_usd. Holds
  caused by the global cap are listed on `budget-hit` instead, so a cap hit
  sends one alert, not one per routine.
- `invalid:<routine>`: the scheduler skipped the routine because its config is
  invalid (`config.routine_problems`: its own validation, the cross-checks and
  the 0600 check on the private files it names). The other routines still
  run. It reads `state/invalid-routines.json`, which the tick rewrites, and
  clears itself on the first tick that finds the routine valid. The details
  carry the reason in `last_error` and, for a file-mode error, the `chmod 600`
  command as the `remedy`.
- `attention:<routine>`: `status` would show the routine as "attention".
  Tick states that a running tick produces on its own (incomplete, overlap)
  are ignored, and so is "interrupted": a failure whose log line names a
  sleep or offline outage is the laptop's, not the routine's. Last-run
  errors alert only on a streak: the last ERROR_STREAK ticks in a row ended
  in error (interrupted ticks neither count nor break the streak, a clean
  tick ends it), or the routine has had no clean tick for AWAKE_WINDOW_SECONDS
  of awake time since the streak's first error. Awake time sums the gaps
  between consecutive daemon ticks that are at most status.AWAKE_GAP_CAP_SECONDS
  apart; a longer gap is sleep and adds nothing. The second rule keeps
  rarely scheduled routines alerting. Only a measured sleep or a dead network
  counts as an outage; timeouts and refused connections stay errors. As a
  safety net, `interrupted:<routine>` alerts (separately from `attention:`,
  so a change of cause alerts again) when at least INTERRUPTED_STREAK ticks in
  a row were interrupted, with no clean or error tick between, and
  AWAKE_WINDOW_SECONDS of awake time passed since the first. A tick the budget held
  neither counts nor resets anything.
- `interrupted:<routine>`: the safety net for outages (see `attention:`).
- `memory-adds:<store>-<hash>`: the newest ADD_FAILURE_STREAK (5) or more
  memory adds of the routines that write to one store (grouped by real path;
  `<hash>` is 6 hex digits of it, so two stores with one folder name stay two
  alerts) all failed (or were parked), with
  no successful add between them, and the newest failure is under a day old
  (see `status.memory_add_streaks`). `status` shows the same line and exits
  non-zero. It is the store-wide view of what `attention:` shows per routine.
- `connector:<server>`: an MCP connector's last error has been newer than
  its last success for more than CONNECTOR_GRACE_SECONDS (counted from the
  first error since that success).
- `new-builtin:cli`: the bridge refused a run because the CLI shows a
  built-in tool outside `claude_bridge.ALLOWED_BUILTINS` (a Claude Code update
  added one and `--tools` did not hide it), and no call of the same kind has
  passed that check since (see `_clears` for "the same kind": the usage log
  mixes callers that do not see the same tools). It alerts at the
  first refusal, with no grace period, and it is one alert under one key:
  the tools are named in its text, not in the key, and a later refusal that
  names another tool changes the text without sending again (the run log gets
  an `alert new-builtin:cli now: ...` line, and `state/alerts-builtin.json`
  holds the current text for the inbox). While it is active, an `attention:`
  whose only issue is a run of failures with this cause is covered by it and
  not sent; after it clears, those failures still raise no `attention:` until
  the routine fails again (see `_check_locked`).

Every alert's details may also say why (all optional; see `cause_of`):

- `cause`: connector_auth, connector_down, tool_error, new_builtin,
  memory_duplicate, meeting_match, budget, invalid_config, run_state or
  unknown.
- `last_error`: the newest ERROR/FATAL line of the routine in logs/run.log
  since its streak began (only the last LOG_TAIL_BYTES are read), cut to
  LAST_ERROR_CHARS with ids and addresses removed.
- `since`: when the streak began (UTC, ISO 8601).
- `remedy`: short generic advice. `state/daemon.yaml` may add or replace the
  text per alert-key prefix (`alert_remedies`, see `load_remedies`).
- `connector`: the connector's server name, when the cause names one.

A recording still being matched to a calendar meeting ("meeting match") and
a memory sink issue whose every stored error (last day) is a near-duplicate
are review items, not failures: they never raise `attention:` by themselves.
A near-duplicate the sink now skips (outcome `duplicate_skipped`) is no error
at all: it shows as a `duplicate` event and an Info line in `status`.
A recording whose match is final, seen in the last day, was not captured and
does raise it ("N meeting not captured").

Budget conditions carry spend by routine. Deduplication state lives in
`state/alerts.json`; `state/alerts.lock` keeps concurrent ticks (capture,
maintenance, calendar) from alerting twice. `state/alerts-builtin.json` is
the built-in alert's own record (see `_load_builtin`): `alerts.json` maps a
key to a time and nothing else, and the inbox reads it as such.
"""
import collections
import datetime
import fcntl
import json
import os
import re
import time
from pathlib import Path

import yaml

from . import (claude_bridge, config, events, invalid_routines, sleepclock,
               state, status)
from .shell import log

ALERT_FILE = "alerts.json"
LOCK_FILE = "alerts.lock"
WARN_FRACTION = 0.8
CONNECTOR_GRACE_SECONDS = 3600
# Failed ticks in a row (interrupted ones do not count) that raise attention.
ERROR_STREAK = 3
# Interrupted ticks in a row (no clean or error tick between) that, with
# AWAKE_WINDOW_SECONDS of awake time since the first, raise `interrupted:`.
INTERRUPTED_STREAK = 3
# Awake time with no clean tick, counted from the first error of the streak,
# that raises attention even when fewer than ERROR_STREAK ticks ran.
AWAKE_WINDOW_SECONDS = 2 * 3600
# Produced by ticks still in flight in another scheduler group, or by an
# outage of the machine, not by faults.
TRANSIENT_ISSUES = ("incomplete", "overlap", "interrupted")
# status's wording for a failed last tick; the streak rules replace it.
_LAST_RUN_ISSUE = re.compile(r"^(?:\d+ last-run errors?|last run)$")

# Review items, not failures: a recording still being matched to a calendar
# meeting, and a memory sink issue made only of near-duplicates. A recording
# whose match is final was not captured, which does alert (see _ledger_facts).
_REVIEW_ISSUE = re.compile(r"^\d+ meeting match$")
_MEMORY_SINK_LINE = re.compile(r"^routine=\S+ memory ERROR\b")
_MEMORY_SINK_ISSUE = re.compile(r"^\d+ memory sink$")
_UNCAPTURED_ISSUE = re.compile(r"^\d+ meeting not captured$")
_PARKED_ISSUE = re.compile(r"^\d+ memory parked$")

LOG_TAIL_BYTES = 256 * 1024
LAST_ERROR_CHARS = 160
MAX_REMEDY_CHARS = 300
CAUSES = ("connector_auth", "connector_down", "tool_error", "new_builtin",
          "memory_duplicate",
          "memory_parked", "memory_add_streak", "meeting_match", "budget",
          "invalid_config", "run_state", "unknown")
# Generic advice; `{server}` is the connector name taken from the data.
REMEDIES = {
    "connector_auth": ("Sign in to the {server} connector again (in Claude "
                       "Code: /mcp), then the routine retries on its next run"),
    "connector_down": ("The {server} connector is not answering; check it in "
                       "Claude Code (/mcp). The routine retries on its next "
                       "run"),
    "tool_error": ("A connector tool call failed; the routine retries on its "
                   "next run. If it keeps failing, check the connector "
                   "(/mcp) and its access"),
    "new_builtin": ("A Claude Code update shows a built-in tool the bridge "
                    "has not reviewed, so it refuses every run. Review the "
                    "tool, add it to DEFAULT_DISALLOWED_TOOLS in "
                    "workspace_daemon/claude_bridge.py, or pin an earlier "
                    "CLI with WORKSPACE_DAEMON_CLAUDE_BIN"),
    "memory_duplicate": ("The memory store skipped a near-duplicate entry; "
                         "nothing to fix"),
    "memory_parked": ("A capture was parked after the memory store kept "
                      "refusing it, or after its model call kept stopping "
                      "on its budget; it is not retried. Log it by hand or "
                      "fix the cause, then run `daemon.py retry-parked`"),
    "memory_add_streak": ("Every recent `memory add` failed and none has "
                          "succeeded since; the store is refusing or "
                          "unreachable. Run the store CLI by hand and read "
                          "logs/run.log"),
    "meeting_match": ("A recording matched no calendar meeting; review it, "
                      "nothing to fix in the daemon"),
    "budget": ("Raise the daily cap in state/budget.yaml (or the routine's "
               "budget.daily_usd), or wait for the day to roll over"),
    "run_state": ("The machine was asleep or offline; the routine retries on "
                  "its next awake run"),
    "invalid_config": ("Fix the routine's config (`daemon.py validate` names "
                       "the problem); it runs again on the next tick"),
    "unknown": "Run `daemon.py status` and read logs/run.log for the routine",
}
_UNNAMED_SERVER = "affected"
# Only the bridge's own tag and the connector's explicit sign-in phrases
# mean an auth failure: a message body (a memory CLI error echoing a note,
# say) may contain any auth word.
_AUTH_MARKERS = (
    "(auth failed)", "sign in again", "re-authenticate", "reauthenticate",
)
# Not "timed out": the Claude CLI itself times out too, and says nothing
# about a connector.
_DOWN_MARKERS = (
    "connection refused", "connection reset", "not connected",
    "failed to connect", "could not resolve host", "name or service not known",
    "network is unreachable", "service unavailable", "mcp server",
    "had no init event",
)
_TOOL_MARKERS = ("tool returned", "tool results unclear", "tool call",
                 "no usable result")
_BUDGET_MARKERS = ("budget exhausted", "daily budget", "budget cap")
_BUILTIN_MARKER = claude_bridge.UNEXPECTED_BUILTIN_ERROR.casefold()
BUILTIN_KEY = "new-builtin:"
# The one key of the alert. The tool names are in its text: a key that named
# them would alert again when a later refusal names one more.
BUILTIN_ALERT = BUILTIN_KEY + "cli"
# What `alerts.json` cannot hold (its shape is read by the inbox): the alert's
# current text while it is active, and the failures it covered.
BUILTIN_FILE = "alerts-builtin.json"
# A tool name as the CLI spells its built-ins. The names come from the CLI's
# init event by way of the usage log, so anything else is left out of the
# alert text and of `details.tools`.
_BUILTIN_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
MAX_BUILTIN_NAMES = 5
_MCP_SERVER = re.compile(r"\bmcp__([A-Za-z0-9][A-Za-z0-9_-]*?)__")
_URL = re.compile(r"https?://\S+")
_EMAIL = re.compile(r"[^\s<>@]+@[^\s<>@]+\.[A-Za-z]{2,}")
# `id=...` and `thread_id=...` tokens are dropped whole.
_ID_FIELD = re.compile(r"(?<![A-Za-z0-9])((?:\w+_)?id)=\S+")
# Slack-shaped ids (a channel, user, group or workspace letter then 8-11
# capitals and digits, at least one digit).
_SLACK_ID = re.compile(r"\b[CDGUW](?=[A-Z0-9]*\d)[A-Z0-9]{8,11}\b")
# Digit runs, and long tokens that mix letters and digits (ids, hashes).
_ID_LIKE = re.compile(
    r"\b(?:\d{5,}|(?=[A-Za-z0-9_-]*\d)[A-Za-z0-9_-]{12,})\b")
# Names such as mcp__srv2__tool or claude-sonnet-4-5: lowercase words joined
# by - or _, never an id.
_IDENTIFIER = re.compile(r"^[a-z]+(?:[-_]+[A-Za-z0-9]+)+$")


def _mask_id(match):
    token = match.group(0)
    return token if _IDENTIFIER.match(token) else "<id>"


def read_log_tail(path, cap=LOG_TAIL_BYTES):
    """The last `cap` bytes of the run log as lines; [] when unreadable."""
    try:
        with Path(path).open("rb") as handle:
            if Path(path).stat().st_size > cap:
                handle.seek(-cap, 2)
                handle.readline()  # discard a partial first line
            return handle.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return []


def clean_error(message, routine_id=None):
    """One log message as a short, id-free `last_error` text."""
    text = str(message)
    if routine_id:
        text = text.replace(f"routine={routine_id} ", "", 1)
    text = _URL.sub("<url>", text)
    text = _EMAIL.sub("<email>", text)
    text = _ID_FIELD.sub(r"\1=<id>", text)
    text = _SLACK_ID.sub("<id>", text)
    text = _ID_LIKE.sub(_mask_id, text)
    return events.one_line(text, LAST_ERROR_CHARS)


def _stamp(epoch):
    return datetime.datetime.fromtimestamp(
        epoch, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def routine_errors(lines, routine_id, floor):
    """(at, message) of the routine's ERROR/FATAL lines stamped at or after
    `floor`, newest first. Sleep and offline lines are skipped: they are
    the machine's, not an error of the routine."""
    found = []
    for line in lines:
        match = status._LOG_LINE.match(line)
        if not match or match.group("at") < floor:
            continue
        message = match.group("message")
        hit = status._ROUTINE_ERROR.match(message)
        if (hit and hit.group("id") == routine_id
                and not sleepclock.text_is_outage(message)):
            found.append((match.group("at"), message))
    found.reverse()  # the log is chronological
    return found


def _is_near_duplicate(message):
    """The memory store's own refusal of an entry it already holds."""
    text = message.casefold()
    return "near-duplicate" in text or "near duplicate" in text


def cause_of(message):
    """The cause tag for one error text (a log message or a usage outcome)."""
    text = str(message).casefold()
    if sleepclock.text_is_outage(text):
        return "run_state"
    if any(m in text for m in _AUTH_MARKERS):
        return "connector_auth"
    if _BUILTIN_MARKER in text:
        return "new_builtin"
    if any(m in text for m in _BUDGET_MARKERS):
        return "budget"
    if _is_near_duplicate(text):
        return "memory_duplicate"
    if "calendar match" in text or "meeting match" in text:
        return "meeting_match"
    if any(m in text for m in _DOWN_MARKERS):
        return "connector_down"
    if any(m in text for m in _TOOL_MARKERS):
        return "tool_error"
    return "unknown"


def server_of(message):
    """The connector server named by an `mcp__<server>__<tool>` name, or None."""
    match = _MCP_SERVER.search(str(message))
    return match.group(1) if match else None


def remedy_for(cause, server=None):
    return REMEDIES.get(cause, REMEDIES["unknown"]).replace(
        "{server}", server or _UNNAMED_SERVER)


def load_remedies(base_dir):
    """Remedy overrides from `alert_remedies` in the optional state/daemon.yaml.

    A mapping of alert-key prefix to text (`attention:`, `connector:zoom`,
    `budget-`...); the longest matching prefix wins and replaces the generic
    remedy. `{server}` and `{routine}` in the text are filled from the alert.
    A missing or malformed file, and any entry that is not a non-empty
    string, add nothing.
    """
    try:
        data = yaml.safe_load((Path(base_dir) / "state" / "daemon.yaml").read_text())
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return {}
    table = data.get("alert_remedies") if isinstance(data, dict) else None
    if not isinstance(table, dict):
        return {}
    return {
        str(prefix): events.one_line(text, MAX_REMEDY_CHARS)
        for prefix, text in table.items()
        if isinstance(text, str) and events.one_line(text, MAX_REMEDY_CHARS)
    }


def override_remedy(key, details, remedies):
    """Set details["remedy"] from the longest configured prefix of `key`."""
    prefix = max((p for p in remedies if key.startswith(p)), key=len,
                 default=None)
    if prefix is None:
        return
    details["remedy"] = remedies[prefix].replace(
        "{server}", str(details.get("connector") or _UNNAMED_SERVER)
    ).replace("{routine}", str(details.get("routine") or ""))


_CAUSE_TEXT = {
    "connector_auth": "connector sign-in expired",
    "connector_down": "connector not answering",
    "tool_error": "connector tool error",
    "new_builtin": "Claude Code added a built-in tool",
    "budget": "budget cap reached",
    "invalid_config": "not running: invalid config",
}


def _spend_text(spent):
    return ", ".join(
        f"{tag} ${spent[tag]:.2f}"
        for tag in sorted(spent, key=lambda tag: (-spent[tag], tag))
    ) or "no spend"


# Keys that cannot be evaluated while the usage log or budget file is
# unreadable: their saved state is kept rather than treated as cleared.
USAGE_KEYS = ("budget-hit:", "budget-80:", "hold:", "connector:", BUILTIN_KEY)
BUDGET_KEYS = ("budget-hit:", "budget-80:", "hold:")


def budget_conditions(routines, entries, budget, now):
    """Active budget conditions as ({key: (message, details)}, quiet keys).

    Who is held comes from claude_bridge.hold_reason, the gate the runner
    applies, evaluated on the same snapshot of the budget file and usage log
    as the spend figures. `entries` is the usage log (or a BridgeError
    reading it) and `budget` is load_budget's (cap, tz) (or a BridgeError).
    Quiet keys are active but covered by the cap-hit or budget-invalid
    alert: they are neither sent nor recorded, so one still active after that
    alert clears alerts then.
    """
    found, quiet = {}, set()
    held = {}
    for routine in routines:
        if not routine.get("enabled", True):
            continue
        reason = claude_bridge.hold_reason(
            budget, entries, routine["id"], config.budget_cap(routine),
            now=now, include_global=config.uses_claude_bridge(routine),
        )
        if reason:
            held[routine["id"]] = reason
    # One key per broken file, so fixing one cannot re-announce the other.
    for key, problem in (("budget-invalid", budget),
                         ("usage-unreadable", entries)):
        if not isinstance(problem, Exception):
            continue
        blocked = sorted(rid for rid, (kind, _) in held.items() if kind == key)
        if key == "budget-invalid" and not blocked:
            continue
        found[key] = (
            f"{problem}; holding {', '.join(blocked) or 'nothing'}",
            {"held": blocked, "cause": "budget" if key == "budget-invalid"
             else "unknown", "remedy": (
                 "Fix state/budget.yaml (daily_usd and day_timezone only)"
                 if key == "budget-invalid" else
                 "Make state/claude-usage.jsonl readable again")},
        )
    if isinstance(entries, Exception):
        return found, quiet
    cap, tz = (None, None) if isinstance(budget, Exception) else budget
    day_start = claude_bridge.day_start_epoch(now, tz)
    day = datetime.datetime.fromtimestamp(day_start, tz).date().isoformat()
    spent = status.spend_by_routine(entries, day_start)
    # Summed per entry in log order, exactly as hold_reason does, so float
    # rounding at the cap cannot split the alert from the gate.
    total = sum(claude_bridge.entry_cost(entry)
                for epoch, entry in entries if epoch >= day_start)
    hit = cap is not None and total >= cap
    for routine in routines:
        own = config.budget_cap(routine)
        rid = routine["id"]
        used = spent.get(rid, 0.0)
        if not routine.get("enabled", True) or own is None or used < own:
            continue
        # Keyed on the routine's own cap, not on which cap the gate reports
        # first, so a later global hit (or its lifting) cannot re-alert it.
        # Hidden behind a cap hit that already lists it.
        key = f"hold:{rid}:{day}"
        found[key] = (
            f"{rid} held: its own cap ${own:g} reached (${used:.2f} today)",
            {"routine": rid, "spent_usd": round(used, 2), "cap_usd": own,
             "cause": "budget", "remedy": remedy_for("budget")},
        )
        if held.get(rid, ("",))[0] in ("global", "budget-invalid"):
            quiet.add(key)  # listed on budget-hit or budget-invalid
    if cap is None:
        return found, quiet
    spend = {tag: round(value, 2) for tag, value in spent.items()}
    if hit:
        by_global = sorted(rid for rid, (kind, _) in held.items()
                           if kind == "global")
        found[f"budget-hit:{day}"] = (
            f"Global Claude cap reached: ${total:.2f} of ${cap:g}; "
            f"holding {', '.join(by_global) or 'nothing'}. "
            f"Spend: {_spend_text(spent)}",
            {"spent_usd": round(total, 2), "cap_usd": cap,
             "held": by_global, "by_routine": spend, "cause": "budget",
             "remedy": remedy_for("budget")},
        )
    elif total >= WARN_FRACTION * cap:
        found[f"budget-80:{day}"] = (
            f"Claude spend at {total / cap:.0%} of the ${cap:g} daily cap "
            f"(${total:.2f}). Spend: {_spend_text(spent)}",
            {"spent_usd": round(total, 2), "cap_usd": cap,
             "by_routine": spend, "cause": "budget",
             "remedy": remedy_for("budget")},
        )
    return found, quiet


def _failing_streak(history, routine_id):
    """Issue text when the routine's run of failed ticks is long enough."""
    streak = history.get("streaks", {}).get(routine_id)
    if not streak:
        return None
    if streak["errors"] >= ERROR_STREAK:
        return f"{streak['errors']} failed runs in a row"
    if streak["awake"] >= AWAKE_WINDOW_SECONDS:
        return (f"failing for {status._duration(streak['awake'])} "
                "of awake time")
    return None


def _cut_short(history, routine_id):
    """Text when a routine only gets interrupted, for long enough."""
    run = history.get("interrupted", {}).get(routine_id)
    if (run and run["ticks"] >= INTERRUPTED_STREAK
            and run["awake"] >= AWAKE_WINDOW_SECONDS):
        return (f"{run['ticks']} interrupted runs in a row, "
                f"{status._duration(run['awake'])} of awake time")
    return None


def _connector_failures(entries):
    """{server: (first, last, outcome)} of failed calls that name the server.

    `first` is the first failure after the server's last success (as in
    status.connector_times); `outcome` is the newest failure's usage outcome.
    """
    times = status.connector_times(entries)["first_error"]
    newest = {}
    for epoch, entry in entries:
        outcome = str(entry.get("outcome", ""))
        if not (outcome == "missing_results" or outcome.startswith("error")):
            continue
        for server in times:
            if (f"mcp__{server}__" in outcome
                    and epoch >= newest.get(server, (0, ""))[0]):
                newest[server] = (epoch, outcome)
    return {
        server: (first, *newest.get(server, (first, "")))
        for server, first in times.items()
    }


def _outcome_cause(outcome):
    """Cause of a connector's failed usage outcome."""
    cause = cause_of(outcome)
    if cause != "unknown":
        return cause
    return "connector_down"


def _ledger_facts(base_dir, now):
    """{routine: {"memory_errors": [text], "uncaptured": n}} from the ledger.

    Both count only the last MEMORY_ERROR_WINDOW_SECONDS, as `status` does.
    `uncaptured` is recordings whose calendar match is final: the transcript
    was not captured. A ledger that cannot be read gives nothing.
    """
    try:
        ledger = state.load(base_dir)
    except Exception:  # noqa: BLE001 - routine_rows reports it
        return {}
    facts = {}
    for entry in ledger.values():
        if not status._within(entry.get("processed_at"), now,
                              status.MEMORY_ERROR_WINDOW_SECONDS):
            continue
        row = facts.setdefault(entry.get("rule_id"),
                               {"memory_errors": [], "uncaptured": 0,
                                "parked": []})
        # A row `retry-parked` reset carries the old error until a run tries
        # it again: not a fresh failure.
        if (entry.get("memory_error")
                and not entry.get("memory_retry_requested_at")):
            row["memory_errors"].append(str(entry["memory_error"]))
        if entry.get("memory") == "memory_error_parked":
            row["parked"].append((str(entry.get("processed_at") or ""),
                                  str(entry.get("memory_parked_error") or "")))
        if (entry.get("calendar_match_rejected")
                and entry.get("calendar_match_final")):
            row["uncaptured"] += 1
    return facts


def _diagnose(lines, rid, streak, issues, failing, now, failures, facts):
    """(issues without review items, details) for one routine's attention.

    Reads the routine's ERROR/FATAL lines since its streak began and says
    what they mean. Near-duplicate memory errors are review items: the memory
    sink issue is dropped when every memory error the ledger holds for the
    last day is one (a real error beside a near-duplicate still alerts, in
    any order), and the streak is dropped when every error line of it is one.
    """
    since = (streak or {}).get("started_at") or (streak or {}).get(
        "first_error_at")
    day_ago = _stamp(now - status.MEMORY_ERROR_WINDOW_SECONDS)
    recent = routine_errors(lines, rid, day_ago)
    errors = routine_errors(lines, rid, since) if since else []

    def duplicate(message):
        return bool(_MEMORY_SINK_LINE.match(message)
                    and _is_near_duplicate(message))

    stored = facts.get("memory_errors", [])
    dropped = set()
    if stored and all(_is_near_duplicate(m) for m in stored):
        dropped.update(i for i in issues if _MEMORY_SINK_ISSUE.match(i))
    if failing and errors and all(duplicate(m) for _, m in errors):
        dropped.add(failing)
    issues = [i for i in issues if i not in dropped]
    if not issues:
        return issues, {}
    details = {}
    if since and failing in issues:
        details["since"] = since
    # With a streak its own errors tell the cause; without one only the
    # memory sink issue has a line to look at.
    pool = errors if failing in issues else (
        [(at, m) for at, m in recent if _MEMORY_SINK_LINE.match(m)]
        if any(_MEMORY_SINK_ISSUE.match(i) for i in issues) else [])
    pool = [(at, m) for at, m in pool if not duplicate(m)] or pool
    cause, server = "unknown", None
    if pool:
        message = pool[0][1]
        cause, server = cause_of(message), server_of(message)
        details["last_error"] = clean_error(message, rid)
        if cause == "tool_error" and server in failures:
            # "no usable result" hides why; the usage log may know.
            if _outcome_cause(failures[server][2]) == "connector_auth":
                cause = "connector_auth"
    elif any(_PARKED_ISSUE.match(i) for i in issues):
        cause = "memory_parked"
        newest = max(facts.get("parked") or [("", "")])  # newest by stamp
        if newest[1]:
            details["last_error"] = clean_error(newest[1], rid)
    elif all(_UNCAPTURED_ISSUE.match(i) for i in issues):
        cause = "meeting_match"
    details["cause"] = cause
    if server and cause in ("connector_auth", "connector_down", "tool_error"):
        details["connector"] = server
    details["remedy"] = remedy_for(cause, server)
    return issues, details


# What an alert may say about a routine's invalid config: no file path and no
# `(<path>, server <name>)` suffix (those stay on the local Health screen).
_LOCAL_PAREN = re.compile(r"\s*\([^()]*(?:/|\bserver\b)[^()]*\)")
# An absolute path runs to the closing `)` or the end of the line, spaces
# included (a path may contain them).
_PATH = re.compile(r"(?<![\w.])~?/[^)\r\n]*")
_FILE_MODE_REMEDY = "chmod 600 the routine's config file; see Health"
_MCP_FILE_MODE_REMEDY = "chmod 600 the routine's MCP config file; see Health"


def _public_reason(text):
    return clean_error(_PATH.sub("<path>", _LOCAL_PAREN.sub("", text)))


def invalid_conditions(base_dir, entries=None):
    """One `invalid:<routine>` condition per routine the scheduler skipped
    for an invalid config. `entries` is the tick's own result
    (`invalid_routines.entries`); without it the record is read. The alert
    carries no file path: the full reason and the exact `chmod 600 <path>`
    are on the local Health screen."""
    found = {}
    if entries is None:
        entries = invalid_routines.read(base_dir)
    for rid, entry in entries.items():
        why = _public_reason(
            invalid_routines.reason(rid, entry["problems"]))
        if entry.get("holds_all"):
            why += f" ({invalid_routines.HOLDS_ALL_TEXT})"
        if entry["hint"].startswith("chmod 600"):
            mcp = any(k in p for p in entry["problems"]
                      for k in ("mcp_config", "mcp_server_from"))
            remedy = clean_error(
                _MCP_FILE_MODE_REMEDY if mcp else _FILE_MODE_REMEDY)
        else:
            remedy = remedy_for("invalid_config")
        details = {"routine": rid, "cause": "invalid_config",
                   "last_error": why, "remedy": remedy}
        if entry["since"]:
            details["since"] = entry["since"]
        found[f"invalid:{rid}"] = (f"{rid} is not running: {why}", details)
    return found


def _key_routine(key):
    """The routine an `attention:`, `interrupted:` or `hold:` key names."""
    kind, _, rest = key.partition(":")
    if kind in ("attention", "interrupted"):
        return rest
    if kind == "hold":
        return rest.rsplit(":", 1)[0]
    return None


def health_conditions(base_dir, routines, entries, now):
    """Routines `status` flags for attention, and connectors failing too long."""
    found = {}
    log_path = Path(base_dir) / "logs" / "run.log"
    history = status.read_tick_history(log_path)
    lines = read_log_tail(log_path)
    facts = _ledger_facts(base_dir, now)
    failures = ({} if isinstance(entries, claude_bridge.BridgeError)
                else _connector_failures(entries))
    for row in status.routine_rows(base_dir, routines, history, now=now):
        if row["armed"] != "yes":
            continue
        rid = row["routine"]
        mine = facts.get(rid, {})
        issues = [
            issue for issue in row["issues"].split(", ")
            if issue != "-" and issue not in TRANSIENT_ISSUES
            and not _LAST_RUN_ISSUE.match(issue)
            and not _REVIEW_ISSUE.match(issue)
        ]
        if mine.get("uncaptured"):
            issues.append(f"{mine['uncaptured']} meeting not captured")
        failing = _failing_streak(history, rid)
        if failing:
            issues.append(failing)
        cut_short = _cut_short(history, rid)
        if cut_short:
            run = history["interrupted"][rid]
            found[f"interrupted:{rid}"] = (
                f"{rid} keeps being interrupted: {cut_short}",
                {"routine": rid, "issues": [cut_short],
                 "cause": "run_state", "since": run["first_at"],
                 "remedy": remedy_for("run_state")},
            )
        if not issues:
            continue
        issues, details = _diagnose(
            lines, rid, history.get("streaks", {}).get(rid), issues, failing,
            now, failures, mine)
        if issues:
            # The short form names the cause in place of the streak text, so
            # it needs a streak to replace.
            named = failing in issues and details.get("cause") in _CAUSE_TEXT
            text = ", ".join(
                _CAUSE_TEXT[details["cause"]] if named and i == failing
                else i for i in issues)
            found[f"attention:{rid}"] = (
                f"{rid}: {text}" if named
                else f"{rid} needs attention: {text}",
                {"routine": rid, "issues": issues, **details},
            )
    for streak in status.memory_add_streaks(base_dir, routines, now):
        found[f"memory-adds:{streak['id']}"] = (
            status.add_streak_text(streak),
            {"routines": streak["routines"], "since": streak["since"],
             "failures": streak["failures"], "cause": "memory_add_streak",
             "remedy": remedy_for("memory_add_streak")},
        )
    if isinstance(entries, claude_bridge.BridgeError):
        return found  # reported by budget_conditions as usage-unreadable
    # connector_times keeps first_error only while no ok has followed it.
    for server, (first, _last, outcome) in failures.items():
        if now - first >= CONNECTOR_GRACE_SECONDS:
            cause = _outcome_cause(outcome)
            duration = status._duration(now - first)
            details = {"connector": server, "cause": cause,
                       "since": _stamp(first)}
            last_error = clean_error(
                re.sub(r"^(?:error|outage): ", "", outcome))
            if last_error:
                details["last_error"] = last_error
            details["remedy"] = remedy_for(cause, server)
            found[f"connector:{server}"] = (
                f"Connector {server} sign-in expired, failing for {duration}"
                if cause == "connector_auth" else
                f"Connector {server} failing for {duration} "
                "with no successful call", details)
    return found


# What a usage row says about its call. `cli` and `mcp` are None in a row
# written before the bridge logged them; `routine` is None for a call made
# outside any usage scope; `attached` is the set of servers the run reported
# as connected, or None when the row does not say.
_Call = collections.namedtuple("_Call", "cli mcp routine tools attached")


def _call_of(entry):
    cli, mcp = entry.get("cli"), entry.get("mcp")
    if not (isinstance(cli, str) and cli and isinstance(mcp, str) and mcp):
        cli = mcp = None
    routine, tools = entry.get("routine"), entry.get("tools")
    attached = entry.get("attached")
    return _Call(
        cli, mcp,
        routine if isinstance(routine, str) and routine else None,
        tuple(sorted(str(t) for t in tools)) if isinstance(tools, list)
        else (),
        frozenset(str(name) for name in attached)
        if isinstance(attached, list) and attached else None)


def _own_cli():
    """`claude_bridge.cli_id` of the CLI this process would start now, or
    None when there is none to find."""
    try:
        return claude_bridge.cli_id(claude_bridge.claude_bin())
    except Exception:  # noqa: BLE001 - no CLI: nothing matches
        return None


# How long after its last refusal a call that is no longer refused counts as
# recovered on weaker proof than `_clears` asks for (see `_outlived`). Longer
# than the interval of a daily routine, so one that is still refused every
# day is refused again first.
OUTLIVED_AFTER = 2 * 86400


def _outlived(passed, refused, own_cli):
    """Whether a passing call OUTLIVED_AFTER or more after the last refusal
    ends it although `_clears` has no proof: the same routine passes, on the
    CLI that was refused or the daemon's own, in the same MCP mode, but with
    fewer servers connected or another tool list. For a refusal that names no
    routine: any call with the same MCP servers passes. Without this the
    alert would stand until the row leaves the log, 7 days on, when a server
    is gone for good or the routine was changed."""
    if passed.cli is None or passed.cli not in (refused.cli, own_cli):
        return False
    if refused.routine is None:
        return passed.mcp == refused.mcp
    return passed.routine == refused.routine and (
        refused.cli is None
        or passed.mcp.partition(":")[0] == refused.mcp.partition(":")[0])


def _clears(passed, refused, own_cli):
    """Whether a call that passed the init check shows that a refused one
    would pass now. Both are `_Call`s.

    - The same kind of call: the same CLI started with the same MCP servers
      (`mcp` equal: `default`, `none`, or `config:<hash>` of the same server
      names). It would have been refused under the same conditions. A bare
      `config` names no servers, so it is never the same kind as another.
      With the user's own connectors (`default`) a call without tools is no
      proof for one with tools: it may end before the connectors attach, and
      so show fewer built-ins.
    - The same call made again: the same routine and tool list, with the same
      MCP mode (`default`, `config` or `none`; an edited config is still that
      routine's call), on the CLI that was refused or on the CLI this daemon
      starts now (`own_cli`). The second is what clears the alert after
      another CLI is pinned, as the refused routines run again; a run by
      hand on some third CLI proves nothing about the daemon's.
    - Either way, when both name the same servers and the refused run says
      which of them were connected, the passing run must have had at least
      those connected: a run whose server failed to connect shows less.
    - A refusal from before the fields (`cli` None) is cleared by the same
      call passing on any CLI (its own is not known), and one that also has
      no routine by any call that passes: it can be matched to nothing, so it
      keeps the rule it was written under.
    - A success from before the fields clears only refusals as old as
      itself, that same rule. It says nothing about a refusal whose kind is
      known.
    """
    if passed.cli is None:
        return refused.cli is None
    if refused.cli is None and refused.routine is None:
        return True
    if passed.mcp == refused.mcp and refused.attached is not None and not (
            passed.attached is not None
            and passed.attached >= refused.attached):
        return False
    if ((passed.cli, passed.mcp) == (refused.cli, refused.mcp)
            and passed.mcp != claude_bridge.MCP_CONFIG
            and (passed.mcp != claude_bridge.MCP_DEFAULT
                 or passed.tools or not refused.tools)):
        return True
    if passed.routine is None or (passed.routine, passed.tools) != (
            refused.routine, refused.tools):
        return False
    if refused.cli is None:
        return True
    return (passed.mcp.partition(":")[0] == refused.mcp.partition(":")[0]
            and passed.cli in (refused.cli, own_cli))


def _builtin_refusals(entries, own_cli=None, recovered=None):
    """(open refusals, when the last was cleared) from the usage log.

    A refusal is a usage row whose outcome carries
    `claude_bridge.UNEXPECTED_BUILTIN_ERROR`. It stays open until a later row
    proves that the init check passes for it (see `_clears`; `own_cli` is the
    CLI this daemon starts now). So the state is decided per kind of call,
    never by which row of the mixed log happens to be the newest: a
    strict-MCP completion, an inbox call or another routine's MCP config
    that passes says nothing about a tool-using run that was refused.

    The proof is the row's `init` field (`claude_bridge.INIT_OK`), whatever
    the row's outcome: a run that ended in a tool error or without results
    still got past the check. A row without the `cli` and `mcp` fields was
    written before they existed: its `ok` or `partial` outcome is the only
    proof it can give, and it counts for refusals of that age only.

    Rows are read in time order, and within one second in file order (the log
    is appended as calls end). Open refusals are returned as
    `{call: [first refusal, tool names, last refusal]}`; the second value is
    the time of the row that cleared the last one, or None while any is open
    (or none was ever cleared).

    `recovered` is that second value as an earlier check saved it: refusals
    before it are over and are not looked at again. The rows alone would not
    say so once the daemon's CLI changes back (`own_cli` is today's).
    """
    marker = claude_bridge.UNEXPECTED_BUILTIN_ERROR
    refused, cleared = {}, None
    for epoch, entry in sorted(entries, key=lambda pair: pair[0]):
        outcome = str(entry.get("outcome", ""))
        call = _call_of(entry)
        if marker in outcome:
            if recovered is not None and epoch < recovered:
                continue
            row = refused.setdefault(call, [epoch, set(), epoch])
            row[2] = epoch
            row[1].update(
                name.strip()
                for name in outcome.split(marker, 1)[1].split(",")
                if _BUILTIN_NAME.match(name.strip()))
        elif (entry.get("init") == claude_bridge.INIT_OK
              if call.cli is not None else outcome in ("ok", "partial")):
            gone = [key for key, (_first, _names, last) in refused.items()
                    if _clears(call, key, own_cli)
                    or (epoch - last >= OUTLIVED_AFTER
                        and _outlived(call, key, own_cli))]
            for key in gone:
                del refused[key]
            if gone and not refused:
                cleared = epoch
    return refused, None if refused else cleared


def builtin_conditions(entries, refused=None):
    """`new-builtin:cli`: the bridge is refusing runs because the CLI shows a
    built-in tool it has not reviewed.

    Active while any refusal is open (see `_builtin_refusals`, whose first
    value `refused` may be passed in). The tools the open refusals name go in
    the text and in `details.tools`; the key is always BUILTIN_ALERT.
    """
    if refused is None:
        refused = _builtin_refusals(entries, _own_cli())[0]
    if not refused:
        return {}
    first = min(row[0] for row in refused.values())
    names = set().union(*(row[1] for row in refused.values()))
    shown = sorted(names)[:MAX_BUILTIN_NAMES]
    more = len(names) - len(shown)
    label = ", ".join(shown) + (f" and {more} more" if more else "")
    details = {"cause": "new_builtin", "since": _stamp(first),
               "remedy": remedy_for("new_builtin")}
    if shown:
        details["tools"] = shown
    return {BUILTIN_ALERT: (
        f"Claude Code added built-in {label or 'tool (name unreadable)'}; "
        "Claude routines are paused until it is reviewed", details)}


def _covered_by_builtin(active):
    """`attention:` keys the `new-builtin:` alert explains: a routine whose
    only issue is its run of failures, failing for that cause. A routine
    with another issue beside it still alerts."""
    return {
        key for key, (_message, details) in active.items()
        if key.startswith("attention:")
        and details.get("cause") == "new_builtin"
        and len(details.get("issues") or []) == 1
    }


def _error_marks(base_dir, active, keys):
    """{routine: stamp of its newest error line} for these `attention:` keys,
    read from the run log since each streak began. A routine with no such
    line (or no streak start) gets none."""
    if not keys:
        return {}
    lines = read_log_tail(Path(base_dir) / "logs" / "run.log")
    marks = {}
    for key in keys:
        rid = _key_routine(key)
        since = active[key][1].get("since")
        errors = routine_errors(lines, rid, since) if since else []
        if errors:
            marks[rid] = errors[0][0]
    return marks


def _load_builtin(path):
    """state/alerts-builtin.json as {"active": dict or None, "covered": {},
    "recovered": epoch or None}.

    `active` is the alert as last evaluated: `{"key", "message", "details"}`,
    the current text for a reader of `alerts.json` (which holds only the
    time). `covered` maps a routine to the stamp of its newest error line
    that the sent alert covered. `recovered` is when the last refusal was
    cleared (see `_builtin_refusals`). Anything malformed is dropped.
    """
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        data = None
    data = data if isinstance(data, dict) else {}
    live = data.get("active")
    if not (isinstance(live, dict) and isinstance(live.get("key"), str)
            and isinstance(live.get("message"), str)
            and isinstance(live.get("details"), dict)):
        live = None
    covered, recovered = data.get("covered"), data.get("recovered")
    if type(recovered) not in (int, float) or not recovered > 0:
        recovered = None
    return {"active": live, "recovered": recovered, "covered": {
        rid: at for rid, at in (
            covered.items() if isinstance(covered, dict) else ())
        if isinstance(rid, str) and isinstance(at, str) and at}}


def _save_builtin(path, side):
    if not any(side.values()):
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return
    _save(path, {key: value for key, value in side.items() if value})


def _one_builtin_key(seen, active):
    """`seen` with the alert under its one key.

    Earlier versions put the tool names in the key (`new-builtin:<tools>`).
    While the alert is active, the time such a key was sent moves to
    BUILTIN_ALERT, so the change of key sends nothing again; the old keys are
    dropped either way.
    """
    old = sorted(key for key in seen
                 if key.startswith(BUILTIN_KEY) and key != BUILTIN_ALERT)
    if not old:
        return seen
    kept = {key: value for key, value in seen.items() if key not in old}
    if active and BUILTIN_ALERT not in kept:
        # A sent one before a pending one, then the earliest.
        kept[BUILTIN_ALERT] = min(
            (seen[key] for key in old),
            key=lambda value: (isinstance(value, dict), str(
                value.get("pending") if isinstance(value, dict) else value)))
    return kept


def _load(path):
    """Saved alert state: key -> sent time, or {"pending": time}.

    Anything else in the file is dropped, so its key counts as new.
    """
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        key: value for key, value in data.items()
        if (isinstance(value, str) and value)
        or (isinstance(value, dict) and isinstance(value.get("pending"), str)
            and value["pending"])
    }


def check(base_dir, routines, now=None, invalid=None):
    """Alert on newly active conditions; forget cleared ones.

    `invalid` is the tick's own `{routine id: entry}` of the routines it
    skipped for an invalid config (`invalid_routines.entries`); they are not
    in `routines`. Their `invalid:` alert comes from it, and their other
    alerts (`attention:`, `interrupted:`, `hold:`) are kept as they are, not
    forgotten as if the routine had recovered. Without it the record file is
    read.

    Returns the keys sent this tick (new ones and retried pending ones).

    Never raises: alerting must not break the tick that runs it.
    """
    now = time.time() if now is None else now
    lock_fd = None
    try:
        state_dir = state.ensure_private_dir(Path(base_dir) / "state")
        lock_fd = os.open(
            str(state_dir / LOCK_FILE), os.O_RDWR | os.O_CREAT, 0o600
        )
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return []  # another tick is checking right now
        return _check_locked(
            base_dir, routines, now, state_dir / ALERT_FILE, invalid)
    except Exception as exc:  # noqa: BLE001 - see docstring
        log(f"alerts WARN check failed: {type(exc).__name__}: {exc}")
        return []
    finally:
        if lock_fd is not None:
            os.close(lock_fd)


def _read(loader):
    try:
        return loader()
    except claude_bridge.BridgeError as exc:
        return exc


def _check_locked(base_dir, routines, now, path, invalid=None):
    entries = _read(lambda: claude_bridge.recent_usage(base_dir, now=now))
    budget = _read(lambda: claude_bridge.load_budget(base_dir))
    active, quiet = budget_conditions(routines, entries, budget, now)
    active.update(health_conditions(base_dir, routines, entries, now))
    usage_unknown = isinstance(entries, Exception)
    side_path = path.with_name(BUILTIN_FILE)
    side = _load_builtin(side_path)
    recovered = side["recovered"]
    if recovered is not None and not (
            0 <= now - recovered <= claude_bridge.USAGE_WINDOW_DAYS * 86400):
        # Every row it speaks of has left the log, or the clock was set back:
        # hide nothing.
        recovered = None
    refused, cleared_at = (({}, None) if usage_unknown else
                           _builtin_refusals(entries, _own_cli(), recovered))
    if cleared_at is not None:
        recovered = max(cleared_at, recovered or 0)
    builtin = builtin_conditions(entries, refused)
    stored = _load(path)
    # While the usage log cannot be read the alert is not evaluated: its
    # saved keys stay as they are (USAGE_KEYS), the old spelling included.
    seen = stored if usage_unknown else _one_builtin_key(stored, builtin)
    # One alert for the outage, not one per routine. While the built-in alert
    # holds (active, or it was when the usage log could last be read), an
    # `attention:` it explains is quiet: neither sent nor recorded. Once the
    # alert has been sent, the newest error line of such a routine is noted
    # as covered (on every tick, and on the tick that finds the alert cleared
    # for the lines written up to the call that cleared it). After the alert
    # clears, the routine stays quiet for as long as that line is still its
    # newest error: those failures were announced by the one alert, and
    # their cause is fixed. A newer error line means the routine failed again
    # after the recovery, and its `attention:` is sent (naming the new cause;
    # or this one, if a refusal never reached the usage log, so a refusal
    # cannot go unannounced). An alert that was never delivered covers
    # nothing.
    holding = bool(builtin) or (
        usage_unknown and any(key.startswith(BUILTIN_KEY) for key in seen))
    explained = _covered_by_builtin(active)
    marks = _error_marks(base_dir, active, explained)
    was_covered = side["covered"]
    # The newest covered line per routine as of this tick.
    covered_until = dict(was_covered)
    if (not holding and cleared_at is not None and any(
            isinstance(value, str) for key, value in stored.items()
            if key.startswith(BUILTIN_KEY))):
        # Sent, and cleared since the last tick.
        for rid, at in marks.items():
            if at <= _stamp(cleared_at):
                covered_until[rid] = max(at, covered_until.get(rid, ""))
    still_covered = set() if holding else {
        key for key in explained
        if _key_routine(key) in marks
        and marks[_key_routine(key)] <= covered_until.get(
            _key_routine(key), "")
    }
    quiet = set(quiet) | (explained if holding else still_covered)
    active.update(builtin)
    if invalid is None:
        invalid = invalid_routines.read(base_dir)
    active.update(invalid_conditions(base_dir, invalid))
    remedies = load_remedies(base_dir)
    for key, (_message, details) in active.items():
        override_remedy(key, details, remedies)
    stamp = datetime.datetime.fromtimestamp(
        now, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    # alerts.json maps key -> time first sent, or {"pending": time} while a
    # send is unconfirmed. Pending keys are saved before sending, so a save
    # that keeps failing sends nothing (no flood), and an unconfirmed send is
    # retried rather than lost.
    due = sorted(
        key for key in active
        if key not in quiet and (key not in seen or isinstance(seen[key], dict))
    )
    unknown = (USAGE_KEYS if usage_unknown else ()) + (
        BUDGET_KEYS if isinstance(budget, Exception) else ())
    remembered = {
        key: value for key, value in seen.items()
        if unknown and key.startswith(unknown)
    }
    remembered.update({
        key: seen.get(key) or {"pending": stamp}
        for key in active if key in seen or key not in quiet
    })
    # A skipped routine is not evaluated: its earlier alerts are neither
    # active nor cleared, so they stay as they were.
    skipped = set(invalid)
    remembered.update({
        key: value for key, value in seen.items()
        if key not in remembered and _key_routine(key) in skipped
    })
    if due or remembered != stored:
        # Saved on every tick with something to send: if saving fails, nothing
        # is sent, so a broken alerts.json cannot cause a resend per tick.
        _save(path, remembered)
    sent = []
    for key in due:
        message, details = active[key]
        if key not in seen:
            log(f"alert {key}: {message}")
        # emit logs its own failure; the key stays pending and is retried.
        if events.emit(base_dir, events.build(
            "daemon", "alert", None, f"daemon:{key}", message, [],
            ts=stamp, details={"key": key, **details},
        )):
            remembered[key] = stamp
            sent.append(key)
            # Saved per send, so a later failure cannot resend this one.
            _save(path, remembered)
    # The built-in alert's own record, written last: it describes what was
    # sent above.
    live = side["active"] if usage_unknown else None
    if builtin:
        message, details = builtin[BUILTIN_ALERT]
        live = {"key": BUILTIN_ALERT, "message": message, "details": details}
        before = side["active"]
        if (BUILTIN_ALERT in seen and before is not None
                and before["message"] != message):
            # Announced earlier with other tool names: the text is brought up
            # to date here and in the file, and nothing is sent again.
            log(f"alert {BUILTIN_ALERT} now: {message}")
    told = any(isinstance(value, str) for key, value in remembered.items()
               if key.startswith(BUILTIN_KEY))
    covered = {rid: at for rid, at in was_covered.items() if rid in skipped}
    for key in explained:
        rid = _key_routine(key)
        if holding and told and rid in marks:
            covered[rid] = marks[rid]
        elif (holding or key in still_covered) and rid in covered_until:
            covered[rid] = covered_until[rid]
    now_side = {"active": live, "covered": covered, "recovered": recovered}
    if now_side != side:
        _save_builtin(side_path, now_side)
    return sent


def _save(path, remembered):
    state.write_atomic(path, json.dumps(remembered, sort_keys=True), mode=0o600)
