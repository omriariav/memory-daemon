"""WhatsApp outcome entries, deterministic store refusals and the retry cap.

A chat-day candidate (`whatsapp:<chat>:<date>`) is captured again when the day
gets new messages. When the first capture stored an open todo, the store
refuses the same source id and asks for the outcome as a new entry that
follows the todo. The sink re-adds it once under its own id; a refusal the
store will repeat is parked at once, and any other memory failure is parked
after `memory.max_error_attempts` tries, so nothing retries forever.
"""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from workspace_daemon import config, llm, memory_sink, runner, state

CHAT = "wac1-example"
DAY = "2026-07-27"
ROOT = f"whatsapp:{CHAT}:{DAY}"
DIGEST = "0123456789abcdef"
TODO = "2026-07-20-open-todo"
ANCHOR = (f"✗ {ROOT} already anchors the open todo {TODO} — log the "
          f"outcome as a new entry with --follows {TODO}\n")
NEWER = ("✗ --follows: target '2026-07-27-outcome' (2026-07-27) must not be "
         "newer than '2026-07-20-open-todo' (2026-07-20)\n")


class FakeResult:
    def __init__(self, stdout="", returncode=0, stderr=""):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


def refusal(text):
    return FakeResult("", returncode=1, stderr=text)


class OutcomeRetryTest(unittest.TestCase):
    def setUp(self):
        memory_sink._slug_cache.clear()
        memory_sink._slug_cache["/store"] = set()
        self.routine = {"id": "r", "memory": {
            "store": "/store", "type": "note", "extract": False}}
        self.item = {
            "id": f"{ROOT}@{DIGEST}", "source_id": ROOT, "title": "t",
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
        self.assertEqual(self.arg(calls[1], "--source-ids"),
                         f"{ROOT}:{DIGEST}")
        self.assertEqual(self.arg(calls[1], "--follows"), TODO)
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

    def test_whatsapp_retry_is_stable_for_a_version_and_distinct_by_version(
            self):
        first = self.capture([refusal(ANCHOR), FakeResult("✓ created a\n")])[1]
        again = self.capture([refusal(ANCHOR), FakeResult("✓ updated a\n")])[1]
        newer = dict(self.item, id=f"{ROOT}@fedcba9876543210")
        later = self.capture(
            [refusal(ANCHOR), FakeResult("✓ created b\n")], item=newer)[1]
        self.assertEqual(self.arg(first[1], "--source-ids"),
                         self.arg(again[1], "--source-ids"))
        self.assertEqual(self.arg(later[1], "--source-ids"),
                         f"{ROOT}:fedcba9876543210")

    def test_refused_re_add_is_deterministic_and_not_retried_again(self):
        out, calls = self.capture([refusal(ANCHOR), refusal(NEWER)])
        self.assertEqual(len(calls), 2)
        self.assertIsInstance(out, memory_sink.MemoryRefused)
        self.assertEqual(out.kind, "follows_newer")
        out, calls = self.capture([refusal(ANCHOR), refusal(ANCHOR)])
        self.assertEqual(len(calls), 2)
        self.assertIsInstance(out, memory_sink.MemoryRefused)
        self.assertEqual(out.kind, "outcome_refused")
        self.assertIn("memory add failed (exit 1)", str(out))

    def test_failed_re_add_without_a_refusal_stays_an_ordinary_error(self):
        out, calls = self.capture([
            refusal(ANCHOR),
            FakeResult("", returncode=1, stderr="store locked")])
        self.assertEqual(len(calls), 2)
        self.assertIs(type(out), RuntimeError)

    def test_follows_newer_refusal_is_deterministic_on_the_first_add(self):
        out, calls = self.capture([refusal(NEWER)])
        self.assertEqual(len(calls), 1)
        self.assertIsInstance(out, memory_sink.MemoryRefused)
        self.assertEqual(out.kind, "follows_newer")

    def test_an_ordinary_failure_is_not_a_refusal(self):
        out, _ = self.capture([FakeResult("", 1, "store locked")])
        self.assertIs(type(out), RuntimeError)

    def test_candidate_without_a_digest_is_not_retried(self):
        for item_id in (ROOT, f"{ROOT}@short", f"{ROOT}@{DIGEST.upper()}"):
            out, calls = self.capture(
                [refusal(ANCHOR)], item=dict(self.item, id=item_id))
            self.assertEqual(len(calls), 1, item_id)
            self.assertIs(type(out), RuntimeError)

    def test_slack_outcome_path_is_unchanged(self):
        root = "slack:C1:1.0"
        item = {"id": f"{root}@2.5", "source_id": root, "title": "t",
                "date": DAY, "frontmatter": {}}
        anchor = (f"✗ {root} already anchors the open todo {TODO} — log the "
                  f"outcome as a new entry with --follows {TODO}\n")
        out, calls = self.capture(
            [refusal(anchor), FakeResult("✓ created o\n")], item=item)
        self.assertEqual(self.arg(calls[1], "--source-ids"), f"{root}:2.5")
        self.assertEqual(self.arg(calls[1], "--follows"), TODO)
        self.assertEqual(out["memory_thread_source_id"], root)
        # A Slack outcome refused too is deterministic as well.
        out, calls = self.capture([refusal(anchor), refusal(NEWER)],
                                  item=item)
        self.assertIsInstance(out, memory_sink.MemoryRefused)

    def test_slack_root_refusal_is_still_already_captured(self):
        root = "slack:C1:1.0"
        item = {"id": f"{root}@1.0", "source_id": root, "title": "t",
                "date": DAY, "frontmatter": {}}
        anchor = (f"✗ {root} already anchors the open todo {TODO} — log the "
                  f"outcome as a new entry with --follows {TODO}\n")
        out, calls = self.capture([refusal(anchor)], item=item)
        self.assertEqual(len(calls), 1)
        self.assertEqual(out["memory"], "unchanged")

    def test_whatsapp_has_no_root_refusal_shortcut(self):
        # A WhatsApp candidate always has a version, so it never counts as
        # "already captured" on the chat-day id's refusal alone.
        item = dict(self.item, id=ROOT)
        out, calls = self.capture([refusal(ANCHOR)], item=item)
        self.assertEqual(len(calls), 1)
        self.assertIs(type(out), RuntimeError)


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
        self.version = "2026-07-28T09:00:00Z"
        self.clock = 0

    def candidate_id(self):
        return f"{self.SOURCE_ID}@{self.version}"

    def routine(self, attempts=3):
        memory = {"store": str(self.base / "memory"), "type": "note"}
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

    def run_once(self, routine, capture):
        def candidates(source):
            return [{"id": self.candidate_id(), "title": "durable update",
                     "raw": {"source_id": self.SOURCE_ID}}]

        def fetch(routine_, source, value):
            return {
                "id": value["id"], "source_id": self.SOURCE_ID,
                "source_kind": "gchat", "title": value["title"],
                "date": "2026-07-28", "body": "Complete daily context.",
                "frontmatter": {}}

        runner.SOURCES["gchat"] = (candidates, fetch)
        self.clock += 1
        with mock.patch.object(memory_sink, "capture", side_effect=capture), \
                mock.patch.object(config, "validate", return_value=[]), \
                mock.patch.object(
                    runner, "utc_now_iso",
                    return_value=f"2026-07-28T10:{self.clock:02d}:00Z"):
            return runner.run(self.base, [routine])

    def record(self, version=None):
        return state.load(self.base)[
            f"{self.SOURCE_ID}@{version or self.version}"]

    def test_parks_after_the_configured_number_of_attempts(self):
        calls = []

        def capture(routine, item, summary, dry_run=False):
            calls.append(item["id"])
            raise RuntimeError("memory add failed (exit 1): store locked")

        routine = self.routine(attempts=3)
        self.run_once(routine, capture)
        record = self.record()
        self.assertIn("memory_error", record)
        self.assertEqual(record["memory_attempts"], 1)
        self.run_once(routine, capture)
        self.assertEqual(self.record()["memory_attempts"], 2)
        self.assertIn("memory_error", self.record())
        self.run_once(routine, capture)
        parked = self.record()
        self.assertEqual(len(calls), 3)
        self.assertEqual(parked["memory"], "memory_error_parked")
        self.assertEqual(parked["memory_attempts"], 3)
        self.assertEqual(parked["memory_parked_reason"], "attempts")
        self.assertIn("store locked", parked["memory_parked_error"])
        self.assertNotIn("memory_error", parked)
        # Settled: later runs do not call the sink (or the model) again.
        for _ in range(3):
            self.run_once(routine, capture)
        self.assertEqual(len(calls), 3)

    def test_default_cap_is_five(self):
        calls = []

        def capture(routine, item, summary, dry_run=False):
            calls.append(1)
            raise RuntimeError("boom")

        routine = self.routine(attempts=None)
        for _ in range(8):
            self.run_once(routine, capture)
        self.assertEqual(len(calls), 5)
        self.assertEqual(self.record()["memory"], "memory_error_parked")

    def test_a_deterministic_refusal_parks_at_once(self):
        calls = []

        def capture(routine, item, summary, dry_run=False):
            calls.append(1)
            raise memory_sink.MemoryRefused(
                "memory add failed (exit 1): " + NEWER, "follows_newer")

        routine = self.routine(attempts=5)
        self.run_once(routine, capture)
        self.run_once(routine, capture)
        self.assertEqual(len(calls), 1)
        parked = self.record()
        self.assertEqual(parked["memory"], "memory_error_parked")
        self.assertEqual(parked["memory_parked_reason"], "follows_newer")
        self.assertNotIn("memory_error", parked)

    def test_a_new_candidate_version_starts_counting_again(self):
        calls = []

        def capture(routine, item, summary, dry_run=False):
            calls.append(item["id"])
            raise RuntimeError("boom")

        routine = self.routine(attempts=2)
        self.run_once(routine, capture)
        self.run_once(routine, capture)
        self.assertEqual(self.record()["memory"], "memory_error_parked")
        old = self.version
        self.version = "2026-07-28T11:00:00Z"
        self.run_once(routine, capture)
        fresh = self.record()
        self.assertEqual(fresh["memory_attempts"], 1)
        self.assertIn("memory_error", fresh)
        self.assertNotIn("memory", fresh)
        self.assertEqual(self.record(old)["memory"], "memory_error_parked")
        self.assertEqual(len(calls), 3)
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

    def test_outages_neither_count_nor_park(self):
        calls = []

        def capture(routine, item, summary, dry_run=False):
            calls.append(1)
            raise RuntimeError("tool call failed: connection refused")

        routine = self.routine(attempts=2)
        for _ in range(4):
            self.run_once(routine, capture)
        record = self.record()
        self.assertIn("memory_error", record)
        self.assertNotIn("memory", record)
        self.assertNotIn("memory_attempts", record)

    def test_parked_candidate_is_a_status_issue(self):
        from workspace_daemon import status

        def capture(routine, item, summary, dry_run=False):
            raise memory_sink.MemoryRefused(
                "memory add failed (exit 1): " + NEWER, "follows_newer")

        routine = self.routine(attempts=5)
        self.run_once(routine, capture)
        stamp = state.load(self.base)[self.candidate_id()]["processed_at"]
        import calendar
        import time as time_module
        now = calendar.timegm(
            time_module.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")) + 60
        [row] = status.routine_rows(
            self.base, [routine], status.read_tick_history(
                self.base / "logs" / "run.log"), now=now)
        self.assertIn("1 memory parked", row["issues"])
        self.assertNotIn("memory sink", row["issues"])


if __name__ == "__main__":
    unittest.main()
