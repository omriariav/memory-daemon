"""retry-parked for the cursor sources slack_mcp and gmail_mcp.

A parked capture of these sources is behind its cursor. `retry-parked` marks
the row, and the source's listing offers the marked row from the ledger, under
the same candidate id: no cursor is moved (workspace_daemon/replay.py).

Everything runs through runner.run with the fake connectors of the two source
test modules (their setUp and helpers are borrowed, not subclassed, so none of
their tests run again here). Synthetic data only.
"""
import contextlib
import io
import json
import unittest
from unittest import mock

import daemon as daemon_cli
import test_gmail_mcp as g
import test_slack_dm_sessions as dm
import test_slack_mcp as s
from workspace_daemon import (
    claude_bridge, config, gmail_mcp, memory_sink, replay, retry_parked, runner,
    slack_mcp, slack_source, state,
)

HOUR = 3600


class ReplayCase(unittest.TestCase):
    """What the two sources share: runs with a memory store that fails for
    chosen candidates, and the files of the checkout."""

    RID = None

    def start(self):
        self.captures = []  # (run number, candidate id), every capture call
        self.runs = 0
        self.failing = {}  # candidate id -> error text

    def run_once(self, spec):
        self.runs += 1
        self.clock[0] += HOUR

        def capture(routine, item, summary):
            self.captures.append((self.runs, item["id"]))
            if item["id"] in self.failing:
                raise RuntimeError(self.failing[item["id"]])
            return {"memory": "created",
                    "memory_entry_id": f"entry-{len(self.captures)}"}

        with mock.patch.object(memory_sink, "capture", side_effect=capture):
            return runner.run(self.base, [spec])

    def captured_in_last_run(self):
        return [item for run, item in self.captures if run == self.runs]

    def ledger(self):
        return json.loads((self.base / "state" / "processed.json").read_text())

    def files(self):
        """Every state file as bytes: what a command may or may not change."""
        return {
            path.name: path.read_bytes()
            for path in sorted((self.base / "state").iterdir())
            if path.is_file() and not path.name.endswith(".lock")
        }

    def retry(self, spec, *ids, **kw):
        if ids:
            (kw["candidate_id"],) = ids
        return retry_parked.retry(
            self.base, routines={self.RID: spec}, **kw)

    def park(self, spec, item_id, error="store refused this one"):
        """Two failures an hour apart park it; one more run moves the cursor
        past it."""
        self.failing[item_id] = error
        self.run_once(spec)
        self.assertIn("memory_error", self.ledger()[item_id])
        self.run_once(spec)
        self.assertEqual(
            self.ledger()[item_id]["memory"], runner.MEMORY_PARKED)
        self.run_once(spec)
        self.assertEqual(self.captured_in_last_run(), [])


# --- slack_mcp ---------------------------------------------------------------

ITEM = s.ts_at(1000)
NEIGHBOUR = s.ts_at(2000)
NEIGHBOUR_REPLY = s.ts_at(3000)
THIRD = s.ts_at(4000)
ITEM_ID = f"slack:{s.CHAN}:{ITEM}@{ITEM}"
NEIGHBOUR_ID = f"slack:{s.CHAN}:{NEIGHBOUR}@{NEIGHBOUR_REPLY}"
THIRD_ID = f"slack:{s.CHAN}:{THIRD}@{THIRD}"


class SlackCase(ReplayCase):
    RID = "slack-mcp-test"
    utc_now = s.RunnerTest.utc_now
    cursor = s.RunnerTest.cursor

    def setUp(self):
        s.RunnerTest.setUp(self)
        self.start()
        self.stop_on = None
        self.afters = []
        self.hits = [
            {"ts": ITEM},
            {"ts": NEIGHBOUR},
            {"ts": NEIGHBOUR_REPLY, "root": NEIGHBOUR},
            {"ts": THIRD},
        ]
        self.connector.search = self.search
        self.connector.thread = lambda a: s.thread_text(
            a["message_ts"], parent_text=f"parent of {a['message_ts']}",
            replies=[(h["ts"], s.BOB, "a reply") for h in self.hits
                     if h.get("root") == a["message_ts"]])

    def analyze(self, routine_, prompt):
        self.prompts.append(prompt)
        if self.stop_on and self.stop_on in prompt:
            raise claude_bridge.BridgeLimitStop("error_max_budget_usd")
        return "A summary."

    def search(self, args):
        self.afters.append(args["after"])
        return s.search_text(
            [h for h in self.hits if float(h["ts"]) >= args["after"]])

    def spec(self, **over):
        spec = s.routine(self.base / "vault", **over)
        spec["memory"] = {"store": "/store", "type": "note",
                          "max_error_attempts": 2}
        return spec

    def thread_reads(self, since):
        return [
            json.loads(line.split(". ", 1)[1])["message_ts"]
            for prompt, (names, _) in list(
                zip(self.connector.prompts, self.connector.calls))[since:]
            if names == [s.THREAD]
            for line in prompt.splitlines()
            if line[:1].isdigit() and ". {" in line
        ]


