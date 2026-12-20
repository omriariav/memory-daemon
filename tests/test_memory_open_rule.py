"""When a todo or pending decision counts as open: the store's rule, mirrored.

The store resolves an open item only from an entry that links to it directly
and closes it: one that names it in `closes`, `drops` or `replaces`, or, when
it states no outcome at all, one of the item's own type or a decision, todo,
note, event or achievement. A meeting, 1on1, hiring, incident, feedback or
summary entry after the item, and a pending decision after a todo, leave it
open. `memory_sink.open_item_ids` is the daemon's one copy of that rule; the
classes below pin the rule itself and every place that reads it.
tests/test_memory_open_rule_cli_contract.py compares it with the real CLI.

All data is synthetic: invented ids, titles and bodies.
"""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from test_memory_parking import FakeResult, FakeStore
from workspace_daemon import google_tasks_sync, memory_sink, person_briefs

DAY = "2026-07-27"
CLOSING = ("decision", "todo", "note", "event", "achievement")
EXTENDING = ("1on1", "hiring", "incident", "feedback", "meeting", "summary")
ALL_TYPES = CLOSING + EXTENDING + ("pending-decision",)


def write(store, entry_id, etype, source_ids=(), date="2026-07-20", graph=None,
          tags=("auto-captured",), **links):
    """One entry file; a summary goes under `summaries/`, like the store's.
    `links` are the link fields: follows, closes, drops, replaces."""
    root = Path(store) / ("memory-graphs/" + graph if graph else "memory")
    folder = root / ("summaries" if etype == "summary" else "entries/2026/07")
    folder.mkdir(parents=True, exist_ok=True)
    front = {"id": entry_id, "date": date, "type": etype,
             "title": f"Seeded {entry_id}", "people": [], "teams": [],
             "tags": list(tags), "source_ids": list(source_ids)}
    front.update({key: list(value) for key, value in links.items()})
    (folder / f"{entry_id}.md").write_text(
        f"---\n{yaml.safe_dump(front)}---\n\nBody of {entry_id}.\n")


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = self.tmp.name

    def write(self, *args, **kwargs):
        write(self.store, *args, **kwargs)

    def open_ids(self, items):
        return memory_sink.open_item_ids(self.store, items)


