"""Queue of meeting action candidates awaiting the owner's review.

One JSON line per meeting, keyed by `meeting_entry_id` (the meeting's source id
when the entry id is unknown). The file is 0600, every change happens under an
exclusive flock on `<queue>.lock`, and a re-run never duplicates a meeting: an
identical row is skipped, a changed one replaces the old line in place.

Row schema (v1):

    {"v": 1, "meeting_entry_id", "review_todo_id", "source_id",
     "source_kind", "recording_id" (only when known), "title", "date", "at",
     "candidates": [{"text", "quote", "due" (only when set), "owner",
                     "status": "valid"|"ungrounded"|"invalid", "reason"}]}

When a second capture of the same meeting (see meeting_merge) finds owner
actions the first one lacked, they go in their OWN row, keyed
`<meeting entry id>:<source>` (`:mi` / `:mila`; the reader's id pattern has no
`#`), titled "<title> (also from MI)", with `parent_entry_id` naming the
meeting entry and the same `review_todo_id`: the review reader skips a row it
already relayed or resolved, so candidates appended to that row later would
never be shown. The first row and the second share ONE `review_todo_id`.
The second row also carries `review_hint` (verify against `parent_entry_id`)
and, for a Mila recording, `recording_id`. `merge_candidates` keeps that second
row current on a re-run (an exact repeat is dropped, a merely similar action
is kept with `possible_duplicate`); the review todo itself is never rewritten
and no second one is filed.

Candidate text lives only here and in the review todo, never in logs.

Lines are separated by "\\n" only and the JSON is ASCII-escaped, so no text can
split a row for a reader that treats U+2028, U+2029 or U+0085 as a line break.
A consumer that rewrites or removes rows must hold `<queue>.lock` (flock)
while it does, as `upsert` does.
"""
import fcntl
import json
import os
import tempfile

from . import owner_todos, state

SCHEMA_VERSION = 1


def row_key(row):
    return row.get("meeting_entry_id") or row.get("source_id")


def build_row(*, meeting_entry_id, review_todo_id, source_id, source_kind,
              recording_id, title, date, at, candidates):
    row = {
        "v": SCHEMA_VERSION,
        "meeting_entry_id": meeting_entry_id,
        "review_todo_id": review_todo_id,
        "source_id": source_id,
        "source_kind": source_kind,
    }
    if recording_id:
        row["recording_id"] = recording_id
    row.update(title=title, date=date, at=at, candidates=candidates)
    return row


def _same(a, b):
    return ({k: v for k, v in a.items() if k != "at"}
            == {k: v for k, v in b.items() if k != "at"})


