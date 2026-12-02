"""tools/backfill_meeting_merge.py: fold old "MI check" notes into their Mila
entries. Dry run by default, `--since` required, only pairs on or after it,
idempotent, never deletes. The notes are built with the daemon's own
`mi_source.note_body`, so a format change breaks these tests. Placeholders
only; the store is a temp directory behind a fake CLI."""
import contextlib
import hashlib
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from workspace_daemon import meeting_merge, memory_sink, mi_source
from meeting_merge_support import FakeStore

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "backfill_meeting_merge", ROOT / "tools" / "backfill_meeting_merge.py")
backfill = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(backfill)

SECRET_TITLE = "Quarterly widget planning"
SECRET_TEXT = "Move the widget launch to the 20th"
DIFF = {
    "decisions": [{"text": SECRET_TEXT}],
    "action_items": [{"text": "Send the plan", "owner": "jane",
                      "due": "2026-12-05", "evidence_ts": ""},
                     {"text": "Book the room", "owner": "", "due": "",
                      "evidence_ts": ""}],
    "fact_conflicts": [{"mila": "Launch is on the 15th",
                        "mi": "Launch moves to the 20th",
                        "mi_time": "00:01:05"}],
}


class BackfillBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name) / "base"
        (self.base / "state").mkdir(parents=True)
        (self.base / "state" / "processed.json").write_text("{}")
        self.sessions = {}
        self.fake = FakeStore(Path(self.tmp.name) / "store")
        self.fake.slugs = set()
        for p in (mock.patch.object(memory_sink, "_cli",
                                    side_effect=self.fake.cli),
                  mock.patch.object(memory_sink, "_commit_store"),
                  mock.patch.object(meeting_merge, "log")):
            p.start()
        self.addCleanup(mock.patch.stopall)

    def pair(self, n, day, diff=DIFF, entry_title=SECRET_TITLE, match="time",
             **note_over):
        """A Mila entry and the old MI check note of event ev<n>, both dated
        `day` (override the note's with `date=`), and the MI session record
        that made the note (`match`: time, date, or None for no record)."""
        if match:
            self.sessions[f"m{n}:s{n}"] = {"match": match,
                                           "event_id": f"ev{n}"}
        (self.base / "state" / "mi-sessions.json").write_text(
            json.dumps({"v": 1, "events": {}, "sessions": self.sessions}))
        entry = f"{day}-mila-{n}"
        self.fake.write(
            entry, source_ids=[f"mila:rec-{n}", f"mila-gcal:ev{n}"],
            people=["jane"], title=entry_title, date=day,
            body="Mila body text.\n- Jane sends the deck.\n")
        note = f"{day}-mi-check-{n}"
        fields = dict(
            etype="note", title=f"MI check: {entry_title}", date=day,
            tags=["mi-check", "auto-captured"], people=["jane"],
            source_ids=[f"mi:m{n}:s{n}", f"mi-check:ev{n}"],
            body=mi_source.note_body(entry, diff))
        fields.update(note_over)
        self.fake.write(note, **fields)
        return entry, note

    def run_main(self, *extra, since="2026-12-02"):
        out = io.StringIO()
        argv = ["--store", str(self.fake.root), "--base-dir", str(self.base)]
        if since:
            argv += ["--since", since]
        with contextlib.redirect_stdout(out):
            code = backfill.main(argv + list(extra))
        return code, out.getvalue()

    def snapshot(self):
        return {i: hashlib.sha256(self.fake.raw(i).encode()).hexdigest()
                for i in self.fake.ids()}


