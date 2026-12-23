"""`daemon.py retry-unparseable`: Slack captures recorded as unparseable.

Synthetic ledgers and cursors in temp dirs only; no real state is read or
written.
"""
import calendar
import contextlib
import copy
import io
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import daemon as daemon_cli
from workspace_daemon import retry_parked, slack_mcp, state

CHAN = "C0EXAMPLE01"
CHAN2 = "C0EXAMPLE02"
CHAN3 = "C0EXAMPLE03"
DM = "D0EXAMPLE01"
SINCE_TEXT = "2026-12-20"
SINCE = calendar.timegm((2026, 12, 20, 0, 0, 0))
NEW = f"{SINCE + 86400}.000100"
OLD = f"{SINCE - 86400}.000100"
ROOT = "1766000000.000100"
BODY_TEXT = "text-that-must-never-be-printed"

SAVED_A = f"saved:slack:{CHAN}:{ROOT}"
SAVED_B = f"saved:slack:{DM}:1766000100.000100"
SAVED_FAILED = f"saved:slack:{CHAN}:1766000200.000100"
SAVED_DONE = f"saved:slack:{CHAN}:1766000300.000100"
SAVED_OLD = f"saved:slack:{CHAN}:1760000000.000100"  # saves have no cutoff
ORD_NEW = f"slack:{CHAN}:{ROOT}@{NEW}"
ORD_DM = f"slack:{DM}:1766000400.000100@{NEW}~1766000400.000100"
ORD_OTHER = f"slack:{CHAN2}:1766000500.000100@{NEW}"
ORD_OLD = f"slack:{CHAN}:1766000600.000100@{OLD}"
ORD_FAILED = f"slack:{CHAN}:1766000700.000100@{NEW}"
ORD_DONE = f"slack:{CHAN}:1766000800.000100@{NEW}"
GMAIL = "gmail:1111111111111111@2222222222222222"
LATE = "2026-12-23T10:00:00Z"
EARLY = "2026-12-10T10:00:00Z"
TARGET = "2026-12-20T00:00:00Z"


def unreadable(reason="unparseable", rule="routine-a", **extra):
    row = {
        "rule_id": rule, "source_kind": "slack_mcp",
        "source_id": "slack:thread", "processed_at": "2026-12-14T08:00:00Z",
        "slack_mcp": "unreadable", "reason": reason, "summary": BODY_TEXT,
    }
    row.update(extra)
    return row


def ledger():
    done = {"rule_id": "routine-a", "source_kind": "slack_mcp",
            "processed_at": "2026-12-12T08:00:00Z", "summary": "captured"}
    return {
        SAVED_A: unreadable(), SAVED_B: unreadable(parser_version=1),
        SAVED_OLD: unreadable(),
        SAVED_FAILED: unreadable("read failed"), SAVED_DONE: dict(done),
        ORD_NEW: unreadable(), ORD_DM: unreadable(), ORD_OTHER: unreadable(),
        ORD_OLD: unreadable(), ORD_FAILED: unreadable("read failed"),
        ORD_DONE: dict(done),
        GMAIL: {"rule_id": "routine-b", "source_kind": "gmail",
                "processed_at": "2026-12-10T08:00:00Z"},
    }


def cursor(routine, cursor_id, at=LATE):
    return f"{routine}:{cursor_id}", {
        "kind": "slack_mcp", "last_successful_scan_at": at}


def cursors():
    return dict([
        cursor("routine-a", f"slack_mcp:channel:{CHAN}:v1"),
        cursor("routine-a", f"slack_mcp:channel:{CHAN2}:v1", EARLY),
        cursor("routine-a", f"slack_mcp:channel:{CHAN3}:v1"),
        cursor("routine-a", "slack_mcp:dms:abc123"),
        cursor("routine-a", "slack_mcp:me:abc123"),
        cursor("routine-b", f"slack_mcp:channel:{CHAN}:v1"),
        ("routine-a:gmail", {"kind": "gmail", "last_successful_scan_at": LATE}),
    ])


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.before = ledger()
        state.save(self.base, copy.deepcopy(self.before))
        self.cursors_before = cursors()
        state.CursorStore(self.base).mark_successful_at([
            (key.split(":", 1)[0], key.split(":", 1)[1], rec["kind"],
             rec["last_successful_scan_at"])
            for key, rec in self.cursors_before.items()
        ])
        patcher = mock.patch("daemon.BASE_DIR", self.base)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = daemon_cli.main(
                ["retry-unparseable", "--since", SINCE_TEXT, *argv])
        return code, out.getvalue(), err.getvalue()

    def ledger_text(self):
        return state.state_file(self.base).read_text()

    def ledger(self):
        return json.loads(self.ledger_text())

    def cursor_text(self):
        return state.cursor_file(self.base).read_text()

    def cursors(self):
        return json.loads(self.cursor_text())

    def backups(self, name):
        return sorted(state.state_file(self.base).parent.glob(
            f"{name}.bak-*"))


