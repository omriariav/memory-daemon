"""`daemon.py retry-parked`: list parked memory captures, or retry them.

A capture is parked (runner.MEMORY_PARKED) after memory.max_error_attempts
failures, or at once on a named refusal, or as a repeated outage, or when its
analyze call was stopped by the CLI's own limit twice (runner._analyze_stop).
A parked row
is settled, so no source lists it again. Retrying one puts the row back in the
state it had before it was parked: a plain `memory_error` row with no attempt
counters, which a run retries when its source offers the item again.

That only happens for some sources, so a row is retried only where a retry is
known to happen (see _SOURCE_CHECKS), and refused otherwise:
  gmail      the runner replays a failed row of the ledger even when the
             query no longer lists the thread.
  whatsapp   lists the chat-day again while the parked digest is still the
             archive's current one (the archive and media are kept).
  mila       lists every completed recording of its recordings file.
  mi         lists the session again until it is terminal or past
             retry_hours; its own attempt counters are cleared in the same
             locked step.
  slack_mcp, gmail_mcp
             list from a cursor that is past the item, and the cursor is not
             moved back (a wider window can show a neighbour thread under a
             version the ledger does not hold, and capture it twice). The
             row is marked instead (replay.MARK) and the source's listing
             offers the marked row from the ledger, under the same id, on
             every run until it is captured or parked again: see replay.py.
             That needs the row's record of how its thread was listed
             (replay.FIELD), which the runner writes on a failing or parked
             row: a row parked before that has none and is refused, as is a
             Slack capture saved by reaction, a row whose query (or channel)
             its source no longer lists, and an older version of a thread
             that has a later row.
Any other source (slack, gchat, zoom, drive_docs, whisper, ...) is refused: a
reset row would never be offered again. Chat and CLI Slack candidates are
digests of what their window showed, so they cannot be offered again as the
same item. So is a row a later settled capture of the same source has
superseded.

Only the chosen rows change, in one atomic write under the run lock; every
other row is kept. No cursor and no other state file is written for a cursor
source, so there are no two writes for a crash to come between.
"""
import calendar
import contextlib
import re
import shutil
import time
from pathlib import Path

from . import config, mi_source, replay, runner, slack_mcp, state, whatsapp_source
from .shell import utc_now_iso

# Fields that mark a row as parked (runner._park_record). The attempt counters
# are cleared by runner._keep_attempts.
_PARKED_FIELDS = ("memory", "memory_parked_reason", "memory_parked_error",
                  "memory_parked_stage")
_FRESH = {"count": 0, "first": None, "outage": 0, "outage_first": None}
OUTAGE_REASON = "repeated outage"
ERROR_WIDTH = 100
# Written by a retry; a row that still has it and is a memory_error has not
# been tried since.
PENDING_FIELD = "memory_retry_requested_at"


class RetryRefused(Exception):
    """The request cannot be done; the message says why."""


def is_parked(entry):
    return isinstance(entry, dict) and entry.get("memory") == runner.MEMORY_PARKED


def is_retry_pending(entry):
    """A reset row that no run has tried again yet."""
    return (isinstance(entry, dict) and bool(entry.get("memory_error"))
            and bool(entry.get(PENDING_FIELD)))


def row_state(entry):
    """What a ledger row is, in words (for a refusal that is not parked)."""
    if not isinstance(entry, dict):
        return "not a ledger row"
    if is_retry_pending(entry):
        return "already reset, and waiting for its next retry"
    if entry.get("memory_error"):
        attempts = entry.get("memory_attempts")
        counted = f" ({attempts} attempt(s) so far)" if attempts else ""
        return f"failing, and retried on every run{counted}"
    if entry.get("memory_held"):
        return "held by a budget or pause stop, and retried on the next run"
    if entry.get("analyze_error"):
        return ("its model call was stopped by the CLI's limit, and it is "
                "tried again on the next run")
    memory = entry.get("memory")
    if memory:
        return f"settled (memory: {memory})"
    return "settled (no memory outcome)"