class SlackReplayTest(SlackCase):
    def test_a_parked_thread_is_captured_from_the_ledger_and_nothing_twice(
            self):
        spec = self.spec()
        self.park(spec, ITEM_ID)
        parked = self.ledger()
        self.assertEqual(set(parked), {ITEM_ID, NEIGHBOUR_ID, THIRD_ID})
        cursor = self.cursor(spec)
        self.assertEqual(cursor, self.utc_now())  # past the parked thread
        cursors = self.files()["cursors.json"]

        self.assertEqual(self.retry(spec, ITEM_ID), ([ITEM_ID], []))
        row = self.ledger()[ITEM_ID]
        self.assertTrue(retry_parked.is_retry_pending(row))
        self.assertEqual(row[replay.MARK], row["memory_retry_requested_at"])
        self.assertEqual(self.files()["cursors.json"], cursors)

        del self.failing[ITEM_ID]
        calls, searches = len(self.connector.calls), len(self.afters)
        totals = self.run_once(spec)
        self.assertEqual(totals["errors"], 0)
        self.assertEqual(self.captured_in_last_run(), [ITEM_ID])
        self.assertEqual(self.thread_reads(calls), [ITEM])
        after = self.ledger()
        self.assertEqual(set(after), set(parked))  # no second version
        self.assertEqual(after[ITEM_ID]["memory"], "created")
        for key in ("memory_error", "memory_retry_requested_at", replay.MARK,
                    replay.FIELD, "memory_attempts", "memory_parked_reason"):
            self.assertNotIn(key, after[ITEM_ID])
        for other in (NEIGHBOUR_ID, THIRD_ID):
            self.assertEqual(after[other], parked[other])
        # The search window was the usual one (cursor - overlap), far past
        # the parked thread, and the cursor moved on as on any clean run.
        self.assertEqual(
            self.afters[searches:],
            [int(slack_source._rfc3339_epoch(cursor)) - HOUR])
        self.assertGreater(self.afters[-1], float(THIRD))
        self.assertEqual(self.cursor(spec), self.utc_now())

        calls = len(self.connector.calls)
        self.run_once(spec)
        self.assertEqual(self.captured_in_last_run(), [])
        self.assertEqual(self.connector.tools_called()[calls:], [s.SEARCH])
        self.assertEqual(self.ledger(), after)

    def test_a_retry_that_fails_again_is_offered_until_it_parks_again(self):
        spec = self.spec()
        self.park(spec, ITEM_ID)
        self.retry(spec, ITEM_ID)
        mark = self.ledger()[ITEM_ID][replay.MARK]

        totals = self.run_once(spec)
        self.assertEqual(totals["errors"], 1)
        row = self.ledger()[ITEM_ID]
        self.assertEqual(row["memory_attempts"], 1)  # counts from 0 again
        self.assertNotIn("memory_retry_requested_at", row)  # it was tried
        self.assertEqual(row[replay.MARK], mark)  # still offered
        self.assertEqual(row["processed_at"], self.utc_now())
        # A capture offered from the ledger holds no cursor.
        self.assertEqual(self.cursor(spec), self.utc_now())

        self.run_once(spec)
        self.assertEqual(self.captured_in_last_run(), [ITEM_ID])
        row = self.ledger()[ITEM_ID]
        self.assertEqual(row["memory"], runner.MEMORY_PARKED)
        self.assertNotIn(replay.MARK, row)  # parked: the retry is over
        self.assertIn(replay.FIELD, row)
        self.run_once(spec)
        self.assertEqual(self.captured_in_last_run(), [])

        self.retry(spec, ITEM_ID)
        del self.failing[ITEM_ID]
        self.run_once(spec)
        self.assertEqual(self.captured_in_last_run(), [ITEM_ID])
        self.assertEqual(self.ledger()[ITEM_ID]["memory"], "created")

    def test_a_hold_keeps_the_mark_and_the_row_is_offered_again(self):
        # A budget or pause stop in the memory step rewrites the row as held:
        # not a failure, and the retry that was asked for is still owed.
        spec = self.spec()
        self.park(spec, ITEM_ID)
        self.retry(spec, ITEM_ID)
        mark = self.ledger()[ITEM_ID][replay.MARK]
        self.clock[0] += HOUR
        with mock.patch.object(
                memory_sink, "capture",
                side_effect=claude_bridge.PausedError("paused")):
            runner.run(self.base, [spec])
        row = self.ledger()[ITEM_ID]
        self.assertTrue(row["memory_held"])
        self.assertNotIn("memory_error", row)
        self.assertEqual(row[replay.MARK], mark)
        self.assertIn(replay.FIELD, row)
        self.assertEqual(self.cursor(spec), self.utc_now())  # holds no cursor
        del self.failing[ITEM_ID]
        self.run_once(spec)
        self.assertEqual(self.captured_in_last_run(), [ITEM_ID])
        row = self.ledger()[ITEM_ID]
        self.assertEqual(row["memory"], "created")
        self.assertNotIn(replay.MARK, row)

    def test_a_read_that_fails_keeps_the_row_marked_and_the_cursor_free(self):
        spec = self.spec()
        self.park(spec, ITEM_ID)
        self.retry(spec, ITEM_ID)
        before = self.ledger()[ITEM_ID]
        self.connector.errors = lambda tool, a: tool == s.THREAD
        self.run_once(spec)
        self.assertEqual(self.captured_in_last_run(), [])
        self.assertEqual(self.ledger()[ITEM_ID], before)
        self.assertEqual(self.cursor(spec), self.utc_now())
        self.connector.errors = lambda tool, a: False
        del self.failing[ITEM_ID]
        self.run_once(spec)
        self.assertEqual(self.captured_in_last_run(), [ITEM_ID])

    def test_a_row_without_the_listing_record_is_refused(self):
        spec = self.spec()
        self.park(spec, ITEM_ID)
        rows = self.ledger()
        del rows[ITEM_ID][replay.FIELD]  # as parked before the change
        state.save(self.base, rows)
        before = self.files()
        with self.assertRaises(retry_parked.RetryRefused) as caught:
            self.retry(spec, ITEM_ID)
        self.assertIn("no record of how the thread was listed",
                      str(caught.exception))
        self.assertIn("parked before the daemon kept one",
                      str(caught.exception))
        ids, skipped = self.retry(spec, everything=True)
        self.assertEqual(ids, [])
        self.assertEqual([item for item, _reason in skipped], [ITEM_ID])
        self.assertEqual(self.files(), before)

    def test_what_else_is_refused(self):
        spec = self.spec()
        self.park(spec, ITEM_ID)
        before = self.files()
        for changed, text in (
            (self.spec(channels=[s.CHAN2]), "not configured any more"),
            (self.spec(exclude_channels=[s.CHAN]), "excluded from capture"),
        ):
            with self.assertRaises(retry_parked.RetryRefused) as caught:
                self.retry(changed, ITEM_ID)
            self.assertIn(text, str(caught.exception))
        with self.assertRaises(retry_parked.RetryRefused) as caught:
            retry_parked.retry(self.base, ITEM_ID, routines={})
        self.assertIn("routine's config is not known", str(caught.exception))
        rows = self.ledger()
        rows[ITEM_ID][replay.FIELD]["hits"] = ["not a timestamp"]
        state.save(self.base, rows)
        with self.assertRaises(retry_parked.RetryRefused) as caught:
            self.retry(spec, ITEM_ID)
        self.assertIn("not usable", str(caught.exception))
        state.save(self.base, json.loads(before["processed.json"]))
        self.assertEqual(self.files(), before)

    def test_a_dry_run_changes_nothing(self):
        spec = self.spec()
        self.park(spec, ITEM_ID)
        before = self.files()
        self.assertEqual(
            self.retry(spec, ITEM_ID, dry_run=True), ([ITEM_ID], []))
        self.assertEqual(
            self.retry(spec, everything=True, dry_run=True), ([ITEM_ID], []))
        self.assertEqual(self.files(), before)
        self.run_once(spec)
        self.assertEqual(self.captured_in_last_run(), [])

    def test_the_retry_is_one_ledger_write_and_dying_in_it_changes_nothing(
            self):
        spec = self.spec()
        self.park(spec, ITEM_ID)
        before = self.files()
        real = state.write_atomic

        def dies(path, text, **kw):
            raise OSError("the process died here")

        with mock.patch.object(state, "write_atomic", dies):
            with self.assertRaises(OSError):
                self.retry(spec, ITEM_ID)
        self.assertEqual(self.files(), before)  # still parked, cursor as was
        self.run_once(spec)
        self.assertEqual(self.captured_in_last_run(), [])

        written = []

        def spy(path, text, **kw):
            written.append(path.name)
            return real(path, text, **kw)

        with mock.patch.object(state, "write_atomic", spy):
            self.retry(spec, ITEM_ID)
        # One write, of the ledger: no cursor, so no second write to lose.
        self.assertEqual(written, ["processed.json"])
        del self.failing[ITEM_ID]
        self.run_once(spec)
        self.assertEqual(self.captured_in_last_run(), [ITEM_ID])

    def test_a_cursor_that_still_reaches_the_thread_offers_it_once(self):
        # Retried right after it parked: its cursor is still held at it, so
        # the window lists the thread itself. One candidate, not two.
        spec = self.spec()
        self.failing[ITEM_ID] = "store refused this one"
        self.run_once(spec)
        self.run_once(spec)
        self.assertEqual(
            self.ledger()[ITEM_ID]["memory"], runner.MEMORY_PARKED)
        held = self.cursor(spec)
        self.assertEqual(held, slack_mcp._rfc3339(float(ITEM)))
        self.retry(spec, ITEM_ID)
        self.assertEqual(self.cursor(spec), held)  # left alone
        del self.failing[ITEM_ID]
        calls = len(self.connector.calls)
        self.run_once(spec)
        self.assertEqual(self.captured_in_last_run(), [ITEM_ID])
        self.assertEqual(self.thread_reads(calls), [ITEM])
        self.assertEqual(self.ledger()[ITEM_ID]["memory"], "created")
        self.assertEqual(self.cursor(spec), self.utc_now())

    def test_a_thread_that_grew_is_one_candidate_under_its_new_version(self):
        spec = self.spec()
        self.park(spec, ITEM_ID)
        self.retry(spec, ITEM_ID)
        reply = f"{int(self.clock[0]) + 60}.000100"
        self.hits.append({"ts": reply, "root": ITEM})
        del self.failing[ITEM_ID]
        calls = len(self.connector.calls)
        self.run_once(spec)
        new_id = f"slack:{s.CHAN}:{ITEM}@{reply}"
        self.assertEqual(self.captured_in_last_run(), [new_id])
        self.assertEqual(self.thread_reads(calls), [ITEM])
        rows = self.ledger()
        self.assertEqual(rows[new_id]["memory"], "created")
        # The reset row is resolved by the capture of the newer version.
        self.assertEqual(set(rows), {new_id, NEIGHBOUR_ID, THIRD_ID})
        self.run_once(spec)
        self.assertEqual(self.captured_in_last_run(), [])

    def test_a_grown_thread_that_fails_keeps_the_mark_on_its_new_row(self):
        spec = self.spec()
        self.park(spec, ITEM_ID)
        self.retry(spec, ITEM_ID)
        mark = self.ledger()[ITEM_ID][replay.MARK]
        reply = f"{int(self.clock[0]) + 60}.000100"
        self.hits.append({"ts": reply, "root": ITEM})
        new_id = f"slack:{s.CHAN}:{ITEM}@{reply}"
        self.failing[new_id] = "store refused the newer one"
        self.run_once(spec)
        self.assertEqual(self.captured_in_last_run(), [new_id])
        row = self.ledger()[new_id]
        self.assertEqual(row[replay.MARK], mark)
        self.assertEqual(sorted(row[replay.FIELD]["hits"]), [ITEM, reply])
        del self.failing[new_id]
        self.run_once(spec)
        self.assertEqual(self.captured_in_last_run(), [new_id])
        self.assertEqual(
            set(self.ledger()), {new_id, NEIGHBOUR_ID, THIRD_ID})

    def test_an_older_version_with_a_later_row_is_refused(self):
        spec = self.spec()
        self.park(spec, ITEM_ID)
        reply = f"{int(self.clock[0]) + 60}.000100"
        self.hits.append({"ts": reply, "root": ITEM})
        self.run_once(spec)  # the newer version is captured
        new_id = f"slack:{s.CHAN}:{ITEM}@{reply}"
        self.assertEqual(self.captured_in_last_run(), [new_id])
        before = self.files()
        with self.assertRaises(retry_parked.RetryRefused) as caught:
            self.retry(spec, ITEM_ID)
        self.assertIn(f"superseded by {new_id}", str(caught.exception))
        self.assertEqual(self.files(), before)

    def test_two_parked_threads_of_one_cursor_and_the_replay_cap(self):
        spec = self.spec()
        self.failing[ITEM_ID] = "alpha refused"
        self.failing[THIRD_ID] = "beta mismatch"
        self.run_once(spec)
        self.run_once(spec)
        self.run_once(spec)
        rows = self.ledger()
        for item_id in (ITEM_ID, THIRD_ID):
            self.assertEqual(rows[item_id]["memory"], runner.MEMORY_PARKED)
        self.assertEqual(self.cursor(spec), self.utc_now())
        ids, skipped = self.retry(spec, everything=True)
        self.assertEqual((sorted(ids), skipped), ([ITEM_ID, THIRD_ID], []))
        self.failing.clear()
        logged = []
        with mock.patch.object(replay, "MAX_PER_RUN", 1), \
                mock.patch.object(slack_mcp, "log", logged.append):
            self.run_once(spec)
            self.assertEqual(self.captured_in_last_run(), [ITEM_ID])  # oldest
            self.assertTrue(any(
                "1 retried thread(s) over the replay cap (1 a run)" in line
                for line in logged), logged)
            self.run_once(spec)
            self.assertEqual(self.captured_in_last_run(), [THIRD_ID])
        rows = self.ledger()
        self.assertEqual(set(rows), {ITEM_ID, NEIGHBOUR_ID, THIRD_ID})
        for item_id in (ITEM_ID, THIRD_ID):
            self.assertEqual(rows[item_id]["memory"], "created")
        self.run_once(spec)
        self.assertEqual(self.captured_in_last_run(), [])

    def test_both_parked_threads_come_back_in_one_run_within_the_cap(self):
        spec = self.spec()
        self.failing[ITEM_ID] = "alpha refused"
        self.failing[THIRD_ID] = "beta mismatch"
        for _ in range(3):
            self.run_once(spec)
        self.retry(spec, everything=True)
        self.failing.clear()
        self.run_once(spec)
        self.assertEqual(self.captured_in_last_run(), [ITEM_ID, THIRD_ID])

    def test_only_a_marked_row_is_offered_from_the_ledger(self):
        # A failing row behind its cursor that no retry asked for stays as it
        # was before: not offered.
        spec = self.spec()
        self.park(spec, ITEM_ID)
        rows = self.ledger()
        row = retry_parked.reset_entry(rows[ITEM_ID])
        del row[replay.MARK]
        state.save(self.base, dict(rows, **{ITEM_ID: row}))
        del self.failing[ITEM_ID]
        self.run_once(spec)
        self.assertEqual(self.captured_in_last_run(), [])

    def check_parked_as_unlisted(self, logged, reason=runner.UNLISTED_REASON):
        row = self.ledger()[ITEM_ID]
        self.assertEqual(row["memory"], runner.MEMORY_PARKED)
        self.assertEqual(row["memory_parked_reason"], reason)
        self.assertEqual(row["memory_parked_error"], "store refused this one")
        for key in ("memory_error", "memory_retry_requested_at", replay.MARK):
            self.assertNotIn(key, row)
        self.assertIn(replay.FIELD, row)
        self.assertEqual(
            sum(f"({reason}:" in line for line in logged), 1, logged)

    def test_a_marked_row_of_a_removed_channel_is_parked_again(self):
        for gone, reason in (({"channels": [s.CHAN2]}, runner.UNLISTED_REASON),
                             ({"exclude_channels": [s.CHAN]},
                              runner.EXCLUDED_REASON)):
            with self.subTest(gone=gone):
                self.setUp()
                spec, other = self.spec(), self.spec(**gone)
                self.park(spec, ITEM_ID)
                self.retry(spec, ITEM_ID)
                del self.failing[ITEM_ID]
                logged = []
                with mock.patch.object(runner, "log", logged.append):
                    self.run_once(other)
                    self.run_once(other)  # said once, not on every run
                self.assertEqual(self.captured_in_last_run(), [])
                self.check_parked_as_unlisted(logged, reason)
                with self.assertRaises(retry_parked.RetryRefused):
                    self.retry(other, ITEM_ID)
                # The channel is back: it can be asked for again.
                self.retry(spec, ITEM_ID)
                self.run_once(spec)
                self.assertEqual(self.captured_in_last_run(), [ITEM_ID])

    def test_a_marked_row_of_a_deleted_routine_is_parked(self):
        spec = self.spec()
        self.park(spec, ITEM_ID)
        self.retry(spec, ITEM_ID)
        other = dict(self.spec(), id="another-routine")
        other["source"] = dict(other["source"], channels=[s.CHAN2])
        logged = []
        with mock.patch.object(runner, "log", logged.append):
            self.run_once(other)  # `spec`'s routine is gone from the config
        self.assertEqual(self.captured_in_last_run(), [])
        row = self.ledger()[ITEM_ID]
        self.assertEqual(row["memory"], runner.MEMORY_PARKED)
        self.assertEqual(row["memory_parked_reason"],
                         runner.ROUTINE_GONE_REASON)
        for key in ("memory_error", replay.MARK):
            self.assertNotIn(key, row)
        self.assertEqual(
            sum(f"({runner.ROUTINE_GONE_REASON}:" in line
                for line in logged), 1, logged)
        self.run_once(other)  # parked: said once, not again
        self.assertEqual(self.ledger()[ITEM_ID], row)

    def test_a_routine_file_discovery_skipped_parks_nothing_as_deleted(self):
        spec = self.spec()
        self.park(spec, ITEM_ID)
        self.retry(spec, ITEM_ID)
        other = dict(self.spec(), id="another-routine")
        other["source"] = dict(other["source"], channels=[s.CHAN2])
        directory = config.routines_dir(self.base)
        directory.mkdir(parents=True, exist_ok=True)
        empty = directory / "slack-mcp-test.yaml"  # emptied: discover skips it
        empty.write_text("")
        self.run_once(other)
        row = self.ledger()[ITEM_ID]
        self.assertNotIn("memory_parked_reason", row)
        self.assertIn(replay.MARK, row)
        empty.unlink()  # now the routine is really gone
        self.run_once(other)
        self.assertEqual(self.ledger()[ITEM_ID]["memory_parked_reason"],
                         runner.ROUTINE_GONE_REASON)

    def test_a_marked_row_of_a_disabled_routine_is_left_alone(self):
        spec = self.spec()
        self.park(spec, ITEM_ID)
        self.retry(spec, ITEM_ID)
        before = self.ledger()[ITEM_ID]
        self.run_once(dict(spec, enabled=False))
        self.assertEqual(self.ledger()[ITEM_ID], before)

    def test_a_dry_run_parks_no_unlisted_row(self):
        spec = self.spec()
        self.park(spec, ITEM_ID)
        self.retry(spec, ITEM_ID)
        before = self.ledger()
        runner._settle_unlisted_retries(
            [self.spec(channels=[s.CHAN2])], state.Store(self.base), True)
        self.assertEqual(self.ledger(), before)

    def test_a_replay_takes_one_of_the_runs_thread_slots(self):
        spec = self.spec()
        self.park(spec, ITEM_ID)
        self.retry(spec, ITEM_ID)
        del self.failing[ITEM_ID]
        new = f"{int(self.clock[0]) - 600}.000000"
        self.hits.append({"ts": new})
        one = self.spec(max_threads_per_run=1)
        self.run_once(one)
        self.assertEqual(self.captured_in_last_run(), [ITEM_ID])
        self.run_once(one)  # the cursor waited for the new thread
        self.assertEqual(self.captured_in_last_run(),
                         [f"slack:{s.CHAN}:{new}@{new}"])

    def test_a_capture_parked_at_the_analyze_step_comes_back_too(self):
        spec = self.spec()
        self.stop_on = f"parent of {ITEM}"
        self.run_once(spec)
        self.assertIn(replay.FIELD, self.ledger()[ITEM_ID])
        self.run_once(spec)
        row = self.ledger()[ITEM_ID]
        self.assertEqual(row["memory"], runner.MEMORY_PARKED)
        self.assertEqual(row["memory_parked_stage"], runner.PARKED_AT_ANALYZE)
        self.run_once(spec)
        self.assertEqual(self.cursor(spec), self.utc_now())
        self.retry(spec, ITEM_ID)
        # Stopped once more: the mark survives the analyze_error row.
        self.run_once(spec)
        row = self.ledger()[ITEM_ID]
        self.assertIn("analyze_error", row)
        self.assertIn(replay.MARK, row)
        self.stop_on = None
        self.run_once(spec)
        self.assertEqual(self.captured_in_last_run(), [ITEM_ID])
        self.assertEqual(self.ledger()[ITEM_ID]["memory"], "created")

    def run_cli(self, spec, *argv):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("daemon.BASE_DIR", self.base), \
                mock.patch.object(daemon_cli, "_routines_by_id",
                                  lambda: {self.RID: spec}), \
                contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = daemon_cli.main(["retry-parked", *argv])
        return code, out.getvalue(), err.getvalue()

    def test_the_command_lists_retries_and_says_what_is_still_retrying(self):
        spec = self.spec()
        self.park(spec, ITEM_ID)
        code, out, _ = self.run_cli(spec)
        self.assertEqual(code, 0)
        self.assertIn(f"  {ITEM_ID}\n    source=slack_mcp", out)
        self.assertIn("    retry: yes", out)
        code, out, _ = self.run_cli(spec, ITEM_ID)
        self.assertEqual(code, 0)
        self.assertIn("retrying 1 parked capture(s) on the next run", out)
        self.assertNotIn("a run per source", out)
        code, out, _ = self.run_cli(spec)
        self.assertIn("retry pending: 1", out)
        self.run_once(spec)  # fails again
        code, out, _ = self.run_cli(spec)
        self.assertNotIn("retry pending", out)
        self.assertIn("retried and failed again: 1 (offered from the ledger "
                      "on every run until captured or parked)", out)
        self.assertIn(f"  {ITEM_ID}\n    routine={self.RID} "
                      "source=slack_mcp", out)

    def test_the_command_says_when_the_replay_cap_spreads_the_retries(self):
        spec = self.spec()
        self.park(spec, ITEM_ID)
        said = "offered from the ledger 0 a run per source"
        with mock.patch.object(replay, "MAX_PER_RUN", 0):
            _, out, _ = self.run_cli(spec, "--all", "--dry-run")
            self.assertIn(said, out)
            code, _, err = self.run_cli(spec, "--all")
            self.assertEqual(code, 1)
            self.assertIn(said, err)
            code, out, _ = self.run_cli(spec, "--all", "--yes")
        self.assertEqual(code, 0)
        self.assertIn(said, out)

    def test_the_cap_is_counted_per_configured_source_when_they_are_known(
            self):
        spec = self.spec()
        second = dict(spec["source"], channels=[s.CHAN2])
        spec["sources"] = [spec.pop("source"), second]
        ledger = {}
        for n, channel in ((1, s.CHAN), (2, s.CHAN), (3, s.CHAN2)):
            item_id = f"slack:{channel}:{n}.000100@{n}.000100"
            ledger[item_id] = {
                "rule_id": self.RID, "source_kind": "slack_mcp",
                replay.FIELD: {
                    "v": replay.VERSION, "channel": channel,
                    "root": f"{n}.000100", "cursors": {}}}
        routines = {self.RID: spec}
        with mock.patch.object(
                slack_mcp, "replay_refusal",
                lambda source, item_id, entry: None
                if f":{source['channels'][0]}:" in item_id else "no"):
            self.assertEqual(retry_parked.paced(ledger, list(ledger)), 3)
            self.assertEqual(
                retry_parked.paced(ledger, list(ledger), routines), 2)

    def test_the_cap_is_counted_per_source(self):
        rows = {f"{kind}{n}": {"rule_id": rid, "source_kind": kind}
                for rid, kind, count in (("a", "slack_mcp", 4),
                                         ("a", "gmail_mcp", 3),
                                         ("a", "gmail", 9))
                for n in range(count)}
        self.assertEqual(retry_parked.paced(rows, list(rows)), 4)
        self.assertEqual(retry_parked.paced(rows, []), 0)

    def test_an_older_parked_version_names_the_newer_one_to_retry(self):
        spec = self.spec()
        self.park(spec, ITEM_ID)
        reply = f"{int(self.clock[0]) + 60}.000100"
        self.hits.append({"ts": reply, "root": ITEM})
        new_id = f"slack:{s.CHAN}:{ITEM}@{reply}"
        self.failing[new_id] = "store refused the newer one"
        for _ in range(3):
            self.run_once(spec)
        self.assertEqual(self.ledger()[new_id]["memory"],
                         runner.MEMORY_PARKED)
        with self.assertRaises(retry_parked.RetryRefused) as caught:
            self.retry(spec, ITEM_ID)
        self.assertIn(f"superseded by {new_id}, a later version",
                      str(caught.exception))
        ids, skipped = self.retry(spec, everything=True)
        self.assertEqual(ids, [new_id])
        self.assertEqual([item for item, _reason in skipped], [ITEM_ID])
        self.failing.clear()
        self.run_once(spec)
        self.assertEqual(self.captured_in_last_run(), [new_id])
        self.assertEqual(self.ledger()[new_id]["memory"], "created")


