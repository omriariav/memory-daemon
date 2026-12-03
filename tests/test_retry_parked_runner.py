"""retry-parked against the real runner and the real MI listing.

The harnesses of the other test modules are borrowed (their setUp and helpers),
not subclassed, so none of their tests run again here. Synthetic data only.
"""
import unittest
from unittest import mock

import test_memory_parking as parking
import test_mi_source as mi_tests
import test_runner_wiring as wiring
from workspace_daemon import (
    gmail, llm, memory_sink, mi_source, retry_parked, runner, state,
)


class GmailReplayTest(unittest.TestCase):
    """The ledger replay of failed Gmail rows retries a reset row, even though
    the query lists nothing any more."""

    setUp = wiring.RunnerWiringTest.setUp
    tearDown = wiring.RunnerWiringTest.tearDown
    ledger = wiring.RunnerWiringTest.ledger

    def run_replay(self, message_id="m1"):
        gmail.search = lambda query, max_results=20: []
        gmail.read_thread = lambda thread_id: {"messages": [{
            "id": message_id,
            "headers": {"subject": "Durable meeting record",
                        "from": "notes@example.com",
                        "date": "Sat, 1 Aug 2026 08:00:00 +0000"},
            "body": "A durable decision and named owner."}]}
        llm.analyze = lambda _routine, prompt: "Recovered meeting summary"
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
        return totals, capture

    def test_a_reset_row_is_retried_and_settles(self):
        state.Store(self.base).record("m1", {
            "rule_id": "wiring", "source_kind": "gmail",
            "source_id": "gmail:thread-1",
            "memory_source_id": "gmail:thread-1",
            "processed_at": "2026-08-01T08:00:00Z",
            "memory": runner.MEMORY_PARKED, "memory_attempts": 5,
            "memory_first_attempt_at": "2026-07-30T08:00:00Z",
            "memory_parked_reason": "attempts",
            "memory_parked_error": "store locked"})
        # Parked: the run does not touch it.
        totals, capture = self.run_replay()
        capture.assert_not_called()
        self.assertEqual(self.ledger()["m1"]["memory"], runner.MEMORY_PARKED)
        ids, skipped = retry_parked.retry(self.base, "m1")
        self.assertEqual((ids, skipped), (["m1"], []))
        totals, capture = self.run_replay()
        self.assertEqual(totals["errors"], 0)
        self.assertEqual(capture.call_count, 1)
        row = self.ledger()["m1"]
        self.assertEqual(row["memory"], "created")
        for key in ("memory_error", "memory_retry_requested_at",
                    "memory_attempts", "memory_parked_reason"):
            self.assertNotIn(key, row)


    def test_an_older_parked_version_defers_to_the_newest_row(self):
        # The replay looks at the newest row of a thread only, so a reset
        # older row would be retry pending for ever: the newest one is retried.
        for row_id, stamp in (("m1", "2026-08-01T08:00:00Z"),
                              ("m2", "2026-08-01T09:00:00Z")):
            state.Store(self.base).record(row_id, {
                "rule_id": "wiring", "source_kind": "gmail",
                "source_id": "gmail:thread-1",
                "memory_source_id": "gmail:thread-1",
                "processed_at": stamp, "memory": runner.MEMORY_PARKED,
                "memory_attempts": 5,
                "memory_first_attempt_at": "2026-07-30T08:00:00Z",
                "memory_parked_reason": "attempts",
                "memory_parked_error": "store locked"})
        before = self.ledger()
        with self.assertRaises(retry_parked.RetryRefused) as caught:
            retry_parked.retry(self.base, "m1")
        self.assertIn("superseded by m2", str(caught.exception))
        ids, skipped = retry_parked.retry(self.base, everything=True)
        self.assertEqual(ids, ["m2"])
        self.assertEqual([i for i, _reason in skipped], ["m1"])
        self.assertEqual(self.ledger()["m1"], before["m1"])
        totals, capture = self.run_replay("m2")
        self.assertEqual(totals["errors"], 0)
        self.assertEqual(capture.call_count, 1)
        self.assertEqual(self.ledger()["m2"]["memory"], "created")
        self.assertEqual(self.ledger()["m1"], before["m1"])