class OpenRuleTest(StoreCase):
    def is_open(self, item_type="todo"):
        return self.open_ids({"item": item_type}) == {"item"}

    def test_an_item_nothing_links_to_is_open(self):
        self.write("item", "todo")
        self.write("other", "note")
        self.assertTrue(self.is_open())

    def test_each_follower_type_after_a_todo(self):
        for kind in ALL_TYPES:
            with self.subTest(follower=kind), tempfile.TemporaryDirectory() as store:
                write(store, "item", "todo")
                write(store, "later", kind, follows=["item"])
                still_open = memory_sink.open_item_ids(store, {"item": "todo"})
                self.assertEqual(
                    still_open == set(), kind in CLOSING,
                    f"a {kind} after a todo")

    def test_each_follower_type_after_a_pending_decision(self):
        # The item's own type closes it too: a newer pending decision
        # replaces the earlier one (it does not close a todo).
        for kind in ALL_TYPES:
            with self.subTest(follower=kind), tempfile.TemporaryDirectory() as store:
                write(store, "item", "pending-decision")
                write(store, "later", kind, follows=["item"])
                still_open = memory_sink.open_item_ids(
                    store, {"item": "pending-decision"})
                self.assertEqual(
                    still_open == set(),
                    kind in CLOSING or kind == "pending-decision",
                    f"a {kind} after a pending decision")

    def test_each_explicit_field_closes_whatever_the_follower_type(self):
        for field in ("closes", "drops", "replaces"):
            for kind in ("meeting", "summary", "pending-decision", "note"):
                with self.subTest(field=field, follower=kind), \
                        tempfile.TemporaryDirectory() as store:
                    write(store, "item", "todo")
                    write(store, "later", kind, follows=["item"],
                          **{field: ["item"]})
                    self.assertEqual(
                        memory_sink.open_item_ids(store, {"item": "todo"}),
                        set())

    def test_an_explicit_field_counts_without_the_matching_follows(self):
        # A hand edit: the CLI writes the id into `follows` too.
        self.write("item", "todo")
        self.write("later", "meeting", drops=["item"])
        self.assertFalse(self.is_open())

    def test_a_follower_that_states_outcomes_closes_only_what_it_names(self):
        self.write("item", "todo")
        self.write("named", "todo")
        self.write("later", "note", follows=["item", "named"],
                   closes=["named"])
        self.assertEqual(
            self.open_ids({"item": "todo", "named": "todo"}), {"item"})

    def test_closing_is_direct_only_a_chain_of_two_does_not_reach_the_item(
            self):
        self.write("item", "todo")
        self.write("meeting", "meeting", follows=["item"])
        self.write("decision", "decision", follows=["meeting"])
        self.assertTrue(self.is_open())

    def test_a_pending_decision_raised_from_a_todo_and_then_decided(self):
        self.write("item", "todo")
        self.write("pending", "pending-decision", follows=["item"])
        self.write("decision", "decision", follows=["pending"])
        self.assertEqual(
            self.open_ids({"item": "todo", "pending": "pending-decision"}),
            {"item"})

    def test_a_closer_that_was_itself_closed_still_counts(self):
        self.write("item", "todo")
        self.write("next", "todo", follows=["item"])
        self.write("done", "note", follows=["next"])
        self.assertEqual(
            self.open_ids({"item": "todo", "next": "todo"}), set())

    def test_mixed_followers_one_closer_is_enough(self):
        self.write("item", "todo")
        self.write("meeting", "meeting", follows=["item"])
        self.write("summary", "summary", follows=["item"])
        self.assertTrue(self.is_open())
        self.write("done", "achievement", follows=["item"])
        self.assertFalse(self.is_open())

    def test_a_follower_in_a_shared_graph_counts(self):
        self.write("item", "todo")
        self.write("later", "note", follows=["item"], graph="team")
        self.assertFalse(self.is_open())
        self.write("other", "todo")
        self.write("meeting", "meeting", follows=["other"], graph="team")
        self.assertEqual(self.open_ids({"other": "todo"}), {"other"})

    def test_a_summary_counts_only_through_an_explicit_field(self):
        self.write("item", "todo")
        self.write("recap", "summary", follows=["item"])
        self.assertTrue(self.is_open())
        self.write("recap", "summary", follows=["item"], closes=["item"])
        self.assertFalse(self.is_open())

    def test_a_removed_follower_reopens_the_item(self):
        self.write("item", "todo")
        self.write("later", "note", follows=["item"])
        self.assertFalse(self.is_open())
        next(Path(self.store).rglob("later.md")).unlink()
        self.assertTrue(self.is_open())

    def test_an_entry_never_closes_itself(self):
        self.write("item", "todo", follows=["item"], closes=["item"])
        self.assertTrue(self.is_open())

    def test_only_todos_and_pending_decisions_are_ever_open(self):
        self.write("a-note", "note")
        self.write("a-decision", "decision")
        self.assertEqual(
            self.open_ids({"a-note": "note", "a-decision": "decision",
                           "nameless": None}), set())

    def test_a_malformed_link_field_is_no_link(self):
        self.write("item", "todo")
        path = Path(self.store) / "memory" / "entries" / "2026" / "07"
        (path / "odd.md").write_text(
            "---\nid: odd\ntype: note\nfollows: item\ncloses: {item: 1}\n"
            "---\nbody\n")
        self.assertTrue(self.is_open())

    def test_many_items_give_the_same_answer_as_a_few(self):
        # Past _ID_NEEDLE_LIMIT the scan looks for the link field names
        # instead of the ids.
        count = memory_sink._ID_NEEDLE_LIMIT + 5
        items = {}
        for number in range(count):
            self.write(f"item-{number}", "todo")
            items[f"item-{number}"] = "todo"
            self.write(f"later-{number}",
                       "note" if number % 2 else "meeting",
                       follows=[f"item-{number}"])
        expected = {f"item-{n}" for n in range(count) if not n % 2}
        self.assertEqual(self.open_ids(items), expected)
        few = {key: items[key] for key in list(items)[:4]}
        self.assertEqual(self.open_ids(few), expected & set(few))

    def test_an_unreadable_store_raises(self):
        self.write("item", "todo")
        path = Path(self.store) / "memory" / "entries" / "2026" / "07"
        (path / "bad.md").write_text("---\nid: [unclosed\nfollows: [item]\n---\n")
        with self.assertRaises(yaml.YAMLError):
            self.open_ids({"item": "todo"})


