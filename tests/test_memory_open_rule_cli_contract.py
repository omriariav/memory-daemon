"""Contract test: the daemon and the real store CLI agree on which items are open.

`memory_sink.open_item_ids` is the daemon's copy of the store's rule for an
open todo / pending decision (src/chains.ts there). This seeds a scratch
store, asks the real CLI (`memory open`) which items are open, and checks
that the daemon gives the same answer: for a todo followed by an entry that
does not close it and one followed by an entry that does, and for every
follower type, every explicit outcome field, a chain of two, mixed
followers, a follower in a shared graph and a summary.

The two drifted apart once without a failing test: the store narrowed its
rule to a direct closer while the daemon kept counting any follower. A store
checkout whose rule differs from the daemon's fails here.

Optional, like tests/test_mila_gcal_cli_contract.py (whose harness it
reuses): skipped unless a checkout of the store repo with node_modules (a
sibling of this repo, or the directory named by $MEMORY_DAEMON_STORE_REPO),
Node 20+ and npx are available. The store code is copied to a scratch
directory, so the real store is never written. CI has no store checkout, so
CI always skips this test: a green CI run does not mean the contract passed.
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
from workspace_daemon import google_tasks_sync, memory_sink

OPEN_TYPES = ("todo", "pending-decision")
# every entry type of the store (src/schema.ts MEMORY_TYPES)
TYPES = ("event", "decision", "todo", "pending-decision", "1on1", "hiring",
         "incident", "achievement", "feedback", "meeting", "note", "summary")
FIELDS = ("closes", "drops", "replaces")
CHANNEL = "slack:c1:"


@unittest.skipIf(SKIP_REASON, SKIP_REASON or "")
class OpenRuleContractTest(unittest.TestCase):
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
        for name in ("memory", "memory-graphs", ".index"):
            shutil.rmtree(self.root / name, ignore_errors=True)
        (self.root / "memory" / "entries").mkdir(parents=True)
        self.items = {}
        self.day = 0

    def seed(self, entry_id, etype, graph=None, **links):
        """One entry file, dated after every entry seeded before it. A
        summary goes under `summaries/`, where the store keeps them."""
        self.day += 1
        base = self.root / (f"memory-graphs/{graph}" if graph else "memory")
        folder = base / ("summaries" if etype == "summary"
                         else "entries/2026/08")
        folder.mkdir(parents=True, exist_ok=True)
        front = {
            "id": entry_id,
            "date": f"2026-{8 + self.day // 28:02d}-{1 + self.day % 28:02d}",
            "type": etype, "title": f"Seeded {entry_id}", "people": [],
            "teams": [], "tags": ["manual"],
            "source_ids": [f"{CHANNEL}{self.day}.0"]}
        front.update({key: list(value) for key, value in links.items()})
        (folder / f"{entry_id}.md").write_text(
            f"---\n{yaml.safe_dump(front)}---\n\n"
            f"Notes about the {entry_id} topic, zebra {entry_id}.\n")
        if etype in OPEN_TYPES:
            self.items[entry_id] = etype

    def cli(self, *args):
        result = memory_sink._cli(self.root, list(args), timeout=300)
        self.assertEqual(
            result.returncode, 0,
            f"{args[0]} failed: {(result.stdout or '') + (result.stderr or '')}")
        return result.stdout

    def store_open(self):
        """Ids the real store lists as open (`memory open` reads the index)."""
        self.cli("index")
        report = json.loads(self.cli(
            "open", "--format", "json", "--limit", "10000"))
        self.assertEqual(report["total"], report["shown"])
        return {row["id"] for row in report["items"]}

    def daemon_open(self):
        return memory_sink.open_item_ids(str(self.root), self.items)

    def test_a_follower_that_does_not_close_and_one_that_does(self):
        self.seed("kept-open", "todo")
        self.seed("standup", "meeting", follows=["kept-open"])
        self.seed("settled", "todo")
        self.seed("done", "note", follows=["settled"])
        store = self.store_open()
        self.assertEqual(store, {"kept-open"})
        self.assertEqual(self.daemon_open(), store)
        # every reader of the rule gives the store's answer too
        offered = memory_sink.recent_entries_for_prefix(
            str(self.root), CHANNEL, open_only=True, days=36500)
        self.assertEqual({row["id"] for row in offered}, store)
        tasks = google_tasks_sync._load_memory_entries(self.root)
        self.assertEqual(
            {key for key in self.items if not tasks[key]["resolved"]}, store)

    def test_every_follower_type_field_and_shape(self):
        expected_open = set()
        for item_type in OPEN_TYPES:
            for kind in TYPES:
                item = f"{item_type}-then-{kind}"
                self.seed(item, item_type)
                self.seed(f"{item}-follower", kind, follows=[item])
            for field in FIELDS:
                for kind in ("meeting", "summary"):
                    item = f"{item_type}-{field}-by-{kind}"
                    self.seed(item, item_type)
                    self.seed(f"{item}-follower", kind, follows=[item],
                              **{field: [item]})
            # an explicit field without the matching follows (a hand edit)
            self.seed(f"{item_type}-hand-dropped", item_type)
            self.seed(f"{item_type}-hand-dropper", "meeting",
                      drops=[f"{item_type}-hand-dropped"])
            # a follower that states outcomes closes only what it names
            self.seed(f"{item_type}-named", item_type)
            self.seed(f"{item_type}-unnamed", item_type)
            self.seed(f"{item_type}-stating", "note",
                      follows=[f"{item_type}-named", f"{item_type}-unnamed"],
                      closes=[f"{item_type}-named"])
            expected_open.add(f"{item_type}-unnamed")
            # a chain of two: the closer is reached only through a meeting
            self.seed(f"{item_type}-far", item_type)
            self.seed(f"{item_type}-far-meeting", "meeting",
                      follows=[f"{item_type}-far"])
            self.seed(f"{item_type}-far-decision", "decision",
                      follows=[f"{item_type}-far-meeting"])
            expected_open.add(f"{item_type}-far")
            # a closer that was itself closed later still counts
            self.seed(f"{item_type}-replaced", item_type)
            self.seed(f"{item_type}-successor", "todo",
                      follows=[f"{item_type}-replaced"])
            self.seed(f"{item_type}-successor-done", "note",
                      follows=[f"{item_type}-successor"])
            # mixed followers: one closer among them is enough
            self.seed(f"{item_type}-mixed", item_type)
            self.seed(f"{item_type}-mixed-meeting", "meeting",
                      follows=[f"{item_type}-mixed"])
            self.seed(f"{item_type}-mixed-win", "achievement",
                      follows=[f"{item_type}-mixed"])
            self.seed(f"{item_type}-talked", item_type)
            self.seed(f"{item_type}-talked-meeting", "meeting",
                      follows=[f"{item_type}-talked"])
            self.seed(f"{item_type}-talked-1on1", "1on1",
                      follows=[f"{item_type}-talked"])
            expected_open.add(f"{item_type}-talked")
            # followers that live only in a shared graph
            self.seed(f"{item_type}-shared-closer", item_type)
            self.seed(f"{item_type}-shared-note", "note", graph="team",
                      follows=[f"{item_type}-shared-closer"])
            self.seed(f"{item_type}-shared-talk", item_type)
            self.seed(f"{item_type}-shared-meeting", "meeting", graph="team",
                      follows=[f"{item_type}-shared-talk"])
            expected_open.add(f"{item_type}-shared-talk")
            # nothing links to it; a follows target no entry carries
            self.seed(f"{item_type}-alone", item_type)
            self.seed(f"{item_type}-dangling", "note",
                      follows=[f"{item_type}-gone"])
            expected_open.add(f"{item_type}-alone")
        store = self.store_open()
        daemon = self.daemon_open()
        self.assertEqual(
            sorted(daemon ^ store), [],
            "the daemon and the store disagree on these items")
        # The shapes above, so that two wrong answers cannot agree.
        self.assertLessEqual(expected_open, store)
        for item_type in OPEN_TYPES:
            for name in ("hand-dropped", "named", "replaced", "mixed",
                         "shared-closer"):
                self.assertNotIn(f"{item_type}-{name}", store)
            for field in FIELDS:
                self.assertNotIn(f"{item_type}-{field}-by-meeting", store)
                self.assertNotIn(f"{item_type}-{field}-by-summary", store)
        self.assertIn("todo-then-meeting", store)
        self.assertIn("todo-then-summary", store)
        self.assertIn("todo-then-pending-decision", store)
        self.assertNotIn("todo-then-note", store)
        self.assertNotIn("pending-decision-then-pending-decision", store)


if __name__ == "__main__":
    unittest.main()