class SinceTest(unittest.TestCase):
    def test_forms(self):
        self.assertEqual(retry_parked.parse_since("3d", now=1000000), 740800)
        self.assertEqual(retry_parked.parse_since("72h", now=1000000), 740800)
        self.assertEqual(retry_parked.parse_since(SINCE_TEXT), SINCE)
        self.assertEqual(
            retry_parked.parse_since("2026-12-20T00:00:00Z"), SINCE)

    def test_nonsense_is_refused(self):
        for text in ("soon", "3", "3w", "2026-13-40", ""):
            with self.subTest(text=text), self.assertRaises(
                retry_parked.RetryRefused
            ):
                retry_parked.parse_since(text)


class PlanTest(unittest.TestCase):
    def plan(self, entries=None, records=None, since=SINCE):
        return retry_parked.plan_unparseable(
            ledger() if entries is None else entries,
            cursors() if records is None else records, since)

    def test_all_saves_and_the_ordinary_rows_inside_the_window(self):
        plan = self.plan()
        self.assertEqual(plan["saved"], sorted([SAVED_A, SAVED_B, SAVED_OLD]))
        self.assertEqual(plan["ordinary"],
                         sorted([ORD_NEW, ORD_DM, ORD_OTHER]))
        self.assertEqual(plan["older"], [ORD_OLD])

    def test_counts_per_kind_and_channel_type(self):
        plan = self.plan()
        self.assertEqual(plan["types"]["saved"], {"channel": 2, "dm": 1})
        self.assertEqual(plan["types"]["ordinary"], {"channel": 2, "dm": 1})

    def test_the_window_is_by_version_not_by_processed_at(self):
        # Every row was processed on 14 Dec; the cutoff reads the version.
        wide = self.plan(since=SINCE - 2 * 86400)
        self.assertIn(ORD_OLD, wide["ordinary"])
        self.assertEqual(self.plan(since=SINCE + 10 * 86400)["ordinary"], [])

    def test_other_rows_are_never_selected(self):
        chosen = set(self.plan()["saved"] + self.plan()["ordinary"])
        for key in (SAVED_FAILED, SAVED_DONE, ORD_FAILED, ORD_DONE, GMAIL):
            self.assertNotIn(key, chosen)
        self.assertEqual(self.plan({SAVED_A: "text", ORD_NEW: None})["saved"],
                         [])

    def test_a_malformed_ordinary_id_is_left_alone(self):
        key = f"slack:{CHAN}:{ROOT}"  # no @version
        plan = self.plan({key: unreadable()})
        self.assertEqual((plan["ordinary"], plan["older"]), ([], [key]))

    def test_covered_channels_rewind_their_own_cursor_only(self):
        # Rows in a channel that has its own cursor.
        entries = {ORD_NEW: unreadable()}
        rewound = {k for k, _o, _n in self.plan(entries)["rewinds"]}
        self.assertEqual(rewound, {f"routine-a:slack_mcp:channel:{CHAN}:v1"})

    def test_an_uncovered_thread_rewinds_the_cursors_that_are_not_a_channel(self):
        entries = {ORD_DM: unreadable()}
        rewound = {k for k, _o, _n in self.plan(entries)["rewinds"]}
        self.assertEqual(rewound, {"routine-a:slack_mcp:dms:abc123",
                                   "routine-a:slack_mcp:me:abc123"})

    def test_only_cursors_past_the_cutoff_move_and_never_forward(self):
        plan = self.plan({ORD_OTHER: unreadable()})  # CHAN2: cursor is older
        self.assertEqual(plan["rewinds"], [])
        for _key, old, new in self.plan()["rewinds"]:
            self.assertEqual((old, new), (LATE, TARGET))

    def test_other_routines_and_kinds_are_untouched(self):
        rewound = {k for k, _o, _n in self.plan()["rewinds"]}
        self.assertNotIn(f"routine-b:slack_mcp:channel:{CHAN}:v1", rewound)
        self.assertNotIn("routine-a:gmail", rewound)
        self.assertNotIn(f"routine-a:slack_mcp:channel:{CHAN3}:v1", rewound)

    def test_saves_alone_rewind_nothing(self):
        self.assertEqual(self.plan({SAVED_A: unreadable()})["rewinds"], [])

    def test_the_cursor_ids_are_the_ones_the_source_uses(self):
        ids = slack_mcp.cursor_ids({
            "kind": "slack_mcp", "channels": [CHAN], "self_user_id": "U0EX",
            "search_tool": "t", "read_thread_tool": "r", "all_dms": True})
        self.assertEqual(
            ids[f"channels:{CHAN}"],
            f"slack_mcp:channel:{CHAN}:v{slack_mcp.CURSOR_SCHEMA}")
        self.assertTrue(ids["dms"].startswith("slack_mcp:dms:"))


