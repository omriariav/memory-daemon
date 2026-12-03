"""`daemon.py retry-parked`: list parked memory captures, or retry them.

A capture is parked (runner.MEMORY_PARKED) after memory.max_error_attempts
failures, or at once on a named refusal, or as a repeated outage. A parked row
is settled, so no source lists it again. Retrying one puts the row back in the
state it had before it was parked: a plain `memory_error` row with no attempt
counters. Every source already retries that state on its own (Gmail replays it
even when its cursor has moved on; WhatsApp keeps the day and its archive and
lists the day again; Mila and MI sessions count it as not captured yet), and
the retry counts from 0. Deleting the row would not do for a source whose
cursor has passed the item.

Only the row's parked fields change; every other ledger row is kept as is.
"""
from . import runner, state
from .shell import utc_now_iso

# Fields that mark a row as parked (runner._park_record). The attempt counters
# are cleared by runner._keep_attempts.
_PARKED_FIELDS = ("memory", "memory_parked_reason", "memory_parked_error")
_FRESH = {"count": 0, "first": None, "outage": 0, "outage_first": None}
OUTAGE_REASON = "repeated outage"
ERROR_WIDTH = 100


class RetryRefused(Exception):
    """The request cannot be done; the message says why."""


def is_parked(entry):
    return isinstance(entry, dict) and entry.get("memory") == runner.MEMORY_PARKED


def row_state(entry):
    """What a ledger row is, in words (for a refusal that is not parked)."""
    if not isinstance(entry, dict):
        return "not a ledger row"
    if entry.get("memory_error"):
        attempts = entry.get("memory_attempts")
        counted = f" ({attempts} attempt(s) so far)" if attempts else ""
        return f"failing, and retried on every run{counted}"
    if entry.get("memory_held"):
        return "held by a budget or pause stop, and retried on the next run"
    memory = entry.get("memory")
    if memory:
        return f"settled (memory: {memory})"
    return "settled (no memory outcome)"


def _one_line(text, width=ERROR_WIDTH):
    text = " ".join(str(text or "").split())
    return text if len(text) <= width else text[: width - 3] + "..."


def parked_rows(entries, routine=None):
    """The parked rows as dicts, ordered by routine, then time, then id."""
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
        })
    rows.sort(key=lambda r: (r["routine"], r["parked_at"], r["id"]))
    return rows


def render(rows):
    """The listing, grouped by routine."""
    if not rows:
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
    return "\n".join(lines)


def reset_entry(entry, now=None):
    """The parked row as the failing row it was before it was parked."""
    error = entry.get("memory_parked_error")
    record = {k: v for k, v in entry.items() if k not in _PARKED_FIELDS}
    runner._keep_attempts(record, _FRESH)
    record["memory_error"] = str(
        error or f"parked ({entry.get('memory_parked_reason') or 'unknown'}); "
                 "retry requested")[:300]
    record["memory_retry_requested_at"] = now or utc_now_iso()
    return record


def plan(entries, candidate_id=None, routine=None, everything=False):
    """The (id, entry) pairs to retry (none is fine for --all), or RetryRefused."""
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
        return [(candidate_id, entry)]
    if not everything:
        raise RetryRefused("name a candidate id, or use --all")
    return [(row["id"], entries[row["id"]])
            for row in parked_rows(entries, routine)]


def retry(base_dir, candidate_id=None, routine=None, everything=False,
          dry_run=False):
    """Retry the chosen parked rows. Returns the ids (would be) retried.

    A real run takes the run lock (the ledger is rewritten whole, so not
    alongside a run) and loads the ledger inside it, so the write is never
    based on a stale copy. One atomic write changes exactly the chosen rows.
    state.AlreadyRunning means a run holds the lock.
    """
    if dry_run:
        chosen = plan(state.Store(base_dir, dry_run=True).entries,
                      candidate_id, routine, everything)
        return [item_id for item_id, _entry in chosen]
    with state.RunLock(base_dir, name="run", wait=30):
        store = state.Store(base_dir)
        chosen = plan(store.entries, candidate_id, routine, everything)
        now = utc_now_iso()
        store.record_many({
            item_id: reset_entry(entry, now) for item_id, entry in chosen
        })
    return [item_id for item_id, _entry in chosen]
