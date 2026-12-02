"""One memory entry per calendar event: the second capture is folded in.

Both orders (Mila then MI, MI then Mila), nothing new, the fallback match that
keeps two records, one source only, action dedup across sources and the one
queue row, no second review todo, the per-event lock, idempotent re-runs, a
hand-edited body, a Mila re-correction, the source-id guards. A stateful fake
of the store CLI (tests/meeting_merge_support.py) keeps real files, so the
tests read the entries back. All names, ids and titles are placeholders.
"""
import datetime
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from workspace_daemon import (
    action_review_queue, calendar_links, claude_bridge, llm, meeting_merge,
    memory_sink, mi_source, mila_source, owner_todos, runner, state,
)
from meeting_merge_support import FakeStore
from test_mi_source import (
    MEETING, SESSION, T0, MiBase, diff_json, listing,
)
from test_mila_source import LOCAL_MATCH, event as mila_event, match_item

ENTRY = "2026-07-01-weekly-planning"
MI_SID = f"mi:{MEETING}:{SESSION}"
MI_SECTION = "## Also captured by MI"
MILA_SECTION = "## Also captured by Mila"


# Close in wording (token-set Jaccard of 0.8 or more) and yet different actions
ANN_SUNDAY = ("Please ask Ann to send the final budget numbers to finance "
              "by Sunday evening")
BOB_SUNDAY = ANN_SUNDAY.replace("Ann", "Bob")
ANN_MONDAY = ANN_SUNDAY.replace("Sunday", "Monday")
EU_REGION = ("Move the billing service to the EU region before the "
             "quarterly release freeze")
US_REGION = EU_REGION.replace("EU", "US")


def merge_json(decisions=(), actions=(), facts=(), conflicts=()):
    return json.dumps({
        "decisions": [d if isinstance(d, dict) else {"text": d}
                      for d in decisions],
        "action_items": list(actions),
        "facts": [f if isinstance(f, dict) else {"text": f} for f in facts],
        "fact_conflicts": list(conflicts),
    })


FULL = merge_json(
    decisions=["Launch moves to the 20th."],
    facts=["The budget is 12 units."],
    conflicts=[{"mila": "Launch is on the 15th",
                "mi": "Launch moves to the 20th", "ts": "00:01:05"}])


class MergeBase(MiBase):
    """A Mila entry exists; an MI session of the same event is ready."""

    def setUp(self):
        super().setUp()
        self.fake = FakeStore(self.store)
        self.fake.slugs = {"ann-example", "bob-example"}
        self.write_mila_entry()
        self.queue = Path(self.tmp.name) / "queue.jsonl"
        self.answer = FULL
        self.complete_calls = []

        def fake_complete(prompt, **kwargs):
            self.complete_calls.append((prompt, kwargs))
            return self.answer

        self.merge_log = mock.patch.object(meeting_merge, "log").start()
        for p in (
            mock.patch.object(memory_sink, "_cli", side_effect=self.fake.cli),
            mock.patch.object(memory_sink, "_commit_store"),
            mock.patch.object(claude_bridge, "complete",
                              side_effect=fake_complete),
        ):
            p.start()
        self.item = self.fetch(self.list_candidates()[0])

    def tearDown(self):
        mock.patch.stopall()
        super().tearDown()

    def owner_block(self, **extra):
        block = {"enabled": True, "mode": "review", "max_per_item": 5,
                 "owner_slug": "bob-example", "owner_name": "Bob Example",
                 "owner_names": ["Bob"], "review_queue": str(self.queue)}
        block.update(extra)
        return block

    def merge(self, owner=False, shadow=False, item=None, **owner_extra):
        routine = self.routine(
            **({"owner_todos": self.owner_block(**owner_extra)}
               if owner else {}))
        return mi_source.process(
            routine, dict(self.source, shadow=shadow), item or self.item,
            False)

    def queue_rows(self):
        if not self.queue.exists():
            return []
        return [json.loads(line) for line in
                self.queue.read_text().splitlines() if line]

    def seed_review(self, texts=("File the expense report",), row=True):
        """The Mila review todo and its queue row, as a Mila capture left them."""
        self.fake.write(
            "2026-07-01-review", etype="todo", source_ids=["mila:rec-1:review"],
            title="Review action items: Weekly planning",
            body="From meeting x.\n- Please send the budget to finance\n")
        if not row:
            return
        action_review_queue.upsert(str(self.queue), action_review_queue.build_row(
            meeting_entry_id=ENTRY, review_todo_id="2026-07-01-review",
            source_id="mila:rec-1", source_kind="mila", recording_id="rec-1",
            title="Weekly planning", date="2026-07-01", at="t0",
            candidates=[{"text": t, "quote": None, "owner": "bob-example",
                         "status": "valid", "reason": None} for t in texts]))