class DryRunTest(Case):
    def test_prints_counts_and_keys_and_changes_nothing(self):
        ledger_before, cursors_before = self.ledger_text(), self.cursor_text()
        code, out, err = self.run_cli()
        self.assertEqual(code, 0, err)
        self.assertIn("saved by reaction: 3 (channel: 2, dm: 1)", out)
        self.assertIn("ordinary threads in the window: 3 (channel: 2, dm: 1)",
                      out)
        self.assertIn("older, left as they are: 1", out)
        for key in (SAVED_A, SAVED_B, ORD_NEW, ORD_DM, ORD_OTHER):
            self.assertIn(key, out)
        for kept in (SAVED_FAILED, SAVED_DONE, ORD_OLD, ORD_FAILED, ORD_DONE,
                     GMAIL):
            self.assertNotIn(kept, out)
        self.assertIn(f"cursor routine-a:slack_mcp:channel:{CHAN}:v1: "
                      f"{LATE} -> {TARGET}", out)
        self.assertIn("nothing changed", out)
        self.assertNotIn(BODY_TEXT, out + err)
        self.assertEqual(self.ledger_text(), ledger_before)
        self.assertEqual(self.cursor_text(), cursors_before)
        self.assertEqual(self.backups("processed.json"), [])
        self.assertEqual(self.backups("cursors.json"), [])

    def test_a_dry_run_needs_no_lock(self):
        with state.RunLock(self.base, name="run"):
            code, out, _ = self.run_cli()
        self.assertEqual(code, 0)
        self.assertIn("saved by reaction: 3", out)

    def test_a_bad_since_is_refused(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = daemon_cli.main(["retry-unparseable", "--since", "soon"])
        self.assertEqual(code, 2)
        self.assertIn("refused", err.getvalue())

    def test_the_default_window_is_three_days(self):
        self.assertEqual(retry_parked.DEFAULT_SINCE, "3d")
        with mock.patch.object(retry_parked.time, "time",
                               return_value=SINCE + 3 * 86400):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                daemon_cli.main(["retry-unparseable"])
        self.assertIn("ordinary threads in the window: 3", out.getvalue())

    def test_nothing_to_do(self):
        state.save(self.base, {SAVED_DONE: self.before[SAVED_DONE]})
        code, out, _ = self.run_cli("--apply")
        self.assertEqual(code, 0)
        self.assertIn("nothing to retry", out)
        self.assertEqual(self.backups("processed.json"), [])


class ApplyTest(Case):
    def test_drops_only_the_chosen_rows(self):
        code, out, err = self.run_cli("--apply")
        self.assertEqual(code, 0, err)
        self.assertIn("dropped 6 row(s), rewound 3 cursor(s)", out)
        self.assertNotIn(BODY_TEXT, out + err)
        gone = {SAVED_A, SAVED_B, SAVED_OLD, ORD_NEW, ORD_DM, ORD_OTHER}
        after = self.ledger()
        self.assertEqual(set(after), set(self.before) - gone)
        for key, value in after.items():
            self.assertEqual(value, self.before[key], key)

    def test_rewinds_only_the_cursors_that_listed_them(self):
        self.run_cli("--apply")
        after = self.cursors()
        rewound = {
            f"routine-a:slack_mcp:channel:{CHAN}:v1",
            "routine-a:slack_mcp:dms:abc123", "routine-a:slack_mcp:me:abc123"}
        self.assertEqual(set(after), set(self.cursors_before))
        for key, record in after.items():
            expected = (TARGET if key in rewound
                        else self.cursors_before[key]["last_successful_scan_at"])
            self.assertEqual(record["last_successful_scan_at"], expected, key)
            self.assertEqual(record["kind"], self.cursors_before[key]["kind"])

    def test_backups_hold_both_files_as_they_were(self):
        ledger_before, cursors_before = self.ledger_text(), self.cursor_text()
        _, out, _ = self.run_cli("--apply")
        (ledger_backup,) = self.backups("processed.json")
        (cursor_backup,) = self.backups("cursors.json")
        self.assertEqual(ledger_backup.read_text(), ledger_before)
        self.assertEqual(cursor_backup.read_text(), cursors_before)
        self.assertIn(str(ledger_backup), out)
        for path in (ledger_backup, cursor_backup,
                     state.state_file(self.base), state.cursor_file(self.base)):
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600, path)

    def test_a_second_apply_finds_nothing_and_adds_no_backup(self):
        self.run_cli("--apply")
        ledger_after, cursors_after = self.ledger_text(), self.cursor_text()
        code, out, _ = self.run_cli("--apply")
        self.assertEqual(code, 0)
        self.assertIn("older, left as they are: 1", out)
        self.assertIn("nothing to retry", out)
        self.assertEqual(self.ledger_text(), ledger_after)
        self.assertEqual(self.cursor_text(), cursors_after)
        self.assertEqual(len(self.backups("processed.json")), 1)

    def test_saves_alone_leave_the_cursors_and_their_file_alone(self):
        state.save(self.base, {SAVED_A: self.before[SAVED_A]})
        cursors_before = self.cursor_text()
        self.run_cli("--apply")
        self.assertEqual(self.ledger(), {})
        self.assertEqual(self.cursor_text(), cursors_before)
        self.assertEqual(self.backups("cursors.json"), [])

    def test_a_run_holding_the_lock_blocks_it_and_nothing_changes(self):
        ledger_before, cursors_before = self.ledger_text(), self.cursor_text()
        with state.RunLock(self.base, name="run"), mock.patch.object(
            state.time, "sleep"
        ), mock.patch.object(
            state.time, "monotonic", side_effect=[0, 0, 100, 100]
        ):
            code, _, err = self.run_cli("--apply")
        self.assertEqual(code, 1)
        self.assertIn("retry later", err)
        self.assertEqual(self.ledger_text(), ledger_before)
        self.assertEqual(self.cursor_text(), cursors_before)
        self.assertEqual(self.backups("processed.json"), [])

    def test_both_files_are_loaded_inside_the_lock(self):
        late = f"saved:slack:{CHAN}:1766000900.000100"
        real = retry_parked.state.load

        def load_after_a_run_added_a_row(base_dir):
            data = real(base_dir)
            data[late] = unreadable()
            return data

        with mock.patch.object(retry_parked.state, "load",
                               load_after_a_run_added_a_row):
            plan, _ = retry_parked.retry_unparseable(
                self.base, apply=True, since=SINCE_TEXT)
        self.assertIn(late, plan["saved"])

    def test_a_crash_after_the_cursors_leaves_the_rows_and_a_rerun_finishes(self):
        with mock.patch.object(retry_parked.state, "save",
                               side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                retry_parked.retry_unparseable(
                    self.base, apply=True, since=SINCE_TEXT)
        self.assertEqual(self.ledger(), self.before)  # no row lost
        self.assertEqual(
            self.cursors()[f"routine-a:slack_mcp:channel:{CHAN}:v1"]
            ["last_successful_scan_at"], TARGET)
        code, out, _ = self.run_cli("--apply")
        self.assertEqual(code, 0)
        self.assertIn("dropped 6 row(s)", out)
        self.assertNotIn(ORD_NEW, self.ledger())

    def test_a_corrupt_ledger_is_refused_untouched(self):
        state.state_file(self.base).write_text("{not json")
        code, _, err = self.run_cli("--apply")
        self.assertEqual(code, 1)
        self.assertIn("refused", err)
        self.assertEqual(self.ledger_text(), "{not json")
        self.assertEqual(self.backups("processed.json"), [])


class RerunPickupTest(Case):
    """What the next listing sees after --apply."""

    def source(self):
        return {"kind": "slack_mcp", "channels": [CHAN], "self_user_id": "U0EX",
                "search_tool": "t", "read_thread_tool": "r"}

    def test_the_channel_query_lists_from_the_cutoff_and_the_rows_are_new(self):
        self.run_cli("--apply")
        cursor_id = slack_mcp.cursor_ids(self.source())[f"channels:{CHAN}"]
        checkpoint = state.CursorStore(self.base).checkpoint(
            "routine-a", cursor_id, "slack_mcp")
        self.assertEqual(checkpoint, TARGET)
        listed_from = slack_mcp.since_for(self.source(), checkpoint)
        overlap = slack_mcp._seconds(slack_mcp.DEFAULTS["overlap"])
        self.assertEqual(
            listed_from, slack_mcp._rfc3339(SINCE - overlap))
        processed = state.Store(self.base, dry_run=True)
        self.assertFalse(slack_mcp._already_done(processed, ORD_NEW))
        self.assertFalse(slack_mcp._saved_done(processed, SAVED_A))
        self.assertTrue(slack_mcp._already_done(processed, ORD_DONE))
        self.assertTrue(slack_mcp._already_done(processed, ORD_OLD))
        self.assertTrue(slack_mcp._already_done(processed, ORD_FAILED))


if __name__ == "__main__":
    unittest.main()