def _one_line(text, width=ERROR_WIDTH):
    text = " ".join(str(text or "").split())
    return text if len(text) <= width else text[: width - 3] + "..."


# --- is a retry going to happen? ---------------------------------------------

def _source_ids(entry):
    return {
        value for value in (entry.get("source_id"),
                            entry.get("memory_source_id"),
                            entry.get("memory_thread_source_id"))
        if isinstance(value, str) and value
    }


def superseded_by(entries, item_id, entry):
    """The id of a later capture of the same source in the same routine (a
    newer version of the item), or None.

    Usually only a settled one counts. For gmail, slack_mcp and gmail_mcp
    any later row does, parked or failing too: their replay of ledger rows
    looks at the newest row of a source only, so an older reset row would
    never be retried (retry the newest one instead)."""
    mine = _source_ids(entry)
    at = str(entry.get("processed_at") or "")
    if not mine:
        return None
    gmail = (entry.get("source_kind") == "gmail"
             or entry.get("source_kind") in runner.REPLAY_SOURCES)
    newest = None
    for other_id, other in entries.items():
        if other_id == item_id or not isinstance(other, dict):
            continue
        if (other.get("rule_id") != entry.get("rule_id")
                or not mine & _source_ids(other)):
            continue
        if not gmail and (other.get("memory_error")
                          or other.get("memory_held") or is_parked(other)):
            continue
        stamp = str(other.get("processed_at") or "")
        later = ((stamp, other_id) > (at, item_id)) if gmail else stamp >= at
        if later and (newest is None or (stamp, other_id) >= newest):
            newest = (stamp, other_id)
    return newest[1] if newest else None


class Checker:
    """Decides, per ledger row, whether resetting it leads to a retry.

    `routines` maps a routine id to its config (daemon.py passes the
    discovered ones); a source's own settings (a WhatsApp archive folder, an
    MI retry window) are looked up there. `now` is an epoch.
    """

    def __init__(self, base_dir, routines=None, now=None):
        self.base_dir = base_dir
        self.routines = routines or {}
        self.now = now

    def _epoch_now(self):
        return time.time() if self.now is None else self.now

    def _source(self, routine_id, kind):
        routine = self.routines.get(routine_id)
        if routine is None:
            return None
        return next((s for s in config.sources(routine)
                     if s.get("kind") == kind), None)

    def refusal(self, entries, item_id, entry):
        """Why this parked row cannot be retried, or None when it can."""
        newer = superseded_by(entries, item_id, entry)
        if newer:
            other = entries.get(newer)
            if replay.failing(other) or is_parked(other):
                return (f"it is superseded by {newer}, a later version of "
                        "the same source that is not captured either: retry "
                        "that one")
            return (f"it is superseded by {newer}, a later settled capture "
                    "of the same source")
        check = _SOURCE_CHECKS.get(entry.get("source_kind"))
        if check is None:
            kind = entry.get("source_kind") or "this source"
            return (f"{kind} does not replay past its cursor; it is captured "
                    "again only when its source lists new activity for it")
        return check(self, item_id, entry)

    # -- per source ----------------------------------------------------------

    def _whatsapp(self, item_id, entry):
        source_id, _sep, digest = item_id.rpartition("@")
        source_id = source_id or entry.get("source_id") or item_id
        source = self._source(entry.get("rule_id"), "whatsapp")
        archive = (source or {}).get("archive_dir")
        if not archive:
            return ("the routine's WhatsApp archive is not known here (no "
                    "routine config found), so it cannot be checked that this "
                    "version of the chat-day is still current")
        current = whatsapp_source.current_digest(archive, source_id)
        if current is None:
            return "the chat-day is no longer in the archive"
        if current != digest:
            return ("the chat-day has changed since, so the archive offers "
                    "a newer version of it instead")
        return None

    def _mi(self, item_id, entry):
        key = item_id.partition(":")[2]
        with _mi_state(self.base_dir):
            session = mi_source.load_state()["sessions"].get(key)
        if session is None:
            return "its MI session is no longer tracked, so it is not listed"
        status = session.get("status")
        if status in mi_source.TERMINAL_STATUSES:
            return f"its MI session is {status}, so it is not listed again"
        source = self._source(entry.get("rule_id"), "mi") or {}
        retry = mi_source.settings(source)["retry_hours"] * 3600
        end = session.get("end")
        if isinstance(end, (int, float)) and self._epoch_now() > end + retry:
            return ("its MI session is past retry_hours; it expires and is "
                    "not listed again")
        return None

    def _replay(self, item_id, entry):
        """slack_mcp and gmail_mcp: the listing offers the row from the
        ledger, when one of the routine's sources still would."""
        kind = entry.get("source_kind")
        routine = self.routines.get(entry.get("rule_id"))
        if routine is None:
            return ("the routine's config is not known here (no routine "
                    "config found), so it cannot be checked that a source "
                    "still lists its thread")
        reasons = [
            runner.REPLAY_SOURCES[kind].replay_refusal(source, item_id, entry)
            for source in config.sources(routine) if source.get("kind") == kind
        ]
        if not reasons:
            return f"its routine has no {kind} source any more"
        if None in reasons:
            return None
        return next((reason for reason in reasons
                     if reason != replay.NOT_LISTED_HERE), reasons[0])