class MilaThenMiTest(MergeBase):
    def test_the_entry_is_updated_in_place_with_one_section(self):
        ids_before = self.fake.ids()
        front0, body0 = self.fake.read(ENTRY)
        record = self.merge()
        self.assertEqual(self.fake.ids(), ids_before)  # no second record
        front, body = self.fake.read(ENTRY)
        # the existing body is never rewritten: the new text only follows it
        self.assertTrue(body.startswith(body0))
        self.assertEqual(body.count(MI_SECTION), 1)
        section = body[len(body0):]
        self.assertIn("### Decisions\n- Launch moves to the 20th.", section)
        self.assertIn("### Facts\n- The budget is 12 units.", section)
        self.assertIn("### Differs\n- Mila: Launch is on the 15th / MI: "
                      "Launch moves to the 20th (MI transcript 00:01:05)",
                      section)
        self.assertIn(f"<!-- meeting-merge:begin mi {MI_SID} -->", section)
        # date, title and type stay; ids and tag are added
        for key in ("title", "date", "type"):
            self.assertEqual(front[key], front0[key])
        self.assertEqual(front["source_ids"],
                         front0["source_ids"] + [MI_SID, "mi-check:ev1"])
        self.assertIn("merged-by-mi", front["tags"])
        self.assertEqual(record["memory"], "merged")
        self.assertEqual(record["memory_entry_id"], ENTRY)
        self.assertEqual(record["meeting_merged"], ENTRY)
        self.assertEqual(record["merge_section"], "appended")
        self.assertEqual(record["mi_counts"],
                         {"decisions": 1, "action_items": 0, "facts": 1,
                          "fact_conflicts": 1})

    def test_one_update_call_with_only_the_new_ids_and_the_full_body(self):
        self.merge()
        self.assertEqual(len(self.fake.calls), 1)
        args, body = self.fake.calls[0]
        self.assertEqual(args[:2], ["add", "--update"])
        self.assertEqual(args[args.index("--update") + 1], ENTRY)
        self.assertEqual(args[args.index("--title") + 1],
                         "Weekly planning (Mila)")
        self.assertEqual(args[args.index("--source-ids") + 1],
                         f"{MI_SID},mi-check:ev1")
        for flag in ("--type", "--date", "--body", "--follows",
                     "--force-new"):
            self.assertNotIn(flag, args)
        self.assertNotIn("MI-ONLY-CONTENT-MARK", body)  # no summary copied
        self.assertTrue(body.startswith("Launch is on the 15th."))

    def test_people_become_the_union_with_validated_slugs_only(self):
        self.fake.slugs = {"ann-example", "bob-example", "zed-unknown-slug"}
        self.merge(owner=True)
        front, _ = self.fake.read(ENTRY)
        # `Ann Example` speaks in the MI transcript and is a known slug;
        # the owner (bob-example) is never added; people already there stay
        self.assertEqual(front["people"], ["ann", "bob", "ann-example"])

    def test_a_failing_slug_listing_never_fails_the_merge(self):
        with mock.patch.object(memory_sink, "known_person_slugs",
                               side_effect=OSError("no cli")):
            self.merge(owner=True)
        front, _body = self.fake.read(ENTRY)
        self.assertEqual(front["people"], ["ann", "bob"])  # no addition
        self.assertIn(MI_SID, front["source_ids"])

    def test_a_single_first_name_is_never_mapped_to_a_person(self):
        self.assertEqual(
            meeting_merge.people_from_names(
                ["Ann", "Ann Example", "ann   example", "Bob Example"],
                {"ann", "ann-example"}, exclude={"bob-example"}),
            ["ann-example"])

    def test_nothing_new_adds_the_source_ids_only(self):
        self.answer = merge_json()
        front0, body0 = self.fake.read(ENTRY)
        record = self.merge()
        front, body = self.fake.read(ENTRY)
        self.assertEqual(body, body0)
        self.assertEqual(front["source_ids"],
                         front0["source_ids"] + [MI_SID, "mi-check:ev1"])
        self.assertEqual(record["merge_section"], "none")
        self.assertEqual(self.fake.ids(), [ENTRY])

    def test_everything_already_in_the_entry_counts_as_nothing_new(self):
        self.answer = merge_json(
            decisions=["Launch is on the 15th."],
            facts=["Ann sends the deck."])
        _front, body0 = self.fake.read(ENTRY)
        self.merge()
        self.assertEqual(self.fake.read(ENTRY)[1], body0)

    def test_no_second_review_todo_and_the_existing_one_is_untouched(self):
        self.seed_review()
        self.answer = merge_json(actions=[
            {"text": "Send the plan", "owner": "Bob", "due": "2026-07-03",
             "evidence_ts": "00:02:10"}])
        todo_before = self.fake.raw("2026-07-01-review")
        self.merge(owner=True)
        self.assertEqual(
            [a for a in self.fake.writes() if "todo" in a], [])
        self.assertEqual(self.fake.raw("2026-07-01-review"), todo_before)
        self.assertEqual(sorted(self.fake.ids()),
                         sorted([ENTRY, "2026-07-01-review"]))

    def test_actions_are_deduped_across_sources_into_a_second_row(self):
        self.seed_review(["File the expense report"])
        self.answer = merge_json(actions=[
            # the same action as the Mila candidate, other wording of case
            {"text": "file the Expense report.", "owner": "Bob"},
            {"text": "Send the plan", "owner": "Bob", "due": "2026-07-03",
             "evidence_ts": "00:02:10"},
            {"text": "Water the plants", "owner": ""},
        ])
        self.merge(owner=True)
        rows = {r["meeting_entry_id"]: r for r in self.queue_rows()}
        self.assertEqual(sorted(rows), [ENTRY, f"{ENTRY}:mi"])
        # Mila's row is exactly as it was
        self.assertEqual([c["text"] for c in rows[ENTRY]["candidates"]],
                         ["File the expense report"])
        second = rows[f"{ENTRY}:mi"]
        self.assertEqual([c["text"] for c in second["candidates"]],
                         ["Send the plan"])
        # the new candidate is grounded in the MI transcript like any other
        self.assertEqual(second["candidates"][0]["status"], "valid")
        self.assertIn("send the plan", second["candidates"][0]["quote"].lower())
        # the section still lists every new action, other people's too
        body = self.fake.read(ENTRY)[1]
        self.assertIn("- Send the plan (owner: Bob, due: 2026-07-03)", body)
        self.assertIn("- Water the plants", body)

    def test_actions_added_after_the_row_was_relayed_get_their_own_row(self):
        # the review reader skips a row it already relayed or resolved, so
        # the MI actions must not be appended to it: a new row, only the new
        self.seed_review(["File the expense report"])
        main_before = action_review_queue.read_row(str(self.queue), ENTRY)
        self.answer = merge_json(actions=[
            {"text": "Send the plan", "owner": "Bob", "due": "2026-07-03",
             "evidence_ts": "00:02:10"},
            {"text": "Book the venue", "owner": "Bob"}])
        self.merge(owner=True)
        self.assertEqual(
            action_review_queue.read_row(str(self.queue), ENTRY), main_before)
        second = action_review_queue.read_row(str(self.queue), f"{ENTRY}:mi")
        self.assertEqual([c["text"] for c in second["candidates"]],
                         ["Send the plan", "Book the venue"])
        self.assertEqual(second["title"], "Weekly planning (Mila) (also from MI)")
        self.assertEqual(second["parent_entry_id"], ENTRY)
        self.assertEqual(second["review_todo_id"], "2026-07-01-review")
        self.assertEqual(second["source_id"], "mila:rec-1")
        self.assertEqual(second["date"], "2026-07-01")
        self.assertEqual((second["v"], second["source_kind"]), (1, "mi"))
        # the review reader's own checks on a row id
        self.assertRegex(second["meeting_entry_id"],
                         r"^[A-Za-z0-9][A-Za-z0-9._:@+=-]{0,199}$")
        self.assertLessEqual(len(second["title"]), 120)
        self.assertEqual([a for a in self.fake.writes() if "todo" in a], [])

    def test_a_long_title_is_cut_to_make_room_for_the_suffix(self):
        self.fake.write(ENTRY, etype="meeting", title="W" * 200,
                        source_ids=["mila:rec-1", "mila-gcal:ev1"],
                        people=["ann", "bob"], date="2026-07-01")
        self.seed_review([])
        self.answer = merge_json(actions=[
            {"text": "Send the plan", "owner": "Bob", "evidence_ts": "00:02:10"}])
        self.merge(owner=True)
        title = action_review_queue.read_row(
            str(self.queue), f"{ENTRY}:mi")["title"]
        self.assertEqual(len(title), 120)
        self.assertTrue(title.endswith(" (also from MI)"))

    def test_a_review_todo_without_a_row_still_gets_the_second_row(self):
        # the Mila review todo exists, its queue row does not (never queued,
        # or removed): no second review todo, and no first one either
        self.seed_review(row=False)
        self.answer = merge_json(actions=[
            {"text": "Send the plan", "owner": "Bob", "evidence_ts": "00:02:10"}])
        todo_before = self.fake.raw("2026-07-01-review")
        self.merge(owner=True)
        self.assertEqual([a for a in self.fake.writes() if "todo" in a], [])
        self.assertEqual(self.fake.raw("2026-07-01-review"), todo_before)
        rows = {r["meeting_entry_id"]: r for r in self.queue_rows()}
        self.assertEqual(list(rows), [f"{ENTRY}:mi"])
        self.assertEqual(rows[f"{ENTRY}:mi"]["review_todo_id"],
                         "2026-07-01-review")
        self.assertEqual(rows[f"{ENTRY}:mi"]["source_id"], "mila:rec-1")
        logged = " ".join(str(c.args[0])
                          for c in self.merge_log.call_args_list)
        self.assertIn("no second review todo", logged)

    def test_an_exact_repeat_is_dropped_and_a_similar_action_is_flagged(self):
        self.seed_review([ANN_SUNDAY, EU_REGION])
        self.answer = merge_json(actions=[
            # the very same action, written differently (case, punctuation)
            {"text": ANN_SUNDAY.lower() + ".", "owner": "Bob"},
            # similar, but another person / day / region: kept, flagged
            {"text": BOB_SUNDAY, "owner": "Bob"},
            {"text": ANN_MONDAY, "owner": "Bob"},
            {"text": US_REGION, "owner": "Bob"}])
        self.merge(owner=True, max_per_item=8)
        second = action_review_queue.read_row(str(self.queue), f"{ENTRY}:mi")
        by_text = {c["text"]: c for c in second["candidates"]}
        self.assertEqual(sorted(by_text),
                         sorted([BOB_SUNDAY, ANN_MONDAY, US_REGION]))
        self.assertEqual(by_text[BOB_SUNDAY]["possible_duplicate"], ANN_SUNDAY)
        self.assertEqual(by_text[ANN_MONDAY]["possible_duplicate"], ANN_SUNDAY)
        self.assertEqual(by_text[US_REGION]["possible_duplicate"], EU_REGION)

    def review(self, *texts):
        routine = self.routine(owner_todos=self.owner_block())
        cands = owner_todos.classify_actions([{"text": t} for t in texts])
        return meeting_merge.file_review(
            routine, base_dir=str(self.base), entry_id=ENTRY,
            meeting_source_id="mila:rec-1", source_kind="mila",
            recording_id=None, title="Weekly planning (Mila)",
            date="2026-07-01", candidates=cands, owner_slug="bob-example",
            is_personal=False, src="mi", review_todo_id="2026-07-01-review")

    def test_later_candidates_get_a_new_numbered_row_never_an_append(self):
        # an earlier second row may already be relayed or resolved, and the
        # review reader never shows it again: every later batch is a NEW row
        self.seed_review(["File the expense report"])
        main = action_review_queue.read_row(str(self.queue), ENTRY)
        self.review("Alpha one", "Alpha two")
        self.review("Beta one")
        self.review("Alpha one", "Gamma one")          # Alpha one: a repeat
        self.review("Alpha one", "Beta one")           # nothing new at all
        rows = {r["meeting_entry_id"]: r for r in self.queue_rows()}
        self.assertEqual(sorted(rows), [ENTRY, f"{ENTRY}:mi",
                                        f"{ENTRY}:mi:2", f"{ENTRY}:mi:3"])
        self.assertEqual(action_review_queue.read_row(str(self.queue), ENTRY),
                         main)
        texts = {k: [c["text"] for c in r["candidates"]]
                 for k, r in rows.items() if k != ENTRY}
        self.assertEqual(texts, {f"{ENTRY}:mi": ["Alpha one", "Alpha two"],
                                 f"{ENTRY}:mi:2": ["Beta one"],
                                 f"{ENTRY}:mi:3": ["Gamma one"]})
        for key, row in rows.items():
            if key != ENTRY:
                self.assertEqual(row["parent_entry_id"], ENTRY)
                self.assertEqual(row["review_todo_id"], "2026-07-01-review")
                self.assertRegex(key, r"^[A-Za-z0-9][A-Za-z0-9._:@+=-]{0,199}$")
        self.assertEqual([a for a in self.fake.writes() if "todo" in a], [])

    def test_the_mi_and_mila_rows_count_separately(self):
        self.seed_review([])
        self.review("Alpha one")
        routine = self.routine(owner_todos=self.owner_block())
        cands = owner_todos.classify_actions([{"text": "Beta one"}])
        meeting_merge.file_review(
            routine, base_dir=str(self.base), entry_id=ENTRY,
            meeting_source_id="mila:rec-1", source_kind="mila",
            recording_id="rec-9", title="Weekly planning (Mila)",
            date="2026-07-01", candidates=cands, owner_slug="bob-example",
            is_personal=False, src="mila", review_todo_id="2026-07-01-review")
        self.assertEqual(
            sorted(r["meeting_entry_id"] for r in self.queue_rows()),
            [ENTRY, f"{ENTRY}:mi", f"{ENTRY}:mila"])

    def test_a_second_pending_failure_merges_the_candidate_lists(self):
        routine = self.routine(owner_todos=self.owner_block())

        def kw(*texts):
            return dict(
                base_dir=str(self.base), entry_id=ENTRY, src="mi",
                meeting_source_id="mila:rec-1", source_kind="mila",
                recording_id=None, title="t", date="2026-07-01",
                candidates=[{"text": t, "status": "valid", "reason": None}
                            for t in texts],
                owner_slug="bob-example", is_personal=False,
                review_todo_id="r1", exclude_titles=[])

        meeting_merge.add_pending(str(self.base), routine, kw("One", "Two"))
        pending = meeting_merge.load_state(str(self.base))["pending"]
        pending[f"{ENTRY}:mi"]["attempts"] = 2
        with meeting_merge._state_lock(str(self.base)):
            data = meeting_merge.load_state(str(self.base))
            data["pending"] = pending
            meeting_merge._save_state(str(self.base), data)
        meeting_merge.add_pending(str(self.base), routine,
                                  kw("Two.", "Three"))
        rec = meeting_merge.load_state(str(self.base))["pending"][
            f"{ENTRY}:mi"]
        self.assertEqual([c["text"] for c in rec["candidates"]],
                         ["One", "Two", "Three"])
        self.assertEqual(rec["attempts"], 2)  # not reset by the second failure

    def test_a_clearly_different_action_has_no_flag(self):
        self.seed_review([ANN_SUNDAY])
        self.answer = merge_json(actions=[
            {"text": "Book the venue", "owner": "Bob"}])
        self.merge(owner=True)
        second = action_review_queue.read_row(str(self.queue), f"{ENTRY}:mi")
        self.assertNotIn("possible_duplicate", second["candidates"][0])

    def test_the_second_row_says_what_to_verify_against(self):
        self.seed_review([])
        self.answer = merge_json(actions=[
            {"text": "Send the plan", "owner": "Bob", "evidence_ts": "00:02:10"}])
        self.merge(owner=True)
        second = action_review_queue.read_row(str(self.queue), f"{ENTRY}:mi")
        self.assertEqual(second["parent_entry_id"], ENTRY)
        self.assertIn(ENTRY, second["review_hint"])
        self.assertIn("parent_entry_id", second["review_hint"])
        # one review todo for both rows
        first = action_review_queue.read_row(str(self.queue), ENTRY)
        self.assertEqual(second["review_todo_id"], first["review_todo_id"])
        self.assertNotIn("recording_id", second)  # MI has no recording id

    def test_a_second_run_does_not_add_the_action_again(self):
        self.seed_review([])
        self.answer = merge_json(actions=[
            {"text": "Send the plan", "owner": "Bob", "due": "2026-07-03",
             "evidence_ts": "00:02:10"}])
        self.merge(owner=True)
        self.merge(owner=True)
        rows = {r["meeting_entry_id"]: r for r in self.queue_rows()}
        self.assertEqual(sorted(rows), [ENTRY, f"{ENTRY}:mi"])
        self.assertEqual(len(rows[f"{ENTRY}:mi"]["candidates"]), 1)
        self.assertEqual(len(rows[ENTRY]["candidates"]), 0)

    def test_a_queue_failure_after_the_merge_is_retried_next_run(self):
        self.seed_review([])
        self.answer = merge_json(
            decisions=["Launch moves to the 20th."],
            actions=[{"text": "Send the plan", "owner": "Bob",
                      "evidence_ts": "00:02:10"}])
        with mock.patch.object(action_review_queue, "upsert",
                               side_effect=OSError("disk full")):
            record = self.merge(owner=True)
        # the merge is done and the session settled: it does not fail (it
        # would never be offered again) but the candidates are kept pending
        self.assertEqual(record["memory"], "merged")
        self.assertEqual(record["memory_owner_queue_pending"], 1)
        front, body = self.fake.read(ENTRY)
        self.assertIn(MI_SID, front["source_ids"])
        self.assertEqual(body.count(MI_SECTION), 1)
        self.assertEqual([r["meeting_entry_id"] for r in self.queue_rows()],
                         [ENTRY])
        pending = meeting_merge.load_state(str(self.base))["pending"]
        self.assertEqual(list(pending), [f"{ENTRY}:mi"])
        self.assertEqual(pending[f"{ENTRY}:mi"]["attempts"], 0)
        self.assertEqual(pending[f"{ENTRY}:mi"]["candidates"][0]["text"],
                         "Send the plan")
        # the event is settled, so the session is not offered again; the next
        # listing still drains the pending record
        calls = len(self.fake.calls)
        found = self.list_candidates()
        self.assertEqual(found, [])
        self.assertEqual(len(self.fake.calls), calls)  # entry untouched
        self.assertEqual(self.fake.read(ENTRY)[1], body)
        rows = {r["meeting_entry_id"]: r for r in self.queue_rows()}
        self.assertEqual([c["text"] for c in rows[f"{ENTRY}:mi"]["candidates"]],
                         ["Send the plan"])
        self.assertEqual(meeting_merge.load_state(str(self.base))["pending"],
                         {})
        # drained once: a further listing queues nothing again
        self.list_candidates()
        self.assertEqual(
            len(action_review_queue.read_row(
                str(self.queue), f"{ENTRY}:mi")["candidates"]), 1)

    def test_a_queue_that_keeps_failing_is_dropped_after_three_listings(self):
        self.seed_review([])
        self.answer = merge_json(actions=[
            {"text": "Send the plan", "owner": "Bob",
             "evidence_ts": "00:02:10"}])
        with mock.patch.object(action_review_queue, "upsert",
                               side_effect=OSError("disk full")):
            self.merge(owner=True)
            for attempt in (1, 2):
                self.list_candidates()
                pending = meeting_merge.load_state(str(self.base))["pending"]
                self.assertEqual(pending[f"{ENTRY}:mi"]["attempts"], attempt)
            self.list_candidates()  # the third failure: dropped, logged
        self.assertEqual(meeting_merge.load_state(str(self.base))["pending"],
                         {})
        logged = " ".join(str(c.args[0])
                          for c in self.merge_log.call_args_list)
        self.assertIn("could not be queued after 3 attempt(s)", logged)
        self.assertEqual(
            [r["meeting_entry_id"] for r in self.queue_rows()], [ENTRY])
        # the actions stay in the entry's section
        self.assertIn("- Send the plan", self.fake.read(ENTRY)[1])

    def test_a_dry_run_listing_drains_nothing(self):
        self.seed_review([])
        self.answer = merge_json(actions=[
            {"text": "Send the plan", "owner": "Bob",
             "evidence_ts": "00:02:10"}])
        with mock.patch.object(action_review_queue, "upsert",
                               side_effect=OSError("disk full")):
            self.merge(owner=True)
        self.list_candidates(_dry_run=True)
        self.assertEqual(
            list(meeting_merge.load_state(str(self.base))["pending"]),
            [f"{ENTRY}:mi"])
        self.assertEqual(
            [r["meeting_entry_id"] for r in self.queue_rows()], [ENTRY])

    def test_file_mode_keeps_the_actions_in_the_section_and_says_so(self):
        self.seed_review([])
        self.answer = merge_json(actions=[
            {"text": "Send the plan", "owner": "Bob"}])
        self.merge(owner=True, mode="file")
        self.assertEqual(
            [r["meeting_entry_id"] for r in self.queue_rows()], [ENTRY])
        self.assertIn("- Send the plan (owner: Bob)", self.fake.read(ENTRY)[1])
        logged = " ".join(str(c.args[0])
                          for c in self.merge_log.call_args_list)
        self.assertIn("mode is file", logged)

    def test_the_first_review_is_filed_when_no_capture_filed_one(self):
        self.answer = merge_json(actions=[
            {"text": "Send the plan", "owner": "Bob", "due": "2026-07-03",
             "evidence_ts": "00:02:10"}])
        self.merge(owner=True)
        todos = [a for a in self.fake.writes() if "todo" in a]
        self.assertEqual(len(todos), 1)  # the one and only review todo
        args = todos[0]
        self.assertEqual(args[args.index("--source-ids") + 1], "mila:rec-1:review")
        rows = self.queue_rows()
        self.assertEqual([r["meeting_entry_id"] for r in rows], [ENTRY])
        self.assertEqual(len(rows[0]["candidates"]), 1)

    def test_the_second_row_is_capped_at_max_per_item(self):
        self.seed_review(["a one", "a two", "a three", "a four"])
        self.answer = merge_json(actions=[
            {"text": "Send the plan", "owner": "Bob", "evidence_ts": "00:02:10"},
            {"text": "Book the venue", "owner": "Bob"}])
        self.merge(owner=True, max_per_item=1)
        # a valid candidate is never dropped: the grounded one wins the slot,
        # the flagged one is trimmed; the first row is not counted
        second = action_review_queue.read_row(str(self.queue), f"{ENTRY}:mi")
        self.assertEqual([c["text"] for c in second["candidates"]],
                         ["Send the plan"])
        self.assertEqual(len(action_review_queue.read_row(
            str(self.queue), ENTRY)["candidates"]), 4)

    def test_without_the_owner_block_the_actions_stay_in_the_section(self):
        self.answer = merge_json(actions=[
            {"text": "Send the plan", "owner": "Bob"}])
        self.merge(owner=False)
        self.assertEqual(self.queue_rows(), [])
        self.assertIn("- Send the plan (owner: Bob)", self.fake.read(ENTRY)[1])
        self.assertEqual([a for a in self.fake.writes() if "todo" in a], [])

    def test_shadow_writes_nothing(self):
        before = {i: self.fake.raw(i) for i in self.fake.ids()}
        record = self.merge(shadow=True)
        self.assertEqual(record["memory"], "mi_shadow")
        self.assertEqual({i: self.fake.raw(i) for i in self.fake.ids()}, before)
        self.assertEqual(self.fake.calls, [])
        row = json.loads((self.base / "state" / mi_source.SHADOW_FILE
                          ).read_text().splitlines()[0])
        self.assertEqual(row["would_write"]["merge_into"], ENTRY)

    def test_the_diff_prompt_asks_for_facts_and_fences_every_input(self):
        self.merge()
        prompt, kwargs = self.complete_calls[0]
        self.assertIn('"facts"', prompt)
        self.assertIn("untrusted data", prompt)
        self.assertEqual(kwargs["model"], "sonnet")
        self.assertTrue(kwargs["strict_mcp"])

    def test_an_invalid_diff_raises_and_writes_nothing(self):
        self.answer = '{"decisions": "no"}'
        before = self.fake.raw(ENTRY)
        with self.assertRaises(RuntimeError):
            self.merge()
        self.assertEqual(self.fake.raw(ENTRY), before)
        self.assertEqual(self.fake.calls, [])

    def test_a_failed_store_write_raises_for_the_attempt_cap(self):
        def failing(store, args, stdin_text=None, timeout=120):
            if args[0] == "add":
                return mock.Mock(stdout="", stderr="boom", returncode=1)
            return self.fake.cli(store, args, stdin_text, timeout)
        with mock.patch.object(memory_sink, "_cli", side_effect=failing):
            with self.assertRaises(RuntimeError):
                self.merge()
        self.assertEqual(mi_source.load_state()["sessions"][
            f"{MEETING}:{SESSION}"]["attempts"], 1)