class SourceThatListsTest(unittest.TestCase):
    """The real runner with the chat harness (a source that lists the item
    each run, as WhatsApp and Mila do)."""

    SOURCE_ID = parking.ParkingRunnerTest.SOURCE_ID
    OTHER_ID = parking.ParkingRunnerTest.OTHER_ID
    STEP = parking.ParkingRunnerTest.STEP
    setUp = parking.ParkingRunnerTest.setUp
    candidate_id = parking.ParkingRunnerTest.candidate_id
    routine = parking.ParkingRunnerTest.routine
    run_once = parking.ParkingRunnerTest.run_once
    record = parking.ParkingRunnerTest.record
    failing = staticmethod(parking.ParkingRunnerTest.failing)

    def park(self, capture, routine):
        for _ in range(3):
            self.run_once(routine, capture)
        self.assertEqual(self.record()["memory"], runner.MEMORY_PARKED)

    def test_a_reset_row_counts_from_zero_and_parks_again(self):
        capture = self.failing("boom")
        routine = self.routine(attempts=3)
        self.park(capture, routine)
        with mock.patch.object(retry_parked.Checker, "refusal",
                               return_value=None):
            retry_parked.retry(self.base, self.candidate_id())
        self.assertTrue(retry_parked.is_retry_pending(self.record()))
        self.run_once(routine, capture)
        row = self.record()
        self.assertEqual(len(capture.calls), 4)
        self.assertEqual(row["memory_attempts"], 1)  # not 4 or 6
        self.assertNotIn("memory_retry_requested_at", row)
        self.assertNotIn("memory", row)
        self.run_once(routine, capture)
        self.run_once(routine, capture)
        self.assertEqual(self.record()["memory"], runner.MEMORY_PARKED)

    def test_a_cursor_source_is_refused_up_front(self):
        capture = self.failing("boom")
        routine = self.routine(attempts=3)
        self.park(capture, routine)
        before = state.load(self.base)
        with self.assertRaises(retry_parked.RetryRefused) as caught:
            retry_parked.retry(self.base, self.candidate_id())
        self.assertIn("gchat does not replay past its cursor",
                      str(caught.exception))
        self.assertEqual(state.load(self.base), before)

    def test_without_the_refusal_a_reset_row_would_be_a_zombie(self):
        # Why the allowlist exists: once the source stops listing the item
        # (its cursor has moved on), a reset row is never tried again.
        capture = self.failing("boom")
        routine = self.routine(attempts=3)
        self.park(capture, routine)
        candidate_id = self.candidate_id()
        self.versions = {}
        with mock.patch.object(retry_parked.Checker, "refusal",
                               return_value=None):
            retry_parked.retry(self.base, candidate_id)
        for _ in range(3):
            self.run_once(routine, capture)
        self.assertEqual(len(capture.calls), 3)
        self.assertTrue(retry_parked.is_retry_pending(
            state.load(self.base)[candidate_id]))

    def test_a_superseded_version_is_refused(self):
        capture = self.failing("boom")
        routine = self.routine(attempts=3)
        self.park(capture, routine)
        old_id = self.candidate_id()
        self.versions = {self.SOURCE_ID: "2026-07-29T09:00:00Z"}
        ok = {"memory": "created", "memory_entry_id": "entry-2"}
        self.run_once(routine, mock.Mock(return_value=ok))
        new_id = self.candidate_id()
        self.assertNotEqual(old_id, new_id)
        self.assertEqual(self.record(version="2026-07-29T09:00:00Z")["memory"],
                         "created")
        before = state.load(self.base)
        with self.assertRaises(retry_parked.RetryRefused) as caught:
            retry_parked.retry(self.base, old_id)
        self.assertIn(f"superseded by {new_id}", str(caught.exception))
        ids, skipped = retry_parked.retry(self.base, everything=True)
        self.assertEqual(ids, [])
        self.assertEqual([i for i, _reason in skipped], [old_id])
        self.assertEqual(state.load(self.base), before)