SID = "slack:c1:1.0"
EXTRA = "mila-gcal:evt1_20260801t100000z"


class CaptureGuardTest(StoreCase):
    """`capture_guard` rules a and b read the same rule."""

    def test_a_hand_logged_todo_followed_only_by_a_meeting_is_still_open(self):
        # The store refreshes an open same-type todo in place (with a
        # warning), which the guard accepts: the plain id. Counted resolved,
        # the capture would move to the derived id beside a todo the store
        # still lists as open.
        self.write("hand-todo", "todo", [SID], tags=["manual"])
        self.write("meeting", "meeting", ["manual:m"], follows=["hand-todo"])
        self.assertEqual(
            memory_sink.capture_guard(self.store, SID, "todo"), (False, []))

    def test_a_hand_logged_todo_that_a_note_closed_still_moves_the_capture(
            self):
        self.write("hand-todo", "todo", [SID], tags=["manual"])
        self.write("done", "note", ["manual:n"], follows=["hand-todo"])
        self.assertEqual(
            memory_sink.capture_guard(self.store, SID, "todo"),
            (True, ["hand-todo"]))

    def test_an_open_item_wins_over_the_derived_id_already_in_use(self):
        # Rule b comes before rule c: the store's target is the open todo.
        self.write("todo", "todo", [SID])
        self.write("meeting", "meeting", ["manual:m"], follows=["todo"])
        self.write("auto", "note", [f"{SID}:auto"])
        self.assertEqual(
            memory_sink.capture_guard(self.store, SID, "decision"),
            (False, []))


class SimulatedTargetTest(StoreCase):
    """The two readers of `_simulated_target` predict the store's refusal for
    an item that only a meeting follows."""

    def test_an_extra_id_on_such_a_todo_is_not_linked(self):
        # Linked, the store would refuse the whole add: the extra id anchors
        # an open todo (test_mila_gcal_cli_contract runs the real CLI).
        self.write("hand-todo", "todo", [EXTRA], tags=["manual"])
        self.write("meeting", "meeting", ["manual:m"], follows=["hand-todo"])
        with mock.patch.object(memory_sink, "log"):
            kept = memory_sink.linkable_extra_source_ids(
                self.store, "mila:x", [EXTRA], "meeting")
        self.assertEqual(kept, [])

    def test_an_extra_id_on_a_closed_todo_is_linked(self):
        self.write("hand-todo", "todo", [EXTRA], tags=["manual"])
        self.write("done", "note", ["manual:n"], follows=["hand-todo"])
        with mock.patch.object(memory_sink, "log"):
            kept = memory_sink.linkable_extra_source_ids(
                self.store, "mila:x", [EXTRA], "meeting")
        self.assertEqual(kept, [EXTRA])

    def test_such_a_todo_is_not_the_entry_an_add_rewrites(self):
        # Its follows link stays: the store refuses the in-place rewrite of
        # an open todo that the add names, and the outcome re-add follows it.
        self.write("todo", "todo", [SID])
        self.write("meeting", "meeting", ["manual:m"], follows=["todo"])
        self.assertEqual(
            memory_sink._refreshed_entry_ids(self.store, [SID], "todo"),
            set())
        self.write("done", "note", ["manual:n"], follows=["todo"])
        self.assertEqual(
            memory_sink._refreshed_entry_ids(self.store, [SID], "todo"),
            {"todo"})