class UsageTest(BackfillBase):
    def test_since_is_required_and_has_no_default(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), \
                self.assertRaises(SystemExit) as ctx:
            backfill.main(["--store", str(self.fake.root)])
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("--since", err.getvalue())

    def test_since_must_be_a_real_date(self):
        for bad in ("2026-13-01", "yesterday", "2026-1-5"):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(self.run_main(since=bad)[0], 2, bad)

    def test_the_store_must_exist(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = backfill.main(["--store", self.tmp.name + "/nope",
                                  "--base-dir", str(self.base),
                                  "--since", "2026-12-02"])
        self.assertEqual(code, 2)

    def test_base_dir_is_required(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), \
                self.assertRaises(SystemExit) as ctx:
            backfill.main(["--store", str(self.fake.root),
                           "--since", "2026-12-02"])
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("--base-dir", err.getvalue())

    def test_base_dir_must_hold_the_daemons_ledger(self):
        for make in (lambda p: None,                      # no state/
                     lambda p: (p / "state").mkdir()):    # no processed.json
            empty = Path(tempfile.mkdtemp(dir=self.tmp.name))
            make(empty)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code = backfill.main(
                    ["--store", str(self.fake.root), "--base-dir", str(empty),
                     "--since", "2026-12-02", "--apply"])
            self.assertEqual(code, 2)
            self.assertIn("processed.json", err.getvalue())
            self.assertEqual(self.fake.calls, [])

    def test_since_may_not_be_before_the_floor(self):
        self.assertEqual(backfill.BACKFILL_FLOOR, "2026-12-02")
        self.pair(1, "2026-12-01")
        for early in ("2026-12-01", "2026-01-01", "2020-05-05"):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code, out = self.run_main("--apply", since=early)
            self.assertEqual(code, 2, early)
            self.assertIn("2026-12-02", err.getvalue())
            self.assertEqual(out, "")
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.run_main(since="2026-12-02")[0], 0)


class DryRunTest(BackfillBase):
    def test_a_dry_run_writes_nothing_and_prints_ids_and_counts_only(self):
        entry, note = self.pair(1, "2026-12-03")
        before = self.snapshot()
        code, out = self.run_main()
        self.assertEqual(code, 0)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.fake.calls, [])
        self.assertFalse(
            (self.base / "state" / meeting_merge.STATE_NAME).exists())
        self.assertFalse(
            (self.base / "state" / meeting_merge.LOCK_DIR).exists())
        self.assertIn("mode: dry-run (nothing written)", out)
        self.assertIn("pairs: 1", out)
        self.assertIn(f"fold {entry} <- {note} (decisions=1 actions=2 "
                      "differs=1)", out)
        # ids and counts only: never a title or any text
        for text in (SECRET_TITLE, SECRET_TEXT, "Send the plan", "widget",
                     "Mila body"):
            self.assertNotIn(text, out)

    def test_only_pairs_on_or_after_since_are_listed(self):
        self.pair(1, "2026-12-01")
        on = self.pair(2, "2026-12-02")
        after = self.pair(3, "2026-12-09")
        code, out = self.run_main(since="2026-12-02")
        self.assertIn("pairs: 2", out)
        self.assertIn(on[0], out)
        self.assertIn(after[0], out)
        self.assertNotIn("2026-12-01", out)
        self.assertIn("before_since=1", out)

    def test_a_pair_needs_both_dates_on_or_after_since(self):
        self.pair(1, "2026-12-03", date="2026-12-01")
        code, out = self.run_main()
        self.assertIn("pairs: 0", out)
        self.assertIn("before_since=1", out)


class SkipTest(BackfillBase):
    def test_a_note_that_names_another_entry_is_skipped(self):
        entry, note = self.pair(1, "2026-12-03")
        self.fake.write(note, etype="note", title="MI check: x",
                        date="2026-12-03", tags=["mi-check"],
                        source_ids=["mi:m1:s1", "mi-check:ev1"],
                        body=mi_source.note_body("some-other-entry", DIFF))
        code, out = self.run_main()
        self.assertIn("pairs: 0", out)
        self.assertIn("mismatch=1", out)

    def test_two_candidates_for_one_event_are_ambiguous(self):
        self.pair(1, "2026-12-03")
        self.fake.write("second-note", etype="note", title="MI check: y",
                        date="2026-12-03", tags=["mi-check"],
                        source_ids=["mi:m9:s9", "mi-check:ev1"],
                        body=mi_source.note_body("2026-12-03-mila-1", DIFF))
        code, out = self.run_main()
        self.assertIn("pairs: 0", out)
        self.assertIn("ambiguous=1", out)

    def test_a_note_not_in_the_daemon_format_is_skipped(self):
        self.pair(1, "2026-12-03", body="Hand written text, not a cross-check.")
        code, out = self.run_main()
        self.assertIn("pairs: 0", out)
        self.assertIn("unparsed=1", out)

    def test_a_note_with_a_stray_line_is_skipped(self):
        body = mi_source.note_body("2026-12-03-mila-1", DIFF) + "\nstray line\n"
        self.pair(1, "2026-12-03", body=body)
        code, out = self.run_main()
        self.assertIn("unparsed=1", out)

    def test_a_fallback_match_session_is_not_folded(self):
        entry, note = self.pair(1, "2026-12-03", match="date")
        before = self.snapshot()
        code, out = self.run_main("--apply")
        self.assertIn("pairs: 0", out)
        self.assertIn("fallback_match=1", out)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.fake.calls, [])

    def test_a_session_for_another_event_is_a_fallback_too(self):
        self.pair(1, "2026-12-03")
        self.sessions["m1:s1"]["event_id"] = "some-other-event"
        (self.base / "state" / "mi-sessions.json").write_text(
            json.dumps({"sessions": self.sessions}))
        code, out = self.run_main()
        self.assertIn("pairs: 0", out)
        self.assertIn("fallback_match=1", out)

    def test_a_note_without_a_session_record_is_skipped(self):
        self.pair(1, "2026-12-03", match=None)
        code, out = self.run_main("--apply")
        self.assertIn("pairs: 0", out)
        self.assertIn("no_session=1", out)
        self.assertEqual(self.fake.calls, [])

    def test_other_entries_are_not_candidates(self):
        # a todo that carries the link, and a Mila entry without a note
        self.fake.write("todo-1", etype="todo",
                        source_ids=["mila:t", "mila-gcal:ev5"],
                        date="2026-12-03", title="t")
        self.fake.write("lonely", source_ids=["mila:l", "mila-gcal:ev6"],
                        date="2026-12-03", title="l")
        code, out = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn("pairs: 0", out)


