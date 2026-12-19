"""A model call the CLI stops on its own limit is counted and parked (#207).

Before: the bridge reported such a stop as "claude exited with code 1", the
runner held the candidate, and the next tick matched it again as new: one
full-budget call per tick, for as long as the item matched.
"""
import datetime
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import test_runner_wiring as wiring
from workspace_daemon import (
    claude_bridge, config, gmail, llm, memory_sink, retry_parked, runner,
    state, status,
)

SOURCE_ID = "gchat:EXAMPLE:daily:2026-07-28"
ITEM_ID = SOURCE_ID + "@2026-07-28T09:00:00Z"
BUDGET = "error_max_budget_usd"


class AnalyzeStopTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        (self.base / "state").mkdir()
        self.saved_source = runner.SOURCES["gchat"]
        self.saved_analyze = llm.analyze
        self.addCleanup(runner.SOURCES.__setitem__, "gchat", self.saved_source)
        self.addCleanup(setattr, llm, "analyze", self.saved_analyze)
        self.clock = datetime.datetime(2026, 7, 28, 10, 0, 0)
        self.calls = 0
        self.captured = []
        self.logs = []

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
            "memory": {"store": str(self.base / "memory"), "type": "note"},
        }

    def analyze(self, outcome):
        """llm.analyze that counts its calls and raises or returns."""
        def fake(routine, prompt):
            self.calls += 1
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        llm.analyze = fake

    def run_once(self):
        def candidates(source):
            return [{"id": ITEM_ID, "title": "durable update",
                     "raw": {"source_id": SOURCE_ID}}]

        def fetch(routine_, source, value):
            return {
                "id": value["id"], "source_id": SOURCE_ID,
                "source_kind": "gchat", "title": value["title"],
                "date": "2026-07-28", "body": "Complete daily context.",
                "frontmatter": {}}

        def capture(routine, item, summary, dry_run=False):
            self.captured.append(item["id"])
            return {"memory": "created", "memory_entry_id": "e1"}

        runner.SOURCES["gchat"] = (candidates, fetch)
        self.clock += datetime.timedelta(minutes=15)
        stamp = self.clock.strftime("%Y-%m-%dT%H:%M:%SZ")
        self.logs = []
        with mock.patch.object(memory_sink, "capture", side_effect=capture), \
                mock.patch.object(config, "validate", return_value=[]), \
                mock.patch.object(runner, "utc_now_iso", return_value=stamp), \
                mock.patch.object(runner, "log", side_effect=self.logs.append):
            return runner.run(self.base, [self.routine()])

    def record(self):
        return state.load(self.base)[ITEM_ID]

    def log_text(self):
        return "\n".join(self.logs)

    def test_the_first_stop_is_counted_and_retried_once(self):
        self.analyze(claude_bridge.BridgeLimitStop(BUDGET))
        totals = self.run_once()
        self.assertEqual(totals["errors"], 1)
        row = self.record()
        self.assertEqual(row["analyze_attempts"], 1)
        self.assertEqual(
            row["analyze_error"],
            "claude run failed: result subtype error_max_budget_usd")
        self.assertEqual(row["analyze_first_attempt_at"], "2026-07-28T10:15:00Z")
        self.assertEqual((row["rule_id"], row["source_kind"], row["source_id"]),
                         ("sweep", "gchat", SOURCE_ID))
        self.assertNotIn("memory", row)
        self.assertNotIn("memory_error", row)
        self.assertEqual(self.captured, [])
        # the log says what happened and what comes next
        self.assertIn("result subtype error_max_budget_usd", self.log_text())
        self.assertIn("attempt 1 of 2", self.log_text())
        self.assertIn("catch-up cursor held", self.log_text())

    def test_the_second_stop_parks_and_no_later_run_pays_again(self):
        self.analyze(claude_bridge.BridgeLimitStop(BUDGET))
        self.run_once()
        self.run_once()
        self.assertIn("retrying id=" + ITEM_ID + " after a stopped model "
                      "call", self.log_text())
        self.assertIn("PARKED id=" + ITEM_ID, self.log_text())
        self.assertIn("analyze.max_budget_usd", self.log_text())
        parked = self.record()
        self.assertEqual(parked["memory"], runner.MEMORY_PARKED)
        self.assertEqual(parked["memory_parked_stage"], "analyze")
        self.assertEqual(parked["memory_parked_reason"],
                         "analyze stopped (error_max_budget_usd)")
        self.assertEqual(parked["memory_attempts"], 2)
        self.assertEqual(parked["memory_first_attempt_at"],
                         "2026-07-28T10:15:00Z")
        self.assertIn("error_max_budget_usd", parked["memory_parked_error"])
        for key in ("analyze_error", "analyze_attempts",
                    "analyze_first_attempt_at", "memory_error"):
            self.assertNotIn(key, parked)
        self.assertEqual(self.calls, 2)
        # Settled: 274 ticks of the report would have been 2 model calls.
        for _ in range(5):
            totals = self.run_once()
        self.assertEqual(self.calls, 2)
        self.assertEqual(totals["errors"], 0)
        # and the source's cursor moves on
        self.assertNotIn("catch-up cursor held", self.log_text())
        self.assertIn("catch-up cursor advanced", self.log_text())

    def test_a_turn_limit_stop_parks_the_same_way(self):
        self.analyze(claude_bridge.BridgeLimitStop("error_max_turns"))
        self.run_once()
        self.run_once()
        self.assertEqual(self.record()["memory_parked_reason"],
                         "analyze stopped (error_max_turns)")

    def test_a_retry_that_works_leaves_an_ordinary_record(self):
        self.analyze(claude_bridge.BridgeLimitStop(BUDGET))
        self.run_once()
        self.analyze("A compact summary.")
        totals = self.run_once()
        self.assertEqual(totals["errors"], 0)
        row = self.record()
        self.assertEqual(row["memory"], "created")
        for key in ("analyze_error", "analyze_attempts",
                    "analyze_first_attempt_at"):
            self.assertNotIn(key, row)
        self.assertEqual(self.captured, [ITEM_ID])
        self.run_once()
        self.assertEqual(self.calls, 2)  # done: not analyzed again

    def test_any_other_failure_is_raised_and_retried_as_before(self):
        # Not deterministic (an outage, a crashed CLI): never counted here,
        # so never parked by this rule.
        for error in (claude_bridge.BridgeError("claude exited with code 1"),
                      claude_bridge.BridgeOutage("claude run timed out"),
                      RuntimeError("boom")):
            with self.subTest(error=type(error).__name__):
                self.analyze(error)
                before = self.calls
                for _ in range(4):
                    totals = self.run_once()
                    self.assertEqual(totals["errors"], 1)
                self.assertEqual(self.calls - before, 4)
                self.assertNotIn(ITEM_ID, state.load(self.base))

    def test_a_parked_row_is_listed_and_a_retry_counts_from_zero(self):
        self.analyze(claude_bridge.BridgeLimitStop(BUDGET))
        self.run_once()
        self.run_once()
        entries = state.load(self.base)
        [row] = retry_parked.parked_rows(entries)
        self.assertEqual(
            (row["id"], row["routine"], row["attempts"], row["reason"]),
            (ITEM_ID, "sweep", 2, "analyze stopped (error_max_budget_usd)"))
        self.assertIn("error_max_budget_usd", row["error"])
        # What `retry-parked <id>` writes: the failing row it was before.
        reset = retry_parked.reset_entry(entries[ITEM_ID])
        self.assertNotIn("memory_parked_stage", reset)
        self.assertNotIn("memory", reset)
        self.assertTrue(reset["memory_error"])
        state.save(self.base, dict(entries, **{ITEM_ID: reset}))
        self.run_once()
        self.assertEqual(self.calls, 3)
        row = self.record()
        self.assertEqual(row["analyze_attempts"], 1)  # counted afresh
        self.assertNotIn("memory_error", row)
        self.run_once()
        self.assertEqual(self.record()["memory"], runner.MEMORY_PARKED)
        self.assertEqual(self.calls, 4)

    def test_a_stop_in_the_sinks_own_model_call_parks_at_two_as_well(self):
        self.analyze("A compact summary.")
        runs = []

        def capture(routine, item, summary, dry_run=False):
            runs.append(item["id"])
            raise claude_bridge.BridgeLimitStop(BUDGET)

        def run():
            self.clock += datetime.timedelta(minutes=1)
            stamp = self.clock.strftime("%Y-%m-%dT%H:%M:%SZ")
            with mock.patch.object(memory_sink, "capture", side_effect=capture), \
                    mock.patch.object(config, "validate", return_value=[]), \
                    mock.patch.object(runner, "utc_now_iso", return_value=stamp), \
                    mock.patch.object(runner, "log"):
                runner.run(self.base, [self.routine()])

        self.run_once()  # sets the source up; the capture succeeds
        state.save(self.base, {})
        run()
        row = self.record()
        self.assertEqual(row["memory_attempts"], 1)
        self.assertIn("error_max_budget_usd", row["memory_error"])
        run()  # a minute later: no 30-minute span, no cap of 5
        parked = self.record()
        self.assertEqual(parked["memory"], runner.MEMORY_PARKED)
        self.assertEqual(parked["memory_parked_reason"],
                         "model call stopped (error_max_budget_usd)")
        self.assertNotIn("memory_parked_stage", parked)
        self.assertTrue(status._memory_add_failed(parked))
        for _ in range(3):
            run()
        self.assertEqual(len(runs), 2)

    def test_a_later_version_that_works_clears_the_older_versions_stop(self):
        # A versioned source: the stopped version is never listed again, so
        # its half-counted row would stay for ever.
        older = SOURCE_ID + "@2026-07-28T08:00:00Z"
        state.save(self.base, {older: {
            "rule_id": "sweep", "source_kind": "gchat",
            "source_id": SOURCE_ID, "processed_at": "2026-07-28T08:30:00Z",
            "analyze_error": "claude run failed: result subtype " + BUDGET,
            "analyze_attempts": 1,
            "analyze_first_attempt_at": "2026-07-28T08:30:00Z"}})
        self.analyze("A compact summary.")
        self.run_once()
        rows = state.load(self.base)
        self.assertEqual(list(rows), [ITEM_ID])
        self.assertEqual(rows[ITEM_ID]["memory"], "created")

    def test_a_row_parked_at_analyze_is_not_a_failed_memory_add(self):
        self.analyze(claude_bridge.BridgeLimitStop(BUDGET))
        self.run_once()
        self.assertFalse(status._memory_add_failed(self.record()))
        self.run_once()
        parked = self.record()
        self.assertFalse(status._memory_add_failed(parked))
        self.assertFalse(status._memory_add_ok(parked))
        # a memory failure parked the usual way still is one
        self.assertTrue(status._memory_add_failed(
            {"memory": runner.MEMORY_PARKED, "memory_parked_reason": "attempts"}))