# Where a retry is known to happen. Gmail's replay and Mila's and WhatsApp's
# own listings need nothing beyond the row; see the module docstring.
_SOURCE_CHECKS = {
    "gmail": lambda checker, item_id, entry: None,
    "mila": lambda checker, item_id, entry: None,
    "whatsapp": Checker._whatsapp,
    "mi": Checker._mi,
    "slack_mcp": Checker._replay,
    "gmail_mcp": Checker._replay,
}


@contextlib.contextmanager
def _mi_state(base_dir):
    """mi_source pointed at this checkout for a moment, then put back."""
    previous = mi_source._base_dir
    mi_source.configure(base_dir)
    try:
        yield
    finally:
        mi_source.configure(previous)


def _clear_mi_counters(base_dir, chosen):
    """Give each chosen MI session its attempts back, so it counts from 0.

    The session record keeps the attempts of failed captures
    (mi_source.MAX_ATTEMPTS) and counts a ledgered failure whose
    processed_at it has not seen. The reset row keeps its processed_at, so it
    is recorded as seen, or the first listing would count it as an attempt.
    """
    with _mi_state(base_dir):
        data = mi_source.load_state()
        changed = False
        for item_id, entry in chosen:
            record = data["sessions"].get(item_id.partition(":")[2])
            if record is None:
                continue
            record["attempts"] = 0
            record["last_error_at"] = entry.get("processed_at")
            changed = True
        if changed:
            mi_source.save_state(data)


# --- listing -------------------------------------------------------------------

def parked_rows(entries, routine=None, checker=None):
    """The parked rows as dicts, ordered by routine, then time, then id.

    With a checker each row also says whether a retry would happen
    (`refusal` is None) or why not."""
    rows = []
    for item_id, entry in entries.items():
        if not is_parked(entry):
            continue
        if routine is not None and entry.get("rule_id") != routine:
            continue
        reason = str(entry.get("memory_parked_reason") or "")
        rows.append({
            "id": item_id,
            "routine": entry.get("rule_id") or "(none)",
            "source": entry.get("source_kind") or "?",
            "parked_at": entry.get("processed_at") or "?",
            "attempts": entry.get("memory_attempts"),
            "outage_runs": entry.get("memory_outage_runs"),
            "reason": reason or "?",
            "kind": "outage" if reason == OUTAGE_REASON else "error",
            "error": _one_line(entry.get("memory_parked_error")),
            "refusal": checker.refusal(entries, item_id, entry)
            if checker else None,
        })
    rows.sort(key=lambda r: (r["routine"], r["parked_at"], r["id"]))
    return rows


