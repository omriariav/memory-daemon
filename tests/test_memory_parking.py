"""WhatsApp outcome entries, named store refusals and the memory retry cap.

A chat-day candidate (`whatsapp:<chat>:<date>`) is captured again when the day
gets new messages. When the first capture stored an open todo, the store
refuses the same source id and asks for the outcome as a new entry that
follows the todo. The sink re-adds it once under its own id (with its own
`--id`); once the outcome exists, later captures of the day are routed to it.
Only NAMED refusals park a candidate at once; any other failure (the store
prints `✗ <message>` for every error, transient ones too) is counted and
parks after `memory.max_error_attempts`, unless it is a store-wide outage.
"""
import contextlib
import datetime
import errno
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from workspace_daemon import (
    claude_bridge, config, llm, memory_sink, mi_source, runner, state, status,
)
from workspace_daemon.shell import MissingBinary

CHAT = "wac1-example"
DAY = "2026-07-27"
ROOT = f"whatsapp:{CHAT}:{DAY}"
DIGEST = "0123456789abcdef"
LATER = "fedcba9876543210"
TODO = "2026-07-20-open-todo"
ANCHOR = (f"✗ {ROOT} already anchors the open todo {TODO} — log the "
          f"outcome as a new entry with --follows {TODO} and a distinct "
          "source id (the outcome message's own id)\n")
NEWER = ("✗ --follows: target '2026-07-27-outcome' (2026-07-27) must not be "
         "newer than '2026-07-20-open-todo' (2026-07-20)\n")
# The refusal alone is what a NEW entry gets when its derived id equals a
# --follows target; with the line before it the store resolved the add to
# that stored entry.
SELF_NEW_ID = "✗ --follows: '2026-07-27-outcome' cannot follow itself\n"
SELF = "↻ matches existing 2026-07-27-outcome via x\n" + SELF_NEW_ID
LOOP = ("✗ --follows: linking '2026-07-27-outcome' → '2026-07-20-open-todo' "
        "would create a cycle\n")
MISSING = "✗ --follows: no entry with id '2026-07-01-gone'\n"
# The store CLI prints `✗ <message>` for every error. None of these says the
# candidate can never be stored, so none parks at once.
TRANSIENT = (
    "✗ graph copies of 'x' have drifted apart:\n  - [default] a.md (1)\n"
    "  - [default] b.md (2)\nRepair with: npx tsx src/cli.ts graphs sync\n",
    "✗ id '2026-07-27-outcome' already exists (graphs: default; "
    "memory/entries/2026/07/2026-07-27-outcome.md)\n  refresh it with "
    "--update 2026-07-27-outcome, or pick a distinct --id\n",
    "✗ embedder failed: could not load the model\n",
    "✗ git commit failed: Unable to create index.lock: File exists\n",
    "✗ ENOSPC: no space left on device, write\n",
)


class FakeResult:
    def __init__(self, stdout="", returncode=0, stderr=""):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


def refusal(text):
    return FakeResult("", returncode=1, stderr=text)


class SelfLinkRetryTest(unittest.TestCase):
    """`_self_link_retry`: the same add without the link the store named."""

    ARGS = ["add", "--type", "note", "--title", "t", "--date", DAY,
            "--source-ids", ROOT, "--follows", "2026-07-27-outcome,older"]

    def test_the_named_target_is_removed_and_the_rest_is_kept(self):
        args, own = memory_sink._self_link_retry(self.ARGS, refusal(SELF))
        self.assertEqual(own, "2026-07-27-outcome")
        self.assertEqual(args, self.ARGS[:-1] + ["older"])
        self.assertEqual(self.ARGS[-1], "2026-07-27-outcome,older")  # a copy

    def test_the_flag_goes_with_its_last_target(self):
        only = self.ARGS[:-1] + ["2026-07-27-outcome", "--force-new"]
        args, own = memory_sink._self_link_retry(only, refusal(SELF))
        self.assertEqual(args, self.ARGS[:-2] + ["--force-new"])

    def test_anything_else_is_left_alone(self):
        retry = memory_sink._self_link_retry
        self.assertIsNone(retry(self.ARGS, FakeResult("✓ updated x\n")))
        self.assertIsNone(retry(self.ARGS, refusal(NEWER)))
        self.assertIsNone(retry(self.ARGS[:-2], refusal(SELF)))  # no --follows
        # a self link the add did not ask for: nothing to take out
        self.assertIsNone(retry(self.ARGS[:-1] + ["older"], refusal(SELF)))
        # the success text of another run quoting the refusal is not one
        self.assertIsNone(retry(self.ARGS, FakeResult(SELF)))

    def test_a_new_entry_whose_id_equals_its_target_keeps_the_link(self):
        # The store resolved nothing: the id it names is the one it derived
        # for the new entry. Dropping the link would drop the point of the add.
        retry = memory_sink._self_link_retry
        self.assertIsNone(retry(self.ARGS, refusal(SELF_NEW_ID)))
        # a match line about another entry does not count
        self.assertIsNone(retry(self.ARGS, refusal(
            "↻ matches existing older via x\n" + SELF_NEW_ID)))

    def test_a_second_self_link_refusal_is_the_named_refusal(self):
        # One retry only: the store naming another target of the same add
        # parks as before.
        # (the second refusal carries its match line too, so only the
        # one-retry rule stops a third add)
        results = [refusal(SELF), refusal(
            "↻ matches existing older via x\n"
            "✗ --follows: 'older' cannot follow itself\n")]
        calls = []
        routine = {"id": "r", "memory": {
            "store": "/store", "type": "note", "extract": True}}
        item = {"id": f"{ROOT}@{DIGEST}", "source_id": ROOT, "title": "t",
                "date": DAY, "frontmatter": {"related_memory_entries": [
                    {"id": "2026-07-27-outcome", "type": "note", "date": DAY},
                    {"id": "older", "type": "note", "date": DAY}]}}
        extraction = {"worthy": True, "type": "note", "title": "t",
                      "owner_attention": True, "people": [], "tags": ["x"],
                      "follows": ["2026-07-27-outcome", "older"], "body": "b"}

        def fake_cli(store, args, stdin_text=None, timeout=120):
            calls.append(list(args))
            return results.pop(0)

        memory_sink._slug_cache.clear()
        memory_sink._slug_cache["/store"] = set()
        with mock.patch.object(memory_sink, "_extract",
                               return_value=extraction), \
                mock.patch.object(memory_sink, "_cli", side_effect=fake_cli), \
                mock.patch.object(
                    memory_sink, "_authenticated_identity",
                    return_value={"email": None, "person": None,
                                  "safe": False}), \
                mock.patch.object(memory_sink.subprocess, "run",
                                  return_value=FakeResult()), \
                mock.patch.object(memory_sink, "log"):
            with self.assertRaises(memory_sink.MemoryRefused) as ctx:
                memory_sink.capture(routine, item, "s")
        self.assertEqual(ctx.exception.kind, "follows_self")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][calls[1].index("--follows") + 1], "older")


