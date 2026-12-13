"""Contract test: `meeting_merge.merge_into_entry` agrees with the real store CLI.

The merge relies on `add --update <id>`: the title and body are replaced by
what is passed (so the merge passes the whole existing body plus the new
section), people, tags and source ids are merged, and the date and the type
stay. This runs the real CLI against a scratch store and reads the entry back.

Optional, like tests/test_mila_gcal_cli_contract.py: skipped unless a checkout
of the store repo with node_modules (a sibling of this repo, or the directory
named by $MEMORY_DAEMON_STORE_REPO), Node 20+ and npx are available. The store
code is COPIED into a scratch directory (only node_modules is symlinked), so
the real store is never written; the test asserts its entry count and the git
state are unchanged. CI has no store checkout, so CI always skips this test: a
green CI run does not mean the contract passed.
"""
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from workspace_daemon import meeting_merge, memory_sink
from test_mila_gcal_cli_contract import (
    STORE_REPO as SIBLING, _entry_count, _git_status, _node_major,
)


def _store_repo():
    named = os.environ.get("MEMORY_DAEMON_STORE_REPO")
    for path in ([Path(named)] if named else []) + (
            [SIBLING] if SIBLING else []):
        try:
            if ((path / "src" / "cli.ts").is_file()
                    and (path / "node_modules" / "tsx").is_dir()
                    and '"name": "personal-memory"' in (
                        path / "package.json").read_text(encoding="utf-8")):
                return path
        except OSError:
            continue
    return None


STORE_REPO = _store_repo()
SKIP = ("store repo (with node_modules) not found"
        if STORE_REPO is None else
        "node 20+ and npx are required" if _node_major() < 20 else None)
OLD_BODY = "Launch is on the 15th.\n- Ann sends the deck.\n"


@unittest.skipIf(SKIP, SKIP or "")
class MergeContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name) / "store"
        cls.root.mkdir()
        cls.base = Path(tmp.name) / "base"
        cls.base.mkdir()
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
        shutil.rmtree(self.base / "state", ignore_errors=True)
        directory = self.root / "memory" / "entries" / "2026" / "12"
        directory.mkdir(parents=True)
        front = {"id": "mila-entry", "date": "2026-12-03", "type": "meeting",
                 "title": "Weekly planning", "people": ["ann"], "teams": [],
                 "tags": ["auto-captured"],
                 "source_ids": ["mila:X", "mila-gcal:ev1"]}
        (directory / "mila-entry.md").write_text(
            f"---\n{yaml.safe_dump(front)}---\n\n{OLD_BODY}")
        patches = [mock.patch.object(memory_sink, "_commit_store"),
                   mock.patch.object(meeting_merge, "log")]
        for p in patches:
            p.start()
        self.addCleanup(mock.patch.stopall)

    def merge(self, **extra):
        kw = dict(base_dir=str(self.base), event_id="ev1",
                  entry_id="mila-entry", src="mi", source_id="mi:m1:s1",
                  link_ids=["mi-check:ev1"],
                  diff={"decisions": [{"text": "Launch moves to the 20th"}]})
        kw.update(extra)
        routine = {"id": "contract",
                   "memory": {"store": str(self.root), "type": "meeting"}}
        return meeting_merge.merge_into_entry(routine, **kw)

    def read(self):
        return memory_sink.read_entry(str(self.root), "mila-entry")

    def test_update_keeps_date_type_title_and_adds_ids_and_the_section(self):
        result = self.merge()
        self.assertEqual((result["result"], result["section"]),
                         ("merged", "appended"))
        front, body = self.read()
        self.assertEqual(front["date"].isoformat()
                         if hasattr(front["date"], "isoformat")
                         else str(front["date"]), "2026-12-03")
        self.assertEqual((front["type"], front["title"]),
                         ("meeting", "Weekly planning"))
        self.assertEqual(front["source_ids"],
                         ["mila:X", "mila-gcal:ev1", "mi:m1:s1",
                          "mi-check:ev1"])
        self.assertIn("merged-by-mi", front["tags"])
        self.assertIn("auto-captured", front["tags"])
        self.assertEqual(front["people"], ["ann"])
        self.assertTrue(body.startswith(OLD_BODY.strip()))
        self.assertIn("## Also captured by MI", body)
        self.assertIn("- Launch moves to the 20th", body)
        entries = list((self.root / "memory" / "entries").rglob("*.md"))
        self.assertEqual(len(entries), 1)  # no second record

    def test_a_rerun_and_a_nothing_new_merge_write_nothing_more(self):
        self.merge()
        _front, body = self.read()
        self.assertEqual(self.merge()["result"], "unchanged")
        self.assertEqual(self.read()[1], body)

    def test_nothing_new_adds_the_ids_only(self):
        result = self.merge(diff=None)
        self.assertEqual(result["section"], "none")
        front, body = self.read()
        self.assertEqual(body, OLD_BODY.strip())
        self.assertIn("mi:m1:s1", front["source_ids"])

    def test_a_replaced_section_leaves_the_rest_of_the_body(self):
        self.merge(src="mila", source_id="mila:Y", link_ids=[],
                   diff={"decisions": [{"text": "first reading"}]},
                   replace=True)
        _front, body = self.read()
        edited = body + "\n\nOwner note."
        path = next((self.root / "memory" / "entries").rglob("*.md"))
        text = path.read_text()
        path.write_text(text.replace(body, edited))
        self.merge(src="mila", source_id="mila:Y", link_ids=[],
                   diff={"decisions": [{"text": "second reading"}]},
                   replace=True)
        _front, after = self.read()
        self.assertNotIn("first reading", after)
        self.assertIn("second reading", after)
        self.assertTrue(after.endswith("Owner note."))
        self.assertTrue(after.startswith(OLD_BODY.strip()))


if __name__ == "__main__":
    unittest.main()
