"""`daemon.py retry-parked`: list parked memory captures, or retry them.

Synthetic ledgers in temp dirs only; no real state file is read or written.
"""
import contextlib
import copy
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import daemon as daemon_cli
from workspace_daemon import retry_parked, runner, slack_mcp, state

GMAIL = "gmail:0a1b2c3d4e5f6071@0a1b2c3d4e5f6072"
OUTAGE = "mila:rec-0001@hash-one"
WHATSAPP = "whatsapp:chat-one:2026-01-05@digest-one"
OTHER = "slack_mcp:channel-one:1700000000.000100"
FAILING = "gmail:1111111111111111@2222222222222222"
HELD = "gmail:3333333333333333@4444444444444444"
DONE = "gmail:5555555555555555@6666666666666666"
LONG_ERROR = "store refused the add: " + "x" * 400


def parked(rule, source_kind, reason, attempts, at, error, **extra):
    row = {
        "rule_id": rule, "source_kind": source_kind, "processed_at": at,
        "memory": runner.MEMORY_PARKED, "memory_attempts": attempts,
        "memory_first_attempt_at": "2026-01-01T00:00:00Z",
        "memory_parked_reason": reason, "memory_parked_error": error,
        "summary": "kept", "calendar_event_id": "event-one",
    }
    row.update(extra)
    return row


def ledger():
    return {
        GMAIL: parked("routine-a", "gmail", "attempts", 5,
                      "2026-01-03T10:00:00Z", LONG_ERROR,
                      memory_operator_confirmed=True),
        OUTAGE: parked("routine-b", "mila", "repeated outage", 5,
                       "2026-01-02T09:00:00Z", "network unreachable",
                       memory_outage_runs=9,
                       memory_outage_first_at="2025-12-30T00:00:00Z"),
        WHATSAPP: parked("routine-a", "whatsapp", "follows_newer", 1,
                         "2026-01-04T08:00:00Z", "target dated after entry"),
        OTHER: {"rule_id": "routine-a", "source_kind": "slack_mcp",
                "processed_at": "2026-01-01T00:00:00Z",
                "memory": "stored", "memory_entry_id": "entry-one"},
        FAILING: {"rule_id": "routine-a", "source_kind": "gmail",
                  "processed_at": "2026-01-03T00:00:00Z",
                  "memory_error": "embedder failed", "memory_attempts": 2,
                  "memory_first_attempt_at": "2026-01-03T00:00:00Z"},
        HELD: {"rule_id": "routine-a", "source_kind": "gmail",
               "processed_at": "2026-01-03T00:00:00Z", "memory_held": True},
        DONE: {"rule_id": "routine-b", "source_kind": "gmail",
               "processed_at": "2026-01-03T00:00:00Z"},
    }


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.before = ledger()
        state.save(self.base, copy.deepcopy(self.before))
        patcher = mock.patch("daemon.BASE_DIR", self.base)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = daemon_cli.main(["retry-parked", *argv])
        return code, out.getvalue(), err.getvalue()

    def ledger(self):
        return json.loads(state.state_file(self.base).read_text())

    def assert_unchanged_except(self, *changed):
        after = self.ledger()
        self.assertEqual(set(after), set(self.before))
        for key, value in self.before.items():
            if key not in changed:
                self.assertEqual(after[key], value, key)