class OutcomeRetryTest(unittest.TestCase):
    def setUp(self):
        memory_sink._slug_cache.clear()
        memory_sink._slug_cache["/store"] = set()
        self.routine = {"id": "r", "memory": {
            "store": "/store", "type": "note", "extract": False}}
        self.item = {
            "id": f"{ROOT}@{DIGEST}", "source_id": ROOT, "title": "Invoice",
            "date": DAY, "frontmatter": {}}

    def capture(self, results, item=None):
        calls = []
        queue = list(results)

        def fake_cli(store, args, stdin_text=None, timeout=120):
            calls.append(list(args))
            return queue.pop(0)

        with mock.patch.object(memory_sink, "_extract", return_value=None), \
                mock.patch.object(memory_sink, "_cli", side_effect=fake_cli), \
                mock.patch.object(
                    memory_sink, "_authenticated_identity",
                    return_value={"email": None, "person": None,
                                  "safe": False}), \
                mock.patch.object(memory_sink.subprocess, "run",
                                  return_value=FakeResult()), \
                mock.patch.object(memory_sink, "log"):
            try:
                out = memory_sink.capture(
                    self.routine, item or self.item, "s")
            except RuntimeError as exc:
                out = exc
        return out, calls

    @staticmethod
    def arg(call, flag):
        return call[call.index(flag) + 1]

    def test_whatsapp_outcome_is_re_added_once_following_the_todo(self):
        out, calls = self.capture(
            [refusal(ANCHOR), FakeResult(f"✓ created {DAY}-outcome\n")])
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.arg(calls[0], "--source-ids"), ROOT)
        self.assertNotIn("--id", calls[0])
        self.assertEqual(self.arg(calls[1], "--source-ids"),
                         f"{ROOT}:{DIGEST}")
        self.assertEqual(self.arg(calls[1], "--follows"), TODO)
        # A distinct --id: the store would derive <date>-<slug> from the
        # title, which can equal the todo's own id.
        self.assertEqual(self.arg(calls[1], "--id"),
                         f"{DAY}-invoice-{DIGEST}")
        self.assertEqual(out["memory"], "created")
        self.assertEqual(out["memory_source_id"], f"{ROOT}:{DIGEST}")
        self.assertEqual(out["memory_thread_source_id"], ROOT)

    def test_whatsapp_retry_keeps_the_follows_the_model_chose(self):
        calls = []

        def fake_cli(store, args, stdin_text=None, timeout=120):
            calls.append(list(args))
            return refusal(ANCHOR) if len(calls) == 1 else FakeResult(
                f"✓ created {DAY}-outcome\n")

        extraction = {"worthy": True, "type": "note", "title": "T",
                      "people": [], "tags": ["x"],
                      "follows": ["2026-07-01-earlier"], "body": "b"}
        self.item["frontmatter"]["related_memory_entries"] = [
            {"id": "2026-07-01-earlier", "type": "todo", "date": "2026-07-01",
             "title": "t"}]
        self.routine["memory"]["extract"] = True
        with mock.patch.object(memory_sink, "_extract",
                               return_value=extraction), \
                mock.patch.object(memory_sink, "_cli", side_effect=fake_cli), \
                mock.patch.object(
                    memory_sink, "_authenticated_identity",
                    return_value={"email": None, "person": None,
                                  "safe": False}), \
                mock.patch.object(memory_sink.subprocess, "run",
                                  return_value=FakeResult()), \
                mock.patch.object(memory_sink, "log"):
            memory_sink.capture(self.routine, self.item, "s")
        self.assertEqual(self.arg(calls[1], "--follows"),
                         f"2026-07-01-earlier,{TODO}")

    def test_retry_id_is_stable_for_a_version_and_distinct_by_version(self):
        first = self.capture([refusal(ANCHOR), FakeResult("✓ created a\n")])[1]
        again = self.capture([refusal(ANCHOR), FakeResult("✓ updated a\n")])[1]
        newer = dict(self.item, id=f"{ROOT}@{LATER}")
        later = self.capture(
            [refusal(ANCHOR), FakeResult("✓ created b\n")], item=newer)[1]
        self.assertEqual(self.arg(first[1], "--source-ids"),
                         self.arg(again[1], "--source-ids"))
        self.assertEqual(self.arg(first[1], "--id"),
                         self.arg(again[1], "--id"))
        self.assertEqual(self.arg(later[1], "--source-ids"),
                         f"{ROOT}:{LATER}")
        self.assertNotEqual(self.arg(first[1], "--id"),
                            self.arg(later[1], "--id"))

    def test_named_refusals_are_deterministic(self):
        for text, kind in ((NEWER, "follows_newer"), (SELF, "follows_self"),
                           (LOOP, "follows_loop"),
                           (MISSING, "follows_missing")):
            # on the first add, with no re-add
            out, calls = self.capture([refusal(text)])
            self.assertEqual(len(calls), 1, kind)
            self.assertIsInstance(out, memory_sink.MemoryRefused, kind)
            self.assertEqual(out.kind, kind)
            self.assertIn("memory add failed (exit 1)", str(out))
            # and on the outcome re-add
            out, calls = self.capture([refusal(ANCHOR), refusal(text)])
            self.assertEqual(len(calls), 2, kind)
            self.assertIsInstance(out, memory_sink.MemoryRefused, kind)

    def test_an_anchor_refusal_naming_the_outcome_id_is_deterministic(self):
        again = ANCHOR.replace(ROOT, f"{ROOT}:{DIGEST}")
        out, calls = self.capture([refusal(ANCHOR), refusal(again)])
        self.assertEqual(len(calls), 2)
        self.assertIsInstance(out, memory_sink.MemoryRefused)
        self.assertEqual(out.kind, "outcome_refused")

    def test_an_anchor_refusal_naming_another_id_is_a_named_refusal(self):
        # Not the outcome's own refusal, but still a named one: the store
        # said an open todo anchors that id, and retrying cannot change it.
        other = ANCHOR.replace(ROOT, "whatsapp:other:2026-07-01")
        out, calls = self.capture([refusal(ANCHOR), refusal(other)])
        self.assertIsInstance(out, memory_sink.MemoryRefused)
        self.assertEqual(out.kind, "open_todo_anchor")

    def test_transient_store_errors_never_park_at_once(self):
        for text in TRANSIENT:
            # on the first add
            out, calls = self.capture([refusal(text)])
            self.assertEqual(len(calls), 1, text)
            self.assertIs(type(out), RuntimeError, text)
            # and after the outcome re-add
            out, calls = self.capture([refusal(ANCHOR), refusal(text)])
            self.assertEqual(len(calls), 2, text)
            self.assertIs(type(out), RuntimeError, text)

    def test_a_failed_add_without_a_refusal_is_an_ordinary_error(self):
        out, _ = self.capture([FakeResult("", 1, "store locked")])
        self.assertIs(type(out), RuntimeError)

    def test_candidate_without_a_digest_is_not_retried(self):
        for item_id in (ROOT, f"{ROOT}@short", f"{ROOT}@{DIGEST.upper()}"):
            out, calls = self.capture(
                [refusal(ANCHOR)], item=dict(self.item, id=item_id))
            self.assertEqual(len(calls), 1, item_id)
            # No outcome id to re-add under: a named refusal that parks at
            # once, so two of them are never grouped as a store outage.
            self.assertIsInstance(out, memory_sink.MemoryRefused, item_id)
            self.assertEqual(out.kind, "open_todo_anchor")

    def test_slack_outcome_path_is_unchanged(self):
        root = "slack:C1:1.0"
        item = {"id": f"{root}@2.5", "source_id": root, "title": "t",
                "date": DAY, "frontmatter": {}}
        anchor = ANCHOR.replace(ROOT, root)
        out, calls = self.capture(
            [refusal(anchor), FakeResult("✓ created o\n")], item=item)
        self.assertEqual(self.arg(calls[1], "--source-ids"), f"{root}:2.5")
        self.assertEqual(self.arg(calls[1], "--follows"), TODO)
        self.assertNotIn("--id", calls[1])  # Slack keeps the store's own id
        self.assertEqual(out["memory_thread_source_id"], root)
        # A named refusal of the Slack outcome is deterministic as well.
        out, calls = self.capture([refusal(anchor), refusal(NEWER)],
                                  item=item)
        self.assertIsInstance(out, memory_sink.MemoryRefused)

    def test_slack_root_refusal_is_still_already_captured(self):
        root = "slack:C1:1.0"
        item = {"id": f"{root}@1.0", "source_id": root, "title": "t",
                "date": DAY, "frontmatter": {}}
        out, calls = self.capture(
            [refusal(ANCHOR.replace(ROOT, root))], item=item)
        self.assertEqual(len(calls), 1)
        self.assertEqual(out["memory"], "unchanged")

    def test_whatsapp_has_no_root_refusal_shortcut(self):
        out, calls = self.capture([refusal(ANCHOR)],
                                  item=dict(self.item, id=ROOT))
        self.assertEqual(len(calls), 1)
        self.assertIsInstance(out, memory_sink.MemoryRefused)
        self.assertEqual(out.kind, "open_todo_anchor")

    def test_the_anchor_refusal_is_named_for_every_source(self):
        for source_id in ("gdrive:abc", "mila:rec-1", "gchat:space:2026-07-27",
                          "gmail:0123456789abcdef"):
            anchor = ANCHOR.replace(ROOT, source_id)
            item = {"id": f"{source_id}@x", "source_id": source_id,
                    "title": "t", "date": DAY, "frontmatter": {}}
            out, calls = self.capture([refusal(anchor)], item=item)
            self.assertEqual(len(calls), 1, source_id)
            self.assertIsInstance(out, memory_sink.MemoryRefused, source_id)
            self.assertEqual(out.kind, "open_todo_anchor", source_id)


class FakeStore:
    """Just enough of the store CLI's `add` to pin how it resolves a todo.

    Mirrors the store's src/cli.ts: the target is picked among the entries
    carrying any of the given source ids (same type; else an open item; else
    notes among notes; else a new sibling is split off), an OPEN item (a todo
    or pending decision that no entry closes) is never rewritten, a todo
    that a direct follower closes is RESOLVED (`is_open`, written out here
    from the store's src/chains.ts, not taken from the daemon), `--follows`
    targets are validated (each exists, is not the written entry, is not
    newer than it and does not link back to it), a type-split entry whose
    derived id is taken gets the type as a suffix, and a new entry's id must
    be unique. The real CLI
    is run by test_outcome_cli_contract and
    test_memory_open_rule_cli_contract (skipped without a store checkout).
    """

    OPEN = ("todo", "pending-decision")
    CLOSING = ("decision", "todo", "note", "event", "achievement")
    OUTCOMES = ("closes", "drops", "replaces")

    @classmethod
    def is_open(cls, entry, entries):
        """Open: a todo / pending decision that no direct follower closes. A
        follower closes it by naming it in closes / drops / replaces, or, when
        it states no outcome at all, by following it with the item's own type
        or a closing type. A meeting after a todo leaves it open."""
        if entry["type"] not in cls.OPEN:
            return False
        for other in entries:
            if other["id"] == entry["id"]:
                continue
            stated = [other.get(field) or [] for field in cls.OUTCOMES]
            if any(entry["id"] in ids for ids in stated):
                return False
            if (not any(stated) and entry["id"] in (other.get("follows") or [])
                    and (other["type"] == entry["type"]
                         or other["type"] in cls.CLOSING)):
                return False
        return True

    def __init__(self, root):
        self.root = Path(root)
        self.dir = self.root / "memory" / "entries" / "2026" / "07"
        self.dir.mkdir(parents=True)
        self.calls = []

    def entries(self):
        found = []
        for path in sorted(self.dir.glob("*.md")):
            front, body = path.read_text().split("---\n", 2)[1:]
            found.append(dict(yaml.safe_load(front), _path=path, _body=body))
        return found

    def seed(self, entry_id, etype, source_ids, follows=(), date=DAY,
             title=None, tags=("auto-captured",), updated=None):
        self.write({
            "id": entry_id, "date": date, "type": etype,
            "title": title or entry_id, "people": [], "teams": [],
            "tags": list(tags), "source_ids": list(source_ids),
            **({"follows": list(follows)} if follows else {}),
            **({"updated": updated} if updated else {})}, "body")

    def write(self, front, body):
        front = {k: v for k, v in front.items() if not k.startswith("_")}
        (self.dir / f"{front['id']}.md").write_text(
            f"---\n{yaml.safe_dump(front)}---\n{body}\n")

    @staticmethod
    def pick_target(matches, etype, is_open):
        """The entry a typed add acts on, or None for a new one."""
        target = next((m for m in matches if m["type"] == etype), None)
        target = target or next((m for m in matches if is_open(m)), None)
        if not target and matches and all(
                m["type"] == "note" for m in matches):
            target = matches[0]
        return target

    def cli(self, store, args, stdin_text=None, timeout=120):
        self.calls.append(list(args))
        assert args[0] == "add"
        opt = {args[i]: args[i + 1] for i in range(1, len(args) - 1, 2)
               if args[i].startswith("--") and args[i] != "--force-new"}
        sids = [s for s in opt.get("--source-ids", "").split(",") if s]
        follows = [s for s in opt.get("--follows", "").split(",") if s]
        etype, date, title = opt["--type"], opt["--date"], opt["--title"]
        entries = self.entries()

        def is_open(e):
            return self.is_open(e, entries)

        matches = sorted(
            (e for e in entries if set(e.get("source_ids") or []) & set(sids)),
            key=lambda e: (e["date"], e["id"]))
        target = self.pick_target(matches, etype, is_open)
        out = ""

        def refusal(text):
            # like the CLI: what it printed before the error stays on stdout
            return FakeResult(out, returncode=1, stderr=text)

        if target:
            via = next(s for s in sids if s in target["source_ids"])
            out += f"↻ matches existing {target['id']} via {via}\n"
            if is_open(target) and (
                    etype != target["type"] or target["id"] in follows):
                return refusal(
                    f"✗ {via} already anchors the open {target['type']} "
                    f"{target['id']} — log the outcome as a new entry with "
                    f"--follows {target['id']} and a distinct source id "
                    "(the outcome message's own id)\n")
        new_id = opt.get("--id") or "-".join(
            [date, re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:60]])
        by_id = {e["id"]: e for e in entries}
        if not target and matches and "--id" not in opt:
            base, n = new_id, 1  # a type-split sibling: a taken id is suffixed
            while new_id in by_id:
                new_id = f"{base}-{etype}" if n == 1 else f"{base}-{etype}-{n}"
                n += 1

        def links(entry):
            return [value for field in ("follows",) + self.OUTCOMES
                    for value in entry.get(field) or []]
        for follow in follows:
            own_id, own_date = (target["id"], target["date"]) if target \
                else (new_id, date)
            if follow == own_id:
                return refusal(f"✗ --follows: '{own_id}' cannot follow itself\n")
            if follow not in by_id:
                return refusal(f"✗ --follows: no entry with id '{follow}'\n")
            if by_id[follow]["date"] > own_date:
                return refusal(
                    f"✗ --follows: target '{follow}' ({by_id[follow]['date']})"
                    f" must not be newer than '{own_id}' ({own_date})\n")
            seen, queue = set(), links(by_id[follow])
            while queue:  # everything the target links to, transitively
                value = queue.pop(0)
                if value == own_id:
                    return refusal(
                        f"✗ --follows: linking '{own_id}' → '{follow}' "
                        "would create a cycle\n")
                if value not in seen:
                    seen.add(value)
                    queue.extend(links(by_id.get(value) or {}))
        if target:
            front = {k: v for k, v in target.items() if not k.startswith("_")}
            front.update(
                type=etype, title=title,
                follows=sorted(set(front.get("follows") or []) | set(follows)),
                source_ids=sorted(set(front["source_ids"]) | set(sids)))
            if not front["follows"]:
                del front["follows"]
            self.write(front, stdin_text or "")
            return FakeResult(out + f"✓ updated {front['id']}\n")
        if new_id in by_id:
            return refusal(f"✗ id '{new_id}' already exists (graphs: default)\n")
        front = {"id": new_id, "date": date, "type": etype, "title": title,
                 "people": [], "teams": [],
                 "tags": opt.get("--tags", "").split(","),
                 "source_ids": sids}
        if follows:
            front["follows"] = follows
        self.write(front, stdin_text or "")
        return FakeResult(out + f"✓ created {new_id}\n")