class SlackDmSessionReplayTest(SlackCase):
    FIRST, LAST = s.ts_at(100), s.ts_at(160)
    SESSION_ID = f"slack:{dm.DM}:{FIRST}@{LAST}"

    def setUp(self):
        super().setUp()
        self.hits = [dm.dm_hit(100, "first", people=[s.ME, s.BOB]),
                     dm.dm_hit(160, "second", people=[s.ME, s.BOB])]
        self.connector.channel = lambda a: dm.channel_text([
            (self.FIRST, s.BOB, "Bob Example", "first"),
            (self.LAST, s.BOB, "Bob Example", "second"),
        ])

    def dm_spec(self):
        return self.spec(
            channels=[], all_dms=True, dm_sessions=dict(dm.SESSIONS),
            read_channel_tool=dm.CHANNEL_TOOL)

    def channel_reads(self, since):
        return [
            json.loads(line.split(". ", 1)[1])
            for prompt, (names, _) in list(
                zip(self.connector.prompts, self.connector.calls))[since:]
            if names == [dm.CHANNEL_TOOL]
            for line in prompt.splitlines()
            if line[:1].isdigit() and ". {" in line
        ]

    def test_a_parked_dm_session_is_read_again_over_the_same_span(self):
        spec = self.dm_spec()
        self.park(spec, self.SESSION_ID)
        first_read = self.channel_reads(0)[0]
        self.assertEqual(self.cursor(spec, "dms"), self.utc_now())
        self.retry(spec, self.SESSION_ID)
        del self.failing[self.SESSION_ID]
        calls = len(self.connector.calls)
        self.run_once(spec)
        self.assertEqual(self.captured_in_last_run(), [self.SESSION_ID])
        self.assertEqual(self.channel_reads(calls), [first_read])
        rows = self.ledger()
        self.assertEqual(set(rows), {self.SESSION_ID})
        self.assertEqual(rows[self.SESSION_ID]["memory"], "created")
        self.run_once(spec)
        self.assertEqual(self.captured_in_last_run(), [])

    def test_a_dm_session_is_refused_once_sessions_are_turned_off(self):
        spec = self.dm_spec()
        self.park(spec, self.SESSION_ID)
        with self.assertRaises(retry_parked.RetryRefused) as caught:
            self.retry(self.spec(channels=[], all_dms=True),
                       self.SESSION_ID)
        self.assertIn("DM sessions are turned off", str(caught.exception))


