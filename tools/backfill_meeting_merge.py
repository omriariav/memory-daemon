#!/usr/bin/env python3
"""One-off: fold old "MI check" notes into the Mila entry of the same meeting.

Before the meeting merge, a Mila meeting entry and the MI cross-check of the
same calendar event were two records: the Mila entry and a note titled
"MI check: <title>". This tool finds each such pair and turns it into the
single record the daemon now writes:

* the note's decisions, actions and differing facts become the Mila entry's
  `## Also captured by MI` section (appended; the body, title, date and type
  of the entry are never touched) and the note's source ids (`mi:<m>:<s>`,
  `mi-check:<event>`) are added to the entry, through `add --update` and under
  the daemon's per-event lock;
* the old note stays in the store, tagged `merged`. It is never deleted, and it
  is not linked with `follows`: `follows` means "supersedes" to the store's
  chain index and to recall, so a link would reorder the entry's timeline and
  could hide the note from searches, while a tag is additive, does not change
  how either entry is ordered, and is undone by removing the tag. The note's
  own review todo and queue row (filed by the old flow) are left alone.
  The store cannot remove a source id (`add --update` only merges), so the
  note keeps the ids the entry also received. The daemon therefore refuses
  every write that would target one of those ids when the note (tagged
  `merged`) and another entry carry it: the capture path and the linked-note
  path hold instead (see `memory_sink._shared_with_superseded`). The
  action-review backfill never selects an `mi-check` note.

A pair needs: a Mila entry carrying `mila-gcal:<event>` and a `mila:` id, a
note tagged `mi-check` carrying `mi-check:<event>` whose first line names
that entry, both dated ON OR AFTER `--since`, and an MI session record (in
`<base>/state/mi-sessions.json`) that matched this event by start time
(`match: time`). A note whose session matched by title and date only (a
fallback match: two records by the owner's decision), or has no session
record, is skipped and counted. A note already tagged `merged`, a second
candidate for the same event, or a note whose body is not in the daemon's
note format is skipped and counted. A run that stopped after the fold but
before tagging the note finishes the tag next time.

Dry run by default: nothing is written and only ids and counts are printed
(never titles or text). `--apply` writes. Re-running is safe: a folded pair is
skipped.

    python3 tools/backfill_meeting_merge.py --store <store> --base-dir <daemon checkout> --since 2026-12-02
    python3 tools/backfill_meeting_merge.py --store <store> --base-dir <daemon checkout> --since 2026-12-02 --apply

`--base-dir` is required: the daemon checkout whose `state/` holds
`processed.json` (the tool refuses a directory without it), `mi-sessions.json`,
the merge lock and the merge ledger. `--since` may not be before
BACKFILL_FLOOR (2026-12-02). Exit status: 0 done, 1 an error on a pair,
2 usage.
"""
import argparse
import datetime
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from workspace_daemon import (  # noqa: E402
    calendar_links, meeting_merge, memory_sink, mi_source, state,
)

# The owner asked for this backfill from 2 Dec 2026 on and nothing earlier.
BACKFILL_FLOOR = "2026-12-02"