def upsert(path, row):
    """Add or replace the meeting's row. Returns "added", "replaced" or
    "unchanged". Raises OSError on I/O trouble (the caller counts it)."""
    key = row_key(row)
    if not key:
        raise ValueError("queue row needs a meeting entry id or source id")
    directory = os.path.dirname(path) or "."
    if not os.path.isdir(directory):
        state.ensure_private_dir(directory)
    lock_fd = os.open(path + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        os.fchmod(lock_fd, 0o600)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        lines, found = _read_lines(path), None
        for index, line in enumerate(lines):
            try:
                old = json.loads(line)
            except ValueError:
                continue  # kept verbatim, never matched
            if isinstance(old, dict) and row_key(old) == key:
                found = index
                if _same(old, row):
                    _private(path)
                    return "unchanged"
                break
        encoded = json.dumps(row, ensure_ascii=True)
        if found is None:
            _append(path, encoded + "\n")
            return "added"
        lines[found] = encoded
        # A stray duplicate of the same key (hand edit) is dropped too.
        kept = [
            line for index, line in enumerate(lines)
            if index == found or not _is_key(line, key)
        ]
        _rewrite(path, directory, "\n".join(kept) + "\n")
        return "replaced"
    finally:
        os.close(lock_fd)  # closing also drops the flock


def merge_candidates(path, key, new_candidates, exclude_keys=(), limit=None,
                     at=None):
    """Append candidates to the meeting's existing row, in place.

    The second capture of one meeting (see meeting_merge) adds its owner
    actions to the row the first capture filed, so the queue keeps one line
    per meeting with the merged count. Under the same exclusive lock as
    `upsert`: the row is found by `key`. A candidate with exactly the same
    normalized text as one already in the row (`owner_todos.exact_action`),
    in `exclude_keys` or repeating an earlier one of `new_candidates` is
    dropped. One that is merely similar (`owner_todos.similar_action`, a
    token-set Jaccard of 0.8 or more) is KEPT and marked
    `possible_duplicate: <the other text>`: "ask Ann ... by Sunday" and "ask
    Bob ... by Monday" score high, so the human review decides. With `limit`
    the new ones
    fill only the slots the row leaves (valid ones are never dropped, as in
    `owner_todos.cap_candidates`). Every other field of the row stays.

    Returns (outcome, added): "replaced" (added > 0), "unchanged" (nothing
    new) or "missing" (no row for `key`: nothing is written, the caller
    decides). Raises OSError on I/O trouble.
    """
    if not key:
        raise ValueError("queue row needs a meeting entry id or source id")
    directory = os.path.dirname(path) or "."
    if not os.path.isdir(directory):
        return "missing", 0
    lock_fd = os.open(path + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        os.fchmod(lock_fd, 0o600)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        lines = _read_lines(path)
        found = None
        for index, line in enumerate(lines):
            try:
                old = json.loads(line)
            except ValueError:
                continue
            if isinstance(old, dict) and row_key(old) == key:
                found = index  # the last line of the key wins
        if found is None:
            return "missing", 0
        row = json.loads(lines[found])
        have = row.get("candidates")
        have = have if isinstance(have, list) else []
        known = [c.get("text") for c in have if isinstance(c, dict)]
        excluded = set(exclude_keys)
        fresh = []
        for cand in new_candidates:
            text = cand.get("text")
            if (owner_todos.action_key(text) in excluded
                    or any(owner_todos.exact_action(text, other)
                           for other in known)):
                continue
            near = next((other for other in known
                         if owner_todos.similar_action(text, other)), None)
            if near is not None and not cand.get("possible_duplicate"):
                # similar, not identical: kept, for the human review to judge
                cand = dict(cand, possible_duplicate=near)
            known.append(text)
            fresh.append(cand)
        if limit is not None:
            slots = max(limit - len(have), 0)
            rank = {"valid": 0, "ungrounded": 1, "invalid": 2}
            fresh.sort(key=lambda c: rank.get(c.get("status"), 3))
            valid = sum(1 for c in fresh if c.get("status") == "valid")
            fresh = fresh[:max(slots, valid)]
        if not fresh:
            _private(path)
            return "unchanged", 0
        row["candidates"] = have + fresh
        if at:
            row["at"] = at
        lines[found] = json.dumps(row, ensure_ascii=True)
        kept = [line for index, line in enumerate(lines)
                if index == found or not _is_key(line, key)]
        _rewrite(path, directory, "\n".join(kept) + "\n")
        return "replaced", len(fresh)
    finally:
        os.close(lock_fd)


def read_row(path, key):
    """The meeting's row (the last line of `key` wins), or None. Lock-free;
    a missing queue is None, any other I/O trouble raises OSError."""
    try:
        lines = _read_lines(path)
    except UnicodeError as exc:
        raise OSError(f"queue is not readable: {type(exc).__name__}")
    found = None
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row_key(row) == key:
            found = row
    return found


def rows_with_prefix(path, prefix):
    """Every row whose key is `prefix` or starts with `prefix` + ":" (the last
    line of a key wins), ordered by key. Lock-free; a missing queue is [],
    any other I/O trouble raises OSError."""
    try:
        lines = _read_lines(path)
    except UnicodeError as exc:
        raise OSError(f"queue is not readable: {type(exc).__name__}")
    found = {}
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        key = row_key(row) if isinstance(row, dict) else None
        if isinstance(key, str) and (key == prefix
                                     or key.startswith(prefix + ":")):
            found[key] = row
    return [found[k] for k in sorted(found)]


def _read_lines(path):
    try:
        with open(path, "r", encoding="utf-8", newline="") as fh:
            text = fh.read()
    except FileNotFoundError:
        return []
    return [line for line in text.split("\n") if line]


def has_row(path, key):
    """Whether the queue holds a row for `key` (a meeting entry id or source
    id). Best effort and lock-free: an unreadable queue counts as no."""
    try:
        for line in _read_lines(path):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and key and (
                    row_key(row) == key or row.get("source_id") == key):
                return True
    except (OSError, UnicodeError):
        pass
    return False


def _is_key(line, key):
    try:
        old = json.loads(line)
    except ValueError:
        return False
    return isinstance(old, dict) and row_key(old) == key


def _private(path):
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _append(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.fchmod(fd, 0o600)
        start = os.fstat(fd).st_size
        data = text.encode("utf-8")
        written = os.write(fd, data)
        if written != len(data):
            os.ftruncate(fd, start)
            raise OSError(f"short write ({written} of {len(data)} bytes)")
    finally:
        os.close(fd)


def _rewrite(path, directory, text):
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".queue-")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