# --- gmail_mcp ---------------------------------------------------------------

def mail_id(thread, message):
    return f"gmail:{g.hexid(thread)}@{g.hexid(message)}"


class GmailCase(ReplayCase):
    RID = "gmail-mcp-test"
    utc_now = g.RunnerTest.utc_now
    analyze = g.RunnerTest.analyze
    cursor = g.RunnerTest.cursor

    # (message number, thread number, received epoch): thread 9 is the item;
    # thread 1 has two messages that are listed together.
    MAIL_ID = mail_id(9, 9)
    PAIR_ID = mail_id(1, 2)
    THIRD_ID = mail_id(3, 3)

    def setUp(self):
        g.RunnerTest.setUp(self)
        self.start()
        now = int(g.NOW)
        self.mail = [(9, 9, now - 40000), (1, 1, now - 30000),
                     (2, 1, now - 20000), (3, 3, now - 10000)]
        self.queries = []
        self.connector.search = lambda args: g.ranged_search(
            self.mail, self.queries, page=10)(args)
        self.connector.fetch = lambda mid: g.message_text(
            thread={m: t for m, t, _ in self.mail}[int(mid, 16)],
            epoch={m: e for m, _, e in self.mail}[int(mid, 16)],
            subject="Quarterly planning notes",
            body=f"body of message {int(mid, 16)}")

    def spec(self, **over):
        spec = g.routine(self.base / "vault", settle_minutes=0, **over)
        spec["memory"] = {"store": "/store", "type": "note",
                          "max_error_attempts": 2}
        return spec

    def fetched(self, since):
        return self.connector.fetched()[since:]