class GmailSecondTryTest(unittest.TestCase):
    """A Gmail thread whose model call was stopped once is tried again from
    the ledger, even when its query lists nothing any more."""

    setUp = wiring.RunnerWiringTest.setUp
    tearDown = wiring.RunnerWiringTest.tearDown
    ledger = wiring.RunnerWiringTest.ledger

    def run_once(self, outcome, listed=()):
        calls = []

        def analyze(_routine, prompt):
            calls.append(1)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        gmail.search = lambda query, max_results=20: list(listed)
        message = {
            "id": "m1",
            "headers": {"subject": "Durable meeting record",
                        "from": "notes@example.com",
                        "date": "Sat, 1 Aug 2026 08:00:00 +0000"},
            "body": "A durable decision and named owner."}
        gmail.read_thread = lambda thread_id: {"messages": [message]}
        gmail.read_message = lambda message_id: message
        llm.analyze = analyze
        r = wiring.routine(
            self.vault,
            sources=[{"kind": "gmail", "query": "from:notes@example.com",
                      "max_results": 0, "actions": []}],
            memory={"store": "/store", "type": "note"})
        r.pop("source")
        r.pop("actions")
        created = {"memory": "created", "memory_entry_id": "entry-1"}
        with mock.patch.object(memory_sink, "capture",
                               return_value=created) as capture:
            totals = runner.run(self.base, [r])
        return totals, len(calls), capture

    def seed_first_stop(self):
        """The row the first stop leaves, written by a real first run: the
        query still lists the thread then."""
        listed = [{"message_id": "m1", "thread_id": "thread-1",
                   "subject": "Durable meeting record"}]
        totals, calls, _ = self.run_once(
            claude_bridge.BridgeLimitStop(BUDGET), listed=listed)
        self.assertEqual((totals["errors"], calls), (1, 1))
        row = self.ledger()["m1"]
        self.assertEqual(row["analyze_attempts"], 1)
        # a Gmail item has no source_id of its own: the thread id is kept
        self.assertEqual(row["memory_source_id"], "gmail:thread-1")
        return row

    def test_the_second_stop_parks_and_nothing_is_replayed_after_it(self):
        first = self.seed_first_stop()
        totals, calls, capture = self.run_once(
            claude_bridge.BridgeLimitStop(BUDGET))
        self.assertEqual((totals["errors"], calls), (1, 1))
        capture.assert_not_called()
        parked = self.ledger()["m1"]
        self.assertEqual(parked["memory_source_id"], "gmail:thread-1")
        self.assertEqual(parked["memory"], runner.MEMORY_PARKED)
        self.assertEqual(parked["memory_parked_stage"], "analyze")
        self.assertEqual(parked["memory_attempts"], 2)
        self.assertEqual(parked["memory_first_attempt_at"],
                         first["analyze_first_attempt_at"])
        totals, calls, capture = self.run_once(
            claude_bridge.BridgeLimitStop(BUDGET))
        self.assertEqual((totals["errors"], calls), (0, 0))

    def test_a_second_try_that_works_is_captured(self):
        self.seed_first_stop()
        totals, calls, capture = self.run_once("Recovered meeting summary")
        self.assertEqual((totals["errors"], calls), (0, 1))
        self.assertEqual(capture.call_count, 1)
        row = self.ledger()["m1"]
        self.assertEqual(row["memory"], "created")
        self.assertNotIn("analyze_error", row)

    def test_retry_parked_gives_a_parked_thread_two_more_tries(self):
        self.seed_first_stop()
        self.run_once(claude_bridge.BridgeLimitStop(BUDGET))
        ids, skipped = retry_parked.retry(self.base, "m1")
        self.assertEqual((ids, skipped), (["m1"], []))
        totals, calls, _ = self.run_once(claude_bridge.BridgeLimitStop(BUDGET))
        self.assertEqual(calls, 1)
        row = self.ledger()["m1"]
        self.assertEqual(row["analyze_attempts"], 1)
        self.assertNotIn("memory", row)
        totals, calls, _ = self.run_once(claude_bridge.BridgeLimitStop(BUDGET))
        self.assertEqual(calls, 1)
        self.assertEqual(self.ledger()["m1"]["memory"], runner.MEMORY_PARKED)
        totals, calls, _ = self.run_once(claude_bridge.BridgeLimitStop(BUDGET))
        self.assertEqual(calls, 0)