class SourceIdOnlyStore(FakeStore):
    """A store checkout from before the `--type` rules: the first entry that
    carries a given source id is the target, whatever its type."""

    @staticmethod
    def pick_target(matches, etype, is_open):
        return matches[0] if matches else None


class ChatDayRoutingTest(unittest.TestCase):
    """Once an outcome follows the chat-day's todo, the todo is resolved and
    later captures of the day must not touch it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = FakeStore(self.tmp.name)
        memory_sink._slug_cache.clear()
        memory_sink._slug_cache[self.tmp.name] = set()
        self.routine = {"id": "r", "memory": {
            "store": self.tmp.name, "type": "note", "extract": True}}

    def capture(self, digest, etype, title, item_id=None, source_id=ROOT,
                follows=(), related=()):
        item = {"id": item_id or f"{source_id}@{digest}",
                "source_id": source_id, "title": title, "date": DAY,
                "frontmatter": (
                    {"related_memory_entries": [dict(r) for r in related]}
                    if related else {})}
        extraction = {"worthy": True, "type": etype, "title": title,
                      "owner_attention": True,
                      "people": [], "tags": ["x"], "follows": list(follows),
                      "body": f"{title} {digest}"}
        with mock.patch.object(memory_sink, "_extract",
                               return_value=extraction) as self.extract, \
                mock.patch.object(memory_sink, "_cli",
                                  side_effect=self.store.cli), \
                mock.patch.object(
                    memory_sink, "_authenticated_identity",
                    return_value={"email": None, "person": None,
                                  "safe": False}), \
                mock.patch.object(memory_sink.subprocess, "run",
                                  return_value=FakeResult()), \
                mock.patch.object(memory_sink, "log"):
            return memory_sink.capture(self.routine, item, "s")

    def ids(self):
        return sorted(e["id"] for e in self.store.entries())

    def entry(self, entry_id):
        return next(e for e in self.store.entries() if e["id"] == entry_id)

    def settle_with_outcome(self):
        todo = self.capture("a" * 16, "todo", "Pay invoice")
        self.assertEqual(todo["memory_entry_id"], "2026-07-27-pay-invoice")
        outcome = self.capture(DIGEST, "note", "Invoice paid")
        self.assertEqual(outcome["memory_source_id"], f"{ROOT}:{DIGEST}")
        self.assertEqual(outcome["memory_entry_id"],
                         f"{DAY}-invoice-paid-{DIGEST}")
        return todo["memory_entry_id"], outcome["memory_entry_id"]

    def test_the_outcome_follows_the_todo_and_resolves_it(self):
        todo, outcome = self.settle_with_outcome()
        self.assertEqual(self.entry(outcome)["follows"], [todo])
        self.assertEqual(self.ids(), sorted([todo, outcome]))

    def test_a_later_version_refreshes_the_outcome_not_the_todo(self):
        todo, outcome = self.settle_with_outcome()
        before = self.entry(todo)["_path"].read_text()
        out = self.capture(LATER, "note", "Invoice paid, receipt sent")
        self.assertEqual(out["memory"], "updated")
        self.assertEqual(out["memory_entry_id"], outcome)
        self.assertEqual(out["memory_source_id"], f"{ROOT}:{DIGEST}")
        self.assertEqual(out["memory_thread_source_id"], ROOT)
        self.assertEqual(self.entry(todo)["_path"].read_text(), before)
        self.assertEqual(self.ids(), sorted([todo, outcome]))
        add = self.store.calls[-1]
        self.assertEqual(add[add.index("--source-ids") + 1],
                         f"{ROOT}:{DIGEST}")
        self.assertNotIn("--id", add)  # refreshing: no id to choose

    def test_a_retry_after_a_crash_finds_the_outcome_in_the_store(self):
        # The outcome was written but the ledger never saw it: the next
        # capture of the same version starts from the chat-day id again.
        todo, outcome = self.settle_with_outcome()
        out = self.capture(DIGEST, "note", "Invoice paid")
        self.assertEqual(out["memory_entry_id"], outcome)
        self.assertIn(out["memory"], ("updated", "unchanged"))
        self.assertEqual(self.ids(), sorted([todo, outcome]))

    def test_without_routing_a_later_todo_capture_overwrites_the_todo(self):
        # The hazard the routing prevents: a todo that an entry follows is
        # resolved, so the store refreshes it in place (same type).
        todo, outcome = self.settle_with_outcome()
        with mock.patch.object(memory_sink, "_route_to_outcome",
                               return_value=None):
            self.capture(LATER, "todo", "Pay another invoice")
        self.assertEqual(self.entry(todo)["title"], "Pay another invoice")

    def test_with_routing_the_todo_keeps_its_own_words(self):
        todo, outcome = self.settle_with_outcome()
        self.capture(LATER, "note", "Receipt sent")
        self.assertEqual(self.entry(todo)["title"], "Pay invoice")

    @staticmethod
    def offered(entry_id, etype="note", date=DAY):
        return {"id": entry_id, "type": etype, "date": date, "title": "t"}

    def test_a_refresh_of_the_outcome_never_follows_itself(self):
        # The third version of the day: the model is offered the outcome
        # entry as a related memory and names it in `follows`. The store
        # would refuse a self link and the candidate would be parked.
        todo, outcome = self.settle_with_outcome()
        out = self.capture(
            LATER, "note", "Invoice paid, receipt sent",
            related=[self.offered(outcome)], follows=[outcome])
        self.assertEqual(out["memory"], "updated")
        self.assertEqual(out["memory_entry_id"], outcome)
        self.assertEqual(self.entry(outcome)["follows"], [todo])
        self.assertNotIn("--follows", self.store.calls[-1])
        self.assertEqual(self.ids(), sorted([todo, outcome]))

    def test_the_refreshed_outcome_is_not_offered_to_the_model(self):
        todo, outcome = self.settle_with_outcome()
        self.capture(LATER, "note", "Receipt sent", related=[
            self.offered(outcome), self.offered(todo, "todo", "2026-07-20")])
        offered = self.extract.call_args[0][1]["frontmatter"][
            "related_memory_entries"]
        self.assertEqual([r["id"] for r in offered], [todo])

    def test_the_guard_drops_the_refreshed_entry_when_it_was_offered(self):
        # Without the offer-side filter, the follows guard still holds. The
        # other follows target stays.
        todo, outcome = self.settle_with_outcome()
        older = "2026-07-01-earlier-note"
        self.store.seed(older, "note", ["manual:y"], date="2026-07-01",
                        tags=["manual"])
        with mock.patch.object(memory_sink, "_refreshed_outcome_ids",
                               return_value=set()):
            out = self.capture(
                LATER, "note", "Receipt sent",
                related=[self.offered(outcome), self.offered(older)],
                follows=[outcome, older])
        self.assertEqual(out["memory"], "updated")
        self.assertEqual(out["memory_entry_id"], outcome)
        add = self.store.calls[-1]
        self.assertEqual(add[add.index("--follows") + 1], older)

    def settle_with_a_decision(self):
        """A todo, and the decision that settled it as the day's outcome."""
        todo = self.capture("a" * 16, "todo", "Pay invoice")["memory_entry_id"]
        outcome = self.capture(DIGEST, "decision", "Invoice approved")
        self.assertEqual(outcome["memory_source_id"], f"{ROOT}:{DIGEST}")
        return todo, outcome["memory_entry_id"]

    def test_another_type_than_the_stored_outcome_is_a_sibling_that_follows_it(
            self):
        # The model answers `note` for a day whose outcome entry is a
        # decision: the store splits a note off beside it, and a follows link
        # from the note to the decision is a real link.
        todo, outcome = self.settle_with_a_decision()
        calls = len(self.store.calls)
        out = self.capture(
            LATER, "note", "Receipt sent",
            related=[self.offered(outcome, "decision")], follows=[outcome])
        self.assertEqual(out["memory"], "created")
        self.assertNotEqual(out["memory_entry_id"], outcome)
        self.assertEqual(self.entry(out["memory_entry_id"])["follows"],
                         [outcome])
        self.assertEqual(self.entry(outcome)["type"], "decision")
        self.assertEqual(len(self.store.calls), calls + 1)  # no second add

    def test_a_store_that_matches_by_source_id_alone_is_not_parked(self):
        # The same capture on a store checkout without the --type rules: it
        # resolves the add to the decision itself and refuses the self link.
        # Before, that parked the day's new version as `follows_self`.
        self.store = SourceIdOnlyStore(Path(self.tmp.name) / "old")
        self.routine["memory"]["store"] = str(self.store.root)
        memory_sink._slug_cache[str(self.store.root)] = set()
        todo, outcome = self.settle_with_a_decision()
        older = "2026-07-01-earlier-note"
        self.store.seed(older, "note", ["manual:y"], date="2026-07-01",
                        tags=["manual"])
        calls = len(self.store.calls)
        out = self.capture(
            LATER, "note", "Receipt sent",
            related=[self.offered(outcome, "decision"), self.offered(older)],
            follows=[outcome, older])
        self.assertEqual(out["memory"], "updated")
        self.assertEqual(out["memory_entry_id"], outcome)
        first, second = self.store.calls[calls:]
        self.assertEqual(first[first.index("--follows") + 1],
                         f"{outcome},{older}")
        # the same add, minus the one link the store named
        self.assertEqual(second[second.index("--follows") + 1], older)
        self.assertEqual(
            [a for i, a in enumerate(first)
             if i != first.index("--follows") + 1],
            [a for i, a in enumerate(second)
             if i != second.index("--follows") + 1])
        self.assertEqual(sorted(self.entry(outcome)["follows"]),
                         sorted([todo, older]))
        self.assertEqual(self.ids(), sorted([todo, outcome, older]))

    def test_the_only_follows_target_being_the_entry_itself_drops_the_flag(
            self):
        self.store = SourceIdOnlyStore(Path(self.tmp.name) / "old")
        self.routine["memory"]["store"] = str(self.store.root)
        memory_sink._slug_cache[str(self.store.root)] = set()
        todo, outcome = self.settle_with_a_decision()
        out = self.capture(
            LATER, "note", "Receipt sent",
            related=[self.offered(outcome, "decision")], follows=[outcome])
        self.assertEqual(out["memory"], "updated")
        self.assertNotIn("--follows", self.store.calls[-1])
        self.assertEqual(self.entry(outcome)["follows"], [todo])

    def test_a_refresh_of_an_ordinary_entry_never_follows_itself(self):
        # The guard is general: any add that rewrites an entry in place
        # skips that entry as a follows target.
        self.store.seed("2026-07-20-plain-note", "note", [ROOT],
                        date="2026-07-20")
        out = self.capture(
            DIGEST, "note", "Plain note, edited",
            related=[self.offered("2026-07-20-plain-note", date="2026-07-20")],
            follows=["2026-07-20-plain-note"])
        self.assertEqual(out["memory"], "updated")
        self.assertEqual(out["memory_entry_id"], "2026-07-20-plain-note")
        self.assertNotIn("--follows", self.store.calls[-1])

    def test_a_new_entry_still_follows_what_it_settles(self):
        # Not a refresh: the follows target is kept.
        self.store.seed("2026-07-20-open-todo", "todo", ["manual:z"],
                        date="2026-07-20")
        out = self.capture(
            DIGEST, "note", "Done", source_id="whatsapp:other:2026-07-27",
            related=[self.offered("2026-07-20-open-todo", "todo",
                                  "2026-07-20")],
            follows=["2026-07-20-open-todo"])
        self.assertEqual(out["memory"], "created")
        self.assertEqual(self.entry(out["memory_entry_id"])["follows"],
                         ["2026-07-20-open-todo"])

    def test_a_same_type_successor_of_an_open_todo_gets_a_new_outcome(self):
        # A later version is a todo that supersedes the open todo and names
        # it in `follows`. The store refuses to rewrite an open todo that is
        # named, so the outcome is added as a new entry that follows it; the
        # follows link must not be dropped as a self link.
        todo = self.capture("a" * 16, "todo", "Pay invoice")["memory_entry_id"]
        out = self.capture(
            DIGEST, "todo", "Pay the corrected invoice",
            related=[self.offered(todo, "todo")], follows=[todo])
        self.assertEqual(out["memory"], "created")
        self.assertEqual(out["memory_source_id"], f"{ROOT}:{DIGEST}")
        self.assertEqual(self.entry(out["memory_entry_id"])["follows"], [todo])
        self.assertEqual(self.entry(todo)["title"], "Pay invoice")
        self.assertEqual(len(self.ids()), 2)

    def test_a_same_type_slack_reply_of_an_open_todo_gets_a_new_outcome(self):
        root = "slack:C1:1.0"
        todo = self.capture("x", "todo", "Pay invoice", item_id=f"{root}@1.0",
                            source_id=root)["memory_entry_id"]
        out = self.capture(
            "y", "todo", "Pay the corrected invoice", item_id=f"{root}@2.0",
            source_id=root, related=[self.offered(todo, "todo")],
            follows=[todo])
        self.assertEqual(out["memory"], "created")
        self.assertEqual(out["memory_source_id"], f"{root}:2.0")
        self.assertEqual(self.entry(out["memory_entry_id"])["follows"], [todo])
        self.assertEqual(self.entry(todo)["title"], "Pay invoice")

    def test_the_offer_filter_keeps_an_open_outcome_offered(self):
        # An outcome that is itself an open todo can be settled by a follows
        # link, so it stays among the related entries.
        todo, outcome = self.settle_with_outcome()
        self.capture(LATER, "todo", "Chase receipt")
        self.assertEqual(self.entry(outcome)["type"], "todo")
        self.capture("c" * 16, "note", "Receipt received", related=[
            self.offered(outcome, "todo")], follows=[outcome])
        offered = self.extract.call_args[0][1]["frontmatter"][
            "related_memory_entries"]
        self.assertEqual([r["id"] for r in offered], [outcome])
        self.assertEqual(len(self.ids()), 3)
        self.assertEqual(
            [e["id"] for e in self.store.entries()
             if outcome in (e.get("follows") or [])] != [], True)

    def test_a_hand_logged_follower_gets_a_versioned_entry(self):
        self.store.seed("2026-07-20-open-todo", "todo", [ROOT],
                        date="2026-07-20")
        self.store.seed("2026-07-21-hand-note", "note", ["manual:x"],
                        follows=["2026-07-20-open-todo"], date="2026-07-21",
                        tags=["manual"])
        before = self.entry("2026-07-20-open-todo")["_path"].read_text()
        out = self.capture(DIGEST, "note", "Invoice paid")
        self.assertEqual(out["memory"], "created")
        self.assertEqual(out["memory_source_id"], f"{ROOT}:{DIGEST}")
        created = self.entry(out["memory_entry_id"])
        # It follows the chain's leaf (the hand-logged note), not the todo.
        self.assertEqual(created["follows"], ["2026-07-21-hand-note"])
        self.assertEqual(created["id"], f"{DAY}-invoice-paid-{DIGEST}")
        self.assertEqual(self.entry("2026-07-20-open-todo")["_path"]
                         .read_text(), before)
        # The next version refreshes that entry: it is the leaf now.
        again = self.capture(LATER, "note", "Invoice paid, receipt sent")
        self.assertEqual(again["memory_entry_id"], created["id"])
        self.assertEqual(len(self.ids()), 3)

    def test_a_hand_logged_note_after_the_outcome_makes_it_the_leaf(self):
        todo, outcome = self.settle_with_outcome()
        self.store.seed("2026-07-27-hand-note", "note", ["manual:x"],
                        follows=[outcome], date=DAY, tags=["manual"])
        found = memory_sink._resolved_chat_day(self.tmp.name, ROOT)
        self.assertEqual(found["leaf"], "2026-07-27-hand-note")
        self.assertIsNone(found["leaf_sid"])  # logged some other way
        out = self.capture("c" * 16, "note", "Invoice paid, receipt sent")
        self.assertEqual(out["memory"], "created")
        self.assertEqual(self.entry(out["memory_entry_id"])["follows"],
                         ["2026-07-27-hand-note"])

    def test_repeated_todo_then_note_then_todo_never_overwrites_a_resolved_entry(
            self):
        # v1 todo, v2 note outcome, v3 todo (the outcome is retyped to an
        # open todo), v4 note (settles it with a follower), v5 todo. The
        # leaf walk sends v5 to the newest follower, not to the resolved v3
        # entry.
        todo, outcome = self.settle_with_outcome()
        self.capture(LATER, "todo", "Send receipt to accountant")
        self.assertEqual(self.entry(outcome)["type"], "todo")
        v4 = self.capture("c" * 16, "note", "Accountant got receipt")
        self.assertEqual(v4["memory"], "created")
        follower = v4["memory_entry_id"]
        self.assertEqual(self.entry(follower)["follows"], [outcome])
        before = self.entry(outcome)["_path"].read_text()
        v5 = self.capture("d" * 16, "todo", "Book next visit")
        self.assertEqual(v5["memory_entry_id"], follower)
        self.assertEqual(self.entry(outcome)["_path"].read_text(), before)
        self.assertEqual(self.entry(todo)["title"], "Pay invoice")
        self.assertEqual(self.ids(), sorted([todo, outcome, follower]))

    def test_the_newest_leaf_wins_by_update_time_not_by_id(self):
        self.store.seed("2026-07-20-open-todo", "todo", [ROOT],
                        date="2026-07-20")
        self.store.seed("2026-07-27-z-first", "note", [f"{ROOT}:{'1' * 16}"],
                        follows=["2026-07-20-open-todo"], updated="2026-07-27")
        self.store.seed("2026-07-27-a-second", "note", [f"{ROOT}:{'2' * 16}"],
                        follows=["2026-07-20-open-todo"], updated="2026-07-28")
        found = memory_sink._resolved_chat_day(self.tmp.name, ROOT)
        self.assertEqual(found["leaf"], "2026-07-27-a-second")
        self.assertEqual(found["leaf_sid"], f"{ROOT}:{'2' * 16}")

    def test_an_open_todo_is_not_routed(self):
        self.store.seed("2026-07-20-open-todo", "todo", [ROOT],
                        date="2026-07-20")
        self.assertIsNone(memory_sink._route_to_outcome(
            self.tmp.name, {"id": f"{ROOT}@{DIGEST}"}, ROOT))
        self.assertIsNone(memory_sink._resolved_chat_day(
            self.tmp.name, ROOT))

    def test_an_unreadable_store_fails_open(self):
        self.assertIsNone(memory_sink._route_to_outcome(
            str(Path(self.tmp.name) / "missing"),
            {"id": f"{ROOT}@{DIGEST}"}, ROOT))

    SLACK = "slack:C1:1.0"

    def slack(self, ts, etype, title):
        return self.capture("x", etype, title,
                            item_id=f"{self.SLACK}@{ts}", source_id=self.SLACK)

    def test_a_slack_reply_after_the_outcome_does_not_touch_the_todo(self):
        todo = self.slack("1.0", "todo", "Pay invoice")["memory_entry_id"]
        outcome = self.slack("2.5", "note", "Invoice paid")
        self.assertEqual(outcome["memory_source_id"], f"{self.SLACK}:2.5")
        before = self.entry(todo)["_path"].read_text()
        # Without routing this todo-typed reply would refresh the resolved
        # todo in place; routed, it is its own entry following the leaf.
        reply = self.slack("3.5", "todo", "Send receipt")
        self.assertEqual(reply["memory"], "created")
        self.assertEqual(reply["memory_source_id"], f"{self.SLACK}:3.5")
        self.assertEqual(reply["memory_thread_source_id"], self.SLACK)
        self.assertEqual(self.entry(reply["memory_entry_id"])["follows"],
                         [outcome["memory_entry_id"]])
        self.assertEqual(self.entry(todo)["_path"].read_text(), before)
        self.assertEqual(len(self.ids()), 3)
        self.assertNotIn("--id", self.store.calls[-1])  # Slack: store's id

    def test_a_slack_reply_retried_after_a_crash_refreshes_its_own_entry(self):
        self.slack("1.0", "todo", "Pay invoice")
        self.slack("2.5", "note", "Invoice paid")
        first = self.slack("3.5", "todo", "Send receipt")
        again = self.slack("3.5", "todo", "Send receipt")
        self.assertEqual(again["memory_entry_id"], first["memory_entry_id"])
        self.assertEqual(len(self.ids()), 3)

    def test_slack_replies_stay_separate_entries(self):
        self.slack("1.0", "todo", "Pay invoice")
        self.slack("2.5", "note", "Invoice paid")
        third = self.slack("3.5", "note", "Receipt sent")
        fourth = self.slack("4.5", "note", "Receipt acknowledged")
        self.assertNotEqual(third["memory_entry_id"],
                            fourth["memory_entry_id"])
        # the fourth follows the third (the chain's leaf)
        self.assertEqual(self.entry(fourth["memory_entry_id"])["follows"],
                         [third["memory_entry_id"]])
        self.assertEqual(len(self.ids()), 4)

    def test_the_slack_root_itself_is_not_routed(self):
        self.store.seed("2026-07-20-open-todo", "todo", [self.SLACK],
                        date="2026-07-20")
        self.store.seed("2026-07-21-outcome", "note", [f"{self.SLACK}:2.5"],
                        follows=["2026-07-20-open-todo"], date="2026-07-21")
        for item_id in (f"{self.SLACK}@1.0", self.SLACK):
            self.assertIsNone(memory_sink._route_to_outcome(
                self.tmp.name, {"id": item_id}, self.SLACK))

    def test_a_reply_dated_before_the_leaf_follows_an_older_entry(self):
        # The store refuses a follows target newer than the entry.
        self.store.seed("2026-07-20-open-todo", "todo", [self.SLACK],
                        date="2026-07-20")
        self.store.seed("2026-07-27-outcome", "note", [f"{self.SLACK}:2.5"],
                        follows=["2026-07-20-open-todo"], date="2026-07-27")
        found = memory_sink._route_to_outcome(
            self.tmp.name, {"id": f"{self.SLACK}@3.5", "date": "2026-07-25"},
            self.SLACK)
        self.assertEqual(
            found, (f"{self.SLACK}:3.5", "2026-07-20-open-todo", True, ()))


