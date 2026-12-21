"""`daemon.py retry-parked`: list parked memory captures, or retry them.

Synthetic ledgers in temp dirs only; no real state file is read or written.
"""
import contextlib
import copy
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import daemon as daemon_cli
from workspace_daemon import alerts, retry_parked, runner, slack_mcp, state, status

GMAIL = "gmail:0a1b2c3d4e5f6071@0a1b2c3d4e5f6072"
GMAIL_SOURCE = "gmail:0a1b2c3d4e5f6071"
OUTAGE = "mila:rec-0001@hash-one"
WHATSAPP_KEY = "whatsapp:chat-one:2026-01-05"
WHATSAPP = f"{WHATSAPP_KEY}@digest-one"
CURSOR = "gchat:space-one:1700000000.000200"
OTHER = "slack_mcp:channel-one:1700000000.000100"
FAILING = "gmail:1111111111111111@2222222222222222"
HELD = "gmail:3333333333333333@4444444444444444"
DONE = "gmail:5555555555555555@6666666666666666"
PENDING = "gmail:7777777777777777@8888888888888888"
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
                      source_id=GMAIL_SOURCE, memory_operator_confirmed=True),
        OUTAGE: parked("routine-b", "mila", "repeated outage", 5,
                       "2026-01-02T09:00:00Z", "network unreachable",
                       source_id="mila:rec-0001", memory_outage_runs=9,
                       memory_outage_first_at="2025-12-30T00:00:00Z"),
        WHATSAPP: parked("routine-a", "whatsapp", "follows_newer", 1,
                         "2026-01-04T08:00:00Z", "target dated after entry",
                         source_id=WHATSAPP_KEY),
        CURSOR: parked("routine-a", "gchat", "attempts", 5,
                       "2026-01-04T09:00:00Z", "store locked",
                       source_id="gchat:space-one"),
        OTHER: {"rule_id": "routine-a", "source_kind": "slack_mcp",
                "processed_at": "2026-01-01T00:00:00Z",
                "memory": "stored", "memory_entry_id": "entry-one",
                "source_id": "slack_mcp:other"},
        FAILING: {"rule_id": "routine-a", "source_kind": "gmail",
                  "processed_at": "2026-01-03T00:00:00Z",
                  "memory_error": "embedder failed", "memory_attempts": 2,
                  "memory_first_attempt_at": "2026-01-03T00:00:00Z"},
        HELD: {"rule_id": "routine-a", "source_kind": "gmail",
               "processed_at": "2026-01-03T00:00:00Z", "memory_held": True},
        DONE: {"rule_id": "routine-b", "source_kind": "gmail",
               "processed_at": "2026-01-03T00:00:00Z"},
        PENDING: {"rule_id": "routine-a", "source_kind": "gmail",
                  "processed_at": "2025-06-01T00:00:00Z",
                  "memory_error": "old parked error",
                  "memory_retry_requested_at": "2026-01-05T00:00:00Z"},
    }


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.archive = self.base / "wa"
        self.set_whatsapp_digest("digest-one")
        self.before = ledger()
        state.save(self.base, copy.deepcopy(self.before))
        self.routines = {"routine-a": {
            "id": "routine-a",
            "source": {"kind": "whatsapp", "archive_dir": str(self.archive)}}}
        for patcher in (mock.patch("daemon.BASE_DIR", self.base),
                        mock.patch.object(daemon_cli, "_routines_by_id",
                                          lambda: self.routines)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def set_whatsapp_digest(self, digest):
        (self.archive / "chats").mkdir(parents=True, exist_ok=True)
        (self.archive / "chats" / "index.json").write_text(json.dumps(
            {"days": {WHATSAPP_KEY: {"digest": digest}}}))

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = daemon_cli.main(["retry-parked", *argv])
        return code, out.getvalue(), err.getvalue()

    def ledger(self):
        return json.loads(state.state_file(self.base).read_text())

    def put(self, rows):
        """Add rows to the ledger on disk (and to the expected copy)."""
        self.before.update(rows)
        state.save(self.base, copy.deepcopy(self.before))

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
        self.assertIn("routine-a: 3 parked", out)
        self.assertIn("routine-b: 1 parked", out)
        for item_id in (GMAIL, OUTAGE, WHATSAPP, CURSOR):
            self.assertIn(item_id, out)
        for item_id in (OTHER, FAILING, HELD, DONE):
            self.assertNotIn(item_id, out)
        self.assertIn("source=gmail parked=2026-01-03T10:00:00Z attempts=5 "
                      "kind=error reason=attempts", out)
        self.assertIn("kind=outage reason=repeated outage", out)
        self.assertIn("9 outage run(s)", out)
        self.assertIn("error: network unreachable", out)
        self.assertEqual(self.ledger(), self.before)

    def test_it_says_whether_a_retry_would_happen(self):
        _, out, _ = self.run_cli("--list")
        lines = out.splitlines()

        def retry_line(item_id):
            return lines[lines.index(f"  {item_id}") + 3]

        self.assertEqual(retry_line(GMAIL), "    retry: yes")
        self.assertEqual(retry_line(OUTAGE), "    retry: yes")
        self.assertEqual(retry_line(WHATSAPP), "    retry: yes")
        self.assertEqual(
            retry_line(CURSOR),
            "    retry: no, gchat does not replay past its cursor; it is "
            "captured again only when its source lists new activity for it")

    def test_reset_rows_not_tried_again_are_listed_as_retry_pending(self):
        _, out, _ = self.run_cli()
        self.assertIn("retry pending: 1", out)
        self.assertIn(f"  {PENDING}", out)
        self.assertIn("reset=2026-01-05T00:00:00Z", out)
        self.run_cli(GMAIL)
        _, out, _ = self.run_cli()
        self.assertIn("retry pending: 2", out)
        self.assertNotIn("routine-a: 3 parked", out)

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
        self.assertFalse(slack_mcp._already_done(processed, OUTAGE))
        self.assertIn("memory_error", row)

    def test_named_refusal_row_is_retried_too(self):
        code, _, _ = self.run_cli(WHATSAPP)
        self.assertEqual(code, 0)
        self.assertEqual(self.ledger()[WHATSAPP]["memory_error"],
                         "target dated after entry")
        self.assert_unchanged_except(WHATSAPP)

    def test_unknown_id(self):
        code, _, err = self.run_cli("gmail:nothing")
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
            PENDING: "already reset, and waiting for its next retry",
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
        self.assertIn("already reset", err)


class SourceAllowlistTest(Case):
    def test_a_cursor_source_is_refused_up_front(self):
        code, _, err = self.run_cli(CURSOR)
        self.assertEqual(code, 1)
        self.assertIn("gchat does not replay past its cursor; it is captured "
                      "again only when its source lists new activity", err)
        self.assertEqual(self.ledger(), self.before)

    def test_every_source_outside_the_allowlist_is_refused(self):
        for kind in ("slack", "gchat", "zoom", "drive_docs", "whisper"):
            row = parked("routine-a", kind, "attempts", 5,
                         "2026-01-04T09:00:00Z", "boom",
                         source_id=f"{kind}:thing")
            self.put({f"{kind}:thing@v1": row})
            code, _, err = self.run_cli(f"{kind}:thing@v1")
            self.assertEqual(code, 1, kind)
            self.assertIn(f"{kind} does not replay past its cursor", err)
        self.assertEqual(self.ledger(), self.before)

    def test_a_row_without_a_source_kind_is_refused(self):
        row = parked("routine-a", None, "attempts", 5,
                     "2026-01-04T09:00:00Z", "boom")
        row.pop("source_kind")
        self.put({"thing@v1": row})
        code, _, err = self.run_cli("thing@v1")
        self.assertEqual(code, 1)
        self.assertIn("does not replay past its cursor", err)

    def test_whatsapp_needs_the_parked_version_to_be_current(self):
        self.set_whatsapp_digest("digest-two")
        code, _, err = self.run_cli(WHATSAPP)
        self.assertEqual(code, 1)
        self.assertIn("the chat-day has changed since", err)
        self.assertEqual(self.ledger(), self.before)

    def test_whatsapp_day_missing_or_expired_is_refused(self):
        (self.archive / "chats" / "index.json").write_text(json.dumps(
            {"days": {WHATSAPP_KEY: {"digest": "digest-one",
                                     "expired": True}}}))
        self.assertIn("no longer in the archive", self.run_cli(WHATSAPP)[2])
        (self.archive / "chats" / "index.json").unlink()
        self.assertIn("no longer in the archive", self.run_cli(WHATSAPP)[2])

    def test_whatsapp_without_routine_config_is_refused(self):
        self.routines = {}
        code, _, err = self.run_cli(WHATSAPP)
        self.assertEqual(code, 1)
        self.assertIn("archive is not known here", err)

    def test_all_skips_refused_rows_and_says_why(self):
        self.set_whatsapp_digest("digest-two")
        code, out, _ = self.run_cli("--all", "--yes")
        self.assertEqual(code, 0)
        self.assertIn("retrying 2 parked capture(s)", out)
        self.assertIn(f"skipped {CURSOR}: gchat does not replay", out)
        self.assertIn(f"skipped {WHATSAPP}: the chat-day has changed", out)
        self.assert_unchanged_except(GMAIL, OUTAGE)

    def test_all_without_routine_config_skips_whatsapp(self):
        self.routines = {}
        code, out, _ = self.run_cli("--all", "--yes", "--routine", "routine-a")
        self.assertEqual(code, 0)
        self.assertIn("retrying 1 parked capture(s)", out)  # gmail only
        self.assertIn(f"skipped {WHATSAPP}: the routine's WhatsApp archive",
                      out)
        self.assert_unchanged_except(GMAIL)

    def test_dry_run_reports_skips_too(self):
        code, out, _ = self.run_cli("--all", "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("would retry 3 parked capture(s)", out)
        self.assertIn(f"skipped {CURSOR}", out)
        self.assertEqual(self.ledger(), self.before)


class SupersededTest(Case):
    def newer(self, **over):
        row = {"rule_id": "routine-a", "source_kind": "gmail",
               "source_id": GMAIL_SOURCE, "memory": "stored",
               "processed_at": "2026-01-09T00:00:00Z"}
        row.update(over)
        self.put({"gmail:0a1b2c3d4e5f6071@0a1b2c3d4e5f6099": row})

    def test_a_newer_settled_version_supersedes_the_parked_row(self):
        self.newer()
        code, _, err = self.run_cli(GMAIL)
        self.assertEqual(code, 1)
        self.assertIn("superseded by gmail:0a1b2c3d4e5f6071@0a1b2c3d4e5f6099",
                      err)
        self.assertEqual(self.ledger(), self.before)

    def test_all_skips_it_and_says_why(self):
        self.newer()
        code, out, _ = self.run_cli("--all", "--yes")
        self.assertEqual(code, 0)
        self.assertIn(f"skipped {GMAIL}: it is superseded by", out)
        self.assert_unchanged_except(OUTAGE, WHATSAPP)

    def test_for_gmail_a_newer_parked_or_failing_row_supersedes_too(self):
        # The Gmail replay looks at the newest row of a source only.
        self.newer(memory=runner.MEMORY_PARKED)
        self.assertEqual(self.run_cli(GMAIL, "--dry-run")[0], 1)
        self.newer(memory_error="still failing", memory=None)
        self.assertEqual(self.run_cli(GMAIL, "--dry-run")[0], 1)

    def test_an_older_or_foreign_row_does_not_supersede(self):
        self.newer(processed_at="2026-01-01T00:00:00Z")
        self.assertEqual(self.run_cli(GMAIL, "--dry-run")[0], 0)
        self.newer(rule_id="routine-b")
        self.assertEqual(self.run_cli(GMAIL, "--dry-run")[0], 0)

    def test_other_sources_ignore_a_newer_parked_or_failing_row(self):
        row = {"rule_id": "routine-b", "source_kind": "mila",
               "source_id": "mila:rec-0001", "processed_at":
               "2026-01-09T00:00:00Z"}
        self.put({"mila:rec-0001@hash-two": dict(
            row, memory=runner.MEMORY_PARKED)})
        self.assertEqual(self.run_cli(OUTAGE, "--dry-run")[0], 0)
        self.put({"mila:rec-0001@hash-two": dict(
            row, memory_error="still failing")})
        self.assertEqual(self.run_cli(OUTAGE, "--dry-run")[0], 0)


class RetryAllTest(Case):
    def test_all_without_yes_changes_nothing(self):
        code, out, err = self.run_cli("--all")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        for item_id in (GMAIL, OUTAGE, WHATSAPP):
            self.assertIn(item_id, err)
        self.assertIn(f"skipped {CURSOR}", err)
        self.assertIn("add --yes", err)
        self.assertEqual(self.ledger(), self.before)

    def test_all_yes_retries_every_retryable_parked_row_only(self):
        code, out, _ = self.run_cli("--all", "--yes")
        self.assertEqual(code, 0)
        self.assertIn("retrying 3 parked capture(s)", out)
        self.assert_unchanged_except(GMAIL, OUTAGE, WHATSAPP)
        for item_id in (GMAIL, OUTAGE, WHATSAPP):
            self.assertFalse(retry_parked.is_parked(self.ledger()[item_id]))
        self.assertTrue(retry_parked.is_parked(self.ledger()[CURSOR]))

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
        code, _, err = self.run_cli(CURSOR, "--dry-run")
        self.assertEqual(code, 1)
        self.assertIn("does not replay past its cursor", err)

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
                base = self.path.parent.parent
                state.save(base, {
                    **json.loads(state.state_file(base).read_text()),
                    "gmail:late": newer})
                return super().__enter__()

        with mock.patch.object(state, "RunLock", Writes):
            self.assertEqual(self.run_cli(GMAIL)[0], 0)
        self.assertEqual(self.ledger()["gmail:late"], newer)
        self.assertFalse(retry_parked.is_parked(self.ledger()[GMAIL]))

    def test_a_row_that_stopped_being_parked_is_not_touched(self):
        real = state.RunLock

        class Settles(real):
            def __enter__(self):
                base = self.path.parent.parent
                rows = json.loads(state.state_file(base).read_text())
                rows[GMAIL] = {"rule_id": "routine-a", "memory": "stored"}
                state.save(base, rows)
                return super().__enter__()

        with mock.patch.object(state, "RunLock", Settles):
            code, _, _ = self.run_cli("--all", "--yes", "--routine",
                                      "routine-a")
        self.assertEqual(code, 0)
        rows = self.ledger()
        self.assertEqual(rows[GMAIL], {"rule_id": "routine-a",
                                       "memory": "stored"})
        self.assertIn("memory_error", rows[WHATSAPP])


class StatusTest(Case):
    """A reset row is `retry pending`, not a fresh failure."""

    NOW = time.mktime((2026, 1, 5, 12, 0, 0, 0, 0, 0))

    def rows(self, ledger_rows):
        state.save(self.base, ledger_rows)
        return status.routine_rows(
            self.base, [{"id": "routine-a", "enabled": True,
                         "source": {"kind": "gmail"}}],
            {}, now=self.NOW)[0]

    def test_counts_retry_pending_whatever_the_age_and_not_as_a_failure(self):
        old = {"rule_id": "routine-a", "source_kind": "gmail",
               "memory_error": "boom", "memory_outage_runs": 9,
               "processed_at": "2025-01-01T00:00:00Z",
               "memory_retry_requested_at": "2026-01-05T00:00:00Z"}
        fresh = dict(old, processed_at="2026-01-05T11:00:00Z")
        row = self.rows({"a": old, "b": fresh})
        self.assertEqual(row["retry_pending"], 2)
        self.assertNotIn("memory sink", row["issues"])
        self.assertNotIn("outage", row["issues"])
        self.assertEqual(row["issues"], "-")

    def test_a_plain_recent_failure_still_counts_as_one(self):
        failing = {"rule_id": "routine-a", "source_kind": "gmail",
                   "memory_error": "boom",
                   "processed_at": "2026-01-05T11:00:00Z"}
        row = self.rows({"a": failing})
        self.assertEqual(row["retry_pending"], 0)
        self.assertEqual(row["issues"], "1 memory sink")

    def test_alert_facts_do_not_re_raise_the_old_error(self):
        state.save(self.base, {"a": {
            "rule_id": "routine-a", "source_kind": "gmail",
            "memory_error": "old parked error",
            "processed_at": "2026-01-05T11:00:00Z",
            "memory_retry_requested_at": "2026-01-05T11:30:00Z"}})
        facts = alerts._ledger_facts(self.base, self.NOW)
        self.assertEqual(
            facts.get("routine-a", {}).get("memory_errors", []), [])

    def test_status_text_names_them(self):
        old = {"rule_id": "routine-a", "source_kind": "gmail",
               "memory_error": "boom", "processed_at": "2025-01-01T00:00:00Z",
               "memory_retry_requested_at": "2026-01-05T00:00:00Z"}
        state.save(self.base, {"a": old})
        with mock.patch.object(status, "probe_launchd",
                               return_value={"loaded": False,
                                             "detail": "test"}):
            text, _healthy = status.render(
                self.base, [{"id": "routine-a", "enabled": True,
                             "source": {"kind": "gmail"}}], now=self.NOW)
        self.assertIn("Info: routine-a: 1 item(s) retry pending", text)


class StoppedCallStatusTest(StatusTest):
    """A model call stopped by its limit is waiting for another try: status
    says so, and tells a setting that stops every call from one large item."""

    test_counts_retry_pending_whatever_the_age_and_not_as_a_failure = None
    test_a_plain_recent_failure_still_counts_as_one = None
    test_alert_facts_do_not_re_raise_the_old_error = None
    test_status_text_names_them = None

    STOP = {"rule_id": "routine-a", "source_kind": "gmail",
            "analyze_error": "claude run failed: result subtype "
                             "error_max_budget_usd",
            "processed_at": "2026-01-05T11:00:00Z"}

    def text(self, ledger_rows):
        state.save(self.base, ledger_rows)
        with mock.patch.object(status, "probe_launchd",
                               return_value={"loaded": False,
                                             "detail": "test"}):
            return status.render(
                self.base, [{"id": "routine-a", "enabled": True,
                             "source": {"kind": "gmail"}}], now=self.NOW)[0]

    def test_a_stop_waiting_for_its_second_try(self):
        counted = dict(self.STOP, analyze_attempts=1,
                       analyze_first_attempt_at="2026-01-05T11:00:00Z")
        unsettled = dict(self.STOP, analyze_unsettled=True)
        row = self.rows({"a": counted, "b": unsettled})
        self.assertEqual((row["stop_waiting"], row["stop_setting"]), (2, 0))
        self.assertEqual(row["issues"], "-")  # the run's errors alert already
        self.assertIn(
            "Info: routine-a: 2 item(s) whose model call was stopped by its "
            "limit, tried again on the next run (parked at its second "
            "counted stop)",
            self.text({"a": counted, "b": unsettled}))

    def test_stops_a_run_did_not_count_point_at_the_setting(self):
        exempt = dict(self.STOP, analyze_exempt_runs=2,
                      analyze_exempt_first_at="2026-01-05T10:45:00Z",
                      analyze_exempt_spend_usd=0.5)
        rows = {"a": exempt, "b": dict(exempt), "c": dict(exempt)}
        row = self.rows(rows)
        self.assertEqual((row["stop_waiting"], row["stop_setting"]), (0, 3))
        text = self.text(rows)
        self.assertIn("Info: routine-a: 3 item(s) not captured because every "
                      "model call of the run was stopped by its limit; check "
                      "the limit the run's errors name (usually "
                      "analyze.max_budget_usd)", text)
        self.assertNotIn("whose model call was stopped", text)

    def test_a_row_with_a_counted_stop_is_waiting_whatever_else_it_has(self):
        # an uncounted run (or a run cut short) and then a counted stop: the
        # last run showed the setting works, and the next stop parks it
        both = dict(self.STOP, analyze_attempts=1,
                    analyze_first_attempt_at="2026-01-05T11:00:00Z",
                    analyze_exempt_runs=1,
                    analyze_exempt_first_at="2026-01-05T10:45:00Z",
                    analyze_exempt_spend_usd=0.25)
        row = self.rows({"a": both})
        self.assertEqual((row["stop_waiting"], row["stop_setting"]), (1, 0))
        self.assertNotIn("every model call", self.text({"a": both}))

    def test_an_old_row_and_a_settled_row_are_not_counted(self):
        old = dict(self.STOP, processed_at="2025-12-01T00:00:00Z")
        parked = {"rule_id": "routine-a", "source_kind": "gmail",
                  "memory": "memory_error_parked",
                  "memory_parked_stage": "analyze",
                  "processed_at": "2026-01-05T11:00:00Z"}
        row = self.rows({"a": old, "b": parked})
        self.assertEqual((row["stop_waiting"], row["stop_setting"]), (0, 0))
        self.assertEqual(row["issues"], "1 memory parked")


class SinkStopStatusTest(StoppedCallStatusTest):
    """The same for a stop in the memory step's own model call."""

    SINK = {"rule_id": "routine-a", "source_kind": "gmail",
            "memory_error": "claude run failed: result subtype "
                            "error_max_budget_usd",
            "processed_at": "2026-01-05T11:00:00Z"}

    def sink(self, rows):
        row = self.rows(rows)
        return (row["sink_stop_waiting"], row["sink_stop_setting"])

    def test_a_sink_stop_is_named(self):
        uncounted = dict(self.SINK, memory_stop_runs=2,
                         memory_stop_first_at="2026-01-05T10:45:00Z",
                         memory_stop_spend_usd=0.5)
        counted = dict(uncounted, memory_attempts=1,
                       memory_first_attempt_at="2026-01-05T10:00:00Z")
        unsettled = dict(self.SINK, memory_stop_unsettled=True)
        rows = {"a": uncounted, "b": dict(uncounted), "c": counted,
                "d": unsettled}
        self.assertEqual(self.sink(rows), (2, 2))
        text = self.text(rows)
        self.assertIn("Info: routine-a: 2 item(s) not stored because every "
                      "model call of the memory step of the run was stopped "
                      "by its limit", text)
        self.assertIn("Info: routine-a: 2 item(s) whose memory step's model "
                      "call was stopped by its limit, tried again on the "
                      "next run", text)

    def test_a_plain_memory_error_is_not_a_stop(self):
        plain = dict(self.SINK, memory_error="boom", memory_attempts=1)
        self.assertEqual(self.sink({"a": plain}), (0, 0))
        text = self.text({"a": plain})
        self.assertNotIn("memory step's model call", text)
        self.assertNotIn("memory step of the run", text)

    def test_an_old_or_reset_sink_stop_is_not_counted(self):
        old = dict(self.SINK, memory_stop_runs=2,
                   processed_at="2025-12-01T00:00:00Z")
        reset = dict(self.SINK, memory_stop_runs=2,
                     memory_retry_requested_at="2026-01-05T00:00:00Z")
        self.assertEqual(self.sink({"a": old, "b": reset}), (0, 0))

    def test_a_later_failure_is_not_labelled_a_limit_stop(self):
        # counters of an earlier stop stay on the row; the latest error is
        # a store outage
        later = dict(self.SINK, memory_stop_runs=2,
                     memory_error="memory store unreachable: connection "
                                  "refused")
        self.assertEqual(self.sink({"a": later}), (0, 0))
        self.assertNotIn("memory step", self.text({"a": later}))
        row = self.rows({"a": later})
        self.assertEqual(row["issues"], "1 memory sink")

    def test_a_sink_stop_is_still_a_memory_error(self):
        row = self.rows({"a": dict(self.SINK, memory_stop_runs=1)})
        self.assertEqual(row["issues"], "1 memory sink")


if __name__ == "__main__":
    unittest.main()
