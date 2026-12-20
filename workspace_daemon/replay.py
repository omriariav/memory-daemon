"""Offering a retried capture of a cursor source again, from the ledger.

`slack_mcp` and `gmail_mcp` list from a cursor per query. A parked capture
sits behind its cursor, so a reset row would never be listed again, and the
cursor cannot be moved back to it exactly: both sources version a thread by
the newest message their listing window shows, and a wider window that is cut
by the page cap (or bisected) can show a neighbour thread under a version the
ledger does not hold, which captures that neighbour a second time.

So the item is offered from the ledger instead, and no cursor moves:
- A failing, held or parked row of these sources keeps how its item was
  listed (FIELD): query cursor ids, message ids and timestamps, at most
  MAX_IDS of each. No text, no address, no subject.
- `daemon.py retry-parked` marks the row it resets (MARK). The runner carries
  the mark through every rewrite of a row that still fails; a capture drops
  it (a fresh row), and so does parking it again (runner._park_record).
  `memory_retry_requested_at` is a different thing: it says no run has tried
  the reset row yet, and is gone after the first try, failed or not.
- The listing offers the marked rows its window did not offer (see `marked`),
  under the same candidate id, at most MAX_PER_RUN a run, oldest first. A
  thread the window offers too is one candidate, the window's, with what the
  marked row listed merged in.
Rows without the mark are not touched: a failing row that was never parked is
still held by its cursor, as before.
"""

FIELD = "replay"
MARK = "replay_requested_at"
VERSION = 1
# Marked rows offered from the ledger in one run, per source.
MAX_PER_RUN = 5
# Ids or timestamps of one kind a row may keep. A listing with more keeps no
# record, and `retry-parked` refuses the row.
MAX_IDS = 300

# replay_refusal's answer when the row is another query's (or source's).
NOT_LISTED_HERE = ("the query that listed it is not configured any more, so "
                   "no source would capture it")

_SAVED = "saved:"


def failing(entry):
    """A row the runner tries again when its source offers the item."""
    return isinstance(entry, dict) and bool(
        entry.get("memory_error") or entry.get("memory_held")
        or entry.get("analyze_error"))


def thread_key(item_id):
    """The thread of a candidate id (`<thread>@<version>`, or a saved one)."""
    key = str(item_id).split("@", 1)[0]
    return key[len(_SAVED):] if key.startswith(_SAVED) else key


def marked(processed, routine_id, kind):
    """[(row id, row)]: the marked failing rows of this routine and source
    kind that are the newest row of their thread, ordered by id.

    An older version of a thread is left alone: a later row says what the
    thread's last outcome was, and `retry-parked` refuses the older one.
    """
    if processed is None or not routine_id:
        return []
    try:
        rows = list(processed.items())
    except TypeError:
        return []
    mine = {
        item_id: entry for item_id, entry in rows
        if isinstance(entry, dict) and entry.get(MARK)
        and entry.get("rule_id") == routine_id
        and entry.get("source_kind") == kind and failing(entry)
    }
    if not mine:
        return []
    threads = {thread_key(item_id) for item_id in mine}
    newest = {}
    for item_id, entry in rows:
        if not isinstance(entry, dict) or entry.get("rule_id") != routine_id:
            continue
        key = thread_key(item_id)
        if key not in threads:
            continue
        stamp = (str(entry.get("processed_at") or ""), item_id)
        if key not in newest or stamp > newest[key]:
            newest[key] = stamp
    return [
        (item_id, entry) for item_id, entry in sorted(mine.items())
        if newest[thread_key(item_id)][1] == item_id
    ]


def keep(record, candidate, snapshot):
    """Write the listing record and the mark of a candidate onto its failing
    row. A parked row keeps the record only (see runner._park_record)."""
    record.pop(FIELD, None)
    record.pop(MARK, None)
    if snapshot is None:
        return record
    record[FIELD] = snapshot
    mark = (candidate.get("raw") or {}).get(MARK)
    if mark and failing(record):
        record[MARK] = mark
    return record