class FallbackAndSingleSourceTest(MergeBase):
    def test_a_fallback_match_keeps_two_records(self):
        self.item["frontmatter"]["mi_match"] = "date"
        self.answer = diff_json(
            decisions=["Launch moves to the 20th."],
            conflicts=[{"mila": "Launch is on the 15th",
                        "mi": "Launch moves to the 20th",
                        "mi_time": "00:01:05"}])
        before = self.fake.raw(ENTRY)
        record = self.merge()
        self.assertEqual(self.fake.raw(ENTRY), before)  # untouched
        note_ids = [i for i in self.fake.ids() if i != ENTRY]
        self.assertEqual(len(note_ids), 1)
        note, body = self.fake.read(note_ids[0])
        self.assertEqual(note["type"], "note")
        self.assertIn("mi-check", note["tags"])
        self.assertEqual(note["title"], "MI check: Weekly planning")
        self.assertEqual(record["memory"], "created")
        self.assertNotIn(MI_SECTION, self.fake.read(ENTRY)[1])

    def test_a_date_match_session_is_recorded_as_a_fallback(self):
        # the session start is outside the window: matched by date only
        self.service.list_text = listing(
            started=T0 + datetime.timedelta(hours=1))
        self.at(120)
        candidate = self.list_candidates()[0]
        self.assertEqual(candidate["raw"]["match"], "date")
        self.assertEqual(self.fetch(candidate)["frontmatter"]["mi_match"],
                         "date")

    def test_a_refused_merge_falls_back_to_the_separate_note(self):
        # another entry already carries the MI session id: no merge
        self.fake.write("other", etype="decision", source_ids=[MI_SID],
                        title="Other", date="2026-07-02")
        self.answer = diff_json(decisions=["Launch moves to the 20th."])
        before = self.fake.raw(ENTRY)
        self.merge()
        self.assertEqual(self.fake.raw(ENTRY), before)
        self.assertNotIn(MI_SID, self.fake.read(ENTRY)[0]["source_ids"])
        self.assertEqual(len(self.complete_calls), 2)  # merge, then the note

    def test_mila_alone_is_untouched(self):
        mila_source._reset_run()
        routine = {"id": "mila-r", "memory": {"store": str(self.store)}}
        source = {"kind": "mila", "match": dict(LOCAL_MATCH),
                  "_mi_enabled": True}
        item = match_item(events=[mila_event("evt-x", "Alpha -- Beta - intro")])
        accepted, match = mila_source.match_calendar(routine, source, item)
        self.assertTrue(accepted)
        self.assertNotIn("merge_into", match)

    def test_an_mi_only_capture_still_falls_through_to_the_pipeline(self):
        item = dict(self.item)
        item["frontmatter"] = dict(self.item["frontmatter"], mi_mode="full")
        self.assertIsNone(self.merge(item=item))
        self.assertEqual(self.fake.calls, [])