def pending_rows(entries, routine=None):
    """Rows reset by a retry that no run has tried again yet."""
    rows = [
        {"id": item_id, "routine": entry.get("rule_id") or "(none)",
         "source": entry.get("source_kind") or "?",
         "requested_at": entry.get(PENDING_FIELD)}
        for item_id, entry in entries.items()
        if is_retry_pending(entry)
        and (routine is None or entry.get("rule_id") == routine)
    ]
    rows.sort(key=lambda r: (r["routine"], r["requested_at"], r["id"]))
    return rows


def replaying_rows(entries, routine=None):
    """Rows of a cursor source that a retry reset, that failed again since,
    and that their listing still offers from the ledger (replay.MARK)."""
    rows = [
        {"id": item_id, "routine": entry.get("rule_id") or "(none)",
         "source": entry.get("source_kind") or "?",
         "requested_at": entry.get(replay.MARK),
         "tried_at": entry.get("processed_at") or "?"}
        for item_id, entry in entries.items()
        if replay.failing(entry) and entry.get(replay.MARK)
        and not is_retry_pending(entry)
        and (routine is None or entry.get("rule_id") == routine)
    ]
    rows.sort(key=lambda r: (r["routine"], str(r["requested_at"]), r["id"]))
    return rows


def paced(entries, ids, routines=None):
    """The most of these ids that one source of one routine offers from the
    ledger, which a run does for at most replay.MAX_PER_RUN per source.

    With `routines` (by id) a row counts for the first configured source of
    its routine that would offer it; a row no source is found for, or any row
    without them, counts for its routine and source kind together."""
    counts = {}
    for item_id in ids:
        entry = entries.get(item_id) or {}
        kind = entry.get("source_kind")
        if kind in runner.REPLAY_SOURCES:
            key = (entry.get("rule_id"), kind)
            routine = (routines or {}).get(entry.get("rule_id"))
            for index, source in enumerate(
                    config.sources(routine) if routine else ()):
                if (source.get("kind") == kind
                        and runner.REPLAY_SOURCES[kind].replay_refusal(
                            source, item_id, entry) is None):
                    key += (index,)
                    break
            counts[key] = counts.get(key, 0) + 1
    return max(counts.values(), default=0)


def render(rows, pending=(), checked=False, replaying=()):
    """The listing: parked rows grouped by routine, then the retry-pending,
    then the retried rows of a cursor source that failed again."""
    if not rows and not pending and not replaying:
        return "no parked captures"
    lines = []
    routine = None
    for row in rows:
        if row["routine"] != routine:
            routine = row["routine"]
            count = sum(1 for r in rows if r["routine"] == routine)
            lines.append(f"{routine}: {count} parked")
        attempts = row["attempts"] if row["attempts"] is not None else "?"
        outage = (f", {row['outage_runs']} outage run(s)"
                  if row["outage_runs"] else "")
        lines.append(f"  {row['id']}")
        lines.append(
            f"    source={row['source']} parked={row['parked_at']} "
            f"attempts={attempts}{outage} kind={row['kind']} "
            f"reason={row['reason']}")
        lines.append(f"    error: {row['error'] or '(none stored)'}")
        if checked:
            lines.append("    retry: " + (
                "yes" if row["refusal"] is None
                else f"no, {row['refusal']}"))
    if not rows:
        lines.append("no parked captures")
    if pending:
        lines.append(f"retry pending: {len(pending)} (reset, not tried "
                     "again yet)")
        for row in pending:
            lines.append(f"  {row['id']}")
            lines.append(f"    routine={row['routine']} "
                         f"source={row['source']} "
                         f"reset={row['requested_at']}")
    if replaying:
        lines.append(f"retried and failed again: {len(replaying)} (offered "
                     "from the ledger on every run until captured or parked)")
        for row in replaying:
            lines.append(f"  {row['id']}")
            lines.append(f"    routine={row['routine']} "
                         f"source={row['source']} "
                         f"reset={row['requested_at']} "
                         f"last_try={row['tried_at']}")
    return "\n".join(lines)