class MiRetryTest(unittest.TestCase):
    """The MI listing keeps its own attempt counters (MAX_ATTEMPTS)."""

    tearDown = mi_tests.MiBase.tearDown
    write_calendar = mi_tests.MiBase.write_calendar
    at = mi_tests.MiBase.at
    list_candidates = mi_tests.MiBase.list_candidates

    KEY = f"{mi_tests.MEETING}:{mi_tests.SESSION}"
    ITEM = f"mi:{KEY}"

    def setUp(self):
        mi_tests.MiBase.setUp(self)
        (self.base / "state").mkdir(exist_ok=True)
        self.at(30 + 91)

    def state_record(self):
        return mi_source.load_state()["sessions"][self.KEY]

    def fail(self, stamp):
        self.processed[self.ITEM] = {
            "memory_error": "boom", "processed_at": stamp}
        self.list_candidates()

    def parked_row(self, stamp="2026-07-01T13:00:00Z"):
        row = {
            "rule_id": "mi-check", "source_kind": "mi",
            "source_id": self.ITEM, "processed_at": stamp,
            "memory": runner.MEMORY_PARKED, "memory_attempts": 3,
            "memory_first_attempt_at": "2026-07-01T12:00:00Z",
            "memory_parked_reason": "attempts",
            "memory_parked_error": "store locked"}
        self.processed[self.ITEM] = row
        state.save(self.base, {self.ITEM: row, "unrelated": {"rule_id": "x"}})
        return row

    def retry(self):
        return retry_parked.retry(
            self.base, self.ITEM, now=self.now.timestamp())

    def test_a_non_terminal_session_is_retried_with_its_attempts_cleared(self):
        self.assertEqual(self.list_candidates()[0]["raw"]["mode"], "full")
        self.fail("2026-07-01T12:00:00Z")
        self.fail("2026-07-01T12:30:00Z")
        self.assertEqual(self.state_record()["attempts"], 2)
        self.parked_row()
        ids, skipped = self.retry()
        self.assertEqual((ids, skipped), ([self.ITEM], []))
        self.assertEqual(self.state_record()["attempts"], 0)
        row = state.load(self.base)[self.ITEM]
        self.assertTrue(retry_parked.is_retry_pending(row))
        self.assertEqual(state.load(self.base)["unrelated"], {"rule_id": "x"})
        # The runner sees a failing row that counts from 0 ...
        processed = state.Store(self.base, dry_run=True)
        self.assertEqual(
            runner._prior_memory_attempts(processed, self.ITEM)["count"], 0)
        # ... the session is offered again, and the reset row is not counted
        # as one more failed attempt.
        self.processed[self.ITEM] = row
        self.assertEqual(len(self.list_candidates()), 1)
        self.assertEqual(self.state_record()["attempts"], 0)
        # A new failure is the first.
        self.fail("2026-07-01T14:00:00Z")
        self.assertEqual(self.state_record()["attempts"], 1)

    def test_without_clearing_the_reset_row_would_cost_an_attempt(self):
        self.list_candidates()
        self.fail("2026-07-01T12:00:00Z")
        self.fail("2026-07-01T12:30:00Z")
        row = self.parked_row()
        with mock.patch.object(retry_parked, "_clear_mi_counters"):
            self.retry()
        self.processed[self.ITEM] = state.load(self.base)[self.ITEM]
        self.list_candidates()
        self.assertEqual(self.state_record()["attempts"], 3)  # counted
        self.assertEqual(row["processed_at"],
                         self.processed[self.ITEM]["processed_at"])

    def test_a_session_past_retry_hours_is_refused(self):
        self.list_candidates()
        self.parked_row()
        self.at(30 + 24 * 60 + 5)
        with self.assertRaises(retry_parked.RetryRefused) as caught:
            self.retry()
        self.assertIn("past retry_hours", str(caught.exception))

    def test_a_terminal_session_is_refused(self):
        self.list_candidates()
        self.parked_row()
        self.at(30 + 24 * 60 + 5)
        self.list_candidates()  # reconcile expires it
        self.assertEqual(self.state_record()["status"], "expired")
        before = state.load(self.base)
        with self.assertRaises(retry_parked.RetryRefused) as caught:
            self.retry()
        self.assertIn("MI session is expired", str(caught.exception))
        self.assertEqual(state.load(self.base), before)

    def test_an_untracked_session_is_refused(self):
        self.parked_row()
        with self.assertRaises(retry_parked.RetryRefused) as caught:
            self.retry()
        self.assertIn("no longer tracked", str(caught.exception))

    def test_a_dry_run_changes_no_counter(self):
        self.list_candidates()
        self.fail("2026-07-01T12:00:00Z")
        self.parked_row()
        retry_parked.retry(self.base, self.ITEM, dry_run=True,
                           now=self.now.timestamp())
        self.assertEqual(self.state_record()["attempts"], 1)
        self.assertTrue(retry_parked.is_parked(
            state.load(self.base)[self.ITEM]))

    def test_mi_state_is_put_back_after_the_check(self):
        self.list_candidates()
        configured = mi_source._base_dir
        row = {"source_kind": "mi", "rule_id": "mi-check"}
        reason = retry_parked.Checker(
            self.base, now=self.now.timestamp()).refusal({}, self.ITEM, row)
        self.assertIsNone(reason)
        self.assertEqual(mi_source._base_dir, configured)
        mi_source.configure(None)
        retry_parked.Checker(self.base).refusal({}, self.ITEM, row)
        self.assertIsNone(mi_source._base_dir)
        mi_source.configure(configured)


if __name__ == "__main__":
    unittest.main()