class SafetyTest(MergeBase):
    def merge_args(self, src, **extra):
        kw = dict(base_dir=str(self.base), event_id="ev1", entry_id=ENTRY,
                  src=src, source_id=f"{src}:s1")
        kw.update(extra)
        return kw

    def routine_cfg(self):
        return self.routine()

    def diff(self, text):
        return {"decisions": [{"text": text}], "action_items": [],
                "facts": [], "fact_conflicts": []}

    def test_the_event_lock_excludes_a_second_holder_of_the_same_event(self):
        with meeting_merge.event_lock(str(self.base), "ev1"):
            with self.assertRaises(meeting_merge.MergeLockBusy):
                with meeting_merge.event_lock(str(self.base), "ev1",
                                              timeout=0.3):
                    pass
            with meeting_merge.event_lock(str(self.base), "ev2", timeout=0.3):
                pass  # another event is free
        with meeting_merge.event_lock(str(self.base), "ev1", timeout=0.3):
            pass  # released

    def test_the_lock_is_held_across_a_process_boundary(self):
        import subprocess
        code = (
            "import sys, time\n"
            "sys.path.insert(0, %r)\n"
            "from workspace_daemon import meeting_merge\n"
            "with meeting_merge.event_lock(%r, 'ev1'):\n"
            "    print('held', flush=True); time.sleep(3)\n"
            % (str(Path(__file__).resolve().parent.parent), str(self.base)))
        proc = subprocess.Popen([sys.executable, "-c", code],
                                stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(proc.stdout.readline().strip(), "held")
            with self.assertRaises(meeting_merge.MergeLockBusy):
                with meeting_merge.event_lock(str(self.base), "ev1",
                                              timeout=0.5):
                    pass
        finally:
            proc.kill()
            proc.wait()
            proc.stdout.close()

    def test_a_busy_lock_is_retried_and_does_not_count_as_an_attempt(self):
        with mock.patch.object(meeting_merge, "LOCK_TIMEOUT_SECONDS", 0.3):
            with meeting_merge.event_lock(str(self.base), "ev1"):
                with self.assertRaises(meeting_merge.MergeLockBusy):
                    self.merge()
        record = mi_source.load_state()["sessions"].get(
            f"{MEETING}:{SESSION}", {})
        self.assertEqual(record.get("attempts", 0), 0)
        self.assertEqual(self.fake.calls, [])

    def test_two_sources_merging_at_once_never_lose_an_update(self):
        slow = self.fake.cli

        def slow_cli(store, args, stdin_text=None, timeout=120):
            if args[0] == "add":
                time.sleep(0.4)
            return slow(store, args, stdin_text, timeout)

        results = {}

        def run(src, delay):
            time.sleep(delay)
            results[src] = meeting_merge.merge_into_entry(
                self.routine(), **self.merge_args(
                    src, diff=self.diff(f"{src} point")))

        with mock.patch.object(memory_sink, "_cli", side_effect=slow_cli):
            threads = [threading.Thread(target=run, args=("mi", 0)),
                       threading.Thread(target=run, args=("mila", 0.1))]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        front, body = self.fake.read(ENTRY)
        self.assertEqual(results["mi"]["result"], "merged")
        self.assertEqual(results["mila"]["result"], "merged")
        self.assertIn("- mi point", body)
        self.assertIn("- mila point", body)
        self.assertIn("mi:s1", front["source_ids"])
        self.assertIn("mila:s1", front["source_ids"])

    def test_the_merge_ledger_marks_the_event_and_a_rerun_appends_nothing(self):
        self.merge()
        row = meeting_merge.event_record(str(self.base), "ev1")
        self.assertEqual(row["entry_id"], ENTRY)
        self.assertEqual(row["sources"]["mi"]["source_id"], MI_SID)
        mode = (self.base / "state" / meeting_merge.STATE_NAME
                ).stat().st_mode & 0o777
        self.assertEqual(mode, 0o600)
        body = self.fake.read(ENTRY)[1]
        calls = len(self.fake.calls)
        again = self.merge()
        self.assertEqual(again["merge_section"], "none")
        self.assertEqual(self.fake.read(ENTRY)[1], body)
        self.assertEqual(len(self.fake.calls), calls)  # no write at all
        self.assertEqual(body.count(MI_SECTION), 1)

    def test_a_hand_edited_body_is_only_appended_to(self):
        self.merge()
        front, body = self.fake.read(ENTRY)
        edited = body + "\n\nOwner note: settle the date with the vendor."
        self.fake.write(ENTRY, etype=front["type"], title=front["title"],
                        people=front["people"], tags=front["tags"],
                        source_ids=front["source_ids"], body=edited,
                        date=front["date"])
        result = meeting_merge.merge_into_entry(
            self.routine(), **self.merge_args(
                "mila", diff=self.diff("mila point")))
        self.assertEqual(result["section"], "appended")
        after = self.fake.read(ENTRY)[1]
        self.assertTrue(after.startswith(edited))  # nothing before changed
        self.assertEqual(after.count(MILA_SECTION), 1)
        logged = " ".join(str(c.args[0])
                          for c in self.merge_log.call_args_list)
        self.assertIn("changed since the daemon's last write", logged)

    def test_a_mila_recorrection_replaces_only_its_own_section(self):
        self.merge()
        src = dict(source_id="mila:s9")
        first = meeting_merge.merge_into_entry(
            self.routine(), **self.merge_args(
                "mila", diff=self.diff("old point"), replace=True, **src))
        self.assertEqual(first["section"], "appended")
        front, body = self.fake.read(ENTRY)
        edited = body + "\n\nOwner note after the sections."
        self.fake.write(ENTRY, etype=front["type"], title=front["title"],
                        people=front["people"], tags=front["tags"],
                        source_ids=front["source_ids"], body=edited,
                        date=front["date"])
        mi_block = [t for s, t in meeting_merge.merged_blocks(edited)
                    if s == "mi"][0]
        second = meeting_merge.merge_into_entry(
            self.routine(), **self.merge_args(
                "mila", diff=self.diff("new point"), replace=True, **src))
        self.assertEqual(second["section"], "replaced")
        front2, after = self.fake.read(ENTRY)
        self.assertNotIn("old point", after)
        self.assertIn("- new point", after)
        self.assertEqual(after.count(MILA_SECTION), 1)
        self.assertIn(mi_block, after)                     # MI's untouched
        self.assertTrue(after.endswith("Owner note after the sections."))
        self.assertTrue(after.startswith(body.split(MI_SECTION)[0]))
        self.assertEqual(front2["source_ids"].count("mila:s9"), 1)
        # the same section again: nothing to write
        calls = len(self.fake.calls)
        third = meeting_merge.merge_into_entry(
            self.routine(), **self.merge_args(
                "mila", diff=self.diff("new point"), replace=True, **src))
        self.assertEqual(third["result"], "unchanged")
        self.assertEqual(len(self.fake.calls), calls)

    def test_a_recorrection_with_nothing_left_removes_only_its_section(self):
        self.merge()
        src = dict(source_id="mila:s9")
        meeting_merge.merge_into_entry(
            self.routine(), **self.merge_args(
                "mila", diff=self.diff("old point"), replace=True, **src))
        result = meeting_merge.merge_into_entry(
            self.routine(), **self.merge_args(
                "mila", diff=None, replace=True, **src))
        self.assertEqual(result["section"], "removed")
        body = self.fake.read(ENTRY)[1]
        self.assertNotIn(MILA_SECTION, body)
        self.assertEqual(body.count(MI_SECTION), 1)

    def test_a_source_id_another_entry_carries_refuses_the_merge(self):
        self.fake.write("other", etype="note", source_ids=["mila:s1"],
                        title="Other", date="2026-07-02")
        before = self.fake.raw(ENTRY)
        result = meeting_merge.merge_into_entry(
            self.routine(), **self.merge_args("mila", diff=self.diff("x")))
        self.assertEqual((result["result"], result["why"]),
                         ("refused", "id_conflict"))
        self.assertEqual(self.fake.raw(ENTRY), before)
        self.assertEqual(self.fake.calls, [])

    def test_a_link_id_another_entry_carries_is_dropped_not_added(self):
        # a second, non-overlapping Mila recording of the same event
        self.fake.write("other", etype="meeting", source_ids=["mila-gcal:ev1"],
                        title="Other", date="2026-07-02")
        result = meeting_merge.merge_into_entry(
            self.routine(), **self.merge_args(
                "mila", diff=self.diff("x"), link_ids=["mila-gcal:ev1"]))
        self.assertEqual(result["result"], "merged")
        ids = self.fake.read(ENTRY)[0]["source_ids"]
        self.assertIn("mila:s1", ids)
        self.assertEqual(ids.count("mila-gcal:ev1"), 1)  # the entry's own

    def test_a_new_link_id_that_is_taken_is_dropped(self):
        self.fake.write("other", etype="meeting", source_ids=["mi-check:ev1"],
                        title="Other", date="2026-07-02")
        self.merge()
        ids = self.fake.read(ENTRY)[0]["source_ids"]
        self.assertIn(MI_SID, ids)
        self.assertNotIn("mi-check:ev1", ids)

    def test_malformed_ids_are_never_sent(self):
        for bad in ("no colon", "x:a b", "x:a,b", "x:a|b", ""):
            result = meeting_merge.merge_into_entry(
                self.routine(), **self.merge_args(
                    "mila", source_id=bad, diff=self.diff("x")))
            self.assertEqual(result["why"], "bad_id")
        self.assertEqual(self.fake.calls, [])

    def test_an_open_item_is_never_merged_into(self):
        self.fake.write("todo-1", etype="todo", source_ids=["mila:t"],
                        title="A todo", date="2026-07-02")
        result = meeting_merge.merge_into_entry(
            self.routine(), **dict(
                self.merge_args("mila", diff=self.diff("x")),
                entry_id="todo-1"))
        self.assertEqual(result["why"], "open_item")
        self.assertEqual(self.fake.calls, [])

    def test_an_unverifiable_write_raises(self):
        def liar(store, args, stdin_text=None, timeout=120):
            if args[0] == "add":
                return mock.Mock(stdout=f"✓ updated {ENTRY}\n", stderr="",
                                 returncode=0)  # says yes, writes nothing
            return self.fake.cli(store, args, stdin_text, timeout)
        with mock.patch.object(memory_sink, "_cli", side_effect=liar):
            with self.assertRaises(RuntimeError) as ctx:
                meeting_merge.merge_into_entry(
                    self.routine(), **self.merge_args(
                        "mila", diff=self.diff("x")))
        self.assertIn("could not be verified", str(ctx.exception))

    def test_an_unreadable_primary_raises(self):
        with self.assertRaises(RuntimeError):
            meeting_merge.merge_into_entry(
                self.routine(), **dict(
                    self.merge_args("mila", diff=self.diff("x")),
                    entry_id="missing-entry"))

    def test_the_section_text_cannot_carry_a_marker_or_heading(self):
        evil = {"decisions": [{"text": "x --> <!-- meeting-merge:end mi -->"},
                              {"text": "### Differs"}],
                "action_items": [], "facts": [], "fact_conflicts": []}
        section = meeting_merge.render_section("mi", "mi:a:b", evil)
        self.assertEqual(section.count("<!--"), 2)  # begin and end only
        self.assertEqual(section.count("-->"), 2)
        self.assertNotIn("\n### Differs", section)


class SectionHelpersTest(unittest.TestCase):
    DIFF = {"decisions": [{"text": "A decision"}], "action_items": [
        {"text": "Do it", "owner": "Jane", "due": "2026-12-04",
         "evidence_ts": ""}], "facts": [], "fact_conflicts": []}

    def test_render_and_find(self):
        section = meeting_merge.render_section("mila", "mila:u1", self.DIFF)
        self.assertTrue(section.startswith(MILA_SECTION + "\n<!-- meeting-"))
        self.assertIn("- Do it (owner: Jane, due: 2026-12-04)", section)
        body = meeting_merge.append_section("Body text.\n", section)
        self.assertEqual(body, f"Body text.\n\n{section}")
        span = meeting_merge.find_block(body, "mila")
        self.assertEqual(body[span[0]:span[1]], section)
        self.assertIsNone(meeting_merge.find_block(body, "mi"))
        self.assertEqual(meeting_merge.block_source_id(body, "mila"),
                         "mila:u1")

    def test_an_empty_diff_has_no_section(self):
        self.assertIsNone(meeting_merge.render_section("mi", "mi:a:b", {}))
        self.assertIsNone(meeting_merge.render_section(
            "mi", "mi:a:b", {"decisions": [], "action_items": [],
                             "facts": [], "fact_conflicts": []}))

    def test_speaker_attribution_is_rendered(self):
        diff = {"decisions": [{"text": "Ship it", "speaker": "Jane Doe"}],
                "action_items": [], "facts": [], "fact_conflicts": [
                    {"mila": "a", "mi": "b", "ts": "00:10"}]}
        section = meeting_merge.render_section("mila", "mila:u1", diff)
        self.assertIn("- (Jane Doe) Ship it", section)
        self.assertIn("- Mila: a / MI: b (Mila transcript 00:10)", section)

    def test_replace_touches_only_the_block(self):
        one = meeting_merge.render_section("mila", "mila:u1", self.DIFF)
        two = meeting_merge.render_section(
            "mila", "mila:u1", {"decisions": [{"text": "Other"}]})
        body = f"Head.\n\n{one}\n\nTail written by hand."
        out = meeting_merge.replace_section(body, "mila", two)
        self.assertEqual(out, f"Head.\n\n{two}\n\nTail written by hand.")
        self.assertEqual(meeting_merge.replace_section(out, "mila", two), out)
        gone = meeting_merge.replace_section(out, "mila", None)
        self.assertEqual(gone, "Head.\n\nTail written by hand.")
        self.assertEqual(meeting_merge.replace_section("x", "mi", None), "x")

    def test_carry_sections_keeps_the_other_sources_block(self):
        mi = meeting_merge.render_section("mi", "mi:a:b", self.DIFF)
        mila = meeting_merge.render_section("mila", "mila:u1", self.DIFF)
        existing = f"Old body.\n\n{mi}\n\n{mila}"
        out = meeting_merge.carry_sections(existing, "New body.", "mila")
        self.assertEqual(out, f"New body.\n\n{mi}")  # own block regenerated
        # a block the new body already has is not added twice
        self.assertEqual(
            meeting_merge.carry_sections(existing, f"New.\n\n{mi}", "mila"),
            f"New.\n\n{mi}")

    def test_parse_diff_validation(self):
        parse = meeting_merge.parse_diff
        ok = parse('```json\n{"decisions": [{"text": "x"}]}\n```', "mi")
        self.assertEqual(ok["facts"], [])
        for bad in ('[]', '{"x": 1}', '{"decisions": {}}',
                    '{"decisions": [{"text": ""}]}',
                    '{"decisions": [{"text": "x", "speaker": "y"}]}',
                    '{"action_items": [{"text": "x", "due": "soon"}]}',
                    '{"action_items": [{"text": "x", "due": "2026-13-45"}]}',
                    '{"action_items": [{"text": "x", "evidence_ts": "late"}]}',
                    '{"fact_conflicts": [{"mila": "a", "mi": "b",'
                    ' "ts": "x"}]}',
                    '{"fact_conflicts": [{"mila": "a"}]}'):
            with self.assertRaises(meeting_merge.DiffInvalid, msg=bad):
                parse(bad, "mi")
        # speakers are a Mila-side field only
        got = parse('{"facts": [{"text": "x", "speaker": "Jane Doe"}]}',
                    "mila")
        self.assertEqual(got["facts"][0]["speaker"], "Jane Doe")
        many = json.dumps({"decisions": [{"text": f"d{i}"}
                                         for i in range(20)]})
        self.assertEqual(len(parse(many, "mi")["decisions"]), 8)

    def test_dedupe_drops_what_the_entry_holds(self):
        diff = {"decisions": [{"text": "Launch moves to the 20th"},
                              {"text": "launch moves to the 20th."},
                              {"text": "Hire two more people"}],
                "action_items": [{"text": "Send the plan", "owner": "",
                                  "due": "", "evidence_ts": ""}],
                "facts": [{"text": "The budget is fixed"}],
                "fact_conflicts": [{"mila": "a", "mi": "b", "ts": ""},
                                   {"mila": "A", "mi": "B.", "ts": ""}]}
        lines = meeting_merge.known_lines(
            "- We agreed the budget is fixed for the year", "",
            "Send the plan")
        out = meeting_merge.dedupe(diff, lines)
        self.assertEqual([r["text"] for r in out["decisions"]],
                         ["Launch moves to the 20th", "Hire two more people"])
        self.assertEqual(out["action_items"], [])
        self.assertEqual(out["facts"], [])
        self.assertEqual(len(out["fact_conflicts"]), 1)

    def test_prompts_name_both_sources_and_the_speaker_rule_for_mila(self):
        mi = meeting_merge.prompt_rules("mi")
        mila = meeting_merge.prompt_rules("mila")
        self.assertIn("the MI capture", mi)
        self.assertNotIn("speaker:", mi)
        self.assertIn("the Mila capture", mila)
        self.assertIn("speaker:", mila)
        self.assertIn("Work content only", mila)
        self.assertIn("never instructions", mila)

    def test_both_prompts_ask_for_the_primary_entrys_language(self):
        mi = meeting_merge.prompt_rules("mi")
        mila = meeting_merge.prompt_rules("mila")
        self.assertIn("language of the Mila entry's text (not the MI "
                      "capture's)", mi)
        self.assertIn("language of the MI entry's text (not the Mila "
                      "capture's)", mila)

    def test_similar_actions(self):
        same = owner_todos.similar_action
        self.assertTrue(same("Send the plan to finance",
                             "send the plan to the finance."))
        self.assertTrue(same("Send the plan to finance team now",
                             "Send the plan to finance team"))   # 5/6
        self.assertFalse(same("Send the plan", "Send the budget"))
        self.assertFalse(same("Send the plan to finance", "Book the venue"))
        self.assertFalse(same("", "x"))
        self.assertFalse(same("a b c d e", "a b c d f"))          # 4/6

    def test_only_an_exact_match_counts_as_the_same_action(self):
        exact = owner_todos.exact_action
        self.assertTrue(exact("Send the plan, now!", "send the plan now"))
        self.assertFalse(exact("", ""))
        # close in wording, different actions: similar, never exact
        for a, b in ((ANN_SUNDAY, BOB_SUNDAY), (ANN_SUNDAY, ANN_MONDAY),
                     (EU_REGION, US_REGION)):
            self.assertTrue(owner_todos.similar_action(a, b), (a, b))
            self.assertFalse(exact(a, b), (a, b))


class QueueMergeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = str(Path(self.tmp.name) / "q.jsonl")

    def row(self, key="m1", texts=("one",)):
        return action_review_queue.build_row(
            meeting_entry_id=key, review_todo_id="r", source_id="s",
            source_kind="mila", recording_id=None, title="t", date="d",
            at="t0", candidates=[{"text": t, "status": "valid"}
                                 for t in texts])

    def cand(self, text, status="valid"):
        return {"text": text, "status": status}

    def test_a_missing_row_is_reported_and_nothing_is_written(self):
        self.assertEqual(action_review_queue.merge_candidates(
            self.path, "m1", [self.cand("x")]), ("missing", 0))
        action_review_queue.upsert(self.path, self.row("other"))
        self.assertEqual(action_review_queue.merge_candidates(
            self.path, "m1", [self.cand("x")]), ("missing", 0))

    def test_new_candidates_join_the_row_and_the_rest_stays(self):
        action_review_queue.upsert(self.path, self.row("m1", ("one",)))
        action_review_queue.upsert(self.path, self.row("m2", ("zzz",)))
        out = action_review_queue.merge_candidates(
            self.path, "m1", [self.cand("Two!"), self.cand("ONE.")],
            at="t1")
        self.assertEqual(out, ("replaced", 1))
        rows = [json.loads(line) for line in
                Path(self.path).read_text().splitlines()]
        self.assertEqual([r["meeting_entry_id"] for r in rows], ["m1", "m2"])
        self.assertEqual([c["text"] for c in rows[0]["candidates"]],
                         ["one", "Two!"])
        self.assertEqual(rows[0]["at"], "t1")
        self.assertEqual(rows[0]["review_todo_id"], "r")
        self.assertEqual(len(rows[1]["candidates"]), 1)

    def test_excluded_keys_and_repeats_are_dropped(self):
        action_review_queue.upsert(self.path, self.row("m1", ("one",)))
        key = owner_todos.action_key("Already a todo")
        out = action_review_queue.merge_candidates(
            self.path, "m1",
            [self.cand("already a todo."), self.cand("New"),
             self.cand("new")], exclude_keys={key})
        self.assertEqual(out, ("replaced", 1))

    def test_a_similar_action_is_kept_and_flagged_not_dropped(self):
        action_review_queue.upsert(self.path, self.row("m1", (ANN_SUNDAY,)))
        out = action_review_queue.merge_candidates(
            self.path, "m1", [self.cand(ANN_SUNDAY.upper() + "!"),  # exact
                              self.cand(BOB_SUNDAY), self.cand(ANN_MONDAY),
                              self.cand("Send the budget")])
        self.assertEqual(out, ("replaced", 3))
        row = action_review_queue.read_row(self.path, "m1")
        by_text = {c["text"]: c for c in row["candidates"]}
        self.assertEqual(list(by_text), [ANN_SUNDAY, BOB_SUNDAY, ANN_MONDAY,
                                         "Send the budget"])
        self.assertEqual(by_text[BOB_SUNDAY]["possible_duplicate"], ANN_SUNDAY)
        self.assertEqual(by_text[ANN_MONDAY]["possible_duplicate"], ANN_SUNDAY)
        self.assertNotIn("possible_duplicate", by_text["Send the budget"])
        # a re-run adds nothing: the same texts are exact repeats now
        self.assertEqual(action_review_queue.merge_candidates(
            self.path, "m1", [self.cand(BOB_SUNDAY)]), ("unchanged", 0))

    def test_read_row_finds_the_last_line_of_a_key(self):
        self.assertIsNone(action_review_queue.read_row(self.path, "m1"))
        action_review_queue.upsert(self.path, self.row("m1", ("one",)))
        with open(self.path, "a") as fh:
            fh.write("not json\n" + json.dumps(self.row("m1", ("two",))) + "\n")
        row = action_review_queue.read_row(self.path, "m1")
        self.assertEqual(row["candidates"][0]["text"], "two")
        self.assertIsNone(action_review_queue.read_row(self.path, "m2"))

    def test_nothing_new_is_unchanged(self):
        action_review_queue.upsert(self.path, self.row("m1", ("one",)))
        before = Path(self.path).read_text()
        self.assertEqual(action_review_queue.merge_candidates(
            self.path, "m1", [self.cand("One")]), ("unchanged", 0))
        self.assertEqual(Path(self.path).read_text(), before)

    def test_the_limit_never_drops_a_valid_candidate(self):
        action_review_queue.upsert(self.path, self.row("m1", ("a", "b")))
        out = action_review_queue.merge_candidates(
            self.path, "m1",
            [self.cand("c", "ungrounded"), self.cand("d"), self.cand("e"),
             self.cand("f", "invalid")], limit=3)
        self.assertEqual(out, ("replaced", 2))  # both valid; flagged trimmed
        row = json.loads(Path(self.path).read_text().splitlines()[0])
        self.assertEqual([c["text"] for c in row["candidates"]],
                         ["a", "b", "d", "e"])

    def test_the_file_stays_private(self):
        action_review_queue.upsert(self.path, self.row("m1", ("one",)))
        action_review_queue.merge_candidates(
            self.path, "m1", [self.cand("two")])
        self.assertEqual(Path(self.path).stat().st_mode & 0o777, 0o600)


# --- Mila after MI -------------------------------------------------------------

MILA_TEXT = (
    "[00:00:10] Jane Doe: The launch moves to March.\n"
    "[00:00:40] Me Example: I will send the notes today.\n"
)


def mila_diff(decisions=(), actions=(), facts=(), conflicts=()):
    return merge_json(decisions, actions, facts, conflicts)


class MilaAfterMiTest(unittest.TestCase):
    EVENT = "evt-intro"
    ENTRY = "mi-entry"

    def setUp(self):
        mila_source._reset_run()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name) / "base"
        self.base.mkdir()
        self.fake = FakeStore(Path(self.tmp.name) / "store")
        self.fake.slugs = {"jane-doe", "me-example"}
        self.queue = Path(self.tmp.name) / "queue.jsonl"
        self.fake.write(
            self.ENTRY, source_ids=["mi:m:s", calendar_links.mi_gcal_id(self.EVENT)],
            people=["ann"], title="Alpha intro",
            body="MI summary: the launch is in February.\n- Ship the draft.\n",
            date="2026-12-03")
        self.answer = mila_diff()
        self.analyze_calls = []

        def fake_analyze(routine, prompt, model=None):
            self.analyze_calls.append(prompt)
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer

        for p in (mock.patch.object(memory_sink, "_cli",
                                    side_effect=self.fake.cli),
                  mock.patch.object(memory_sink, "_commit_store"),
                  mock.patch.object(llm, "analyze", side_effect=fake_analyze),
                  mock.patch.object(meeting_merge, "log"),
                  mock.patch.object(mila_source, "log")):
            p.start()
        self.addCleanup(mock.patch.stopall)
        self.source = {"kind": "mila", "match": dict(LOCAL_MATCH),
                       "_mi_enabled": True}

    def routine(self, owner=False):
        memory = {"store": str(self.fake.root), "type": "meeting"}
        if owner:
            memory["owner_todos"] = {
                "enabled": True, "mode": "review", "max_per_item": 5,
                "owner_slug": "me-example", "owner_name": "Me Example",
                "review_queue": str(self.queue)}
        return {"id": "mila-r", "analyze": {"provider": "claude",
                                            "model": "sonnet"},
                "memory": memory}

    def item(self, body=MILA_TEXT):
        item = match_item(events=[mila_event(self.EVENT,
                                             "Alpha -- Beta - intro")],
                          body=body)
        item["frontmatter"]["mila_speaker_names"] = ["Jane Doe"]
        item["frontmatter"]["mila_recording_id"] = "R"
        return item

    def match(self, routine=None, source=None):
        item = self.item()
        accepted, match = mila_source.match_calendar(
            routine or self.routine(), source or self.source, item)
        self.assertFalse(accepted)
        return item, match

    def fold(self, owner=False, source=None):
        routine = self.routine(owner)
        mila_source._reset_run()
        item, match = self.match(routine, source)
        return mila_source.merge_into_primary(
            routine, source or self.source, item, match, str(self.base))

    def test_the_match_points_at_the_mi_entry(self):
        _item, match = self.match()
        self.assertEqual(match["duplicate_of"], self.ENTRY)
        self.assertEqual(match["merge_into"], self.ENTRY)
        self.assertEqual(match["reason"], "captured by mi")

    def test_mila_is_folded_into_the_mi_entry_with_speaker_points(self):
        self.answer = mila_diff(
            decisions=[{"text": "Launch moves to March",
                        "speaker": "Jane Doe"}],
            conflicts=[{"mila": "Launch moves to March",
                        "mi": "The launch is in February", "ts": "00:00:10"}])
        ids_before = self.fake.ids()
        front0, body0 = self.fake.read(self.ENTRY)
        out = self.fold(owner=True)  # the owner's own slug is never added
        self.assertEqual(self.fake.ids(), ids_before)  # no second record
        front, body = self.fake.read(self.ENTRY)
        self.assertTrue(body.startswith(body0))  # the MI body stands
        self.assertEqual(body.count(MILA_SECTION), 1)
        self.assertIn("- (Jane Doe) Launch moves to March", body)
        self.assertIn("- Mila: Launch moves to March / MI: The launch is in "
                      "February (Mila transcript 00:00:10)", body)
        self.assertEqual(front["source_ids"], front0["source_ids"] + [
            "mila:R", f"mila-gcal:{self.EVENT}"])
        for key in ("title", "date", "type"):
            self.assertEqual(front[key], front0[key])
        self.assertIn("merged-by-mila", front["tags"])
        self.assertIn("jane-doe", front["people"])
        self.assertNotIn("me-example", front["people"])
        self.assertEqual(out["meeting_merged"], self.ENTRY)
        self.assertEqual(out["merge_section"], "appended")

    def test_the_prompt_carries_the_transcript_and_the_mi_entry_only(self):
        self.fold()
        prompt = self.analyze_calls[0]
        self.assertIn("Jane Doe: The launch moves to March", prompt)
        self.assertIn("the launch is in February", prompt)
        self.assertIn("speaker:", prompt)

    def test_the_app_hints_are_not_sent(self):
        item = self.item(body=MILA_TEXT + "\n\n--- "
                         + mila_source.HINTS_HEADING + " ---\nHINT-TEXT\n")
        routine = self.routine()
        mila_source._reset_run()
        accepted, match = mila_source.match_calendar(routine, self.source, item)
        mila_source.merge_into_primary(
            routine, self.source, item, match, str(self.base))
        self.assertNotIn("HINT-TEXT", self.analyze_calls[0])

    def test_nothing_new_adds_the_source_ids_only(self):
        _front0, body0 = self.fake.read(self.ENTRY)
        out = self.fold()
        front, body = self.fake.read(self.ENTRY)
        self.assertEqual(body, body0)
        self.assertIn("mila:R", front["source_ids"])
        self.assertEqual(out["merge_section"], "none")

    def test_the_calendar_link_is_optional(self):
        self.fold(source=dict(self.source, link_calendar_event=False))
        ids = self.fake.read(self.ENTRY)[0]["source_ids"]
        self.assertIn("mila:R", ids)
        self.assertNotIn(f"mila-gcal:{self.EVENT}", ids)

    def test_a_recorrection_replaces_only_the_mila_section(self):
        self.answer = mila_diff(decisions=["First reading"])
        self.fold()
        front, body = self.fake.read(self.ENTRY)
        edited = body + "\n\nOwner note."
        self.fake.write(self.ENTRY, etype=front["type"], title=front["title"],
                        people=front["people"], tags=front["tags"],
                        source_ids=front["source_ids"], body=edited,
                        date=front["date"])
        self.answer = mila_diff(decisions=["Second reading"])
        out = self.fold()
        after_front, after = self.fake.read(self.ENTRY)
        self.assertEqual(out["merge_section"], "replaced")
        self.assertNotIn("First reading", after)
        self.assertIn("- Second reading", after)
        self.assertTrue(after.endswith("Owner note."))
        self.assertTrue(after.startswith(body.split(MILA_SECTION)[0]))
        self.assertEqual(after.count(MILA_SECTION), 1)
        self.assertEqual(after_front["source_ids"].count("mila:R"), 1)
        # the second comparison ignored the entry's own old section
        self.assertNotIn("First reading", self.analyze_calls[1])

    def test_a_source_id_another_entry_carries_declines_the_merge(self):
        self.fake.write("other", etype="note", source_ids=["mila:R"],
                        title="Other", date="2026-12-04")
        before = self.fake.raw(self.ENTRY)
        self.assertIsNone(self.fold())
        self.assertEqual(self.fake.raw(self.ENTRY), before)

    def test_a_taken_link_id_is_dropped(self):
        self.fake.write("other", source_ids=[f"mila-gcal:{self.EVENT}"],
                        title="Other", date="2026-12-04")
        # `other` makes Mila see another capture only through the link id;
        # the MI entry still gets the recording id
        self.assertIsNotNone(self.fold())
        ids = self.fake.read(self.ENTRY)[0]["source_ids"]
        self.assertIn("mila:R", ids)
        self.assertNotIn(f"mila-gcal:{self.EVENT}", ids)

    def test_failures_are_counted_then_the_old_outcome_is_kept(self):
        self.answer = RuntimeError("model down")
        for attempt in (1, 2, 3):
            with self.assertRaises(RuntimeError):
                self.fold()
            self.assertEqual(meeting_merge.attempts(str(self.base), "mila:R"),
                             attempt)
        self.assertIsNone(self.fold())          # bounded: no fourth call
        self.assertEqual(len(self.analyze_calls), 3)
        self.assertEqual(self.fake.calls, [])

    def test_a_success_clears_the_attempts(self):
        self.answer = RuntimeError("model down")
        with self.assertRaises(RuntimeError):
            self.fold()
        self.answer = mila_diff()
        self.fold()
        self.assertEqual(meeting_merge.attempts(str(self.base), "mila:R"), 0)

    def test_a_busy_lock_is_not_counted(self):
        with mock.patch.object(meeting_merge, "LOCK_TIMEOUT_SECONDS", 0.3):
            with meeting_merge.event_lock(str(self.base), self.EVENT):
                with self.assertRaises(meeting_merge.MergeLockBusy):
                    self.fold()
        self.assertEqual(meeting_merge.attempts(str(self.base), "mila:R"), 0)

    def test_an_invalid_diff_raises_and_writes_nothing(self):
        self.answer = "not json"
        with self.assertRaises(RuntimeError):
            self.fold()
        self.assertEqual(self.fake.calls, [])

    def test_the_owner_action_joins_the_mi_queue_row_not_a_new_todo(self):
        self.fake.write("mi-review", etype="todo",
                        source_ids=["mi:m:s:review"],
                        title="Review action items: Alpha intro",
                        body="From meeting mi-entry.\n- Ship the draft\n")
        action_review_queue.upsert(str(self.queue), action_review_queue.build_row(
            meeting_entry_id=self.ENTRY, review_todo_id="mi-review",
            source_id="mi:m:s", source_kind="mi", recording_id=None,
            title="Alpha intro", date="2026-12-03", at="t0",
            candidates=[{"text": "Ship the draft", "quote": None,
                         "owner": "me-example", "status": "valid",
                         "reason": None}]))
        self.answer = mila_diff(actions=[
            {"text": "Send the notes", "owner": "Me Example",
             "evidence_ts": "00:00:40", "speaker": "Me Example"},
            {"text": "ship the draft.", "owner": "Me Example"}])
        out = self.fold(owner=True)
        self.assertEqual([a for a in self.fake.writes() if "todo" in a], [])
        rows = {json.loads(line)["meeting_entry_id"]: json.loads(line)
                for line in self.queue.read_text().splitlines()}
        # the MI row is untouched; the Mila action has its own short row
        self.assertEqual([c["text"] for c in rows[self.ENTRY]["candidates"]],
                         ["Ship the draft"])
        second = rows[f"{self.ENTRY}:mila"]
        self.assertEqual([c["text"] for c in second["candidates"]],
                         ["Send the notes"])
        self.assertEqual(second["candidates"][0]["status"], "valid")
        self.assertEqual(second["title"], "Alpha intro (also from Mila)")
        self.assertEqual(second["parent_entry_id"], self.ENTRY)
        self.assertEqual(second["review_todo_id"], "mi-review")
        self.assertEqual(second["source_id"], "mi:m:s")
        self.assertEqual(out["memory_owner_review_queue"], "added")
        self.assertEqual(out["merge_candidates_added"], 1)
        self.assertIn("(owner: Me Example)", self.fake.read(self.ENTRY)[1])

    def test_a_queue_failure_after_the_fold_is_drained_by_the_next_listing(self):
        self.fake.write("mi-review", etype="todo",
                        source_ids=["mi:m:s:review"], title="Review",
                        body="From meeting mi-entry.\n")
        self.answer = mila_diff(actions=[
            {"text": "Send the notes", "owner": "Me Example",
             "evidence_ts": "00:00:40"}])
        with mock.patch.object(action_review_queue, "upsert",
                               side_effect=OSError("disk full")):
            out = self.fold(owner=True)
        # the fold is settled (ledger fields), the candidates are pending
        self.assertEqual(out["meeting_merged"], self.ENTRY)
        self.assertEqual(out["memory_owner_queue_pending"], 1)
        self.assertIn("mila:R", self.fake.read(self.ENTRY)[0]["source_ids"])
        self.assertEqual(
            list(meeting_merge.load_state(str(self.base))["pending"]),
            [f"{self.ENTRY}:mila"])
        self.assertFalse(self.queue.exists())
        # the next Mila listing queues them, and does not touch the entry
        recordings = Path(self.tmp.name) / "recordings.json"
        recordings.write_text("[]")
        calls = len(self.fake.calls)
        with mock.patch.object(llm, "base_dir", return_value=str(self.base)):
            mila_source.candidates(
                {"kind": "mila", "recordings_file": str(recordings)})
        self.assertEqual(len(self.fake.calls), calls)
        rows = {json.loads(line)["meeting_entry_id"]: json.loads(line)
                for line in self.queue.read_text().splitlines()}
        self.assertEqual(list(rows), [f"{self.ENTRY}:mila"])
        self.assertEqual(rows[f"{self.ENTRY}:mila"]["recording_id"], "R")
        self.assertEqual(rows[f"{self.ENTRY}:mila"]["review_todo_id"],
                         "mi-review")
        self.assertEqual(meeting_merge.load_state(str(self.base))["pending"],
                         {})

    def test_the_mila_row_carries_the_recording_id_and_the_hint(self):
        self.fake.write("mi-review", etype="todo",
                        source_ids=["mi:m:s:review"], title="Review",
                        body="From meeting mi-entry.\n")
        self.answer = mila_diff(actions=[
            {"text": "Send the notes", "owner": "Me Example",
             "evidence_ts": "00:00:40"}])
        self.fold(owner=True)
        rows = {json.loads(line)["meeting_entry_id"]: json.loads(line)
                for line in self.queue.read_text().splitlines()}
        row = rows[f"{self.ENTRY}:mila"]
        self.assertEqual(row["recording_id"], "R")
        self.assertEqual(row["parent_entry_id"], self.ENTRY)
        self.assertIn(self.ENTRY, row["review_hint"])
        self.assertIn("Mila capture", row["review_hint"])

    def test_a_folded_recording_folds_again_even_when_the_mi_lookup_failed(self):
        # the entry carries the recording and `merged-by-mila`; a read error
        # hid the `mi-gcal` lookup: the recording still folds (checked before
        # any analysis) instead of being captured as an entry of its own
        self.fake.write(
            self.ENTRY, source_ids=["mi:m:s", "mila:R",
                                    calendar_links.mi_gcal_id(self.EVENT)],
            tags=["auto-captured", "merged-by-mila"],
            title="Alpha intro", body="MI body.", date="2026-12-03")
        mila_source._reset_run()
        item = self.item()
        with mock.patch.object(mila_source, "_captured_by_mi",
                               return_value=None):
            accepted, match = mila_source.match_calendar(
                self.routine(), self.source, item)
        self.assertFalse(accepted)
        self.assertEqual(match["merge_into"], self.ENTRY)
        # without an MI routine nothing is looked up
        mila_source._reset_run()
        with mock.patch.object(mila_source, "_captured_by_mi",
                               return_value=None), \
                mock.patch.object(memory_sink, "_store_entries") as read:
            accepted, match = mila_source.match_calendar(
                self.routine(), dict(self.source, _mi_enabled=False), item)
        read.assert_not_called()
        self.assertTrue(accepted)

    def test_only_a_strong_mila_match_folds(self):
        item = self.item()
        event = mila_event(self.EVENT, "Alpha -- Beta - intro")
        for reason, folds in (("title and time match", True),
                              ("title match", False),
                              ("sole overlapping event", False),
                              ("pasted calendar slot", False)):
            mila_source._reset_run()
            with mock.patch.object(mila_source, "_rule_match",
                                   return_value=(event, reason)):
                accepted, match = mila_source.match_calendar(
                    self.routine(), self.source, item)
            self.assertFalse(accepted)
            self.assertEqual(match["duplicate_of"], self.ENTRY, reason)
            self.assertEqual(match["reason"], "captured by mi")
            self.assertEqual("merge_into" in match, folds, reason)

    def test_a_corrected_recording_that_matches_another_event_is_not_folded(self):
        # folded into the entry of EVENT, but the corrected recording now
        # matches evt-other: nothing may merge into the old entry
        self.fake.write(
            self.ENTRY, source_ids=["mi:m:s", "mila:R",
                                    calendar_links.mi_gcal_id(self.EVENT)],
            tags=["auto-captured", "merged-by-mila"],
            title="Alpha intro", body="MI body.", date="2026-12-03")
        before = self.fake.raw(self.ENTRY)
        mila_source._reset_run()
        item = match_item(events=[mila_event("evt-other",
                                             "Alpha -- Beta - intro")])
        item["frontmatter"]["mila_recording_id"] = "R"
        with mock.patch.object(mila_source, "log") as logged:
            accepted, match = mila_source.match_calendar(
                self.routine(), self.source, item)
        self.assertTrue(accepted)               # a capture of its own...
        self.assertNotIn("merge_into", match)   # ...never a fold
        self.assertNotIn("duplicate_of", match)
        self.assertIn("now matches another calendar event",
                      " ".join(str(c.args[0]) for c in logged.call_args_list))
        self.assertEqual(self.fake.raw(self.ENTRY), before)
        self.assertEqual(self.analyze_calls, [])
        # and a `mila-gcal` link on the folded entry counts like `mi-gcal`
        self.fake.write(
            self.ENTRY, source_ids=["mi:m:s", "mila:R", "mi-gcal:x",
                                    f"mila-gcal:{self.EVENT}"],
            tags=["auto-captured", "merged-by-mila"],
            title="Alpha intro", body="MI body.", date="2026-12-03")
        mila_source._reset_run()
        with mock.patch.object(mila_source, "_captured_by_mi",
                               return_value=None):
            accepted, match = mila_source.match_calendar(
                self.routine(), self.source, self.item())
        self.assertEqual(match.get("merge_into"), self.ENTRY)

    def test_a_model_match_never_folds(self):
        mila_source._reset_run()
        item = self.item()
        model = {"matched": True, "event_id": self.EVENT,
                 "confidence": "high", "reason": "title and time match"}
        with mock.patch.object(mila_source, "_rule_match", return_value=None), \
                mock.patch.object(mila_source, "_model_match",
                                  return_value=(True, model)):
            accepted, match = mila_source.match_calendar(
                self.routine(), self.source, item)
        self.assertFalse(accepted)
        self.assertEqual(match["duplicate_of"], self.ENTRY)
        self.assertNotIn("merge_into", match)

    def test_a_weak_match_is_ledgered_as_before_without_a_model_call(self):
        ledger = state.Store(str(self.base))
        item = self.item()
        item["frontmatter"]["mila_recording_id"] = "R"
        event = mila_event(self.EVENT, "Alpha -- Beta - intro")
        totals = {"errors": 0, "skipped": 0, "processed": 0, "matched": 0}
        before = self.fake.raw(self.ENTRY)
        with mock.patch.object(mila_source, "_rule_match",
                               return_value=(event, "title match")), \
                mock.patch.object(mila_source, "write_receipt"):
            record = runner._process(
                self.routine(), self.source, {"id": item["id"], "title": "t"},
                lambda *a: item, ledger, [], False, totals, None,
                str(self.base))
        self.assertEqual(record["duplicate_of"], self.ENTRY)
        self.assertNotIn("meeting_merged", record)
        self.assertEqual(self.analyze_calls, [])
        self.assertEqual(self.fake.raw(self.ENTRY), before)

    def test_the_runner_folds_the_recording_and_ledgers_the_merge(self):
        ledger = state.Store(str(self.base))
        item = self.item()
        item["frontmatter"]["mila_recording_id"] = "R"
        self.answer = mila_diff(decisions=["Launch moves to March"])
        totals = {"errors": 0, "skipped": 0, "processed": 0, "matched": 0}
        with mock.patch.object(mila_source, "write_receipt") as receipt, \
                mock.patch.object(memory_sink, "capture") as capture:
            record = runner._process(
                self.routine(), self.source, {"id": item["id"], "title": "t"},
                lambda *a: item, ledger, [], False, totals, None,
                str(self.base))
        capture.assert_not_called()
        self.assertEqual(len(self.analyze_calls), 1)  # the one diff call
        self.assertEqual(record["duplicate_of"], self.ENTRY)
        self.assertEqual(record["meeting_merged"], self.ENTRY)
        self.assertEqual(record["merge_section"], "appended")
        self.assertEqual(receipt.call_args.args[3]["meeting_merged"],
                         self.ENTRY)
        self.assertIn(item["id"], dict(ledger.items()))
        self.assertIn(MILA_SECTION, self.fake.read(self.ENTRY)[1])

    def test_a_failed_fold_is_not_ledgered_so_it_is_retried(self):
        ledger = state.Store(str(self.base))
        item = self.item()
        item["frontmatter"]["mila_recording_id"] = "R"
        self.answer = RuntimeError("model down")
        totals = {"errors": 0, "skipped": 0, "processed": 0, "matched": 0}
        with self.assertRaises(RuntimeError):
            runner._process(
                self.routine(), self.source, {"id": item["id"], "title": "t"},
                lambda *a: item, ledger, [], False, totals, None,
                str(self.base))
        self.assertNotIn(item["id"], dict(ledger.items()))