# --- retrying ------------------------------------------------------------------

def reset_entry(entry, now=None):
    """The parked row as the failing row it was before it was parked."""
    error = entry.get("memory_parked_error")
    record = {k: v for k, v in entry.items() if k not in _PARKED_FIELDS}
    runner._keep_attempts(record, _FRESH)
    for field in runner._SINK_STOP_FIELDS:  # a fresh start in every counter
        record.pop(field, None)
    record["memory_error"] = str(
        error or f"parked ({entry.get('memory_parked_reason') or 'unknown'}); "
                 "retry requested")[:300]
    record[PENDING_FIELD] = now or utc_now_iso()
    if entry.get("source_kind") in runner.REPLAY_SOURCES:
        # Unlike PENDING_FIELD this outlives the first try: the listing
        # offers the row for as long as it carries it (replay.py).
        record[replay.MARK] = record[PENDING_FIELD]
    return record


def plan(entries, checker, candidate_id=None, routine=None, everything=False):
    """(chosen, skipped): the (id, entry) pairs to retry, and the
    (id, reason) pairs of parked rows left alone (--all only).

    A single id that cannot be retried raises RetryRefused with the reason;
    so does a request that names neither an id nor --all."""
    if candidate_id is not None:
        entry = entries.get(candidate_id)
        if entry is None:
            raise RetryRefused(f"no ledger row with id {candidate_id}")
        if routine is not None and entry.get("rule_id") != routine:
            raise RetryRefused(
                f"{candidate_id} belongs to routine "
                f"{entry.get('rule_id') or '(none)'}, not {routine}")
        if not is_parked(entry):
            raise RetryRefused(
                f"{candidate_id} is not parked: {row_state(entry)}")
        reason = checker.refusal(entries, candidate_id, entry)
        if reason:
            raise RetryRefused(f"{candidate_id} cannot be retried: {reason}")
        return [(candidate_id, entry)], []
    if not everything:
        raise RetryRefused("name a candidate id, or use --all")
    chosen, skipped = [], []
    for row in parked_rows(entries, routine):
        entry = entries[row["id"]]
        reason = checker.refusal(entries, row["id"], entry)
        if reason:
            skipped.append((row["id"], reason))
        else:
            chosen.append((row["id"], entry))
    return chosen, skipped


def retry(base_dir, candidate_id=None, routine=None, everything=False,
          dry_run=False, routines=None, now=None):
    """Retry the chosen parked rows. Returns (ids retried or that would be,
    skipped (id, reason) pairs).

    A real run takes the run lock (the ledger is rewritten whole, so not
    alongside a run) and loads the ledger inside it, so the write is never
    based on a stale copy. The MI session counters are cleared first, then
    one atomic write changes exactly the chosen rows.
    state.AlreadyRunning means a run holds the lock.
    """
    checker = Checker(base_dir, routines, now)
    if dry_run:
        chosen, skipped = plan(
            state.Store(base_dir, dry_run=True).entries, checker,
            candidate_id, routine, everything)
        return [item_id for item_id, _entry in chosen], skipped
    with state.RunLock(base_dir, name="run", wait=30):
        store = state.Store(base_dir)
        chosen, skipped = plan(
            store.entries, checker, candidate_id, routine, everything)
        stamp = utc_now_iso()
        _clear_mi_counters(
            base_dir, [(i, e) for i, e in chosen
                       if e.get("source_kind") == "mi"])
        store.record_many({
            item_id: reset_entry(entry, stamp) for item_id, entry in chosen
        })
    return [item_id for item_id, _entry in chosen], skipped