class OfferedOpenItemsTest(StoreCase):
    """The open items a Slack item may be judged a duplicate of."""

    PREFIX = "slack:c1:"

    def ids(self):
        return sorted(row["id"] for row in memory_sink.recent_entries_for_prefix(
            self.store, self.PREFIX, open_only=True, days=36500))

    def test_items_that_no_entry_closed_are_offered(self):
        self.write("after-a-meeting", "todo", [f"{self.PREFIX}1.0"])
        self.write("meeting", "meeting", ["manual:m"],
                   follows=["after-a-meeting"])
        self.write("in-a-recap", "todo", [f"{self.PREFIX}2.0"])
        self.write("recap", "summary", follows=["in-a-recap"])
        self.write("raised", "todo", [f"{self.PREFIX}3.0"])
        self.write("pending", "pending-decision", [f"{self.PREFIX}3.0:1"],
                   follows=["raised"])
        self.write("done", "todo", [f"{self.PREFIX}4.0"])
        self.write("note", "note", ["manual:n"], follows=["done"])
        self.write("dropped", "pending-decision", [f"{self.PREFIX}5.0"])
        self.write("standup", "meeting", ["manual:s"], follows=["dropped"],
                   drops=["dropped"])
        self.assertEqual(
            self.ids(), ["after-a-meeting", "in-a-recap", "pending", "raised"])


class OwnAnchorTest(StoreCase):
    """A `duplicate_of` verdict never pre-empts the settling of the item's
    own open todo."""

    def accepted(self, etype):
        meta = {memory_sink.RELATED_OPEN_KEY: [
            {"id": "sibling", "type": "todo", "date": DAY, "title": "t"}]}
        with mock.patch.object(memory_sink, "log"):
            return memory_sink._accepted_duplicate_of(
                {"duplicate_of": "sibling"}, meta, etype, True, False, "r",
                SID, self.store)

    def test_an_own_todo_followed_only_by_a_meeting_blocks_the_skip(self):
        # The store refuses this add and the sink logs the outcome as a new
        # entry that follows the todo; skipped, the todo would never close.
        self.write("own", "todo", [SID])
        self.write("meeting", "meeting", ["manual:m"], follows=["own"])
        self.assertIsNone(self.accepted("pending-decision"))

    def test_an_own_todo_that_a_note_closed_does_not_block_it(self):
        self.write("own", "todo", [SID])
        self.write("done", "note", ["manual:n"], follows=["own"])
        self.assertEqual(self.accepted("pending-decision"), "sibling")


CHAT_DAY = f"whatsapp:wac1-example:{DAY}"
DIGEST = "0123456789abcdef"
LATER = "fedcba9876543210"
THIRD = "c" * 16