class GmailReplayTest(GmailCase):
    def test_a_parked_thread_is_captured_from_the_ledger_and_nothing_twice(
            self):
        spec = self.spec()
        self.park(spec, self.MAIL_ID)
        parked = self.ledger()
        self.assertEqual(
            set(parked), {self.MAIL_ID, self.PAIR_ID, self.THIRD_ID})
        cursor = self.cursor(spec)
        self.assertEqual(cursor, self.utc_now())
        cursors = self.files()["cursors.json"]

        self.assertEqual(self.retry(spec, self.MAIL_ID),
                         ([self.MAIL_ID], []))
        row = self.ledger()[self.MAIL_ID]
        self.assertTrue(retry_parked.is_retry_pending(row))
        self.assertIn(replay.MARK, row)
        self.assertEqual(self.files()["cursors.json"], cursors)

        del self.failing[self.MAIL_ID]
        reads, searches = len(self.connector.fetched()), len(self.queries)
        totals = self.run_once(spec)
        self.assertEqual(totals["errors"], 0)
        self.assertEqual(self.captured_in_last_run(), [self.MAIL_ID])
        self.assertEqual(self.fetched(reads), [g.hexid(9)])
        after = self.ledger()
        self.assertEqual(set(after), set(parked))  # no second version
        self.assertEqual(after[self.MAIL_ID]["memory"], "created")
        for key in ("memory_error", "memory_retry_requested_at", replay.MARK,
                    replay.FIELD, "memory_attempts", "memory_parked_reason"):
            self.assertNotIn(key, after[self.MAIL_ID])
        for other in (self.PAIR_ID, self.THIRD_ID):
            self.assertEqual(after[other], parked[other])
        # One search, from cursor - overlap: far past the parked thread.
        self.assertEqual(len(self.queries) - searches, 1)
        start = int(slack_source._rfc3339_epoch(cursor)) - HOUR
        self.assertIn(f"after:{start}", self.queries[-1])
        self.assertEqual(self.cursor(spec), self.utc_now())

        reads = len(self.connector.fetched())
        self.run_once(spec)
        self.assertEqual(self.captured_in_last_run(), [])
        self.assertEqual(self.fetched(reads), [])
        self.assertEqual(self.ledger(), after)

    def test_a_retry_that_fails_again_is_offered_until_it_parks_again(self):
        spec = self.spec()
        self.park(spec, self.MAIL_ID)
        self.retry(spec, self.MAIL_ID)
        mark = self.ledger()[self.MAIL_ID][replay.MARK]
        self.run_once(spec)
        row = self.ledger()[self.MAIL_ID]
        self.assertEqual(row["memory_attempts"], 1)
        self.assertNotIn("memory_retry_requested_at", row)
        self.assertEqual(row[replay.MARK], mark)
        self.assertEqual(self.cursor(spec), self.utc_now())  # not held
        self.run_once(spec)
        row = self.ledger()[self.MAIL_ID]
        self.assertEqual(row["memory"], runner.MEMORY_PARKED)
        self.assertNotIn(replay.MARK, row)
        self.run_once(spec)
        self.assertEqual(self.captured_in_last_run(), [])
        self.retry(spec, self.MAIL_ID)
        del self.failing[self.MAIL_ID]
        self.run_once(spec)
        self.assertEqual(self.captured_in_last_run(), [self.MAIL_ID])

    def test_a_row_without_the_listing_record_is_refused(self):
        spec = self.spec()
        self.park(spec, self.MAIL_ID)
        rows = self.ledger()
        del rows[self.MAIL_ID][replay.FIELD]
        state.save(self.base, rows)
        before = self.files()
        with self.assertRaises(retry_parked.RetryRefused) as caught:
            self.retry(spec, self.MAIL_ID)
        self.assertIn("no record of how the thread was listed",
                      str(caught.exception))
        self.assertEqual(self.files(), before)

    def test_a_changed_query_and_a_bad_record_are_refused(self):
        spec = self.spec()
        self.park(spec, self.MAIL_ID)
        before = self.files()
        with self.assertRaises(retry_parked.RetryRefused) as caught:
            self.retry(self.spec(query="label:other"), self.MAIL_ID)
        self.assertIn("not configured any more", str(caught.exception))
        rows = self.ledger()
        rows[self.MAIL_ID][replay.FIELD]["messages"] = [["../etc", 5]]
        state.save(self.base, rows)
        with self.assertRaises(retry_parked.RetryRefused) as caught:
            self.retry(spec, self.MAIL_ID)
        self.assertIn("not usable", str(caught.exception))
        state.save(self.base, json.loads(before["processed.json"]))
        self.assertEqual(self.files(), before)

    def test_a_dry_run_changes_nothing(self):
        spec = self.spec()
        self.park(spec, self.MAIL_ID)
        before = self.files()
        self.assertEqual(self.retry(spec, self.MAIL_ID, dry_run=True),
                         ([self.MAIL_ID], []))
        self.assertEqual(self.files(), before)

    def test_dying_in_the_one_write_changes_nothing(self):
        spec = self.spec()
        self.park(spec, self.MAIL_ID)
        before = self.files()

        def dies(path, text, **kw):
            raise OSError("the process died here")

        with mock.patch.object(state, "write_atomic", dies):
            with self.assertRaises(OSError):
                self.retry(spec, self.MAIL_ID)
        self.assertEqual(self.files(), before)

    def test_a_cursor_that_still_reaches_the_thread_offers_it_once(self):
        spec = self.spec()
        self.failing[self.MAIL_ID] = "store refused this one"
        self.run_once(spec)
        self.run_once(spec)
        self.assertEqual(
            self.ledger()[self.MAIL_ID]["memory"], runner.MEMORY_PARKED)
        held = self.cursor(spec)
        self.assertEqual(held, gmail_mcp._rfc3339(self.mail[0][2]))
        self.retry(spec, self.MAIL_ID)
        self.assertEqual(self.cursor(spec), held)
        del self.failing[self.MAIL_ID]
        reads = len(self.connector.fetched())
        self.run_once(spec)
        self.assertEqual(self.captured_in_last_run(), [self.MAIL_ID])
        self.assertEqual(self.fetched(reads), [g.hexid(9)])
        self.assertEqual(self.cursor(spec), self.utc_now())

    def test_a_thread_that_grew_is_one_candidate_that_reads_both(self):
        spec = self.spec()
        self.park(spec, self.MAIL_ID)
        self.retry(spec, self.MAIL_ID)
        mark = self.ledger()[self.MAIL_ID][replay.MARK]
        self.mail.append((10, 9, int(self.clock[0]) + 60))
        new_id = mail_id(9, 10)
        self.failing[new_id] = "store refused the newer one"
        reads = len(self.connector.fetched())
        self.run_once(spec)
        # One candidate, under the version the window shows, and it reads
        # the parked message as well as the new one.
        self.assertEqual(self.captured_in_last_run(), [new_id])
        self.assertEqual(self.fetched(reads), [g.hexid(9), g.hexid(10)])
        row = self.ledger()[new_id]
        self.assertEqual(row[replay.MARK], mark)
        self.assertEqual([m for m, _ in row[replay.FIELD]["messages"]],
                         [g.hexid(9), g.hexid(10)])
        # The next run's window holds the new message only: the row's record
        # still brings the parked one.
        del self.failing[new_id]
        reads = len(self.connector.fetched())
        self.run_once(spec)
        self.assertEqual(self.captured_in_last_run(), [new_id])
        self.assertEqual(self.fetched(reads), [g.hexid(9), g.hexid(10)])
        rows = self.ledger()
        self.assertEqual(set(rows), {new_id, self.PAIR_ID, self.THIRD_ID})
        self.assertEqual(rows[new_id]["memory"], "created")
        self.run_once(spec)
        self.assertEqual(self.captured_in_last_run(), [])

    def test_two_parked_threads_of_the_one_cursor(self):
        spec = self.spec()
        self.failing[self.MAIL_ID] = "alpha refused"
        self.failing[self.THIRD_ID] = "beta mismatch"
        for _ in range(3):
            self.run_once(spec)
        ids, skipped = self.retry(spec, everything=True)
        self.assertEqual((sorted(ids), skipped),
                         (sorted([self.MAIL_ID, self.THIRD_ID]), []))
        self.failing.clear()
        logged = []
        with mock.patch.object(replay, "MAX_PER_RUN", 1), \
                mock.patch.object(gmail_mcp, "log", logged.append):
            self.run_once(spec)
            self.assertEqual(self.captured_in_last_run(), [self.MAIL_ID])
            self.assertTrue(any(
                "1 retried thread(s) over the replay cap (1 a run)" in line
                for line in logged), logged)
        self.run_once(spec)
        self.assertEqual(self.captured_in_last_run(), [self.THIRD_ID])
        rows = self.ledger()
        self.assertEqual(
            set(rows), {self.MAIL_ID, self.PAIR_ID, self.THIRD_ID})
        self.assertEqual(rows[self.PAIR_ID]["memory"], "created")
        self.run_once(spec)
        self.assertEqual(self.captured_in_last_run(), [])

    def test_a_replay_takes_one_of_the_runs_thread_slots(self):
        spec = self.spec()
        self.park(spec, self.MAIL_ID)
        self.retry(spec, self.MAIL_ID)
        del self.failing[self.MAIL_ID]
        self.mail.append((4, 4, int(self.clock[0]) - 600))
        one = self.spec(max_threads_per_run=1)
        self.run_once(one)
        self.assertEqual(self.captured_in_last_run(), [self.MAIL_ID])
        self.run_once(one)  # the cursor waited for the new thread
        self.assertEqual(self.captured_in_last_run(), [mail_id(4, 4)])

    def test_a_replayed_capture_is_watched_for_follow_ups(self):
        spec = self.spec(followups=True)
        self.park(spec, self.MAIL_ID)
        self.retry(spec, self.MAIL_ID)
        del self.failing[self.MAIL_ID]
        self.run_once(spec)
        self.assertEqual(self.captured_in_last_run(), [self.MAIL_ID])
        watch = self.ledger()[self.MAIL_ID][gmail_mcp.FOLLOWUP_FIELD]
        self.assertEqual(watch["thread"], g.hexid(9))
        self.assertEqual(watch["ids"], [g.hexid(9)])