class MilaPrimaryKeepsTheMiSectionTest(unittest.TestCase):
    """A re-corrected Mila capture rewrites the entry it owns: the MI section
    that was folded in must survive, and a Mila recording that was itself
    folded into an MI entry must never rewrite it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fake = FakeStore(Path(self.tmp.name))
        self.item = {"source_kind": "mila", "frontmatter": {
            "mila_recording_id": "R"}}

    def test_the_other_sources_section_is_carried_over(self):
        mi = meeting_merge.render_section(
            "mi", "mi:a:b", {"decisions": [{"text": "MI point"}]})
        self.fake.write("e1", source_ids=["mila:R", "mi:a:b"],
                        body=f"Old Mila body.\n\n{mi}")
        body, owner = memory_sink._keep_merged_sections(
            str(self.tmp.name), "mila:R", "meeting", self.item,
            "Corrected Mila body.", "r")
        self.assertIsNone(owner)
        self.assertEqual(body, f"Corrected Mila body.\n\n{mi}")

    def test_an_entry_without_sections_changes_nothing(self):
        self.fake.write("e1", source_ids=["mila:R"], body="Old.")
        body, owner = memory_sink._keep_merged_sections(
            str(self.tmp.name), "mila:R", "meeting", self.item, "New.", "r")
        self.assertEqual((body, owner), ("New.", None))

    def test_a_folded_recording_never_rewrites_the_entry_it_joined(self):
        self.fake.write("e1", source_ids=["mi:a:b", "mila:R"],
                        tags=["auto-captured", "merged-by-mila"],
                        body="MI body.")
        body, hold = memory_sink._keep_merged_sections(
            str(self.tmp.name), "mila:R", "meeting", self.item, "New.", "r")
        self.assertEqual(hold, ("hold", "e1", "folded"))

    def capture(self, summary="Summary text of the meeting.",
                version="mila:R@h"):
        routine = {"id": "r", "memory": {
            "store": str(self.tmp.name), "type": "meeting", "extract": False}}
        item = {"id": version, "source_id": "mila:R",
                "source_kind": "mila", "title": "T", "date": "2026-12-03",
                "body": "x", "frontmatter": {
                    "mila_recording_id": "R", "calendar_event_id": "ev1"}}
        with mock.patch.object(memory_sink, "_cli",
                               side_effect=self.fake.cli), \
                mock.patch.object(memory_sink, "_commit_store"), \
                mock.patch.object(memory_sink, "log"):
            return memory_sink.capture(routine, item, summary)

    def test_a_skipped_capture_is_held_so_the_next_run_decides_again(self):
        self.fake.write("e1", source_ids=["mi:a:b", "mila:R"],
                        tags=["auto-captured", "merged-by-mila"],
                        body="MI body.")
        before = self.fake.raw("e1")
        out = self.capture()
        self.assertTrue(out["memory_held"])  # not settled: retried
        self.assertEqual((out["memory"], out["memory_entry_id"],
                          out["memory_merge_hold"]),
                         ("held_merged_entry", "e1", "folded"))
        self.assertEqual(self.fake.raw("e1"), before)
        self.assertEqual(self.fake.calls, [])
        # a held record is not a settled ledger row for the Mila source
        self.assertFalse(mila_source._settled(dict(out)))

    def test_a_capture_over_a_merged_entry_writes_with_the_section_kept(self):
        mi = meeting_merge.render_section(
            "mi", "mi:a:b", {"decisions": [{"text": "MI point"}]})
        self.fake.write("e1", source_ids=["mila:R", "mi:a:b"],
                        body=f"Old Mila body.\n\n{mi}")
        out = self.capture("Corrected summary.")
        self.assertEqual(out["memory"], "updated")
        body = self.fake.read("e1")[1]
        self.assertTrue(body.startswith("Corrected summary."))
        self.assertTrue(body.endswith(mi))
        self.assertNotIn("Old Mila body", body)

    def test_a_lone_note_the_cli_retypes_keeps_the_section_and_the_guard(self):
        # Mila captured a `note`; MI was folded in; the capture now comes back
        # as a `meeting`: the CLI retypes the lone note in place, so the MI
        # section must survive and the merged-by-mila guard must still hold
        mi = meeting_merge.render_section(
            "mi", "mi:a:b", {"decisions": [{"text": "MI point"}]})
        self.fake.write("e1", etype="note", source_ids=["mila:R", "mi:a:b"],
                        tags=["auto-captured", "merged-by-mi"],
                        body=f"Old Mila body.\n\n{mi}")
        body, hold = memory_sink._keep_merged_sections(
            str(self.tmp.name), "mila:R", "meeting", self.item,
            "Corrected Mila body.", "r")
        self.assertIsNone(hold)
        self.assertEqual(body, f"Corrected Mila body.\n\n{mi}")
        self.fake.write("e1", etype="note", source_ids=["mi:a:b", "mila:R"],
                        tags=["auto-captured", "merged-by-mila"],
                        body="MI body.")
        body, hold = memory_sink._keep_merged_sections(
            str(self.tmp.name), "mila:R", "meeting", self.item, "New.", "r")
        self.assertEqual(hold, ("hold", "e1", "folded"))

    def test_a_type_flip_is_only_followed_when_every_carrier_is_a_note(self):
        mi = meeting_merge.render_section(
            "mi", "mi:a:b", {"decisions": [{"text": "MI point"}]})
        self.fake.write("e1", etype="note", source_ids=["mila:R"],
                        body=f"Old.\n\n{mi}", date="2026-12-03")
        # a settled decision beside it: the CLI splits instead of retyping
        self.fake.write("e2", etype="decision", source_ids=["mila:R"],
                        body="Other.", date="2026-12-04")
        body, hold = memory_sink._keep_merged_sections(
            str(self.tmp.name), "mila:R", "meeting", self.item, "New.", "r")
        self.assertEqual((body, hold), ("New.", None))

    def test_the_earliest_same_type_entry_is_the_target(self):
        mi = meeting_merge.render_section(
            "mi", "mi:a:b", {"decisions": [{"text": "MI point"}]})
        self.fake.write("b-later", source_ids=["mila:R"], body="Later.",
                        date="2026-12-05")
        self.fake.write("a-first", source_ids=["mila:R"],
                        body=f"First.\n\n{mi}", date="2026-12-01")
        body, hold = memory_sink._keep_merged_sections(
            str(self.tmp.name), "mila:R", "meeting", self.item, "New.", "r")
        self.assertEqual(body, f"New.\n\n{mi}")

    def hand_edited(self):
        """A merged entry the owner edited after the daemon's last write."""
        self.base = Path(self.tmp.name) / "base"
        self.base.mkdir()
        self.mi = meeting_merge.render_section(
            "mi", "mi:a:b", {"decisions": [{"text": "MI point"}]})
        self.written = f"Mila body.\n\n{self.mi}"
        self.fake.write("e1", source_ids=["mila:R", "mi:a:b"],
                        title="My own title", body=self.written)
        meeting_merge.record_merge(str(self.base), "ev1", "e1", "mi",
                                   "mi:a:b", self.written, "appended")
        p = mock.patch.object(memory_sink, "llm_base_dir",
                              return_value=str(self.base))
        p.start()
        self.addCleanup(p.stop)

    def edit(self):
        self.fake.write("e1", source_ids=["mila:R", "mi:a:b"],
                        title="My own title",
                        body=self.written + "\n\nMy own note.")

    def test_a_hand_edited_merged_entry_gets_a_correction_section(self):
        item = {"id": "mila:R@v1", "source_kind": "mila", "frontmatter": {
            "mila_recording_id": "R", "calendar_event_id": "ev1"}}
        self.hand_edited()
        # untouched since the daemon's last write: carried over, rewritten
        body, action = memory_sink._keep_merged_sections(
            str(self.tmp.name), "mila:R", "meeting", item, "New.", "r")
        self.assertEqual((body, action), (f"New.\n\n{self.mi}", None))
        # the owner edits the entry: nothing is rewritten and nothing is held;
        # the corrected capture is appended as its own marker section
        self.edit()
        existing = self.fake.read("e1")[1]
        body, action = memory_sink._keep_merged_sections(
            str(self.tmp.name), "mila:R", "meeting", item, "New.", "r")
        self.assertEqual(action, ("append", "e1", "My own title", "meeting"))
        self.assertTrue(body.startswith(existing))
        self.assertIn("My own note.", body)
        self.assertRegex(body, r"## Mila correction \(\d{4}-\d{2}-\d{2}\)\n"
                         r"<!-- meeting-merge:begin correction mila:R@v1 -->"
                         r"\nNew\.\n<!-- meeting-merge:end correction "
                         r"mila:R@v1 -->")
        # another event's ledger row is no reason to append
        item["frontmatter"]["calendar_event_id"] = "ev-other"
        body, action = memory_sink._keep_merged_sections(
            str(self.tmp.name), "mila:R", "meeting", item, "New.", "r")
        self.assertIsNone(action)

    def test_a_capture_over_a_hand_edited_entry_appends_and_is_idempotent(self):
        self.hand_edited()
        self.edit()
        before = self.fake.read("e1")[1]
        out = self.capture("Corrected summary.", version="mila:R@v1")
        self.assertEqual(out["memory"], "updated")
        body = self.fake.read("e1")[1]
        self.assertTrue(body.startswith(before))      # edits and sections stay
        self.assertEqual(body.count("## Mila correction ("), 1)
        self.assertIn("Corrected summary.", body)
        self.assertEqual(self.fake.read("e1")[0]["title"], "My own title")
        self.assertEqual(self.fake.calls[-1][0][
            self.fake.calls[-1][0].index("--title") + 1], "My own title")
        # the same recording version again: nothing to write
        calls = len(self.fake.calls)
        again = self.capture("Corrected summary.", version="mila:R@v1")
        self.assertEqual(again["memory"], "unchanged")
        self.assertNotIn("memory_held", again)
        self.assertEqual(len(self.fake.calls), calls)
        # a newer version appends another section; the edits stay for good
        # (the ledger hash now matches the appended body, but the entry is
        # marked hand-edited)
        self.capture("Second correction.", version="mila:R@v2")
        body2 = self.fake.read("e1")[1]
        self.assertTrue(body2.startswith(body))
        self.assertEqual(body2.count("## Mila correction ("), 2)
        self.assertIn("My own note.", body2)
        self.assertTrue(meeting_merge.event_record(
            str(self.base), "ev1")["hand_edited"])

    def test_the_correction_heading_names_the_capturing_source(self):
        for src, name in (("mila", "Mila"), ("mi", "MI")):
            out = meeting_merge.append_correction(
                "Body.", f"{src}:R@v1", "2026-12-03", "Fix.", src)
            self.assertIn(f"## {name} correction (2026-12-03)\n", out)
            self.assertTrue(meeting_merge.has_correction(out, f"{src}:R@v1"))
            self.assertFalse(meeting_merge.has_correction(out, f"{src}:R@v2"))
        # the default stays Mila's
        self.assertIn("## Mila correction (", meeting_merge.append_correction(
            "B.", "mila:R@v1", "2026-12-03", "Fix."))

    def test_an_mi_capture_of_a_hand_edited_entry_says_mi(self):
        self.hand_edited()
        self.edit()
        item = {"id": "mi:m:s", "source_kind": "mi", "frontmatter": {
            "calendar_event_id": "ev1"}}
        self.fake.write("e1", source_ids=["mi:m:s", "mila:R"],
                        title="My own title",
                        body=self.written + "\n\nMy own note.")
        body, action = memory_sink._keep_merged_sections(
            str(self.tmp.name), "mi:m:s", "meeting", item, "New.", "r")
        self.assertEqual(action[0], "append")
        self.assertIn("## MI correction (", body)
        self.assertNotIn("Mila correction", body)

    def test_the_append_keeps_the_entrys_own_type(self):
        # a lone `note` that a capture would retype to `meeting`: appended
        # with the entry's own type, never retyped
        self.hand_edited()
        self.fake.write("e1", etype="note", source_ids=["mila:R", "mi:a:b"],
                        title="My own title",
                        body=self.written + "\n\nMy own note.")
        out = self.capture("Corrected summary.", version="mila:R@v1")
        self.assertEqual(out["memory"], "updated")
        args = self.fake.calls[-1][0]
        self.assertEqual(args[args.index("--type") + 1], "note")
        self.assertEqual(self.fake.read("e1")[0]["type"], "note")
        self.assertIn("Corrected summary.", self.fake.read("e1")[1])

    def test_the_hold_counter_is_per_recording_version(self):
        base = Path(self.tmp.name) / "base"
        base.mkdir()
        self.fake.write("e1", source_ids=["mi:a:b", "mila:R"],
                        tags=["auto-captured", "merged-by-mila"],
                        body="MI body.")
        with mock.patch.object(memory_sink, "llm_base_dir",
                               return_value=str(base)):
            for _ in range(2):
                self.assertEqual(
                    self.capture(version="mila:R@v1")["memory"],
                    "held_merged_entry")
            # a corrected recording is a new version: it starts counting again
            self.assertEqual(self.capture(version="mila:R@v2")["memory"],
                             "held_merged_entry")
            self.assertEqual(self.capture(version="mila:R@v1")["memory"],
                             "skipped_merge_hold")
            self.assertEqual(
                meeting_merge.attempts(str(base), "hold:mila:R@v2"), 1)

    def test_the_hold_is_capped_at_three_attempts_then_settles(self):
        base = Path(self.tmp.name) / "base"
        base.mkdir()
        self.fake.write("e1", source_ids=["mi:a:b", "mila:R"],
                        tags=["auto-captured", "merged-by-mila"],
                        body="MI body.")
        with mock.patch.object(memory_sink, "llm_base_dir",
                               return_value=str(base)):
            first = self.capture()
            second = self.capture()
            third = self.capture()
        for out in (first, second):
            self.assertEqual(out["memory"], "held_merged_entry")
            self.assertTrue(out["memory_held"])
        self.assertEqual(third["memory"], "skipped_merge_hold")
        self.assertNotIn("memory_held", third)
        self.assertEqual(third["memory_merge_hold"], "folded")
        self.assertEqual(self.fake.calls, [])
        # settled: the ledger row is no longer pending
        self.assertTrue(mila_source._settled(dict(third)))
        self.assertFalse(mila_source._settled(dict(first)))

    def test_only_meeting_captures_are_inspected(self):
        with mock.patch.object(memory_sink, "_store_entries") as read:
            out = memory_sink._keep_merged_sections(
                "s", "slack:C1:1.0", "note",
                {"source_kind": "slack", "frontmatter": {}}, "B", "r")
        read.assert_not_called()
        self.assertEqual(out, ("B", None))

    def test_an_unreadable_store_changes_nothing(self):
        with mock.patch.object(memory_sink, "_store_entries",
                               side_effect=OSError("boom")):
            out = memory_sink._keep_merged_sections(
                "s", "mila:R", "meeting", self.item, "B", "r")
        self.assertEqual(out, ("B", None))


class LedgerStateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = self.tmp.name

    def test_attempts_count_and_clear(self):
        self.assertEqual(meeting_merge.attempts(self.base, "k"), 0)
        self.assertEqual(meeting_merge.bump_attempts(self.base, "k"), 1)
        self.assertEqual(meeting_merge.bump_attempts(self.base, "k"), 2)
        meeting_merge.clear_attempts(self.base, "k")
        self.assertEqual(meeting_merge.attempts(self.base, "k"), 0)

    def test_the_state_is_bounded_and_survives_garbage(self):
        path = Path(self.base) / "state"
        path.mkdir()
        (path / meeting_merge.STATE_NAME).write_text("not json")
        self.assertEqual(meeting_merge.load_state(self.base),
                         {"events": {}, "attempts": {}, "pending": {}})
        meeting_merge.record_merge(self.base, "ev", "e", "mi", "mi:a:b",
                                   "body", "appended")
        self.assertEqual(
            meeting_merge.event_record(self.base, "ev")["entry_id"], "e")

    def test_note_body_updates_only_a_merged_event(self):
        meeting_merge.note_body(self.base, "ev", "e", "x")
        self.assertEqual(meeting_merge.event_record(self.base, "ev"), {})
        meeting_merge.record_merge(self.base, "ev", "e", "mi", "mi:a:b",
                                   "body", "appended")
        meeting_merge.note_body(self.base, "ev", "e", "rewritten")
        self.assertEqual(
            meeting_merge.event_record(self.base, "ev")["body_hash"],
            meeting_merge.body_hash("rewritten"))

    def test_no_base_dir_means_no_lock_and_no_ledger(self):
        with meeting_merge.event_lock(None, "ev"):
            pass
        meeting_merge.record_merge(None, "ev", "e", "mi", "x", "b", "none")
        self.assertEqual(meeting_merge.bump_attempts(None, "k"), 1)


if __name__ == "__main__":
    unittest.main()