class RoutingTest(unittest.TestCase):
    """A capture that continues a chain also follows the chain's todos that no
    entry closed, so a closing capture settles them in the store."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = FakeStore(self.tmp.name)
        memory_sink._slug_cache.clear()
        memory_sink._slug_cache[self.tmp.name] = set()
        self.routine = {"id": "r", "memory": {
            "store": self.tmp.name, "type": "note", "extract": True}}

    def capture(self, digest, etype, title, source_id=CHAT_DAY, item_id=None,
                date=DAY):
        item = {"id": item_id or f"{source_id}@{digest}",
                "source_id": source_id, "title": title, "date": date,
                "frontmatter": {}}
        extraction = {"worthy": True, "type": etype, "title": title,
                      "owner_attention": True, "people": [], "tags": ["x"],
                      "follows": [], "body": f"{title} {digest}"}
        with mock.patch.object(memory_sink, "_extract",
                               return_value=extraction), \
                mock.patch.object(memory_sink, "_cli",
                                  side_effect=self.store.cli), \
                mock.patch.object(
                    memory_sink, "_authenticated_identity",
                    return_value={"email": None, "person": None,
                                  "safe": False}), \
                mock.patch.object(memory_sink.subprocess, "run",
                                  return_value=FakeResult()), \
                mock.patch.object(memory_sink, "log") as self.log:
            return memory_sink.capture(self.routine, item, "s")

    def entry(self, entry_id):
        return next(e for e in self.store.entries() if e["id"] == entry_id)

    def is_open(self, entry_id):
        entries = self.store.entries()
        return FakeStore.is_open(
            next(e for e in entries if e["id"] == entry_id), entries)

    def ids(self):
        return sorted(e["id"] for e in self.store.entries())

    # --- Slack: each reply is its own entry ------------------------------

    SLACK = "slack:c1:1.0"

    def slack(self, ts, etype, title):
        return self.capture("x", etype, title, source_id=self.SLACK,
                            item_id=f"{self.SLACK}@{ts}")

    def test_a_reply_after_a_meeting_entry_still_settles_the_todo(self):
        todo = self.slack("1.0", "todo", "Pay invoice")["memory_entry_id"]
        self.store.seed("hand-meeting", "meeting", ["manual:m"],
                        follows=[todo], tags=["manual"])
        self.assertTrue(self.is_open(todo))  # a meeting closes nothing
        reply = self.slack("2.5", "note", "Invoice paid")
        self.assertEqual(reply["memory"], "created")
        self.assertEqual(reply["memory_source_id"], f"{self.SLACK}:2.5")
        # the chain's leaf, and the todo itself: that link closes it
        self.assertEqual(self.entry(reply["memory_entry_id"])["follows"],
                         ["hand-meeting", todo])
        self.assertFalse(self.is_open(todo))
        self.assertEqual(len(self.store.calls), 2)  # no refusal on the way
        logged = " ".join(str(c.args[0]) for c in self.log.call_args_list)
        self.assertIn(f"also following {todo} (still open", logged)

    def test_a_reply_of_a_type_that_closes_nothing_leaves_the_todo_open(self):
        todo = self.slack("1.0", "todo", "Pay invoice")["memory_entry_id"]
        self.store.seed("hand-meeting", "meeting", ["manual:m"],
                        follows=[todo], tags=["manual"])
        reply = self.slack("2.5", "incident", "Payment system down")
        self.assertEqual(sorted(self.entry(reply["memory_entry_id"])["follows"]),
                         sorted(["hand-meeting", todo]))
        self.assertTrue(self.is_open(todo))
        # the next reply still follows it, and a note closes it
        done = self.slack("3.5", "note", "Invoice paid")
        self.assertIn(todo, self.entry(done["memory_entry_id"])["follows"])
        self.assertFalse(self.is_open(todo))

    def test_once_closed_the_todo_is_not_followed_again(self):
        todo = self.slack("1.0", "todo", "Pay invoice")["memory_entry_id"]
        outcome = self.slack("2.5", "note", "Invoice paid")["memory_entry_id"]
        self.assertFalse(self.is_open(todo))
        reply = self.slack("3.5", "note", "Receipt sent")
        self.assertEqual(self.entry(reply["memory_entry_id"])["follows"],
                         [outcome])
        self.assertEqual(
            memory_sink._resolved_chat_day(self.tmp.name, self.SLACK)["open"],
            [])

    # --- WhatsApp: one outcome entry per day ---------------------------------

    def day_with_a_meeting_outcome(self):
        todo = self.capture("a" * 16, "todo", "Pay invoice")["memory_entry_id"]
        outcome = self.capture(DIGEST, "meeting", "Call about the invoice")
        self.assertEqual(outcome["memory_source_id"], f"{CHAT_DAY}:{DIGEST}")
        self.assertTrue(self.is_open(todo))
        return todo, outcome["memory_entry_id"]

    def test_the_day_stays_one_entry_while_the_todo_is_open(self):
        todo, outcome = self.day_with_a_meeting_outcome()
        again = self.capture(LATER, "meeting", "Call about the invoice, part 2")
        self.assertEqual(again["memory"], "updated")
        self.assertEqual(again["memory_entry_id"], outcome)
        self.assertEqual(self.ids(), sorted([todo, outcome]))
        self.assertTrue(self.is_open(todo))
        self.assertEqual(self.entry(todo)["title"], "Pay invoice")

    def test_a_closing_capture_of_the_day_settles_the_todo(self):
        todo, outcome = self.day_with_a_meeting_outcome()
        done = self.capture(LATER, "note", "Invoice paid")
        self.assertEqual(done["memory"], "created")  # a sibling of the meeting
        self.assertEqual(done["memory_source_id"], f"{CHAT_DAY}:{DIGEST}")
        self.assertEqual(self.entry(done["memory_entry_id"])["follows"], [todo])
        self.assertFalse(self.is_open(todo))
        self.assertEqual(self.entry(outcome)["type"], "meeting")
        # and the next version refreshes that note: nothing piles up
        again = self.capture(THIRD, "note", "Invoice paid, receipt sent")
        self.assertEqual(again["memory_entry_id"], done["memory_entry_id"])
        self.assertEqual(len(self.ids()), 3)

    def test_a_pending_decision_raised_from_the_todo_then_decided(self):
        todo = self.capture("a" * 16, "todo", "Pay invoice")["memory_entry_id"]
        pending = self.capture(
            DIGEST, "pending-decision", "Which account pays")["memory_entry_id"]
        self.assertTrue(self.is_open(todo))
        self.assertTrue(self.is_open(pending))
        decided = self.capture(LATER, "decision", "The main account pays")
        self.assertEqual(decided["memory"], "created")
        self.assertEqual(sorted(self.entry(decided["memory_entry_id"])["follows"]),
                         sorted([todo, pending]))
        self.assertFalse(self.is_open(todo))
        self.assertFalse(self.is_open(pending))
        self.assertEqual(self.entry(todo)["title"], "Pay invoice")

    def test_a_todo_dated_after_the_item_is_not_followed(self):
        # The store refuses a follows target newer than the entry. (Only a
        # hand edit dates a follower before the todo it follows.)
        self.store.seed("late-todo", "todo", [CHAT_DAY], date="2026-07-29")
        self.store.seed("hand-meeting", "meeting", ["manual:m"],
                        follows=["late-todo"], date="2026-07-26")
        found = memory_sink._resolved_chat_day(
            self.tmp.name, CHAT_DAY, item_date=DAY)
        self.assertEqual(found["open"], ["late-todo"])
        routed = memory_sink._route_to_outcome(
            self.tmp.name, {"id": f"{CHAT_DAY}@{DIGEST}", "date": DAY},
            CHAT_DAY)
        self.assertEqual(
            routed, (f"{CHAT_DAY}:{DIGEST}", "hand-meeting", True, ()))

    def test_an_open_item_that_carries_the_routed_id_is_not_named(self):
        # Naming it would turn the store's in-place refresh into a refusal.
        self.store.seed("todo", "todo", [CHAT_DAY], date="2026-07-20")
        self.store.seed("pending", "pending-decision", [f"{CHAT_DAY}:{DIGEST}"],
                        follows=["todo"])
        self.store.seed("meeting", "meeting", [f"{CHAT_DAY}:{DIGEST}"],
                        follows=["pending"])
        found = memory_sink._resolved_chat_day(self.tmp.name, CHAT_DAY)
        self.assertEqual(found["open"], ["todo", "pending"])
        routed = memory_sink._route_to_outcome(
            self.tmp.name, {"id": f"{CHAT_DAY}@{LATER}", "date": DAY},
            CHAT_DAY)
        self.assertEqual(routed, (f"{CHAT_DAY}:{DIGEST}", None, False, ("todo",)))

    def test_a_leaf_is_never_listed_as_open(self):
        # An open leaf is the store's to guard: it refuses an add that would
        # rewrite it, and the outcome re-add follows it.
        self.store.seed("todo", "todo", [CHAT_DAY], date="2026-07-20")
        self.store.seed("next", "todo", [f"{CHAT_DAY}:{DIGEST}"],
                        follows=["todo"])
        found = memory_sink._resolved_chat_day(self.tmp.name, CHAT_DAY)
        self.assertEqual((found["leaf"], found["open"]), ("next", []))

    def test_an_explicit_outcome_without_follows_starts_the_chain(self):
        self.store.seed("todo", "todo", [CHAT_DAY], date="2026-07-20")
        self.store.write({
            "id": "hand-drop", "date": DAY, "type": "meeting", "title": "t",
            "people": [], "teams": [], "tags": ["manual"],
            "source_ids": ["manual:d"], "drops": ["todo"]}, "body")
        found = memory_sink._resolved_chat_day(self.tmp.name, CHAT_DAY)
        self.assertEqual((found["todo"], found["leaf"], found["open"]),
                         ("todo", "hand-drop", []))

    def test_the_owners_follow_up_reminder_is_never_followed(self):
        thread = "gmail:a1b2c3d4e5f60718"
        self.store.seed("todo", "todo", [thread], date="2026-07-20")
        self.store.seed("meeting", "meeting", ["manual:m"], follows=["todo"])
        self.store.seed("reminder", "todo", [f"{thread}:followup-open"],
                        follows=["meeting"])
        self.store.seed("call", "meeting", ["manual:c"], follows=["reminder"])
        found = memory_sink._resolved_chat_day(self.tmp.name, thread)
        self.assertEqual(found["open"], ["todo"])


class GoogleTasksResolvedTest(StoreCase):
    """The Google Tasks sync completes a task only for a todo the store
    counts resolved."""

    def resolved(self, entry_id="item"):
        return google_tasks_sync._load_memory_entries(self.store)[
            entry_id]["resolved"]

    def test_a_todo_followed_only_by_a_meeting_is_not_resolved(self):
        self.write("item", "todo")
        self.write("meeting", "meeting", follows=["item"])
        self.assertFalse(self.resolved())

    def test_a_note_or_a_stated_outcome_resolves_it(self):
        self.write("item", "todo")
        self.write("done", "note", follows=["item"])
        self.assertTrue(self.resolved())
        self.write("other", "todo")
        self.write("standup", "meeting", follows=["other"], drops=["other"])
        self.assertTrue(self.resolved("other"))

    def test_a_closer_in_a_shared_graph_resolves_it(self):
        self.write("item", "todo")
        self.write("done", "note", follows=["item"], graph="team")
        self.assertTrue(self.resolved())

    def test_an_entry_of_another_type_is_judged_as_a_todo(self):
        # The sync may turn it back into a todo (`reclassify_non_todo`).
        self.write("item", "note")
        self.assertFalse(self.resolved())
        self.write("done", "note", follows=["item"])
        self.assertTrue(self.resolved())

    def test_an_unreadable_shared_graph_is_an_error_not_an_open_todo(self):
        self.write("item", "todo")
        folder = Path(self.store) / "memory-graphs" / "team" / "entries"
        folder.mkdir(parents=True)
        (folder / "bad.md").write_text("---\nid: [unclosed\nfollows: [item]\n---\n")
        with self.assertRaises(RuntimeError):
            google_tasks_sync._load_memory_entries(self.store)


class PersonBriefOpenThreadsTest(StoreCase):
    """A person brief names a thread as open exactly when the store does."""

    def open_threads(self):
        routine = {"id": "r", "memory": {"store": self.store}}
        entries = [
            person_briefs._read_entry(
                self.store, str(path.relative_to(self.store)))
            for path in sorted(Path(self.store).rglob("*.md"))
            if "alex-example" in path.read_text()]
        with mock.patch.object(person_briefs, "log") as self.log:
            facts = person_briefs._facts_from_store(
                entries, "alex-example", routine, "person-brief", self.store)
        return sorted(e["id"] for e in facts["open_threads"])

    def about_alex(self, entry_id, etype, **links):
        self.write(entry_id, etype, tags=["alex-example"], **links)

    def test_a_meeting_about_the_person_does_not_close_their_todo(self):
        self.about_alex("ask", "todo")
        self.about_alex("sync", "meeting", follows=["ask"])
        self.assertEqual(self.open_threads(), ["ask"])

    def test_a_closer_that_is_not_about_the_person_still_closes_it(self):
        self.about_alex("ask", "todo")
        self.write("done", "note", follows=["ask"])
        self.about_alex("other", "pending-decision")
        self.write("standup", "meeting", drops=["other"])
        self.assertEqual(self.open_threads(), [])

    def test_an_unreadable_store_names_no_open_thread(self):
        self.about_alex("ask", "todo")
        folder = Path(self.store) / "memory-graphs" / "team" / "entries"
        folder.mkdir(parents=True)
        (folder / "bad.md").write_text("---\nid: [unclosed\nfollows: [ask]\n---\n")
        self.assertEqual(self.open_threads(), [])
        self.assertIn("could not read the store",
                      str(self.log.call_args_list[-1].args[0]))


if __name__ == "__main__":
    unittest.main()