THREAD = "a1b2c3d4e5f60718"
THREAD_2 = "b2c3d4e5f6071829"
MSG_1 = "00000000000000a1"
MSG_2 = "00000000000000a2"
MSG_3 = "00000000000000a3"


class GmailOutcomeTest(unittest.TestCase):
    """A Gmail thread whose source id anchors an open todo: a later message
    is logged as a new entry that follows the todo, under
    `gmail:<thread>:<newest message id>`, and later messages refresh it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = FakeStore(self.tmp.name)
        memory_sink._slug_cache.clear()
        memory_sink._slug_cache[self.tmp.name] = set()
        self.routine = {"id": "r", "memory": {
            "store": self.tmp.name, "type": "note", "extract": True}}

    def capture(self, thread, message, etype, title, connector=True,
                follows=(), related=()):
        # The connector source's item id is gmail:<thread>@<newest message>;
        # the other source's is the message id. Both carry gmail_message_id.
        source_id = f"gmail:{thread}"
        meta = {"gmail_thread_id": thread, "gmail_message_id": message}
        if related:
            meta["related_memory_entries"] = list(related)
        item = {"id": f"{source_id}@{message}" if connector else message,
                "source_id": source_id, "title": title, "date": DAY,
                "frontmatter": meta}
        extraction = {"worthy": True, "type": etype, "title": title,
                      "owner_attention": True, "people": [], "tags": ["x"],
                      "follows": list(follows), "body": f"{title} {message}"}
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
                mock.patch.object(memory_sink, "log"):
            return memory_sink.capture(self.routine, item, "s")

    def ids(self):
        return sorted(e["id"] for e in self.store.entries())

    def entry(self, entry_id):
        return next(e for e in self.store.entries() if e["id"] == entry_id)

    def test_the_reply_is_a_new_entry_that_follows_the_todo(self):
        todo = self.capture(THREAD, MSG_1, "todo", "Send the quote")
        self.assertEqual(todo["memory_source_id"], f"gmail:{THREAD}")
        before = self.entry(todo["memory_entry_id"])["_path"].read_text()
        out = self.capture(THREAD, MSG_2, "note", "Quote sent")
        self.assertEqual(out["memory"], "created")
        self.assertEqual(out["memory_source_id"], f"gmail:{THREAD}:{MSG_2}")
        self.assertEqual(out["memory_thread_source_id"], f"gmail:{THREAD}")
        created = self.entry(out["memory_entry_id"])
        self.assertEqual(created["follows"], [todo["memory_entry_id"]])
        self.assertEqual(created["source_ids"], [f"gmail:{THREAD}:{MSG_2}"])
        self.assertEqual(created["id"], f"{DAY}-quote-sent-{MSG_2}")
        self.assertEqual(self.entry(todo["memory_entry_id"])["_path"]
                         .read_text(), before)
        # first the refused add under the thread id, then the outcome add
        self.assertEqual(len(self.store.calls), 3)
        self.assertEqual(len(self.ids()), 2)

    def test_the_other_gmail_source_gives_the_same_outcome_id(self):
        # Its item id is the message id; the suffix is still the message id.
        self.capture(THREAD, MSG_1, "todo", "Send the quote", connector=False)
        out = self.capture(THREAD, MSG_2, "note", "Quote sent",
                           connector=False)
        self.assertEqual(out["memory_source_id"], f"gmail:{THREAD}:{MSG_2}")

    def test_a_later_message_refreshes_the_outcome_not_the_todo(self):
        todo = self.capture(THREAD, MSG_1, "todo", "Send the quote")
        outcome = self.capture(THREAD, MSG_2, "note", "Quote sent")
        before = self.entry(todo["memory_entry_id"])["_path"].read_text()
        out = self.capture(THREAD, MSG_3, "todo", "Chase the signature")
        self.assertEqual(out["memory"], "updated")
        self.assertEqual(out["memory_entry_id"], outcome["memory_entry_id"])
        self.assertEqual(out["memory_source_id"], f"gmail:{THREAD}:{MSG_2}")
        self.assertEqual(out["memory_thread_source_id"], f"gmail:{THREAD}")
        self.assertEqual(self.entry(todo["memory_entry_id"])["_path"]
                         .read_text(), before)
        self.assertEqual(len(self.ids()), 2)
        add = self.store.calls[-1]
        self.assertNotIn("--id", add)  # refreshing: no id to choose

    def test_a_refresh_never_follows_the_outcome_itself(self):
        # The #190 shape for a thread: the outcome is offered and named.
        todo = self.capture(THREAD, MSG_1, "todo", "Send the quote")
        outcome = self.capture(THREAD, MSG_2, "note", "Quote sent")
        oid = outcome["memory_entry_id"]
        out = self.capture(
            THREAD, MSG_3, "note", "Quote signed",
            related=[{"id": oid, "type": "note", "date": DAY, "title": "t"}],
            follows=[oid])
        self.assertEqual(out["memory"], "updated")
        self.assertEqual(self.entry(oid)["follows"],
                         [todo["memory_entry_id"]])

    def test_a_retry_of_the_same_message_finds_the_outcome(self):
        self.capture(THREAD, MSG_1, "todo", "Send the quote")
        first = self.capture(THREAD, MSG_2, "note", "Quote sent")
        again = self.capture(THREAD, MSG_2, "note", "Quote sent")
        self.assertEqual(again["memory_entry_id"], first["memory_entry_id"])
        self.assertEqual(len(self.ids()), 2)

    def test_two_threads_get_two_outcome_entries(self):
        todos = {t: self.capture(t, MSG_1, "todo", f"Task {i}")
                 for i, t in enumerate((THREAD, THREAD_2))}
        outs = [self.capture(t, MSG_2, "note", f"Done {i}")
                for i, t in enumerate((THREAD, THREAD_2))]
        self.assertEqual(len({o["memory_entry_id"] for o in outs}), 2)
        for thread, out in zip((THREAD, THREAD_2), outs):
            self.assertEqual(out["memory"], "created")
            self.assertEqual(self.entry(out["memory_entry_id"])["follows"],
                             [todos[thread]["memory_entry_id"]])
        self.assertEqual(len(self.ids()), 4)

    def test_a_message_id_that_equals_the_thread_id_works(self):
        # A thread's first message has the thread's id.
        self.capture(THREAD, MSG_1, "todo", "Send the quote")
        out = self.capture(THREAD, THREAD, "note", "Quote sent")
        self.assertEqual(out["memory_source_id"], f"gmail:{THREAD}:{THREAD}")

    def test_a_follow_up_entry_is_never_refreshed_or_followed(self):
        # The owner's Chat follow-up reminder (gmail:<thread>:followup-open)
        # follows the thread's todo. An ordinary capture neither refreshes it
        # nor follows it: it follows the todo, and the reminder stays open.
        self.store.seed("2026-07-20-open-todo", "todo", [f"gmail:{THREAD}"],
                        date="2026-07-20")
        self.store.seed("2026-07-21-chat-followup", "todo",
                        [f"gmail:{THREAD}:followup-open"],
                        follows=["2026-07-20-open-todo"], date="2026-07-21")
        reminder = self.entry("2026-07-21-chat-followup")["_path"].read_text()
        found = memory_sink._resolved_chat_day(
            self.tmp.name, f"gmail:{THREAD}")
        self.assertIsNone(found["leaf"])
        self.assertIsNone(found["leaf_sid"])
        self.assertEqual([row[2] for row in found["members"]],
                         ["2026-07-20-open-todo"])
        out = self.capture(THREAD, MSG_2, "note", "Quote sent")
        self.assertEqual(out["memory"], "created")
        self.assertEqual(out["memory_source_id"], f"gmail:{THREAD}:{MSG_2}")
        outcome = self.entry(out["memory_entry_id"])
        self.assertEqual(outcome["follows"], ["2026-07-20-open-todo"])
        # the next message refreshes that outcome, never the reminder
        again = self.capture(THREAD, MSG_3, "note", "Quote signed")
        self.assertEqual(again["memory"], "updated")
        self.assertEqual(again["memory_entry_id"], out["memory_entry_id"])
        self.assertEqual(self.entry("2026-07-21-chat-followup")["_path"]
                         .read_text(), reminder)
        followed = {t for e in self.store.entries()
                    for t in e.get("follows") or []}
        self.assertNotIn("2026-07-21-chat-followup", followed)

    def test_an_outcome_that_became_an_open_todo_gets_a_new_outcome(self):
        # M1 todo; M2 note = outcome O; M3 todo retypes O into an open todo;
        # M4 note is routed to O's id, the store refuses (O is open), and the
        # outcome re-add creates gmail:T:M4 following O.
        msg_4 = "00000000000000a4"
        todo = self.capture(THREAD, MSG_1, "todo", "Send the quote")
        outcome = self.capture(THREAD, MSG_2, "note", "Quote sent")
        oid = outcome["memory_entry_id"]
        retyped = self.capture(THREAD, MSG_3, "todo", "Chase the signature")
        self.assertEqual(retyped["memory_entry_id"], oid)
        self.assertEqual(self.entry(oid)["type"], "todo")
        out = self.capture(THREAD, msg_4, "note", "Signature received")
        self.assertEqual(out["memory"], "created")
        self.assertEqual(out["memory_source_id"], f"gmail:{THREAD}:{msg_4}")
        self.assertEqual(out["memory_thread_source_id"], f"gmail:{THREAD}")
        self.assertEqual(self.entry(out["memory_entry_id"])["follows"], [oid])
        self.assertEqual(self.entry(oid)["follows"],
                         [todo["memory_entry_id"]])
        self.assertEqual(len(self.ids()), 3)

    def test_a_store_change_during_the_model_call_is_seen(self):
        # The offer filter reads the store before the model call. An entry
        # written during that call (one that settles the open todo) must be
        # seen by the routing after it: reusing the earlier reads would let
        # the add rewrite the now resolved todo in place.
        todo = self.capture(THREAD, MSG_1, "todo", "Send the quote")
        tid = todo["memory_entry_id"]
        before = self.entry(tid)["_path"].read_text()
        extraction = {"worthy": True, "type": "todo", "title": "Resend quote",
                      "owner_attention": True, "people": [], "tags": ["x"],
                      "follows": [], "body": "b"}

        def slow_extract(*args, **kwargs):
            self.store.seed("2026-07-27-hand-done", "note", ["manual:q"],
                            follows=[tid], tags=["manual"])
            return extraction

        item = {"id": f"gmail:{THREAD}@{MSG_2}", "source_id": f"gmail:{THREAD}",
                "title": "x", "date": DAY, "frontmatter": {
                    "gmail_thread_id": THREAD, "gmail_message_id": MSG_2,
                    "related_memory_entries": [
                        {"id": tid, "type": "todo", "date": DAY,
                         "title": "t"}]}}
        with mock.patch.object(memory_sink, "_extract",
                               side_effect=slow_extract), \
                mock.patch.object(memory_sink, "_cli",
                                  side_effect=self.store.cli), \
                mock.patch.object(
                    memory_sink, "_authenticated_identity",
                    return_value={"email": None, "person": None,
                                  "safe": False}), \
                mock.patch.object(memory_sink.subprocess, "run",
                                  return_value=FakeResult()), \
                mock.patch.object(memory_sink, "log"):
            out = memory_sink.capture(self.routine, item, "s")
        self.assertEqual(out["memory"], "created")
        self.assertEqual(out["memory_source_id"], f"gmail:{THREAD}:{MSG_2}")
        self.assertEqual(self.entry(out["memory_entry_id"])["follows"],
                         ["2026-07-27-hand-done"])
        self.assertEqual(self.entry(tid)["_path"].read_text(), before)

    def test_the_outcome_goes_on_the_derived_id_too(self):
        # A hand-logged note carries the thread id, so the daemon captures
        # under gmail:<thread>:auto; its outcome is gmail:<thread>:auto:<msg>.
        self.store.seed("2026-07-01-hand-note", "note", [f"gmail:{THREAD}"],
                        date="2026-07-01", tags=["manual"])
        todo = self.capture(THREAD, MSG_1, "todo", "Send the quote")
        self.assertEqual(todo["memory_source_id"], f"gmail:{THREAD}:auto")
        out = self.capture(THREAD, MSG_2, "note", "Quote sent")
        self.assertEqual(out["memory"], "created")
        self.assertEqual(out["memory_source_id"],
                         f"gmail:{THREAD}:auto:{MSG_2}")
        self.assertEqual(self.entry(out["memory_entry_id"])["follows"],
                         [todo["memory_entry_id"]])
        again = self.capture(THREAD, MSG_3, "note", "Quote signed")
        self.assertEqual(again["memory"], "updated")
        self.assertEqual(again["memory_entry_id"], out["memory_entry_id"])

    def test_a_same_type_successor_of_an_open_todo_gets_a_new_outcome(self):
        # The model answers a todo that supersedes the thread's open todo and
        # names it in follows: the follows link must survive (the store
        # refuses to rewrite an open todo that is named, and the outcome is
        # added as a new entry that follows it).
        todo = self.capture(THREAD, MSG_1, "todo", "Send the quote")
        tid = todo["memory_entry_id"]
        out = self.capture(
            THREAD, MSG_2, "todo", "Send the corrected quote",
            related=[{"id": tid, "type": "todo", "date": DAY, "title": "t"}],
            follows=[tid])
        self.assertEqual(out["memory"], "created")
        self.assertEqual(out["memory_source_id"], f"gmail:{THREAD}:{MSG_2}")
        self.assertEqual(self.entry(out["memory_entry_id"])["follows"], [tid])
        self.assertEqual(self.entry(tid)["title"], "Send the quote")

    def test_the_outcome_source_id_needs_a_thread_and_a_message_id(self):
        item = {"id": f"gmail:{THREAD}@{MSG_2}",
                "frontmatter": {"gmail_message_id": MSG_2}}
        self.assertEqual(
            memory_sink._outcome_source_id(item, f"gmail:{THREAD}"),
            f"gmail:{THREAD}:{MSG_2}")
        # the message id comes from the item id when the frontmatter lacks it
        self.assertEqual(
            memory_sink._outcome_source_id(
                {"id": f"gmail:{THREAD}@{MSG_2}"}, f"gmail:{THREAD}"),
            f"gmail:{THREAD}:{MSG_2}")
        for bad in ({"id": f"gmail:{THREAD}"},
                    {"id": "gmail:t@short", "frontmatter": {
                        "gmail_message_id": "short"}},
                    {"id": f"gmail:{THREAD}@{MSG_2.upper()}"}):
            self.assertIsNone(memory_sink._outcome_source_id(
                bad, f"gmail:{THREAD}"))
        # an outcome id or the derived id is rebuilt on its base
        for base, built in (
                (f"gmail:{THREAD}:auto", f"gmail:{THREAD}:auto:{MSG_2}"),
                (f"gmail:{THREAD}:{MSG_1}", f"gmail:{THREAD}:{MSG_2}"),
                (f"gmail:{THREAD}:auto:{MSG_1}",
                 f"gmail:{THREAD}:auto:{MSG_2}")):
            self.assertEqual(memory_sink._outcome_source_id(item, base), built)
        # the same message again has no further id to try; the follow-up id
        # is not a thread's
        for none in (f"gmail:{THREAD}:{MSG_2}",
                     f"gmail:{THREAD}:auto:{MSG_2}",
                     f"gmail:{THREAD}:followup-open", "gmail:"):
            self.assertIsNone(memory_sink._outcome_source_id(item, none))


class GmailOutcomeRunnerTest(unittest.TestCase):
    """The runner side: two threads in one run, both settled by outcome
    entries, hold nothing back."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        (self.base / "state").mkdir()
        self.addCleanup(self.tmp.cleanup)
        self.store = FakeStore(self.base)
        memory_sink._slug_cache.clear()
        memory_sink._slug_cache[str(self.base)] = set()
        self.saved_source = runner.SOURCES["gchat"]
        self.saved_analyze = llm.analyze
        llm.analyze = lambda routine, prompt: "A compact summary."
        self.addCleanup(runner.SOURCES.__setitem__, "gchat", self.saved_source)
        self.addCleanup(setattr, llm, "analyze", self.saved_analyze)
        self.clock = datetime.datetime(2026, 7, 28, 10, 0, 0)
        for thread in (THREAD, THREAD_2):
            self.store.seed(f"2026-07-20-todo-{thread[:4]}", "todo",
                            [f"gmail:{thread}"], date="2026-07-20")

    def routine(self):
        return {
            "id": "sweep", "enabled": True,
            "source": {
                "kind": "gchat", "all_spaces": True, "hours": 26,
                "max_results": 0, "max_per_space": 0,
                "batch_messages": "daily",
                "batch_messages_after": "2026-07-28T06:00:00Z",
                "catch_up": True, "catch_up_overlap": "1h"},
            "analyze": {"provider": "gemini", "model": "m",
                        "instruction": "Keep durable decisions."},
            "memory": {"store": str(self.base), "type": "note",
                       "extract": False},
        }

    def run_once(self, message_id=MSG_2):
        """One run over both threads. With `message_id` None the items carry
        no Gmail message id, so no outcome id can be made for them."""
        def candidates(source):
            return [{"id": f"gmail:{t}@{MSG_2}", "title": "thread",
                     "raw": {"thread": t}} for t in (THREAD, THREAD_2)]

        def fetch(routine_, source, value):
            thread = value["raw"]["thread"]
            meta = {"gmail_thread_id": thread}
            if message_id:
                meta["gmail_message_id"] = message_id
            return {
                "id": value["id"] if message_id else f"gmail:{thread}",
                "source_id": f"gmail:{thread}",
                "source_kind": "gchat", "title": f"Quote {thread[:4]} sent",
                "date": "2026-07-28", "body": "Complete thread context.",
                "frontmatter": meta}

        runner.SOURCES["gchat"] = (candidates, fetch)
        self.clock += datetime.timedelta(minutes=31)
        stamp = self.clock.strftime("%Y-%m-%dT%H:%M:%SZ")
        logs = []
        with contextlib.ExitStack() as stack:
            for patch in (
                    mock.patch.object(memory_sink, "_cli",
                                      side_effect=self.store.cli),
                    mock.patch.object(
                        memory_sink, "_authenticated_identity",
                        return_value={"email": None, "person": None,
                                      "safe": False}),
                    mock.patch.object(memory_sink.subprocess, "run",
                                      return_value=FakeResult()),
                    mock.patch.object(config, "validate", return_value=[]),
                    mock.patch.object(runner, "utc_now_iso",
                                      return_value=stamp),
                    mock.patch.object(runner, "log", side_effect=logs.append),
                    mock.patch.object(memory_sink, "log")):
                stack.enter_context(patch)
            runner.run(self.base, [self.routine()])
        return logs

    def rows(self):
        return state.load(self.base)

    def test_two_threads_are_stored_as_outcomes_and_nothing_is_held(self):
        logs = self.run_once()
        rows = self.rows()
        self.assertEqual(len(rows), 2)
        for row in rows.values():
            self.assertNotIn("memory_error", row)
            self.assertEqual(row["memory"], "created")
        self.assertEqual(
            sorted(row["memory_source_id"] for row in rows.values()),
            sorted(f"gmail:{t}:{MSG_2}" for t in (THREAD, THREAD_2)))
        self.assertEqual(len(self.store.entries()), 4)
        text = "\n".join(logs)
        self.assertNotIn("store outage", text)
        self.assertNotIn("catch-up cursor held", text)
        self.assertIn("catch-up cursor advanced", text)

    def test_two_anchor_refusals_are_parked_never_an_outage(self):
        # No message id, so no outcome id can be made: the store's refusal
        # stands. It is a named refusal of that candidate; two of them in
        # one run, with the same normalised text, are not an outage.
        logs = self.run_once(message_id=None)
        rows = self.rows()
        self.assertEqual(len(rows), 2)
        for row in rows.values():
            self.assertEqual(row["memory"], "memory_error_parked")
            self.assertEqual(row["memory_parked_reason"], "open_todo_anchor")
        self.assertNotIn("store outage", "\n".join(logs))