_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_NOTE_ID = re.compile(r"^mi:[A-Za-z0-9][A-Za-z0-9._-]{0,99}"
                      r":[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_FIRST = re.compile(r"^Cross-check of (\S+) against the MI capture")
_ACTION = re.compile(r"^(?P<text>.*?)(?: \((?P<extra>(?:owner|due): .*)\))?$")
_CONFLICT = re.compile(r"^Mila: (?P<mila>.*) / MI: (?P<mi>.*?)"
                       r"(?: \(MI transcript (?P<ts>[^)]*)\))?$")
_HEADINGS = {
    "## Decisions not in the Mila entry": "decisions",
    "## Action items not in the Mila entry or its review todo": "action_items",
    "## Facts that differ": "fact_conflicts",
}


def parse_note(body):
    """(referenced entry id, diff) of a daemon-written MI check note, or
    None when the body is not in that format."""
    lines = [line.rstrip() for line in str(body).strip().splitlines()]
    first = _FIRST.match(lines[0]) if lines else None
    if not first:
        return None
    diff = {"decisions": [], "action_items": [], "facts": [],
            "fact_conflicts": []}
    current = None
    for line in lines[1:]:
        if not line.strip():
            continue
        if line in _HEADINGS:
            current = _HEADINGS[line]
            continue
        if current is None or not line.startswith("- "):
            return None
        text = line[2:].strip()
        if current == "decisions":
            diff["decisions"].append({"text": text})
        elif current == "action_items":
            m = _ACTION.match(text)
            row = {"text": m.group("text"), "owner": "", "due": "",
                   "evidence_ts": ""}
            for part in (m.group("extra") or "").split(", "):
                label, _, value = part.partition(": ")
                if label in ("owner", "due"):
                    row[label] = value
            diff["action_items"].append(row)
        else:
            m = _CONFLICT.match(text)
            if not m:
                return None
            diff["fact_conflicts"].append({
                "mila": m.group("mila"), "mi": m.group("mi"),
                "ts": m.group("ts") or ""})
    if not any(diff.values()):
        return None
    return first.group(1), diff


def _ids(frontmatter):
    return [s for s in frontmatter.get("source_ids") or []
            if isinstance(s, str)]


def _date(frontmatter):
    value = str(frontmatter.get("date") or "")[:10]
    return value if _DATE.match(value) else ""


def load_sessions(base_dir):
    """{`<meeting>:<session>`: record} of the MI source's state
    (`state/mi-sessions.json`); empty when absent or unreadable."""
    try:
        data = json.loads(
            (Path(base_dir) / "state" / mi_source.STATE_FILE).read_text())
    except (OSError, ValueError):
        return {}
    sessions = data.get("sessions") if isinstance(data, dict) else None
    return {k: v for k, v in (sessions or {}).items() if isinstance(v, dict)}


def find_pairs(store, since, sessions):
    """({event id: pair}, skipped counts). A pair is a dict with `entry`,
    `note` (frontmatter dicts), `note_body`, `note_sid`, `diff`. Only a note
    whose MI session matched its calendar event by start time (`match` is
    `time` in `sessions`, for that very event) is folded: a title-and-date
    (fallback) match may be another meeting, which the daemon keeps as two
    records; a note with no session record is skipped too."""
    entries, notes = {}, {}
    skipped = {"before_since": 0, "already_merged": 0, "ambiguous": 0,
               "unparsed": 0, "mismatch": 0, "fallback_match": 0,
               "no_session": 0}
    for frontmatter, body in memory_sink._store_entries(store):
        ids = _ids(frontmatter)
        tags = frontmatter.get("tags") or []
        entry_id = frontmatter.get("id")
        if not (isinstance(entry_id, str) and entry_id):
            continue
        if meeting_merge.SUPERSEDED_TAG in tags and "mi-check" in tags:
            for sid in ids:
                if sid.startswith("mi-check:"):
                    skipped["already_merged"] += 1
                    break
            continue
        if "mi-check" in tags:
            for sid in ids:
                if sid.startswith(calendar_links.MI_CHECK_SCHEME + ":"):
                    notes.setdefault(sid.split(":", 1)[1], []).append(
                        (frontmatter, body))
            continue
        if frontmatter.get("type") in memory_sink.OPEN_ITEM_TYPES:
            continue
        link = [s for s in ids if s.startswith("mila-gcal:")]
        plain = [s for s in ids if s.startswith("mila:")
                 and "#action-" not in s and not s.endswith(":review")]
        if link and plain:
            for sid in link:
                entries.setdefault(sid.split(":", 1)[1], []).append(
                    (frontmatter, body))
    pairs = {}
    for event_id in sorted(set(entries) & set(notes)):
        if len(entries[event_id]) != 1 or len(notes[event_id]) != 1:
            skipped["ambiguous"] += 1
            continue
        entry, _entry_body = entries[event_id][0]
        note, note_body = notes[event_id][0]
        if not (_date(entry) >= since and _date(note) >= since
                and _date(entry) and _date(note)):
            skipped["before_since"] += 1
            continue
        note_sid = next((s for s in _ids(note) if _NOTE_ID.match(s)), None)
        if note_sid is None:
            skipped["unparsed"] += 1
            continue
        record = sessions.get(note_sid[len("mi:"):])
        if record is None:
            skipped["no_session"] += 1
            continue
        if record.get("match") != "time" or record.get("event_id") != event_id:
            skipped["fallback_match"] += 1
            continue
        parsed = parse_note(note_body)
        if parsed is None:
            skipped["unparsed"] += 1
            continue
        if parsed[0] != entry["id"]:
            skipped["mismatch"] += 1
            continue
        pairs[event_id] = {"entry": entry, "note": note,
                           "note_body": note_body.strip(),
                           "note_sid": note_sid, "diff": parsed[1]}
    return pairs, skipped


def _mark_note(routine, store, note, body):
    """Tag the old note `merged` (title, body, type and date as they are)."""
    note_id = note["id"]
    r = memory_sink._cli(
        store, ["add", "--update", note_id, "--title",
                str(note.get("title") or note_id).strip() or note_id,
                "--tags", meeting_merge.SUPERSEDED_TAG],
        stdin_text=body, timeout=300)
    memory_sink._commit_store(store, "memory: meeting merge backfill (note)")
    after = memory_sink.read_entry(store, note_id)
    if (after is None
            or meeting_merge.SUPERSEDED_TAG not in (after[0].get("tags") or [])
            or after[1].strip() != body.strip()):
        raise RuntimeError(
            f"the old note could not be tagged (exit {r.returncode})")


def main(argv=None):
    ap = argparse.ArgumentParser(
        description=__doc__.split("\n\n")[0],
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--store", required=True,
                    help="the personal-memory store (the CLI's directory)")
    ap.add_argument("--since", required=True, metavar="YYYY-MM-DD",
                    help="only pairs dated on or after this day (required; "
                    f"never before {BACKFILL_FLOOR})")
    ap.add_argument("--apply", action="store_true",
                    help="write (default: dry run, nothing written)")
    ap.add_argument("--base-dir", required=True,
                    help="the daemon checkout whose state/ holds the "
                    "daemon's ledger (processed.json, mi-sessions.json), the "
                    "merge lock and the merge ledger (required)")
    args = ap.parse_args(argv)
    try:
        datetime.date.fromisoformat(args.since)
        if not _DATE.match(args.since):
            raise ValueError
    except ValueError:
        print("error: --since must be a real YYYY-MM-DD date", file=sys.stderr)
        return 2
    if args.since < BACKFILL_FLOOR:
        print(f"error: --since may not be before {BACKFILL_FLOOR} (the "
              "owner's floor for this backfill)", file=sys.stderr)
        return 2
    base = Path(args.base_dir).expanduser()
    if not (base / "state").is_dir() \
            or not state.state_file(str(base)).is_file():
        print("error: --base-dir has no state/processed.json: it must be "
              "the daemon checkout that runs the routines", file=sys.stderr)
        return 2
    args.base_dir = str(base)
    store = str(Path(args.store).expanduser())
    if not (Path(store) / "memory").is_dir():
        print("error: --store has no memory/ directory", file=sys.stderr)
        return 2
    pairs, skipped = find_pairs(store, args.since, load_sessions(args.base_dir))
    mode = "apply" if args.apply else "dry-run (nothing written)"
    print(f"mode: {mode}\nsince: {args.since}\npairs: {len(pairs)}")
    routine = {"id": "meeting-merge-backfill", "memory": {"store": store}}
    folded = unchanged = errors = 0
    for event_id, pair in pairs.items():
        entry, note, diff = pair["entry"], pair["note"], pair["diff"]
        counts = (f"decisions={len(diff['decisions'])} "
                  f"actions={len(diff['action_items'])} "
                  f"differs={len(diff['fact_conflicts'])}")
        if not args.apply:
            # an entry that already carries the note's id was folded by an
            # earlier run that stopped before tagging the note
            what = "tag" if pair["note_sid"] in _ids(entry) else "fold"
            print(f"  {what} {entry['id']} <- {note['id']} ({counts})")
            continue
        try:
            result = meeting_merge.merge_into_entry(
                routine, base_dir=args.base_dir, event_id=event_id,
                entry_id=entry["id"], src="mi", source_id=pair["note_sid"],
                link_ids=[calendar_links.mi_check_id(event_id)], diff=diff,
                tolerate=(note["id"],))
            if result["result"] == "refused":
                print(f"  refused {entry['id']} ({result.get('why')})")
                errors += 1
                continue
            _mark_note(routine, store, note, pair["note_body"])
        except Exception as exc:
            print(f"  error {entry['id']} <- {note['id']}: "
                  f"{type(exc).__name__}")
            errors += 1
            continue
        if result["result"] == "merged":
            folded += 1
        else:
            unchanged += 1
        print(f"  {result['result']} {entry['id']} <- {note['id']} ({counts})")
    print("skipped: " + " ".join(f"{k}={v}" for k, v in skipped.items()))
    if args.apply:
        print(f"folded={folded} unchanged={unchanged} errors={errors}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