class ListTest(Case):
    def test_default_lists_parked_rows_per_routine(self):
        code, out, _ = self.run_cli()
        self.assertEqual(code, 0)
        self.assertIn("routine-a: 2 parked", out)
        self.assertIn("routine-b: 1 parked", out)
        for item_id in (GMAIL, OUTAGE, WHATSAPP):
            self.assertIn(item_id, out)
        for item_id in (OTHER, FAILING, HELD, DONE):
            self.assertNotIn(item_id, out)
        self.assertIn("source=gmail parked=2026-01-03T10:00:00Z attempts=5 "
                      "kind=error reason=attempts", out)
        self.assertIn("kind=outage reason=repeated outage", out)
        self.assertIn("9 outage run(s)", out)
        self.assertIn("error: network unreachable", out)
        self.assertEqual(self.ledger(), self.before)

    def test_error_is_truncated_to_one_line(self):
        _, out, _ = self.run_cli("--list")
        line = next(x for x in out.splitlines() if "store refused" in x)
        self.assertTrue(line.endswith("..."))
        self.assertLessEqual(len(line), len("    error: ") + 100)

    def test_routine_filter(self):
        _, out, _ = self.run_cli("--routine", "routine-b")
        self.assertIn(OUTAGE, out)
        self.assertNotIn(GMAIL, out)
        _, out, _ = self.run_cli("--routine", "routine-c")
        self.assertEqual(out.strip(), "no parked captures")

    def test_list_does_not_create_or_lock(self):
        empty = tempfile.TemporaryDirectory()
        self.addCleanup(empty.cleanup)
        with mock.patch("daemon.BASE_DIR", Path(empty.name)):
            code, out, _ = self.run_cli()
        self.assertEqual((code, out.strip()), (0, "no parked captures"))
        self.assertEqual(os.listdir(empty.name), [])


class RetryOneTest(Case):
    def test_resets_exactly_that_row(self):
        code, out, _ = self.run_cli(GMAIL, "--routine", "routine-a")
        self.assertEqual(code, 0)
        self.assertIn(GMAIL, out)
        self.assert_unchanged_except(GMAIL)
        row = self.ledger()[GMAIL]
        for key in ("memory", "memory_parked_reason", "memory_parked_error",
                    "memory_attempts", "memory_first_attempt_at"):
            self.assertNotIn(key, row)
        self.assertTrue(row["memory_error"].startswith("store refused"))
        self.assertLessEqual(len(row["memory_error"]), 300)
        self.assertIn("memory_retry_requested_at", row)
        # What the capture was is kept.
        self.assertEqual(row["summary"], "kept")
        self.assertTrue(row["memory_operator_confirmed"])
        self.assertEqual(row["processed_at"], "2026-01-03T10:00:00Z")

    def test_the_sources_see_a_failing_row_that_counts_from_zero(self):
        self.run_cli(OUTAGE)
        processed = state.Store(self.base, dry_run=True)
        row = processed.get(OUTAGE)
        self.assertEqual(
            runner._prior_memory_attempts(processed, OUTAGE),
            {"count": 0, "first": None, "outage": 0, "outage_first": None})
        self.assertNotIn("memory_outage_runs", row)
        self.assertNotIn("memory_outage_first_at", row)
        # The retry paths of every source treat it as not yet captured.
        self.assertFalse(slack_mcp._already_done(processed, OUTAGE))
        self.assertIn("memory_error", row)

    def test_named_refusal_row_is_retried_too(self):
        code, _, _ = self.run_cli(WHATSAPP)
        self.assertEqual(code, 0)
        self.assertEqual(self.ledger()[WHATSAPP]["memory_error"],
                         "target dated after entry")
        self.assert_unchanged_except(WHATSAPP)

    def test_unknown_id(self):
        code, out, err = self.run_cli("gmail:nothing")
        self.assertEqual(code, 1)
        self.assertIn("refused: no ledger row with id gmail:nothing", err)
        self.assertEqual(self.ledger(), self.before)

    def test_wrong_routine_is_refused(self):
        code, _, err = self.run_cli(GMAIL, "--routine", "routine-b")
        self.assertEqual(code, 1)
        self.assertIn("belongs to routine routine-a, not routine-b", err)
        self.assertEqual(self.ledger(), self.before)

    def test_not_parked_says_what_the_row_is(self):
        expected = {
            FAILING: "failing, and retried on every run (2 attempt(s)",
            HELD: "held by a budget or pause stop",
            OTHER: "settled (memory: stored)",
            DONE: "settled (no memory outcome)",
        }
        for item_id, words in expected.items():
            code, _, err = self.run_cli(item_id)
            self.assertEqual(code, 1, item_id)
            self.assertIn("is not parked", err)
            self.assertIn(words, err)
        self.assertEqual(self.ledger(), self.before)

    def test_retrying_twice_refuses_the_second_time(self):
        self.assertEqual(self.run_cli(GMAIL)[0], 0)
        code, _, err = self.run_cli(GMAIL)
        self.assertEqual(code, 1)
        self.assertIn("failing", err)