class ChainWalkCostTest(unittest.TestCase):
    """The leaf walk is cheap: it stops at entries dated after the item, is
    cut at MAX_CHAIN_DEPTH, and scans the store once for both anchors."""

    ITEM = {"id": f"{ROOT}@{DIGEST}", "date": DAY}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = FakeStore(self.tmp.name)
        self.store.seed(TODO, "todo", [ROOT], date="2026-07-20")

    def chain(self, length, first="2026-07-28", own=False, step_days=1):
        """`length` entries, each following the previous one (the first
        follows the todo), dated `first` plus `step_days` each."""
        day = datetime.date.fromisoformat(first)
        previous = TODO
        for number in range(length):
            entry_id = f"entry-{number:03d}"
            self.store.seed(
                entry_id, "note",
                [f"{ROOT}:{number:016x}"] if own else [f"manual:{number}"],
                follows=[previous],
                date=(day + datetime.timedelta(days=number * step_days))
                .isoformat())
            previous = entry_id

    def scans(self, func, *args, **kwargs):
        with mock.patch.object(memory_sink, "_store_entries",
                               wraps=memory_sink._store_entries) as scan:
            result = func(*args, **kwargs)
        return result, scan

    def test_a_chain_across_later_days_costs_two_scans(self):
        self.chain(60)  # every entry is dated after the item
        found, scan = self.scans(
            memory_sink._resolved_chat_day, self.tmp.name, ROOT,
            item_date=DAY)
        # the anchored todos, their followers, and which of the chain's
        # todos are still open: three scans however long the chain is
        self.assertLessEqual(scan.call_count, 3)
        # Recorded as followers (the todo is resolved) but not walked past,
        # and never a leaf: the capture follows the todo itself.
        self.assertEqual(found["todo"], TODO)
        self.assertIsNone(found["leaf"])
        self.assertEqual(found["open"], [])
        routed, scan = self.scans(
            memory_sink._route_to_outcome, self.tmp.name, self.ITEM, ROOT)
        self.assertLessEqual(scan.call_count, 3)
        self.assertEqual(routed, (f"{ROOT}:{DIGEST}", TODO, True, ()))

    def test_an_entry_dated_after_the_item_still_settles_the_one_it_follows(
            self):
        self.store.seed("entry-a", "note", ["manual:a"], follows=[TODO],
                        date=DAY)
        self.store.seed("entry-b", "note", ["manual:b"], follows=["entry-a"],
                        date="2026-07-30")
        found = memory_sink._resolved_chat_day(
            self.tmp.name, ROOT, item_date=DAY)
        self.assertIsNone(found["leaf"])  # entry-a is followed
        self.assertEqual(
            memory_sink._route_to_outcome(self.tmp.name, self.ITEM, ROOT),
            (f"{ROOT}:{DIGEST}", "entry-a", True, ()))

    def test_the_walk_is_cut_at_the_depth_cap(self):
        depth = memory_sink.MAX_CHAIN_DEPTH
        self.chain(depth + 2, first=DAY, own=True, step_days=0)
        logged = []
        with mock.patch.object(memory_sink, "log", side_effect=logged.append):
            found, scan = self.scans(
                memory_sink._resolved_chat_day, self.tmp.name, ROOT,
                item_date=DAY)
        self.assertTrue(found["truncated"])
        self.assertLessEqual(scan.call_count, 3 + depth)
        self.assertEqual(len(found["members"]), depth + 1)  # todo + 10 levels
        self.assertIsNone(found["leaf"])
        self.assertTrue(any("deeper than" in line for line in logged))
        # Fail open: a versioned entry following the deepest entry seen,
        # not a refresh of an own-id entry that is not the real leaf.
        routed = memory_sink._route_to_outcome(
            self.tmp.name, self.ITEM, ROOT)
        self.assertEqual(
            routed, (f"{ROOT}:{DIGEST}", f"entry-{depth - 1:03d}", True, ()))

    def test_a_chain_just_inside_the_cap_still_finds_its_leaf(self):
        depth = memory_sink.MAX_CHAIN_DEPTH
        self.chain(depth, first=DAY, own=True, step_days=0)
        found = memory_sink._resolved_chat_day(
            self.tmp.name, ROOT, item_date=DAY)
        self.assertFalse(found["truncated"])
        self.assertEqual(found["leaf"], f"entry-{depth - 1:03d}")

    def test_one_scan_finds_both_anchors(self):
        self.chain(1, first=DAY)
        found, scan = self.scans(
            memory_sink._resolved_chat_day, self.tmp.name, ROOT,
            item_date=DAY)
        first = scan.call_args_list[0]
        self.assertEqual(set(first.kwargs["needles"]),
                         {ROOT, f"{ROOT}:auto"})
        self.assertEqual(found["anchor"], ROOT)

    def test_the_auto_anchor_is_found_by_the_same_scan(self):
        self.store.seed("auto-todo", "todo", [f"{ROOT}:auto"],
                        date="2026-07-20")
        self.store.seed("auto-outcome", "note", [f"{ROOT}:auto:{DIGEST}"],
                        follows=["auto-todo"], date=DAY)
        self.store.entries()  # the plain todo of setUp is unresolved
        found = memory_sink._resolved_chat_day(
            self.tmp.name, ROOT, item_date=DAY)
        self.assertEqual(found["anchor"], f"{ROOT}:auto")
        self.assertEqual(found["leaf_sid"], f"{ROOT}:auto:{DIGEST}")

    def test_a_shared_cache_reads_each_file_once(self):
        self.chain(5, first=DAY, own=True, step_days=0)
        reads = {}
        original = Path.read_text

        def counting(path, *args, **kwargs):
            reads[path] = reads.get(path, 0) + 1
            return original(path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", counting):
            memory_sink._resolved_chat_day(
                self.tmp.name, ROOT, item_date=DAY, cache={})
        self.assertEqual(set(reads.values()), {1})
        reads.clear()
        with mock.patch.object(Path, "read_text", counting):
            memory_sink._resolved_chat_day(
                self.tmp.name, ROOT, item_date=DAY)
        self.assertGreater(max(reads.values()), 1)  # no cache: re-read


class MaxAttemptsConfigTest(unittest.TestCase):
    def test_default_and_override(self):
        self.assertEqual(memory_sink.max_error_attempts({}), 5)
        self.assertEqual(memory_sink.max_error_attempts(
            {"memory": {"max_error_attempts": 2}}), 2)

    def test_invalid_values_fall_back_and_fail_validation(self):
        for bad in (0, -1, 1.5, "3", True, None):
            routine = {"id": "r", "memory": {
                "store": "/store", "max_error_attempts": bad}}
            self.assertEqual(memory_sink.max_error_attempts(routine), 5, bad)
            self.assertTrue(
                any("max_error_attempts" in p
                    for p in memory_sink.validate(routine)), bad)

    def test_valid_value_passes_validation(self):
        routine = {"id": "r", "memory": {
            "store": "/store", "max_error_attempts": 3}}
        self.assertEqual(memory_sink.validate(routine), [])


class ParkingRunnerTest(unittest.TestCase):
    """The runner counts failed memory captures per candidate version."""

    SOURCE_ID = "gchat:EXAMPLE:daily:2026-07-28"
    OTHER_ID = "gchat:OTHER:daily:2026-07-28"
    STEP = 31  # minutes between runs: more than PARK_MIN_SPAN_SECONDS

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        (self.base / "state").mkdir()
        self.addCleanup(self.tmp.cleanup)
        self.saved_source = runner.SOURCES["gchat"]
        self.saved_analyze = llm.analyze
        llm.analyze = lambda routine, prompt: "A compact summary."
        self.addCleanup(runner.SOURCES.__setitem__, "gchat", self.saved_source)
        self.addCleanup(setattr, llm, "analyze", self.saved_analyze)
        self.versions = {self.SOURCE_ID: "2026-07-28T09:00:00Z"}
        self.clock = datetime.datetime(2026, 7, 28, 10, 0, 0)

    def candidate_id(self, source_id=None):
        source_id = source_id or self.SOURCE_ID
        return f"{source_id}@{self.versions[source_id]}"

    def routine(self, attempts=3, **memory_extra):
        memory = {"store": str(self.base / "memory"), "type": "note",
                  **memory_extra}
        if attempts is not None:
            memory["max_error_attempts"] = attempts
        return {
            "id": "sweep", "enabled": True,
            "source": {
                "kind": "gchat", "all_spaces": True, "hours": 26,
                "max_results": 0, "max_per_space": 0,
                "batch_messages": "daily",
                "batch_messages_after": "2026-07-28T06:00:00Z",
                "catch_up": True, "catch_up_overlap": "1h"},
            "analyze": {"provider": "gemini", "model": "m",
                        "instruction": "Keep durable decisions."},
            "memory": memory,
        }

    def run_once(self, routine, capture, step=None):
        def candidates(source):
            return [{"id": self.candidate_id(sid), "title": "durable update",
                     "raw": {"source_id": sid}} for sid in self.versions]

        def fetch(routine_, source, value):
            return {
                "id": value["id"], "source_id": value["raw"]["source_id"],
                "source_kind": "gchat", "title": value["title"],
                "date": "2026-07-28", "body": "Complete daily context.",
                "frontmatter": {}}

        runner.SOURCES["gchat"] = (candidates, fetch)
        self.clock += datetime.timedelta(minutes=step or self.STEP)
        stamp = self.clock.strftime("%Y-%m-%dT%H:%M:%SZ")
        with mock.patch.object(memory_sink, "capture", side_effect=capture), \
                mock.patch.object(config, "validate", return_value=[]), \
                mock.patch.object(runner, "utc_now_iso", return_value=stamp):
            return runner.run(self.base, [routine])

    def record(self, source_id=None, version=None):
        source_id = source_id or self.SOURCE_ID
        return state.load(self.base)[
            f"{source_id}@{version or self.versions[source_id]}"]

    @staticmethod
    def failing(text="memory add failed (exit 1): ✗ store locked"):
        def capture(routine, item, summary, dry_run=False):
            capture.calls.append(item["id"])
            raise RuntimeError(text)
        capture.calls = []
        return capture

    def test_parks_after_the_configured_number_of_attempts(self):
        capture = self.failing()
        routine = self.routine(attempts=3)
        self.run_once(routine, capture)
        record = self.record()
        self.assertIn("memory_error", record)
        self.assertEqual(record["memory_attempts"], 1)
        self.assertTrue(record["memory_first_attempt_at"])
        self.run_once(routine, capture)
        self.assertEqual(self.record()["memory_attempts"], 2)
        self.assertIn("memory_error", self.record())
        self.run_once(routine, capture)
        parked = self.record()
        self.assertEqual(len(capture.calls), 3)
        self.assertEqual(parked["memory"], "memory_error_parked")
        self.assertEqual(parked["memory_attempts"], 3)
        self.assertEqual(parked["memory_parked_reason"], "attempts")
        self.assertIn("store locked", parked["memory_parked_error"])
        self.assertNotIn("memory_error", parked)
        # Settled: later runs do not call the sink (or the model) again.
        for _ in range(3):
            self.run_once(routine, capture)
        self.assertEqual(len(capture.calls), 3)

    def test_default_cap_is_five(self):
        capture = self.failing("boom")
        routine = self.routine(attempts=None)
        for _ in range(8):
            self.run_once(routine, capture)
        self.assertEqual(len(capture.calls), 5)
        self.assertEqual(self.record()["memory"], "memory_error_parked")

    def test_parking_needs_half_an_hour_between_first_and_last_attempt(self):
        capture = self.failing("boom")
        routine = self.routine(attempts=3)
        for _ in range(3):  # attempts 20 minutes apart: 3 counted, span 20
            self.run_once(routine, capture, step=10)
        self.assertNotIn("memory", self.record())
        self.assertEqual(self.record()["memory_attempts"], 3)
        self.run_once(routine, capture, step=10)  # span reaches 30 minutes
        self.assertEqual(self.record()["memory"], "memory_error_parked")
        self.assertEqual(len(capture.calls), 4)

    def test_a_named_refusal_parks_at_once(self):
        calls = []

        def capture(routine, item, summary, dry_run=False):
            calls.append(1)
            raise memory_sink.MemoryRefused(
                "memory add failed (exit 1): " + NEWER, "follows_newer")

        routine = self.routine(attempts=5)
        self.run_once(routine, capture, step=1)
        self.run_once(routine, capture, step=1)
        self.assertEqual(len(calls), 1)
        parked = self.record()
        self.assertEqual(parked["memory"], "memory_error_parked")
        self.assertEqual(parked["memory_parked_reason"], "follows_newer")
        self.assertNotIn("memory_error", parked)

    def test_two_candidates_with_the_same_named_refusal_both_park(self):
        self.versions[self.OTHER_ID] = "2026-07-28T09:00:00Z"

        def capture(routine, item, summary, dry_run=False):
            raise memory_sink.MemoryRefused(
                f"memory add failed (exit 1): ✗ --follows: '{item['id']}' "
                "cannot follow itself", "follows_self")

        self.run_once(self.routine(), capture, step=1)
        for sid in (self.SOURCE_ID, self.OTHER_ID):
            self.assertEqual(self.record(sid)["memory"], "memory_error_parked")

    def test_transient_store_errors_are_counted_not_parked_at_once(self):
        # (disk full is a store outage: see the outage test)
        for text in [t for t in TRANSIENT if "ENOSPC" not in t]:
            self.tearDown_state()
            capture = self.failing(f"memory add failed (exit 1): {text}")
            routine = self.routine(attempts=3)
            self.run_once(routine, capture)
            record = self.record()
            self.assertIn("memory_error", record, text)
            self.assertNotIn("memory", record, text)
            self.assertEqual(record["memory_attempts"], 1, text)

    def tearDown_state(self):
        state.save(self.base, {})

    def test_a_new_candidate_version_starts_counting_again(self):
        capture = self.failing("boom")
        routine = self.routine(attempts=2)
        self.run_once(routine, capture)
        self.run_once(routine, capture)
        self.assertEqual(self.record()["memory"], "memory_error_parked")
        old = self.versions[self.SOURCE_ID]
        self.versions[self.SOURCE_ID] = "2026-07-28T11:00:00Z"
        self.run_once(routine, capture)
        fresh = self.record()
        self.assertEqual(fresh["memory_attempts"], 1)
        self.assertIn("memory_error", fresh)
        self.assertNotIn("memory", fresh)
        self.assertEqual(self.record(version=old)["memory"],
                         "memory_error_parked")
        self.assertEqual(len(capture.calls), 3)
        self.run_once(routine, capture)
        self.assertEqual(self.record()["memory"], "memory_error_parked")

    def test_a_success_clears_the_count(self):
        outcomes = [RuntimeError("boom"), {"memory": "created"}]

        def capture(routine, item, summary, dry_run=False):
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        routine = self.routine(attempts=3)
        self.run_once(routine, capture)
        self.run_once(routine, capture)
        record = self.record()
        self.assertEqual(record["memory"], "created")
        self.assertNotIn("memory_attempts", record)
        self.assertNotIn("memory_error", record)

    def test_a_hold_keeps_the_attempts_already_counted(self):
        outcomes = [RuntimeError("boom"), claude_bridge.BudgetExhausted("cap"),
                    RuntimeError("boom")]

        def capture(routine, item, summary, dry_run=False):
            raise outcomes.pop(0)

        routine = self.routine(attempts=5)
        self.run_once(routine, capture)
        self.run_once(routine, capture)
        held = self.record()
        self.assertTrue(held["memory_held"])
        self.assertEqual(held["memory_attempts"], 1)
        self.assertTrue(held["memory_first_attempt_at"])
        self.run_once(routine, capture)
        self.assertEqual(self.record()["memory_attempts"], 2)

    def test_dependency_and_store_outages_neither_count_nor_park(self):
        store = str(self.base / "memory")
        errors = (
            RuntimeError("tool call failed: connection refused"),
            FileNotFoundError(
                errno.ENOENT, "No such file or directory", "npx"),
            FileNotFoundError(
                errno.ENOENT, "No such file or directory", "/opt/bin/tsx"),
            FileNotFoundError(
                errno.ENOENT, "No such file or directory", store),
            MissingBinary("required binary 'npx' not found on PATH."),
            RuntimeError("memory add failed (exit 1): "
                         "(no output besides embedder warnings)"),
            OSError(errno.ENOSPC, "No space left on device"),
            RuntimeError("memory add failed (exit 1): ✗ ENOSPC: no space "
                         "left on device, write"),
        )
        for error in errors:
            self.tearDown_state()

            def capture(routine, item, summary, dry_run=False, error=error):
                raise error

            routine = self.routine(attempts=5)
            for _ in range(3):
                self.run_once(routine, capture)
            record = self.record()
            self.assertIn("memory_error", record, repr(error))
            self.assertNotIn("memory", record, repr(error))
            self.assertNotIn("memory_attempts", record, repr(error))
            self.assertEqual(record["memory_outage_runs"], 3, repr(error))

    def test_a_file_not_found_for_another_file_is_the_candidates_own(self):
        for filename in ("/tmp/attachments/photo.jpg", None):
            self.tearDown_state()

            def capture(routine, item, summary, dry_run=False,
                        filename=filename):
                raise FileNotFoundError(
                    errno.ENOENT, "No such file or directory", filename)

            routine = self.routine(attempts=5)
            self.run_once(routine, capture)
            record = self.record()
            self.assertEqual(record["memory_attempts"], 1, filename)
            self.assertNotIn("memory_outage_runs", record, filename)

    def test_outage_runs_are_bounded_and_park_as_a_repeated_outage(self):
        def capture(routine, item, summary, dry_run=False):
            raise RuntimeError("tool call failed: connection refused")

        routine = self.routine(attempts=3)
        # An afternoon off the network: many exempt runs, well under a day.
        for _ in range(12):  # 12 runs, 31 minutes apart: 5.7 hours
            self.run_once(routine, capture)
        record = self.record()
        self.assertNotIn("memory", record)
        self.assertEqual(record["memory_outage_runs"], 12)
        self.assertIn("memory_error", record)
        # The first exempt run is now 24 hours old: parked.
        self.run_once(routine, capture, step=19 * 60)
        parked = self.record()
        self.assertEqual(parked["memory"], "memory_error_parked")
        self.assertEqual(parked["memory_parked_reason"], "repeated outage")
        self.assertNotIn("memory_error", parked)
        self.run_once(routine, capture)
        self.assertEqual(self.record()["memory"], "memory_error_parked")

    def test_a_day_old_outage_with_too_few_runs_does_not_park(self):
        def capture(routine, item, summary, dry_run=False):
            raise RuntimeError("tool call failed: connection refused")

        routine = self.routine(attempts=5)
        for _ in range(3):  # a run a day: old enough, but only 3 of 5 runs
            self.run_once(routine, capture, step=25 * 60)
        record = self.record()
        self.assertNotIn("memory", record)
        self.assertEqual(record["memory_outage_runs"], 3)

    def test_exempt_runs_pile_up_as_a_visible_status_issue(self):
        def capture(routine, item, summary, dry_run=False):
            raise RuntimeError("tool call failed: connection refused")

        routine = self.routine(attempts=9)

        def issues():
            stamp = state.load(self.base)[self.candidate_id()]["processed_at"]
            now = datetime.datetime.strptime(
                stamp, "%Y-%m-%dT%H:%M:%SZ").replace(
                    tzinfo=datetime.timezone.utc).timestamp() + 60
            [row] = status.routine_rows(
                self.base, [routine], status.read_tick_history(
                    self.base / "logs" / "run.log"), now=now)
            return row["issues"]

        for _ in range(2):
            self.run_once(routine, capture)
        self.assertNotIn("outage retries", issues())
        self.assertIn("1 memory sink", issues())
        self.run_once(routine, capture)
        self.assertIn("1 memory outage retries", issues())
        self.assertIn("1 memory sink", issues())

    def test_the_same_error_on_two_candidates_is_a_store_outage(self):
        self.versions[self.OTHER_ID] = "2026-07-28T09:00:00Z"

        def capture(routine, item, summary, dry_run=False):
            return self.same_error(item)

        routine = self.routine(attempts=5)
        for _ in range(4):
            self.run_once(routine, capture)
        for sid in (self.SOURCE_ID, self.OTHER_ID):
            record = self.record(sid)
            self.assertIn("memory_error", record)
            self.assertNotIn("memory", record)
            self.assertNotIn("memory_attempts", record)
            self.assertNotIn("memory_first_attempt_at", record)
            self.assertEqual(record["memory_outage_runs"], 4)

    def test_a_store_outage_across_candidates_is_bounded_too(self):
        self.versions[self.OTHER_ID] = "2026-07-28T09:00:00Z"

        def capture(routine, item, summary, dry_run=False):
            return self.same_error(item)

        routine = self.routine(attempts=3)
        for _ in range(4):  # over three hours: nothing parks
            self.run_once(routine, capture)
        for sid in (self.SOURCE_ID, self.OTHER_ID):
            self.assertNotIn("memory", self.record(sid))
        self.run_once(routine, capture, step=24 * 60)  # a day after the first
        for sid in (self.SOURCE_ID, self.OTHER_ID):
            parked = self.record(sid)
            self.assertEqual(parked["memory"], "memory_error_parked")
            self.assertEqual(parked["memory_parked_reason"],
                             "repeated outage")
            self.assertEqual(parked.get("memory_attempts"), 0)

    @staticmethod
    def same_error(item):
        # Entry ids, paths and source ids differ per candidate.
        chat = item["source_id"].split(":")[1].lower()
        raise RuntimeError(
            f"memory add failed (exit 1): ✗ cannot lock "
            f"memory/entries/2026/07/2026-07-28-{chat}.md "
            f"for entry 2026-07-28-note-{chat} (attempt 12)")

    def test_an_outage_run_does_not_erase_earlier_counts(self):
        # One candidate failed alone twice (counted); then a store-wide
        # outage hits two candidates: the earlier count stays, the outage's
        # attempt is not added.
        capture = self.failing("memory add failed (exit 1): ✗ one-off")
        routine = self.routine(attempts=9)
        self.run_once(routine, capture)
        self.run_once(routine, capture)
        self.assertEqual(self.record()["memory_attempts"], 2)
        self.versions[self.OTHER_ID] = "2026-07-28T09:00:00Z"
        self.run_once(routine, self.failing("✗ the store is down"))
        self.assertEqual(self.record()["memory_attempts"], 2)
        self.assertNotIn("memory_attempts", self.record(self.OTHER_ID))

    def test_one_candidate_failing_alone_still_parks(self):
        self.versions[self.OTHER_ID] = "2026-07-28T09:00:00Z"

        def capture(routine, item, summary, dry_run=False):
            if item["source_id"] == self.OTHER_ID:
                return {"memory": "created"}
            raise RuntimeError("memory add failed (exit 1): ✗ boom")

        routine = self.routine(attempts=2)
        self.run_once(routine, capture)
        self.run_once(routine, capture)
        self.assertEqual(self.record()["memory"], "memory_error_parked")
        self.assertEqual(self.record(self.OTHER_ID)["memory"], "created")

    def test_an_operator_confirmed_re_drive_works_on_a_parked_row(self):
        results = [
            memory_sink.MemoryRefused("memory add failed (exit 1): " + NEWER,
                                      "follows_newer"),
            {"memory": "created"},
        ]
        calls = []

        def capture(routine, item, summary, dry_run=False):
            calls.append(1)
            outcome = results.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        routine = self.routine(
            attempts=3, operator_confirmed_source_ids=[self.SOURCE_ID])
        self.run_once(routine, capture)
        self.assertEqual(self.record()["memory"], "memory_error_parked")
        self.run_once(routine, capture)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.record()["memory"], "created")

    def test_a_re_driven_parked_row_counts_from_zero(self):
        row = {"memory": "memory_error_parked", "memory_attempts": 7,
               "memory_first_attempt_at": "2026-07-01T00:00:00Z"}
        self.assertEqual(
            runner._prior_memory_attempts({"x": row}, "x"),
            {"count": 0, "first": None, "outage": 0, "outage_first": None})

    def test_parked_candidate_is_a_status_issue(self):
        def capture(routine, item, summary, dry_run=False):
            raise memory_sink.MemoryRefused(
                "memory add failed (exit 1): " + NEWER, "follows_newer")

        routine = self.routine(attempts=5)
        self.run_once(routine, capture)
        stamp = state.load(self.base)[self.candidate_id()]["processed_at"]
        now = datetime.datetime.strptime(
            stamp, "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=datetime.timezone.utc).timestamp() + 60
        [row] = status.routine_rows(
            self.base, [routine], status.read_tick_history(
                self.base / "logs" / "run.log"), now=now)
        self.assertIn("1 memory parked", row["issues"])
        self.assertNotIn("memory sink", row["issues"])


class NormaliseTest(unittest.TestCase):
    def test_ids_dates_and_numbers_are_stripped(self):
        one = runner._normalise_memory_error(RuntimeError(
            "memory add failed (exit 1): ✗ id '2026-07-27-foo' is busy "
            "whatsapp:chat-a:2026-07-27 try 3 deadbeef0123"))
        two = runner._normalise_memory_error(RuntimeError(
            "memory add failed (exit 1): ✗ id '2026-07-28-bar' is busy "
            "whatsapp:chat-b:2026-07-28 try 9 0123deadbeef"))
        self.assertEqual(one, two)
        self.assertNotEqual(one, runner._normalise_memory_error(
            RuntimeError("memory add failed (exit 1): ✗ something else")))

    def test_unquoted_entry_ids_and_paths_are_stripped(self):
        one = runner._normalise_memory_error(RuntimeError(
            "memory add failed (exit 1): ✗ cannot lock "
            "/store/memory/entries/2026/07/2026-07-27-pay-invoice.md "
            "for 2026-07-27-pay-invoice"))
        two = runner._normalise_memory_error(RuntimeError(
            "memory add failed (exit 1): ✗ cannot lock "
            "/store/memory/entries/2026/08/2026-08-01-book-visit.md "
            "for 2026-08-01-book-visit"))
        self.assertEqual(one, two)


class MiDoneTest(unittest.TestCase):
    def test_a_parked_session_is_not_done(self):
        processed = {
            "mi:parked": {"memory": "memory_error_parked"},
            "mi:saved": {"memory": "created"},
            "mi:held": {"memory_held": True},
        }
        self.assertFalse(mi_source._done(processed, "mi:parked"))
        self.assertFalse(mi_source._done(processed, "mi:held"))
        self.assertTrue(mi_source._done(processed, "mi:saved"))


if __name__ == "__main__":
    unittest.main()