class LedgerRowTest(unittest.TestCase):
    """What a row keeps, and which rows the listing looks at."""

    def test_only_a_candidate_that_carries_the_mark_marks_its_row(self):
        for mark in (None, "2026-01-05T10:00:00Z"):
            raw = {"keys": ["q"]}
            if mark:
                raw[replay.MARK] = mark
            for status, kept in (({"memory_error": "x"}, mark),
                                 ({"memory_held": True}, mark),
                                 ({"memory": runner.MEMORY_PARKED}, None)):
                with mock.patch.object(slack_mcp, "replay_snapshot",
                                       return_value={"v": replay.VERSION}):
                    row = runner._keep_replay(
                        dict(status), {"kind": "slack_mcp"}, {"raw": raw})
                self.assertIn(replay.FIELD, row)
                self.assertEqual(row.get(replay.MARK), kept)

    def test_the_record_holds_ids_and_times_only_and_is_bounded(self):
        batch = {"cfg": {}, "spans": {}}
        group = {"mention": True, "replies": 2, "root_seen": True,
                 "keys": {f"channels:{s.CHAN}", "saved:eyes"},
                 "hit_ts": {ITEM, THIRD}, "dm": False}
        candidate = slack_mcp._candidate(
            ITEM_ID, f"slack:{s.CHAN}:{ITEM}", s.CHAN, ITEM, group, batch)
        record = slack_mcp.replay_snapshot(s.source(), candidate)
        self.assertEqual(record, {
            "v": 1, "hits": [ITEM, THIRD], "mention": True, "replies": 2,
            "root_seen": True,
            "cursors": {f"channels:{s.CHAN}":
                        f"slack_mcp:channel:{s.CHAN}:v{slack_mcp.CURSOR_SCHEMA}"},
        })
        group["hit_ts"] = {s.ts_at(n) for n in range(replay.MAX_IDS + 1)}
        candidate = slack_mcp._candidate(
            ITEM_ID, f"slack:{s.CHAN}:{ITEM}", s.CHAN, ITEM, group, batch)
        self.assertIsNone(slack_mcp.replay_snapshot(s.source(), candidate))
        saved = slack_mcp._candidate(
            "saved:" + f"slack:{s.CHAN}:{ITEM}", f"slack:{s.CHAN}:{ITEM}",
            s.CHAN, ITEM, dict(group, hit_ts={ITEM}, normal_ts=ITEM, ts=ITEM,
                               bare=False, thread=False),
            {"cfg": slack_mcp.settings(s.source()), "spans": {}}, saved=True)
        self.assertIsNone(slack_mcp.replay_snapshot(s.source(), saved))

        mail = {"messages": [(g.hexid(1), 5), (g.hexid(2), 9)],
                "newest_id": g.hexid(2), "newest_epoch": 9,
                "subject": "never kept", "withheld": 1,
                "untrusted": [g.hexid(1)]}
        candidate = gmail_mcp._candidate(
            mail_id(7, 2), f"gmail:{g.hexid(7)}", g.hexid(7), mail,
            [g.hexid(1), g.hexid(2)], {})
        record = gmail_mcp.replay_snapshot(g.source(), candidate)
        self.assertEqual(record, {
            "v": 1, "cursors": gmail_mcp.cursor_ids(g.source()),
            "newest": [g.hexid(2), 9],
            "messages": [[g.hexid(1), 5], [g.hexid(2), 9]],
            "untrusted": [g.hexid(1)], "withheld": 1,
        })
        self.assertNotIn("never kept", json.dumps(record))
        self.assertEqual(
            gmail_mcp._replay_group(record),
            dict(mail, subject=None))
        mail["messages"] = [(g.hexid(n), n) for n in range(replay.MAX_IDS + 1)]
        candidate = gmail_mcp._candidate(
            mail_id(7, 2), f"gmail:{g.hexid(7)}", g.hexid(7), mail, [], {})
        self.assertIsNone(gmail_mcp.replay_snapshot(g.source(), candidate))

    def test_only_the_newest_marked_failing_row_of_a_thread_is_looked_at(
            self):
        def row(at, **extra):
            return dict({"rule_id": "r", "source_kind": "slack_mcp",
                         "processed_at": at}, **extra)

        marked = {"memory_error": "boom", replay.MARK: "2026-01-01T00:00:00Z"}
        rows = {
            "slack:c1:1.000001@1.000001": row("2026-01-01T00:00:00Z",
                                              **marked),
            "slack:c1:2.000001@2.000001": row("2026-01-01T00:00:00Z",
                                              **marked),
            "slack:c1:2.000001@3.000001": row("2026-01-02T00:00:00Z",
                                              memory="created"),
            "slack:c1:4.000001@4.000001": row(
                "2026-01-01T00:00:00Z", memory_error="boom"),  # not marked
            "slack:c1:5.000001@5.000001": row(
                "2026-01-01T00:00:00Z", memory="created",
                **{replay.MARK: "2026-01-01T00:00:00Z"}),  # not failing
            "slack:c1:6.000001@6.000001": dict(
                row("2026-01-01T00:00:00Z", **marked), rule_id="other"),
            "slack:c1:7.000001@7.000001": dict(
                row("2026-01-01T00:00:00Z", **marked), source_kind="gchat"),
            "slack:c1:8.000001@8.000001": row("2026-01-01T00:00:00Z",
                                              **marked),
            "saved:slack:c1:8.000001": row("2026-01-03T00:00:00Z",
                                           memory="created"),
        }
        self.assertEqual(
            [item for item, _row in replay.marked(rows, "r", "slack_mcp")],
            ["slack:c1:1.000001@1.000001"])
        self.assertEqual(replay.marked(rows, None, "slack_mcp"), [])
        self.assertEqual(replay.marked(None, "r", "slack_mcp"), [])
        self.assertEqual(replay.marked(mock.Mock(), "r", "slack_mcp"), [])


if __name__ == "__main__":
    unittest.main()