class AnalyzeBudgetConfigTest(unittest.TestCase):
    def problems(self, **analyze):
        routine = {
            "id": "r", "source": {"kind": "gmail", "query": "is:starred"},
            "analyze": {"model": "sonnet", "instruction": "x", **analyze},
        }
        return [p for p in config.validate(routine) if "max_budget_usd" in p]

    def test_a_claude_routine_may_set_the_budget_of_one_analyze_call(self):
        for value in (0.01, 0.5, 1, 5):
            self.assertEqual(
                self.problems(provider="claude", max_budget_usd=value), [])

    def test_a_bad_value_is_a_problem(self):
        for value in (0, 0.001, 5.01, -1, "0.5", True, None):
            with self.subTest(value=value):
                [problem] = self.problems(provider="claude",
                                          max_budget_usd=value)
                self.assertIn("a number from 0.01 to 5", problem)

    def test_it_is_refused_for_another_provider(self):
        [problem] = self.problems(provider="gemini", max_budget_usd=0.5)
        self.assertIn("provider claude only", problem)

    def test_analyze_passes_it_to_the_bridge(self):
        seen = []

        def complete(prompt, **kwargs):
            seen.append(kwargs["max_budget_usd"])
            return "text"

        saved = llm._base_dir
        self.addCleanup(setattr, llm, "_base_dir", saved)
        llm._base_dir = "/nonexistent"
        with mock.patch.object(claude_bridge, "complete", complete):
            llm.analyze({"analyze": {"provider": "claude", "model": "m"}}, "p")
            llm.analyze({"analyze": {"provider": "claude", "model": "m",
                                     "max_budget_usd": 0.6}}, "p")
        self.assertEqual(seen, [claude_bridge.DEFAULT_COMPLETE_BUDGET_USD, 0.6])
        self.assertEqual(claude_bridge.DEFAULT_COMPLETE_BUDGET_USD, 0.25)


if __name__ == "__main__":
    unittest.main()