class RetryAllTest(Case):
    def test_all_without_yes_changes_nothing(self):
        code, out, err = self.run_cli("--all")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        for item_id in (GMAIL, OUTAGE, WHATSAPP):
            self.assertIn(item_id, err)
        self.assertIn("add --yes", err)
        self.assertEqual(self.ledger(), self.before)

    def test_all_yes_retries_every_parked_row_only(self):
        code, out, _ = self.run_cli("--all", "--yes")
        self.assertEqual(code, 0)
        self.assertIn("retrying 3 parked capture(s)", out)
        self.assert_unchanged_except(GMAIL, OUTAGE, WHATSAPP)
        for item_id in (GMAIL, OUTAGE, WHATSAPP):
            self.assertFalse(retry_parked.is_parked(self.ledger()[item_id]))
        self.assertEqual(retry_parked.parked_rows(self.ledger()), [])

    def test_all_with_routine_only_touches_that_routine(self):
        code, _, _ = self.run_cli("--all", "--routine", "routine-b", "--yes")
        self.assertEqual(code, 0)
        self.assert_unchanged_except(OUTAGE)
        self.assertFalse(retry_parked.is_parked(self.ledger()[OUTAGE]))

    def test_all_with_nothing_parked(self):
        code, out, _ = self.run_cli("--all", "--yes", "--routine", "routine-c")
        self.assertEqual(code, 0)
        self.assertIn("no parked captures for routine routine-c", out)
        self.assertEqual(self.ledger(), self.before)

    def test_usage_errors(self):
        for argv in (("--yes",), (GMAIL, "--all"), (GMAIL, "--list"),
                     ("--all", "--list"), (GMAIL, "--yes")):
            code, _, err = self.run_cli(*argv)
            self.assertEqual(code, 2, argv)
            self.assertTrue(err, argv)
        self.assertEqual(self.ledger(), self.before)


class DryRunTest(Case):
    def test_dry_run_one_and_all_write_nothing(self):
        raw = state.state_file(self.base).read_bytes()
        mtime = state.state_file(self.base).stat().st_mtime_ns
        with mock.patch.object(state, "write_atomic") as write:
            code, out, _ = self.run_cli(GMAIL, "--dry-run")
            self.assertEqual(code, 0)
            self.assertIn("would retry 1 parked capture(s)", out)
            self.assertIn(GMAIL, out)
            code, out, _ = self.run_cli("--all", "--dry-run")
            self.assertEqual(code, 0)
            self.assertIn("would retry 3 parked capture(s)", out)
            write.assert_not_called()
        self.assertEqual(state.state_file(self.base).read_bytes(), raw)
        self.assertEqual(state.state_file(self.base).stat().st_mtime_ns, mtime)

    def test_dry_run_refuses_like_a_real_run(self):
        code, _, err = self.run_cli(DONE, "--dry-run")
        self.assertEqual(code, 1)
        self.assertIn("is not parked", err)

    def test_dry_run_takes_no_lock(self):
        with mock.patch.object(state, "RunLock") as lock:
            self.run_cli("--all", "--dry-run")
            self.run_cli()
        lock.assert_not_called()