class ApplyTest(BackfillBase):
    def test_apply_folds_the_note_and_tags_it_without_deleting(self):
        entry, note = self.pair(1, "2026-12-03")
        front0, body0 = self.fake.read(entry)
        nfront0, nbody0 = self.fake.read(note)
        code, out = self.run_main("--apply")
        self.assertEqual(code, 0)
        self.assertIn("mode: apply", out)
        self.assertIn("folded=1 unchanged=0 errors=0", out)
        front, body = self.fake.read(entry)
        self.assertTrue(body.startswith(body0))      # body never rewritten
        self.assertEqual(body.count("## Also captured by MI"), 1)
        self.assertIn("- Move the widget launch to the 20th", body)
        self.assertIn("- Send the plan (owner: jane, due: 2026-12-05)", body)
        self.assertIn("- Book the room", body)
        self.assertIn("- Mila: Launch is on the 15th / MI: Launch moves to "
                      "the 20th (MI transcript 00:01:05)", body)
        for key in ("title", "date", "type", "people"):
            self.assertEqual(front[key], front0[key])
        self.assertEqual(front["source_ids"], front0["source_ids"]
                         + ["mi:m1:s1", "mi-check:ev1"])
        self.assertIn("merged-by-mi", front["tags"])
        # the old note stays: same body, title, type, date; tagged merged
        nfront, nbody = self.fake.read(note)
        self.assertEqual(nbody, nbody0)
        for key in ("title", "date", "type", "source_ids"):
            self.assertEqual(nfront[key], nfront0[key])
        self.assertIn("merged", nfront["tags"])
        self.assertNotIn("follows", nfront)
        self.assertEqual(sorted(self.fake.ids()), sorted([entry, note]))
        # the merge ledger knows the event
        self.assertEqual(
            meeting_merge.event_record(str(self.base), "ev1")["entry_id"],
            entry)

    def test_apply_touches_nothing_before_since(self):
        old = self.pair(1, "2026-12-01")
        self.pair(2, "2026-12-03")
        before = {i: self.fake.raw(i) for i in old}
        self.run_main("--apply")
        self.assertEqual({i: self.fake.raw(i) for i in old}, before)

    def test_a_second_run_is_idempotent(self):
        self.pair(1, "2026-12-03")
        self.run_main("--apply")
        after = self.snapshot()
        calls = len(self.fake.calls)
        code, out = self.run_main("--apply")
        self.assertEqual(code, 0)
        self.assertEqual(self.snapshot(), after)
        self.assertEqual(len(self.fake.calls), calls)
        self.assertIn("pairs: 0", out)
        self.assertIn("already_merged=1", out)
        code, out = self.run_main()
        self.assertIn("pairs: 0", out)

    def test_a_run_that_stopped_before_tagging_finishes_the_tag(self):
        entry, note = self.pair(1, "2026-12-03")
        with mock.patch.object(backfill, "_mark_note",
                               side_effect=RuntimeError("stop")):
            code, out = self.run_main("--apply")
        self.assertEqual(code, 1)
        self.assertIn("errors=1", out)
        self.assertNotIn("merged", self.fake.read(note)[0]["tags"])
        body = self.fake.read(entry)[1]
        # the dry run says only the tag is left
        code, out = self.run_main()
        self.assertIn(f"tag {entry} <- {note}", out)
        code, out = self.run_main("--apply")
        self.assertEqual(code, 0)
        self.assertEqual(self.fake.read(entry)[1], body)  # no second section
        self.assertEqual(body.count("## Also captured by MI"), 1)
        self.assertIn("merged", self.fake.read(note)[0]["tags"])

    def test_a_refused_fold_is_an_error_and_leaves_both_untouched(self):
        entry, note = self.pair(1, "2026-12-03")
        self.fake.write("squatter", etype="decision", title="s",
                        date="2026-12-04", source_ids=["mi:m1:s1"])
        before = (self.fake.raw(entry), self.fake.raw(note))
        code, out = self.run_main("--apply")
        self.assertEqual(code, 1)
        self.assertIn("refused", out)
        self.assertEqual((self.fake.raw(entry), self.fake.raw(note)), before)

    def test_the_old_notes_own_ids_do_not_block_the_fold(self):
        # the note carries the very ids the entry receives
        entry, note = self.pair(1, "2026-12-03")
        self.run_main("--apply")
        ids = self.fake.read(entry)[0]["source_ids"]
        self.assertIn("mi:m1:s1", ids)
        self.assertIn("mi:m1:s1", self.fake.read(note)[0]["source_ids"])

    def test_writes_under_a_shared_id_are_refused_afterwards(self):
        # The store cannot drop an id from the old note, so two entries carry
        # `mi:m1:s1` after the fold: no write may target it.
        entry, note = self.pair(1, "2026-12-03")
        store = str(self.fake.root)
        self.assertFalse(memory_sink._shared_with_superseded(store, "mi:m1:s1"))
        self.run_main("--apply")
        self.assertTrue(memory_sink._shared_with_superseded(store, "mi:m1:s1"))
        self.assertTrue(
            memory_sink._shared_with_superseded(store, "mi-check:ev1"))
        self.assertFalse(
            memory_sink._shared_with_superseded(store, "mila:rec-1"))
        calls = len(self.fake.calls)
        routine = {"id": "r", "memory": {"store": store}}
        out = memory_sink.add_linked_note(
            routine, "mi:m1:s1", [], "note", "t", "2026-12-03", [],
            ["mi-check"], "body")
        self.assertEqual(out, ("duplicate_skipped", None))
        self.assertEqual(len(self.fake.calls), calls)  # nothing written
        item = {"source_kind": "mi", "frontmatter": {}}
        body, hold = memory_sink._keep_merged_sections(
            store, "mi:m1:s1", "meeting", item, "New", "r")
        self.assertEqual(hold[0::2], ("hold", "shared_id"))

    def test_the_output_never_carries_content(self):
        self.pair(1, "2026-12-03")
        code, out = self.run_main("--apply")
        for text in (SECRET_TITLE, SECRET_TEXT, "Send the plan", "widget"):
            self.assertNotIn(text, out)


