"""Contract test: the outcome path agrees with the real store CLI.

`memory_sink` re-adds a chat-day's outcome after the store refuses to rewrite
an open todo, routes later captures of a settled chat-day to the outcome, and
parks only the store's NAMED refusals. This runs the real CLI against a
scratch store to pin the texts and behaviours that code depends on.

Optional, like test_mila_gcal_cli_contract (whose harness it reuses): skipped
unless a sibling checkout of the store repo (with node_modules), Node 20+ and
npx are available. The store code is copied to a scratch directory, so the
real store is never written. CI has no sibling store checkout, so CI always
skips this test: a green CI run does not mean the contract passed.
"""
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from test_mila_gcal_cli_contract import (
    SKIP_REASON, STORE_REPO, _entry_count, _git_status)
from workspace_daemon import memory_sink

CHAT_DAY = "whatsapp:wac1-example:2026-07-27"
TODO = "2026-07-20-open-todo"
DIGEST = "0123456789abcdef"
LATER = "fedcba9876543210"


class FakeResult:
    def __init__(self, out):
        self.stdout, self.stderr, self.returncode = "", out, 1


@unittest.skipIf(SKIP_REASON, SKIP_REASON or "")
class OutcomeCliContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        shutil.copytree(STORE_REPO / "src", cls.root / "src")
        for name in ("package.json", "tsconfig.json"):
            shutil.copy2(STORE_REPO / name, cls.root / name)
        (cls.root / "node_modules").symlink_to(STORE_REPO / "node_modules")
        patch = mock.patch.dict(os.environ, {
            "MEMORY_EMBEDDINGS": "fake", "MEMORY_QUIET": "1"})
        patch.start()
        cls.addClassCleanup(patch.stop)

    def setUp(self):
        before = (_entry_count(STORE_REPO), _git_status(STORE_REPO))
        self.addCleanup(lambda: self.assertEqual(
            (_entry_count(STORE_REPO), _git_status(STORE_REPO)), before,
            "the real store was modified"))
        for name in ("memory", ".index"):
            shutil.rmtree(self.root / name, ignore_errors=True)
        (self.root / "memory" / "entries" / "2026" / "07").mkdir(parents=True)

    def seed(self, name, etype, source_ids, date="2026-07-20", follows=()):
        front = {
            "id": name, "date": date, "type": etype, "title": f"Seeded {name}",
            "people": [], "teams": [], "tags": ["auto-captured"],
            "source_ids": list(source_ids)}
        if follows:
            front["follows"] = list(follows)
        (self.root / "memory" / "entries" / "2026" / "07"
         / f"{name}.md").write_text(
            f"---\n{yaml.safe_dump(front)}---\n\nBody of {name}, kumquat.\n")

    def add(self, *args):
        result = memory_sink._cli(
            self.root, ["add", "--body", "Unrelated words about wombats.",
                        *args], timeout=180)
        return result, (result.stdout or "") + (result.stderr or "")

    def add_args(self, etype, title, sids, date="2026-07-27", extra=()):
        return ["--type", etype, "--title", title, "--date", date,
                "--source-ids", sids, *extra]

    def test_open_todo_refusal_then_outcome_re_add_with_its_own_id(self):
        self.seed(TODO, "todo", [CHAT_DAY])
        args = ["add", *self.add_args("note", "Invoice paid", CHAT_DAY)]
        result, out = self.add(*args[1:])
        self.assertNotEqual(result.returncode, 0, out)
        item = {"id": f"{CHAT_DAY}@{DIGEST}"}
        retry = memory_sink._open_todo_outcome_retry(
            args, result, item, CHAT_DAY)
        self.assertIsNotNone(retry, out)
        retry_args, outcome_sid, todo_id = retry
        self.assertEqual((outcome_sid, todo_id),
                         (f"{CHAT_DAY}:{DIGEST}", TODO))
        result, out = self.add(*retry_args[1:])
        self.assertEqual(result.returncode, 0, out)
        entry_id = retry_args[retry_args.index("--id") + 1]
        self.assertIn(f"✓ created {entry_id}", out)
        self.assertNotEqual(entry_id, TODO)
        # The todo is now resolved; the outcome is findable in the store.
        found = memory_sink._resolved_chat_day(str(self.root), CHAT_DAY)
        self.assertEqual(found["todo"], TODO)
        self.assertEqual(found["leaf"], entry_id)
        self.assertEqual(found["leaf_sid"], f"{CHAT_DAY}:{DIGEST}")

    def test_a_settled_todo_is_refreshed_in_place_so_routing_is_needed(self):
        self.seed(TODO, "todo", [CHAT_DAY])
        self.seed("2026-07-27-outcome", "note", [f"{CHAT_DAY}:{DIGEST}"],
                  date="2026-07-27", follows=[TODO])
        # The hazard: a same-type add under the chat-day id rewrites the
        # (resolved) todo.
        result, out = self.add(*self.add_args("todo", "Pay more", CHAT_DAY))
        self.assertEqual(result.returncode, 0, out)
        self.assertIn(f"↻ matches existing {TODO} via {CHAT_DAY}", out)
        # Routed under the outcome's id, the same capture touches the
        # outcome only.
        self.seed(TODO, "todo", [CHAT_DAY])
        found = memory_sink._route_to_outcome(
            str(self.root), {"id": f"{CHAT_DAY}@{DIGEST}"}, CHAT_DAY)
        self.assertEqual(found, (f"{CHAT_DAY}:{DIGEST}", None, False, ()))
        result, out = self.add(*self.add_args(
            "note", "Invoice paid and receipt sent", found[0],
            extra=["--follows", TODO]))
        self.assertEqual(result.returncode, 0, out)
        self.assertIn("↻ matches existing 2026-07-27-outcome via", out)
        text = (self.root / "memory" / "entries" / "2026" / "07"
                / f"{TODO}.md").read_text()
        self.assertIn(f"Seeded {TODO}", text)

    def store_open(self):
        """Ids the real store lists as open (`memory open` reads the index)."""
        for args in (["index"], ["open", "--format", "json",
                                 "--limit", "10000"]):
            result = memory_sink._cli(self.root, args, timeout=300)
            self.assertEqual(result.returncode, 0, result.stderr)
        return {row["id"] for row in json.loads(result.stdout)["items"]}

    def test_a_todo_that_only_a_meeting_follows_is_closed_by_the_routed_outcome(
            self):
        # The day's outcome entry is a meeting: it follows the todo without
        # closing it, so the store still refuses another type under the
        # chat-day id.
        outcome = "2026-07-27-call"
        self.seed(TODO, "todo", [CHAT_DAY])
        self.seed(outcome, "meeting", [f"{CHAT_DAY}:{DIGEST}"],
                  date="2026-07-27", follows=[TODO])
        self.assertEqual(self.store_open(), {TODO})
        result, out = self.add(*self.add_args("note", "Invoice paid", CHAT_DAY))
        self.assertNotEqual(result.returncode, 0, out)
        self.assertIn(f"already anchors the open todo {TODO}", out)
        # Routed, the capture continues the day's entry and names the todo,
        # so a closing type settles it. The store splits the note off beside
        # the meeting (another type is never rewritten in place).
        routed = memory_sink._route_to_outcome(
            str(self.root), {"id": f"{CHAT_DAY}@{LATER}",
                             "date": "2026-07-27"}, CHAT_DAY)
        self.assertEqual(
            routed, (f"{CHAT_DAY}:{DIGEST}", None, False, (TODO,)))
        result, out = self.add(*self.add_args(
            "note", "Invoice paid", routed[0],
            extra=["--follows", ",".join(routed[3])]))
        self.assertEqual(result.returncode, 0, out)
        self.assertIn("✓ created", out)
        self.assertEqual(self.store_open(), set())
        self.assertEqual(
            memory_sink.open_item_ids(str(self.root), {TODO: "todo"}), set())
        self.assertIn("type: meeting", (
            self.root / "memory" / "entries" / "2026" / "07"
            / f"{outcome}.md").read_text())

    def test_a_same_type_capture_of_that_day_refreshes_the_meeting_entry(self):
        # The todo stays open in the store (a meeting closes nothing), and
        # the day stays one entry: the add names the todo and is not refused.
        outcome = "2026-07-27-call"
        self.seed(TODO, "todo", [CHAT_DAY])
        self.seed(outcome, "meeting", [f"{CHAT_DAY}:{DIGEST}"],
                  date="2026-07-27", follows=[TODO])
        result, out = self.add(*self.add_args(
            "meeting", "Call about the invoice", f"{CHAT_DAY}:{DIGEST}",
            extra=["--follows", TODO]))
        self.assertEqual(result.returncode, 0, out)
        self.assertIn(f"↻ matches existing {outcome} via", out)
        self.assertEqual(self.store_open(), {TODO})
        self.assertEqual(
            memory_sink.open_item_ids(str(self.root), {TODO: "todo"}), {TODO})

    def test_a_reply_captured_again_names_only_the_open_todos_above_it(self):
        # root (todo) <- first (meeting) <- second (todo) <- third (meeting):
        # both todos are open, but `second` follows `first`.
        thread = "slack:c1:1.0"
        self.seed("root", "todo", [thread])
        self.seed("first", "meeting", [f"{thread}:2.5"], date="2026-07-27",
                  follows=["root"])
        self.seed("second", "todo", [f"{thread}:3.5"], date="2026-07-27",
                  follows=["first"])
        self.seed("third", "meeting", [f"{thread}:4.5"], date="2026-07-27",
                  follows=["second"])
        self.assertEqual(self.store_open(), {"root", "second"})
        # The hazard: the store refuses a link from `first` to an entry
        # that follows it, and the sink parks a capture so refused.
        result, out = self.add(*self.add_args(
            "meeting", "Kickoff, with the notes", f"{thread}:2.5",
            extra=["--follows", "root,second"]))
        self.assertNotEqual(result.returncode, 0, out)
        self.assertEqual(memory_sink._deterministic_refusal(out),
                         "follows_loop", out)
        # Reply 2.5 captured again: only `root` is above its entry.
        routed = memory_sink._route_to_outcome(
            str(self.root), {"id": f"{thread}@2.5", "date": "2026-07-27"},
            thread)
        self.assertEqual(routed, (f"{thread}:2.5", None, False, ("root",)))
        result, out = self.add(*self.add_args(
            "meeting", "Kickoff, with the notes", routed[0],
            extra=["--follows", ",".join(routed[3])]))
        self.assertEqual(result.returncode, 0, out)
        self.assertIn("↻ matches existing first via", out)
        self.assertEqual(self.store_open(), {"root", "second"})
        # A middle reply captured again: `root` and `second` are above it.
        routed = memory_sink._route_to_outcome(
            str(self.root), {"id": f"{thread}@4.5", "date": "2026-07-27"},
            thread)
        self.assertEqual(
            routed, (f"{thread}:4.5", None, False, ("root", "second")))
        result, out = self.add(*self.add_args(
            "meeting", "Review, with the notes", routed[0],
            extra=["--follows", ",".join(routed[3])]))
        self.assertEqual(result.returncode, 0, out)
        self.assertIn("↻ matches existing third via", out)
        # A new reply follows the leaf and both todos, and closes them.
        routed = memory_sink._route_to_outcome(
            str(self.root), {"id": f"{thread}@5.5", "date": "2026-07-27"},
            thread)
        self.assertEqual(
            routed, (f"{thread}:5.5", "third", True, ("root", "second")))
        result, out = self.add(*self.add_args(
            "note", "All of it is done", routed[0],
            extra=["--follows", ",".join([routed[1], *routed[3]])]))
        self.assertEqual(result.returncode, 0, out)
        self.assertIn("✓ created", out)
        self.assertEqual(self.store_open(), set())

    def test_follows_validation_refusals_are_the_named_ones(self):
        self.seed(TODO, "todo", [CHAT_DAY], date="2026-07-30")
        result, out = self.add(*self.add_args(
            "note", "Outcome", f"{CHAT_DAY}:{DIGEST}",
            extra=["--follows", TODO]))
        self.assertNotEqual(result.returncode, 0, out)
        self.assertEqual(memory_sink._deterministic_refusal(out),
                         "follows_newer", out)
        result, out = self.add(*self.add_args(
            "note", "Outcome", f"{CHAT_DAY}:{DIGEST}",
            extra=["--id", "2026-07-27-self", "--follows", "2026-07-27-self"]))
        self.assertEqual(memory_sink._deterministic_refusal(out),
                         "follows_self", out)

    def test_missing_follows_target_is_a_named_refusal(self):
        result, out = self.add(*self.add_args(
            "note", "Outcome", f"{CHAT_DAY}:{DIGEST}",
            extra=["--follows", "2026-07-01-gone"]))
        self.assertNotEqual(result.returncode, 0, out)
        self.assertEqual(memory_sink._deterministic_refusal(out),
                         "follows_missing", out)

    def test_follows_loop_refusal_is_named(self):
        self.seed("2026-07-25-b", "note", ["manual:b"], date="2026-07-25")
        self.seed("2026-07-20-a", "note", ["manual:a"], date="2026-07-20",
                  follows=["2026-07-25-b"])
        result, out = self.add(
            "--update", "2026-07-25-b", "--title", "B again",
            "--follows", "2026-07-20-a")
        self.assertNotEqual(result.returncode, 0, out)
        self.assertEqual(memory_sink._deterministic_refusal(out),
                         "follows_loop", out)

    def test_a_taken_id_is_not_a_named_refusal(self):
        self.seed(TODO, "todo", [CHAT_DAY])
        result, out = self.add(*self.add_args(
            "note", "Outcome", f"{CHAT_DAY}:{DIGEST}", extra=["--id", TODO]))
        self.assertNotEqual(result.returncode, 0, out)
        self.assertIn("already exists", out)
        self.assertIsNone(memory_sink._deterministic_refusal(out))


if __name__ == "__main__":
    unittest.main()