class LockAndWriteTest(Case):
    def test_real_run_holds_the_run_lock_around_the_read_and_write(self):
        events = []
        real_lock, real_store = state.RunLock, state.Store

        class Spy(real_lock):
            def __enter__(self):
                events.append(("lock", self.wait, self.path.name))
                return super().__enter__()

            def __exit__(self, *exc):
                events.append(("unlock",))
                return super().__exit__(*exc)

        def store(*args, **kwargs):
            if not kwargs.get("dry_run"):
                events.append(("load",))
            return real_store(*args, **kwargs)

        real_write = state.write_atomic

        def write(*args, **kwargs):
            events.append(("write", Path(args[0]).name, kwargs.get("mode")))
            return real_write(*args, **kwargs)

        with mock.patch.object(state, "RunLock", Spy), \
                mock.patch.object(state, "Store", store), \
                mock.patch.object(state, "write_atomic", write):
            self.assertEqual(self.run_cli(GMAIL)[0], 0)
        self.assertEqual(events, [
            ("lock", 30, "run.lock"), ("load",),
            ("write", "processed.json", 0o600), ("unlock",),
        ])
        self.assertEqual(
            sorted(p.name for p in (self.base / "state").iterdir()),
            ["processed.json", "run.lock"])
        mode = state.state_file(self.base).stat().st_mode & 0o777
        self.assertEqual(mode, 0o600)

    def test_a_busy_run_lock_refuses_and_changes_nothing(self):
        real = state.RunLock
        holder = real(self.base, name="run")
        with holder, mock.patch.object(
                state, "RunLock",
                lambda base, name, wait: real(base, name=name, wait=0)):
            code, _, err = self.run_cli(GMAIL)
            all_code, _, _ = self.run_cli("--all", "--yes")
        self.assertEqual((code, all_code), (1, 1))
        self.assertIn("retry later", err)
        self.assertEqual(self.ledger(), self.before)

    def test_ledger_is_read_again_inside_the_lock(self):
        # A run that finished between the preview and the write must not be
        # overwritten with the older copy of the ledger.
        newer = {"rule_id": "routine-a", "source_kind": "gmail",
                 "processed_at": "2026-02-01T00:00:00Z", "memory": "stored"}
        real = state.RunLock

        class Writes(real):
            def __enter__(self):
                state.save(self.path.parent.parent, {
                    **json.loads(state.state_file(
                        self.path.parent.parent).read_text()),
                    "gmail:late": newer})
                return super().__enter__()

        with mock.patch.object(state, "RunLock", Writes):
            self.assertEqual(self.run_cli(GMAIL)[0], 0)
        self.assertEqual(self.ledger()["gmail:late"], newer)
        self.assertFalse(retry_parked.is_parked(self.ledger()[GMAIL]))

    def test_a_row_that_stopped_being_parked_is_refused_inside_the_lock(self):
        real = state.RunLock

        class Settles(real):
            def __enter__(self):
                base = self.path.parent.parent
                rows = json.loads(state.state_file(base).read_text())
                rows[GMAIL] = {"rule_id": "routine-a", "memory": "stored"}
                state.save(base, rows)
                return super().__enter__()

        with mock.patch.object(state, "RunLock", Settles):
            code, _, err = self.run_cli("--all", "--yes", "--routine",
                                        "routine-a")
        self.assertEqual(code, 0)
        rows = self.ledger()
        self.assertEqual(rows[GMAIL], {"rule_id": "routine-a",
                                       "memory": "stored"})
        self.assertIn("memory_error", rows[WHATSAPP])


class SourceNotesTest(Case):
    def test_whatsapp_day_keeps_its_archive_and_is_listed_again(self):
        from workspace_daemon import whatsapp_source
        before = state.Store(self.base, dry_run=True)
        self.assertTrue(whatsapp_source._settled(before.get(WHATSAPP)))
        self.run_cli(WHATSAPP)
        after = state.Store(self.base, dry_run=True)
        # No longer settled: the day is captured again, and the archive,
        # which is only expired for a settled non-parked day, is kept.
        self.assertFalse(whatsapp_source._settled(after.get(WHATSAPP)))


if __name__ == "__main__":
    unittest.main()
