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
Any other source (gmail_mcp, slack, slack_mcp, gchat, ...) moves a cursor past
the item, so a reset row would never be offered again: it is refused. So is a
row a later settled capture of the same source has superseded.

Only the chosen rows change, in one atomic write; every other row is kept.
"""
import contextlib
import time

from . import config, mi_source, runner, state, whatsapp_source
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

    Usually only a settled one counts. For gmail any later row does, parked or
    failing too: the replay of failed Gmail rows looks at the newest row of a
    source only, so an older reset row would never be retried (retry the
    newest one instead)."""
    mine = _source_ids(entry)
    at = str(entry.get("processed_at") or "")
    if not mine:
        return None
    gmail = entry.get("source_kind") == "gmail"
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
            return (f"it is superseded by {newer}, a later settled capture "
                    "of the same source")
        check = _SOURCE_CHECKS.get(entry.get("source_kind"))
        if check is None:
            kind = entry.get("source_kind") or "this source"
            return (f"{kind} does not replay past its cursor; re-capture it "
                    "by hand or wait for new activity")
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


# Where a retry is known to happen. Gmail's replay and Mila's and WhatsApp's
# own listings need nothing beyond the row; see the module docstring.
_SOURCE_CHECKS = {
    "gmail": lambda checker, item_id, entry: None,
    "mila": lambda checker, item_id, entry: None,
    "whatsapp": Checker._whatsapp,
    "mi": Checker._mi,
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


def render(rows, pending=(), checked=False):
    """The listing: parked rows grouped by routine, then the retry-pending."""
    if not rows and not pending:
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
