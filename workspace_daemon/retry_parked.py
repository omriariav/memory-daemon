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


def paced(entries, ids):
    """The most of these ids that one source of one routine offers from the
    ledger, which a run does for at most replay.MAX_PER_RUN per source."""
    counts = {}
    for item_id in ids:
        entry = entries.get(item_id) or {}
        kind = entry.get("source_kind")
        if kind in runner.REPLAY_SOURCES:
            key = (entry.get("rule_id"), kind)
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
# recorded at once as `slack_mcp: unreadable, reason: unparseable`:
#  - a thread saved by reaction, under `saved:slack:<channel>:<root>`. The row
#    reads as done, so no later save of the thread was captured. Slack's
#    look-back lists a save again every run, so dropping its row is enough.
#  - an ordinary thread (or DM session), under `slack:<channel>:<root>@<ver>`,
#    <ver> being the newest message the listing showed. Dropping the row is not
#    enough: the search cursors moved past the thread when it was recorded. The
#    cursors that listed it are rewound to the cutoff as well, so the next runs
#    list the window again; threads already captured are done in the ledger and
#    skipped, the dropped ones are new work, read at most `max_threads_per_run`
#    a run, oldest first, and the watermark of the deferred rest holds each
#    cursor, exactly as after a first run (`bootstrap`).
# Rows whose thread activity is older than the cutoff are left as they are.

SAVED_UNPARSEABLE_PREFIX = slack_mcp.SAVED_PREFIX + "slack:"
ORDINARY_PREFIX = "slack:"
DEFAULT_SINCE = "3d"
_CHANNEL_CURSOR = "slack_mcp:channel:"
_CHANNEL_TYPES = {"C": "channel", "G": "group", "D": "dm"}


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
            f"--since {text!r}: use 3d, 72h, a date (2026-12-20) or an "
            "RFC3339 instant")


def is_unparseable(entry):
    return (
        isinstance(entry, dict)
        and entry.get("slack_mcp") == "unreadable"
        and entry.get("reason") == "unparseable"
    )


def channel_type(channel):
    return _CHANNEL_TYPES.get(str(channel)[:1], "other")


def _ordinary_parts(key):
    """(channel, version ts) of `slack:<ch>:<root>@<ver>[~<first>]`, or None."""
    match = re.fullmatch(
        r"slack:([A-Z0-9]+):(\d+\.\d+)@(\d+\.\d+)(?:~\d+\.\d+)?", key)
    return (match.group(1), float(match.group(3))) if match else None


def plan_unparseable(entries, cursors, since):
    """What retry-unparseable would do, as plain data (no text, keys only).

    {"saved": [keys], "ordinary": [keys], "older": [keys left alone],
     "types": {"saved"|"ordinary": {channel type: count}},
     "rewinds": [(cursor key, checkpoint, new checkpoint)]}.
    `cursors` is the cursor store's {key: record}; `since` an epoch.
    """
    saved, ordinary, older = [], [], []
    for key, entry in sorted(entries.items()):
        if not isinstance(key, str) or not is_unparseable(entry):
            continue
        if key.startswith(SAVED_UNPARSEABLE_PREFIX):
            saved.append(key)
        elif key.startswith(ORDINARY_PREFIX):
            parts = _ordinary_parts(key)
            (ordinary if parts and parts[1] >= since else older).append(key)
    types = {"saved": {}, "ordinary": {}}
    for kind, keys in (("saved", saved), ("ordinary", ordinary)):
        for key in keys:
            channel = key.split(":")[2 if kind == "saved" else 1]
            kind_types = types[kind]
            kind_types[channel_type(channel)] = kind_types.get(
                channel_type(channel), 0) + 1
    target = slack_mcp._rfc3339(since)
    rewinds = []
    rule_of = {k: str(entries[k].get("rule_id")) for k in ordinary}
    for rule in sorted(set(rule_of.values())):
        mine = [k for k in ordinary if rule_of[k] == rule]
        channels = {_ordinary_parts(k)[0] for k in mine}
        prefix = f"{rule}:slack_mcp:"
        records = {
            key: record for key, record in cursors.items()
            if isinstance(key, str) and key.startswith(prefix)
            and isinstance(record, dict) and record.get("kind") == "slack_mcp"
        }
        covered = {
            c for c in channels
            if any(k.startswith(f"{rule}:{_CHANNEL_CURSOR}{c}:")
                   for k in records)
        }
        for key, record in sorted(records.items()):
            cursor_id = key[len(rule) + 1:]
            if cursor_id.startswith(_CHANNEL_CURSOR):
                chosen = cursor_id.split(":")[2] in channels
            else:
                # A thread no channel cursor covers (a DM, a mention, a
                # person's thread) was listed by one of the others.
                chosen = bool(channels - covered)
            checkpoint = record.get("last_successful_scan_at")
            try:
                later = slack_mcp.slack_source._rfc3339_epoch(checkpoint) > since
            except (ValueError, TypeError):
                later = False
            if chosen and later:
                rewinds.append((key, checkpoint, target))
    return {"saved": saved, "ordinary": ordinary, "older": older,
            "types": types, "rewinds": rewinds}


def backup_path(path, now=None):
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now))
    path = Path(path)
    return path.with_name(f"{path.name}.bak-{stamp}")


def retry_unparseable(base_dir, apply=False, since=DEFAULT_SINCE, now=None):
    """(plan, backups): what was found, and the backup files written.

    A dry run (the default) reads the ledger and the cursors and writes
    nothing. With `apply` the run lock is taken (both files are rewritten
    whole), both are loaded inside it, a copy of each file to change is saved
    beside it, the cursors are rewound first, then the rows dropped, each in
    one atomic write. A crash between the two leaves the rows in place and
    the cursors rewound: running it again finishes the job. No row, no write
    and no backup. state.AlreadyRunning means a run holds the lock; nothing
    is changed then.
    """
    cutoff = parse_since(since, now)
    if not apply:
        return plan_unparseable(
            state.Store(base_dir, dry_run=True).entries,
            state.CursorStore(base_dir, dry_run=True).entries, cutoff), []
    with state.RunLock(base_dir, name="run", wait=30):
        entries = state.load(base_dir)
        cursor_store = state.CursorStore(base_dir)
        plan = plan_unparseable(entries, cursor_store.entries, cutoff)
        drop = set(plan["saved"]) | set(plan["ordinary"])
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