# --- Slack captures recorded as unparseable -------------------------------------
#
# Until the thread-format fix, a Slack thread whose read could not be parsed was
# recorded at once as `slack_mcp: unreadable, reason: unparseable` (a DM session
# whose thread could not be parsed as `read failed`):
#  - a thread saved by reaction, under `saved:slack:<channel>:<root>`. The row
#    reads as done, so no later save of the thread was captured. The save
#    search lists a fixed look-back (`save_reaction_lookback_days`, by the
#    message's date) every run, so dropping the row of a root inside it is
#    enough. A root older than that is not listed again: its row is kept and
#    reported ("may not be listed again").
#  - an ordinary thread or DM session, under `slack:<channel>:<root>@<ver>`,
#    <ver> being the newest message the listing showed. Dropping the row alone
#    is not enough: the search cursors moved past the thread when it was
#    recorded. The cursors that listed it are rewound to the cutoff as well, so
#    the next runs list the window again; threads already captured are done in
#    the ledger and skipped, the dropped ones are new work, read at most
#    `max_threads_per_run` a run, oldest first, and the watermark of the
#    deferred rest holds each cursor, exactly as after a first run
#    (`bootstrap`).
# Only rows written before the fix are chosen (no `parser_version`, or an older
# one). Rows whose thread activity is older than the cutoff are left as they
# are, and so are rows of a routine whose config has no slack_mcp source: the
# cursors to rewind and the look-back are the routine's.

SAVED_UNPARSEABLE_PREFIX = slack_mcp.SAVED_PREFIX + "slack:"
ORDINARY_PREFIX = "slack:"
DEFAULT_SINCE = "3d"
MAX_SINCE_DAYS = 14
# The connector changed its thread format about 9 Dec 2026; a DM session
# thread that failed to parse before the fix was recorded as `read failed`.
DEFAULT_READ_FAILED_SINCE = "2026-12-09"
_CHANNEL_TYPES = {"C": "channel", "G": "group", "D": "dm"}
KINDS = ("saved", "ordinary", "dm_read_failed")


def parse_since(text, now=None):
    """Epoch seconds of a cutoff: `3d`, `72h`, a date or an RFC3339 instant."""
    now = time.time() if now is None else now
    text = str(text).strip()
    match = re.fullmatch(r"(\d+)([dh])", text)
    if match:
        return now - int(match.group(1)) * (
            86400 if match.group(2) == "d" else 3600)
    try:
        if re.fullmatch(r"\d{4}-\d\d-\d\d", text):
            return calendar.timegm(time.strptime(text, "%Y-%m-%d"))
        return slack_mcp.slack_source._rfc3339_epoch(text)
    except (ValueError, TypeError):
        raise RetryRefused(
            f"{text!r}: use 3d, 72h, a date (2026-12-20) or an RFC3339 instant")


def is_unparseable(entry):
    return (
        isinstance(entry, dict)
        and entry.get("slack_mcp") == "unreadable"
        and entry.get("reason") in ("unparseable", slack_mcp.HELD_REASON)
    )


def old_reading(entry):
    """Written before the current thread reading: no `parser_version`, or an
    older one, or held for good (`slack_mcp.HELD_REASON`: it may have been
    the format, not the thread, so any reading may retry it). A row the
    current reading judged is not retried."""
    if entry.get("reason") == slack_mcp.HELD_REASON:
        return True
    version = entry.get("parser_version")
    return not isinstance(version, int) or version < slack_mcp.THREAD_PARSER_VERSION


def channel_type(channel):
    return _CHANNEL_TYPES.get(str(channel)[:1], "other")


def _ordinary_parts(key):
    """(channel, version ts) of `slack:<ch>:<root>@<ver>[~<first>]`, or None."""
    match = re.fullmatch(
        r"slack:([A-Z0-9]+):(\d+\.\d+)@(\d+\.\d+)(?:~\d+\.\d+)?", key)
    return (match.group(1), float(match.group(3))) if match else None


def _saved_parts(key):
    """(channel, root ts) of `saved:slack:<ch>:<root>`, or None."""
    match = re.fullmatch(r"saved:slack:([A-Z0-9]+):(\d+\.\d+)", key)
    return (match.group(1), float(match.group(2))) if match else None


def _slack_sources(routine):
    return [
        source for source in config.sources(routine or {})
        if isinstance(source, dict) and source.get("kind") == "slack_mcp"
    ]