class ParseNoteTest(unittest.TestCase):
    def test_the_daemons_note_round_trips(self):
        parsed = backfill.parse_note(mi_source.note_body("entry-x", DIFF))
        self.assertEqual(parsed[0], "entry-x")
        diff = parsed[1]
        self.assertEqual(diff["decisions"], DIFF["decisions"])
        self.assertEqual(diff["action_items"][0],
                         {"text": "Send the plan", "owner": "jane",
                          "due": "2026-12-05", "evidence_ts": ""})
        self.assertEqual(diff["action_items"][1]["owner"], "")
        self.assertEqual(diff["fact_conflicts"], [{
            "mila": "Launch is on the 15th", "mi": "Launch moves to the 20th",
            "ts": "00:01:05"}])

    def test_a_conflict_without_a_time(self):
        diff = {"decisions": [], "action_items": [], "fact_conflicts": [
            {"mila": "a", "mi": "b", "mi_time": ""}]}
        parsed = backfill.parse_note(mi_source.note_body("e", diff))
        self.assertEqual(parsed[1]["fact_conflicts"][0]["ts"], "")

    def test_garbage_is_none(self):
        for body in ("", "plain", "Cross-check of x against the MI capture "
                     "of the same meeting.",
                     "Cross-check of x against the MI capture of the same "
                     "meeting.\n\n## Unknown heading\n- a"):
            self.assertIsNone(backfill.parse_note(body))


if __name__ == "__main__":
    unittest.main()