def _read_failed_dm(entry, since_failed):
    if not (isinstance(entry, dict) and entry.get("slack_mcp") == "unreadable"
            and entry.get("reason") == "read failed" and old_reading(entry)):
        return False
    try:
        at = slack_mcp.slack_source._rfc3339_epoch(entry.get("processed_at"))
    except (ValueError, TypeError):
        return False
    return since_failed is not None and at >= since_failed


def plan_unparseable(entries, cursors, since, routines=None, now=None,
                     read_failed_since=None):
    """What retry-unparseable would do, as plain data (no text, keys only).

    `entries` is the ledger, `cursors` the cursor store's {key: record},
    `since` an epoch, `routines` {routine id: config} and `read_failed_since`
    an epoch (None: DM sessions recorded as `read failed` are not chosen).
    Returns {kind: [keys to drop]} for each of KINDS, plus
    "saved_stale" (saves older than their look-back: kept), "older" (kept),
    "unconfigured" (rows of a routine with no slack_mcp source: kept),
    "types" ({kind: {channel type: count}}) and
    "rewinds" ([(cursor key, checkpoint, new checkpoint)]).
    """
    now = time.time() if now is None else now
    routines = routines or {}
    plan = {kind: [] for kind in KINDS}
    plan.update(saved_stale=[], older=[], unconfigured=[])
    rule_of = {}
    for key, entry in sorted(entries.items()):
        if not isinstance(key, str) or not isinstance(entry, dict):
            continue
        saved = key.startswith(SAVED_UNPARSEABLE_PREFIX)
        ordinary = key.startswith(ORDINARY_PREFIX)
        if saved and is_unparseable(entry) and old_reading(entry):
            kind, parts = "saved", _saved_parts(key)
        elif ordinary and is_unparseable(entry) and old_reading(entry):
            kind, parts = "ordinary", _ordinary_parts(key)
        elif ordinary and _read_failed_dm(entry, read_failed_since):
            kind, parts = "dm_read_failed", _ordinary_parts(key)
            if parts and channel_type(parts[0]) not in ("dm", "group"):
                continue
        else:
            continue
        rule = str(entry.get("rule_id"))
        sources = _slack_sources(routines.get(rule))
        if not sources:
            plan["unconfigured"].append(key)
            continue
        if parts is None:
            plan["older"].append(key)
        elif kind == "saved":
            # The save search lists back `save_reaction_lookback_days` from
            # the time it runs, by the message's date; a routine with no
            # save reactions does not search for saves at all.
            days = [
                slack_mcp.settings(src)["save_reaction_lookback_days"]
                for src in sources if src.get("save_reactions")
            ]
            # One day short of the look-back: the search is run a little
            # after "now", and a root at the very edge may be out of it.
            if days and parts[1] >= now - (min(days) - 1) * 86400:
                plan["saved"].append(key)
            else:
                plan["saved_stale"].append(key)
        elif parts[1] >= since:
            plan[kind].append(key)
            rule_of[key] = rule
        else:
            plan["older"].append(key)
    plan["types"] = {kind: {} for kind in KINDS}
    for kind in KINDS:
        for key in plan[kind]:
            channel = (_saved_parts(key) if kind == "saved"
                       else _ordinary_parts(key))[0]
            kind_types = plan["types"][kind]
            kind_types[channel_type(channel)] = kind_types.get(
                channel_type(channel), 0) + 1
    plan["rewinds"] = _rewinds(
        entries, cursors, since, routines,
        plan["ordinary"] + plan["dm_read_failed"])
    return plan


def _rewinds(entries, cursors, since, routines, keys):
    """The cursors that listed these rows, from the routine's current cursor
    ids: a channel's own cursor for a channel the config searches by itself,
    and every other cursor (a person, mentions, DMs) for a thread no channel
    cursor covers. Only a cursor already later than the cutoff moves."""
    target = slack_mcp._rfc3339(since)
    by_rule = {}
    for key in keys:
        by_rule.setdefault(str(entries[key].get("rule_id")), []).append(key)
    rewinds = []
    for rule, rows in sorted(by_rule.items()):
        # One cursor-id map per source: two sources of a routine each have
        # their own mentions and DM cursors, and a merged map would keep one.
        maps = [slack_mcp.cursor_ids(source)
                for source in _slack_sources(routines.get(rule))]
        channels = {_ordinary_parts(k)[0] for k in rows}
        covered = {c for c in channels
                   if any(f"channels:{c}" in ids for ids in maps)}
        wanted = set()
        for ids in maps:
            wanted |= {ids[f"channels:{c}"] for c in channels
                       if f"channels:{c}" in ids}
            if channels - covered:
                wanted |= {i for q, i in ids.items()
                           if not q.startswith("channels:")}
        for cursor_id in sorted(wanted):
            record = cursors.get(f"{rule}:{cursor_id}")
            if not isinstance(record, dict) or record.get("kind") != "slack_mcp":
                continue
            checkpoint = record.get("last_successful_scan_at")
            try:
                later = slack_mcp.slack_source._rfc3339_epoch(checkpoint) > since
            except (ValueError, TypeError):
                continue
            if later:
                rewinds.append((f"{rule}:{cursor_id}", checkpoint, target))
    return rewinds


def backup_path(path, now=None):
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now))
    path = Path(path)
    return path.with_name(f"{path.name}.bak-{stamp}")


def retry_unparseable(base_dir, apply=False, since=DEFAULT_SINCE, now=None,
                      routines=None, force=False,
                      read_failed_since=DEFAULT_READ_FAILED_SINCE):
    """(plan, backups): what was found, and the backup files written.

    A cutoff more than MAX_SINCE_DAYS back is refused unless `force`.
    A dry run (the default) reads the ledger and the cursors and writes
    nothing. With `apply` the run lock is taken (both files are rewritten
    whole), both are loaded inside it, a copy of each file to change is saved
    beside it, the cursors are rewound first, then the rows dropped, each in
    one atomic write. A crash between the two leaves the rows in place and
    the cursors rewound: running it again finishes the job. No row, no write
    and no backup. state.AlreadyRunning means a run holds the lock; nothing
    is changed then.
    """
    now = time.time() if now is None else now
    cutoff = parse_since(since, now)
    if now - cutoff > MAX_SINCE_DAYS * 86400 and not force:
        raise RetryRefused(
            f"--since {since} reaches back more than {MAX_SINCE_DAYS} days: "
            "the search windows are bounded and a long rewind re-reads a "
            "great deal. Add --force if that is what you want")
    failed_since = (
        None if str(read_failed_since).lower() in ("", "off", "never", "none")
        else parse_since(read_failed_since, now))

    def plan_for(entries, cursors):
        return plan_unparseable(entries, cursors, cutoff, routines, now,
                                failed_since)

    if not apply:
        return plan_for(
            state.Store(base_dir, dry_run=True).entries,
            state.CursorStore(base_dir, dry_run=True).entries), []
    with state.RunLock(base_dir, name="run", wait=30):
        entries = state.load(base_dir)
        cursor_store = state.CursorStore(base_dir)
        plan = plan_for(entries, cursor_store.entries)
        drop = {key for kind in KINDS for key in plan[kind]}
        if not drop:
            return plan, []
        backups = []
        if plan["rewinds"]:
            backups.append(_backup(state.cursor_file(base_dir), now))
            cursor_store.mark_successful_at([
                (key.split(":slack_mcp:", 1)[0],
                 "slack_mcp:" + key.split(":slack_mcp:", 1)[1],
                 "slack_mcp", new)
                for key, _old, new in plan["rewinds"]
            ])
        backups.append(_backup(state.state_file(base_dir), now))
        state.save(base_dir, {k: v for k, v in entries.items() if k not in drop})
    return plan, backups


def _backup(path, now=None):
    backup = backup_path(path, now)
    shutil.copy2(path, backup)
    backup.chmod(0o600)
    return backup
