"""`daemon.py retry-unparseable`: Slack captures recorded as unparseable.

Synthetic ledgers, cursors and routine config in temp dirs only; no real state
is read or written.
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
CHAN4 = "C0EXAMPLE04"  # no channel cursor in the config: found by a mention
DM = "D0EXAMPLE01"
SINCE_TEXT = "2026-12-20"
SINCE = calendar.timegm((2026, 12, 20, 0, 0, 0))
NOW = SINCE + 3 * 86400
DAY = 86400


def ts(epoch, micro=100):
    return f"{int(epoch)}.{micro:06d}"


NEW = ts(SINCE + DAY)            # a version inside the window
OLD = ts(SINCE - DAY)            # a version before it
IN_LOOKBACK = ts(NOW - 10 * DAY)   # a root the save search still lists
OUT_LOOKBACK = ts(NOW - 20 * DAY)  # a root it no longer lists
BODY_TEXT = "text-that-must-never-be-printed"

SAVED_A = f"saved:slack:{CHAN}:{IN_LOOKBACK}"
SAVED_B = f"saved:slack:{DM}:{ts(NOW - 9 * DAY, 200)}"
SAVED_STALE = f"saved:slack:{CHAN}:{OUT_LOOKBACK}"
SAVED_CURRENT = f"saved:slack:{CHAN}:{ts(NOW - 8 * DAY, 300)}"
SAVED_FAILED = f"saved:slack:{CHAN}:{ts(NOW - 7 * DAY, 400)}"
SAVED_DONE = f"saved:slack:{CHAN}:{ts(NOW - 6 * DAY, 500)}"
SAVED_ELSEWHERE = f"saved:slack:{CHAN}:{ts(NOW - 5 * DAY, 600)}"
ORD_NEW = f"slack:{CHAN}:{ts(SINCE, 1)}@{NEW}"
ORD_DM = f"slack:{DM}:{ts(SINCE, 2)}@{NEW}~{ts(SINCE, 2)}"
ORD_OTHER = f"slack:{CHAN2}:{ts(SINCE, 3)}@{NEW}"
ORD_MENTION = f"slack:{CHAN4}:{ts(SINCE, 4)}@{NEW}"
ORD_OLD = f"slack:{CHAN}:{ts(SINCE, 5)}@{OLD}"
ORD_FAILED = f"slack:{CHAN}:{ts(SINCE, 6)}@{NEW}"
ORD_CURRENT = f"slack:{CHAN}:{ts(SINCE, 7)}@{NEW}"
ORD_DONE = f"slack:{CHAN}:{ts(SINCE, 8)}@{NEW}"
DM_FAILED = f"slack:{DM}:{ts(SINCE, 9)}@{NEW}"
DM_FAILED_EARLY = f"slack:{DM}:{ts(SINCE, 10)}@{NEW}"
DM_FAILED_CURRENT = f"slack:{DM}:{ts(SINCE, 11)}@{NEW}"
DM_FAILED_OLD = f"slack:{DM}:{ts(SINCE, 12)}@{OLD}"
ROW_NO_SOURCE = f"slack:{CHAN}:{ts(SINCE, 13)}@{NEW}"
GMAIL = "gmail:1111111111111111@2222222222222222"
LATE = "2026-12-23T10:00:00Z"
EARLY = "2026-12-10T10:00:00Z"
TARGET = "2026-12-20T00:00:00Z"
FAILED_AT = "2026-12-14T08:00:00Z"

SOURCE = {
    "kind": "slack_mcp", "channels": [CHAN, CHAN2, CHAN3],
    "self_user_id": "U0EXAMPLEA", "search_tool": "mcp__example__search",
    "read_thread_tool": "mcp__example__thread", "include_mentions": True,
    "all_dms": True, "save_reactions": ["floppy_disk"],
}
ROUTINES = {"routine-a": {"id": "routine-a", "source": SOURCE}}
IDS = slack_mcp.cursor_ids(SOURCE)
CH1, CH2, CH3 = (IDS[f"channels:{c}"] for c in (CHAN, CHAN2, CHAN3))
DMS, ME = IDS["dms"], IDS["me"]


def row(reason="unparseable", rule="routine-a", at=FAILED_AT, **extra):
    entry = {
        "rule_id": rule, "source_kind": "slack_mcp",
        "source_id": "slack:thread", "processed_at": at,
        "slack_mcp": "unreadable", "reason": reason, "summary": BODY_TEXT,
    }
    entry.update(extra)
    return entry


def ledger():
    done = {"rule_id": "routine-a", "source_kind": "slack_mcp",
            "processed_at": "2026-12-12T08:00:00Z", "summary": "captured"}
    return {
        SAVED_A: row(), SAVED_B: row(parser_version=1),
        SAVED_STALE: row(), SAVED_CURRENT: row(parser_version=slack_mcp.THREAD_PARSER_VERSION),
        SAVED_FAILED: row("read failed"), SAVED_DONE: dict(done),
        ORD_NEW: row(), ORD_DM: row(), ORD_OTHER: row(), ORD_MENTION: row(),
        ORD_OLD: row(), ORD_FAILED: row("read failed"),
        ORD_CURRENT: row(parser_version=slack_mcp.THREAD_PARSER_VERSION), ORD_DONE: dict(done),
        DM_FAILED: row("read failed"),
        DM_FAILED_EARLY: row("read failed", at="2026-12-01T08:00:00Z"),
        DM_FAILED_CURRENT: row("read failed", parser_version=slack_mcp.THREAD_PARSER_VERSION),
        DM_FAILED_OLD: row("read failed"),
        ROW_NO_SOURCE: row(rule="routine-b"),
        GMAIL: {"rule_id": "routine-c", "source_kind": "gmail",
                "processed_at": "2026-12-10T08:00:00Z"},
    }


def cursor(routine, cursor_id, at=LATE):
    return f"{routine}:{cursor_id}", {
        "kind": "slack_mcp", "last_successful_scan_at": at}


def cursors():
    return dict([
        cursor("routine-a", CH1), cursor("routine-a", CH2, EARLY),
        cursor("routine-a", CH3), cursor("routine-a", DMS),
        cursor("routine-a", ME),
        cursor("routine-a", f"slack_mcp:channel:{CHAN4}:v1"),  # not in config
        cursor("routine-b", CH1),
        ("routine-a:gmail", {"kind": "gmail", "last_successful_scan_at": LATE}),
    ])


DROPPED = {SAVED_A, SAVED_B, ORD_NEW, ORD_DM, ORD_OTHER, ORD_MENTION,
           DM_FAILED}


def plan(entries=None, records=None, since=SINCE, routines=None,
         failed_since=calendar.timegm((2026, 12, 9, 0, 0, 0))):
    return retry_parked.plan_unparseable(
        ledger() if entries is None else entries,
        cursors() if records is None else records, since,
        ROUTINES if routines is None else routines, NOW, failed_since)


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
        self.routines = ROUTINES
        for patcher in (
            mock.patch("daemon.BASE_DIR", self.base),
            mock.patch.object(daemon_cli, "_routines_by_id",
                              lambda: self.routines),
            mock.patch.object(retry_parked.time, "time", return_value=NOW),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_cli(self, *argv, since=SINCE_TEXT):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = daemon_cli.main(
                ["retry-unparseable", "--since", since, *argv])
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
    def test_what_is_chosen(self):
        found = plan()
        self.assertEqual(found["saved"], sorted([SAVED_A, SAVED_B]))
        self.assertEqual(found["ordinary"], sorted(
            [ORD_NEW, ORD_DM, ORD_OTHER, ORD_MENTION]))
        self.assertEqual(found["dm_read_failed"], [DM_FAILED])

    def test_only_rows_of_an_older_reading_are_chosen(self):
        found = plan()
        chosen = {k for kind in retry_parked.KINDS for k in found[kind]}
        for key in (SAVED_CURRENT, ORD_CURRENT, DM_FAILED_CURRENT):
            self.assertNotIn(key, chosen)
        self.assertIn(SAVED_B, chosen)  # parser_version 1 < current
        entries = {ORD_NEW: row(parser_version=slack_mcp.THREAD_PARSER_VERSION)}
        self.assertEqual(plan(entries)["ordinary"], [])
        entries = {ORD_NEW: row(parser_version=slack_mcp.THREAD_PARSER_VERSION
                                + 1)}
        self.assertEqual(plan(entries)["ordinary"], [])
        entries = {ORD_NEW: row(parser_version="x")}
        self.assertEqual(plan(entries)["ordinary"], [ORD_NEW])

    def test_a_held_row_is_chosen_whatever_its_parser_version(self):
        current = slack_mcp.THREAD_PARSER_VERSION
        entries = {
            ORD_NEW: row(slack_mcp.HELD_REASON, parser_version=current),
            ORD_CURRENT: row(parser_version=current),
        }
        self.assertEqual(plan(entries)["ordinary"], [ORD_NEW])

    def test_rows_of_the_version_2_reading_are_chosen_again(self):
        # Version 3 reads DM and group DM threads and author-less messages;
        # a row version 2 judged unreadable for those is worth another read.
        self.assertEqual(slack_mcp.THREAD_PARSER_VERSION, 3)
        entries = {
            ORD_NEW: row(parser_version=2),
            ORD_DM: row(parser_version=2),
            ORD_CURRENT: row(parser_version=3),
        }
        found = plan(entries)
        self.assertEqual(found["ordinary"], sorted([ORD_NEW, ORD_DM]))
        self.assertTrue(retry_parked.old_reading(row(parser_version=2)))
        self.assertFalse(retry_parked.old_reading(row(parser_version=3)))

    def test_a_save_older_than_the_look_back_is_kept_and_reported(self):
        found = plan()
        self.assertEqual(found["saved_stale"], [SAVED_STALE])
        self.assertNotIn(SAVED_STALE, found["saved"])

    def test_the_look_back_is_the_routines(self):
        short = dict(SOURCE, save_reaction_lookback_days=7)
        found = plan(routines={"routine-a": {"id": "routine-a",
                                             "source": short}})
        self.assertEqual(found["saved"], [])  # both are 9 and 10 days old
        self.assertEqual(sorted(found["saved_stale"]),
                         sorted([SAVED_A, SAVED_B, SAVED_STALE]))
        wide = dict(SOURCE, save_reaction_lookback_days=30)
        found = plan(routines={"routine-a": {"id": "routine-a",
                                             "source": wide}})
        self.assertIn(SAVED_STALE, found["saved"])
        self.assertEqual(found["saved_stale"], [])

    def test_a_save_at_the_edge_of_the_look_back_is_kept(self):
        # Dropped only when its root is a day inside the look-back (13 of 14).
        inside = f"saved:slack:{CHAN}:{ts(NOW - 12 * DAY - 3600)}"
        edge = f"saved:slack:{CHAN}:{ts(NOW - 13 * DAY - 3600)}"
        exact = f"saved:slack:{CHAN}:{ts(NOW - 14 * DAY)}"
        found = plan({inside: row(), edge: row(), exact: row()})
        self.assertEqual(found["saved"], [inside])
        self.assertEqual(found["saved_stale"], sorted([edge, exact]))

    def test_a_routine_that_searches_no_saves_lists_none_again(self):
        plain = {k: v for k, v in SOURCE.items() if k != "save_reactions"}
        found = plan(routines={"routine-a": {"id": "routine-a",
                                             "source": plain}})
        self.assertEqual(found["saved"], [])
        self.assertIn(SAVED_A, found["saved_stale"])

    def test_a_routine_without_a_slack_source_is_left_alone(self):
        self.assertEqual(plan()["unconfigured"], [ROW_NO_SOURCE])
        found = plan(routines={})
        self.assertEqual(
            {k for kind in retry_parked.KINDS for k in found[kind]}, set())
        self.assertIn(ORD_NEW, found["unconfigured"])
        self.assertEqual(found["rewinds"], [])

    def test_read_failed_dm_rows_need_the_date_and_no_newer_reading(self):
        self.assertEqual(plan()["dm_read_failed"], [DM_FAILED])
        self.assertNotIn(DM_FAILED_EARLY, plan()["dm_read_failed"])
        later = calendar.timegm((2026, 12, 20, 0, 0, 0))
        self.assertEqual(plan(failed_since=later)["dm_read_failed"], [])
        self.assertEqual(plan(failed_since=None)["dm_read_failed"], [])
        # a read-failed row of a plain channel is a real read failure
        self.assertNotIn(ORD_FAILED, plan()["dm_read_failed"])

    def test_read_failed_dm_rows_follow_the_window_rules(self):
        found = plan()
        self.assertIn(DM_FAILED_OLD, found["older"])
        self.assertNotIn(DM_FAILED_OLD, found["dm_read_failed"])

    def test_counts_per_kind_and_channel_type(self):
        types = plan()["types"]
        self.assertEqual(types["saved"], {"channel": 1, "dm": 1})
        self.assertEqual(types["ordinary"], {"channel": 3, "dm": 1})
        self.assertEqual(types["dm_read_failed"], {"dm": 1})

    def test_the_window_is_by_version_not_by_processed_at(self):
        wide = plan(since=SINCE - 2 * DAY)
        self.assertIn(ORD_OLD, wide["ordinary"])
        self.assertEqual(plan(since=SINCE + 10 * DAY)["ordinary"], [])

    def test_other_rows_are_never_selected(self):
        found = plan()
        chosen = {k for kind in retry_parked.KINDS for k in found[kind]}
        for key in (SAVED_FAILED, SAVED_DONE, ORD_FAILED, ORD_DONE, GMAIL):
            self.assertNotIn(key, chosen)
        self.assertEqual(plan({SAVED_A: "text", ORD_NEW: None})["saved"], [])

    def test_a_malformed_ordinary_id_is_left_alone(self):
        key = f"slack:{CHAN}:{IN_LOOKBACK}"  # no @version
        found = plan({key: row()})
        self.assertEqual((found["ordinary"], found["older"]), ([], [key]))

    def rewound(self, entries):
        return {k for k, _o, _n in plan(entries)["rewinds"]}

    def test_a_covered_channel_rewinds_its_own_cursor_only(self):
        self.assertEqual(self.rewound({ORD_NEW: row()}), {f"routine-a:{CH1}"})

    def test_an_uncovered_thread_rewinds_the_cursors_that_are_not_a_channel(self):
        self.assertEqual(self.rewound({ORD_DM: row()}),
                         {f"routine-a:{DMS}", f"routine-a:{ME}"})

    def test_coverage_is_the_configs_cursor_ids_not_the_cursors_in_the_file(self):
        # CHAN4 has a cursor record in the file, but the config no longer
        # searches it by itself: its thread was found by another query.
        rewound = self.rewound({ORD_MENTION: row()})
        self.assertEqual(rewound, {f"routine-a:{DMS}", f"routine-a:{ME}"})
        self.assertNotIn(f"routine-a:slack_mcp:channel:{CHAN4}:v1", rewound)

    def test_only_cursors_past_the_cutoff_move_and_never_forward(self):
        self.assertEqual(self.rewound({ORD_OTHER: row()}), set())  # CHAN2 early
        for _key, old, new in plan()["rewinds"]:
            self.assertEqual((old, new), (LATE, TARGET))

    def test_other_routines_and_kinds_are_untouched(self):
        rewound = {k for k, _o, _n in plan()["rewinds"]}
        self.assertNotIn(f"routine-b:{CH1}", rewound)
        self.assertNotIn("routine-a:gmail", rewound)
        self.assertNotIn(f"routine-a:{CH3}", rewound)

    def test_saves_alone_rewind_nothing(self):
        self.assertEqual(plan({SAVED_A: row()})["rewinds"], [])

    def test_two_sources_keep_their_own_mention_and_dm_cursors(self):
        other = dict(SOURCE, self_user_id="U0EXAMPLEB", channels=[CHAN3])
        ids = slack_mcp.cursor_ids(other)
        self.assertNotEqual(ids["me"], ME)
        self.assertNotEqual(ids["dms"], DMS)
        routines = {"routine-a": {"id": "routine-a",
                                  "sources": [SOURCE, other]}}
        records = dict(cursors())
        for cursor_id in (ids["me"], ids["dms"]):
            records.update([cursor("routine-a", cursor_id)])
        found = plan({ORD_DM: row()}, records, routines=routines)
        self.assertEqual(
            {k for k, _o, _n in found["rewinds"]},
            {f"routine-a:{i}" for i in (DMS, ME, ids["me"], ids["dms"])})

    def test_a_channel_cursor_of_another_source_is_found(self):
        other = dict(SOURCE, self_user_id="U0EXAMPLEB", channels=[CHAN4])
        routines = {"routine-a": {"id": "routine-a",
                                  "sources": [SOURCE, other]}}
        own = slack_mcp.cursor_ids(other)[f"channels:{CHAN4}"]
        records = dict(cursors())
        records.update([cursor("routine-a", own)])
        found = plan({ORD_MENTION: row()}, records, routines=routines)
        self.assertEqual({k for k, _o, _n in found["rewinds"]},
                         {f"routine-a:{own}"})

    def test_a_read_failed_dm_rewinds_like_an_ordinary_one(self):
        self.assertEqual(self.rewound({DM_FAILED: row("read failed")}),
                         {f"routine-a:{DMS}", f"routine-a:{ME}"})

    def test_the_cursor_ids_are_the_ones_the_source_uses(self):
        self.assertEqual(
            IDS[f"channels:{CHAN}"],
            f"slack_mcp:channel:{CHAN}:v{slack_mcp.CURSOR_SCHEMA}")
        self.assertTrue(DMS.startswith("slack_mcp:dms:"))


class DryRunTest(Case):
    def test_prints_counts_and_keys_and_changes_nothing(self):
        ledger_before, cursors_before = self.ledger_text(), self.cursor_text()
        code, out, err = self.run_cli()
        self.assertEqual(code, 0, err)
        self.assertIn(
            "saved by reaction, root inside the look-back: 2 "
            "(channel: 1, dm: 1)", out)
        self.assertIn(
            "ordinary threads and DM sessions in the window: 4 "
            "(channel: 3, dm: 1)", out)
        self.assertIn("DM sessions recorded as read failed, in the window: 1",
                      out)
        self.assertIn("may not be listed again (save older than its "
                      "look-back, kept): 1", out)
        self.assertIn("older than the cutoff, left as they are: 2", out)
        self.assertIn("no slack_mcp source in the config, left as they are: 1",
                      out)
        for key in DROPPED:
            self.assertIn(key, out)
        self.assertIn(f"kept (may not be listed again) {SAVED_STALE}", out)
        for kept in (SAVED_FAILED, SAVED_DONE, ORD_OLD, ORD_FAILED, ORD_DONE,
                     ORD_CURRENT, SAVED_CURRENT, DM_FAILED_EARLY, DM_FAILED_CURRENT, GMAIL):
            self.assertNotIn(kept, out)
        self.assertIn(f"cursor routine-a:{CH1}: {LATE} -> {TARGET}", out)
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
        self.assertIn("saved by reaction", out)

    def test_a_bad_since_is_refused(self):
        code, _, err = self.run_cli(since="soon")
        self.assertEqual(code, 2)
        self.assertIn("refused", err)

    def test_a_since_beyond_fourteen_days_needs_force(self):
        code, out, err = self.run_cli(since="15d")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("--force", err)
        self.assertEqual(self.backups("processed.json"), [])
        code, out, _ = self.run_cli("--force", since="15d")
        self.assertEqual(code, 0)
        self.assertIn("ordinary threads", out)
        self.assertEqual(self.run_cli(since="14d")[0], 0)

    def test_the_default_window_is_three_days(self):
        self.assertEqual(retry_parked.DEFAULT_SINCE, "3d")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            daemon_cli.main(["retry-unparseable"])
        self.assertIn("in the window: 4", out.getvalue())

    def test_read_failed_dm_rows_can_be_switched_off_or_moved(self):
        _, out, _ = self.run_cli("--include-read-failed-since", "off")
        self.assertIn("recorded as read failed, in the window: 0", out)
        _, out, _ = self.run_cli("--include-read-failed-since", "2026-11-30")
        self.assertIn("recorded as read failed, in the window: 2", out)

    def test_an_unreadable_config_changes_nothing(self):
        self.routines = {}
        _, out, _ = self.run_cli("--apply")
        self.assertIn("nothing to retry", out)
        self.assertEqual(self.ledger(), self.before)
        self.assertEqual(self.backups("processed.json"), [])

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
        self.assertIn("dropped 7 row(s), rewound 3 cursor(s)", out)
        self.assertNotIn(BODY_TEXT, out + err)
        after = self.ledger()
        self.assertEqual(set(after), set(self.before) - DROPPED)
        for key, value in after.items():
            self.assertEqual(value, self.before[key], key)
        self.assertIn(SAVED_STALE, after)  # kept, not deleted

    def test_rewinds_only_the_cursors_that_listed_them(self):
        self.run_cli("--apply")
        after = self.cursors()
        rewound = {f"routine-a:{CH1}", f"routine-a:{DMS}", f"routine-a:{ME}"}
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
        self.assertIn("nothing to retry", out)
        self.assertEqual(self.ledger_text(), ledger_after)
        self.assertEqual(self.cursor_text(), cursors_after)
        self.assertEqual(len(self.backups("processed.json")), 1)

    def test_a_row_the_new_reading_judged_is_never_dropped(self):
        self.run_cli("--apply")
        after = self.ledger()
        for key in (SAVED_CURRENT, ORD_CURRENT, DM_FAILED_CURRENT):
            self.assertIn(key, after)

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
        late = f"saved:slack:{CHAN}:{ts(NOW - 4 * DAY, 700)}"
        real = retry_parked.state.load

        def load_after_a_run_added_a_row(base_dir):
            data = real(base_dir)
            data[late] = row()
            return data

        with mock.patch.object(retry_parked.state, "load",
                               load_after_a_run_added_a_row):
            found, _ = retry_parked.retry_unparseable(
                self.base, apply=True, since=SINCE_TEXT, now=NOW,
                routines=ROUTINES)
        self.assertIn(late, found["saved"])

    def test_a_crash_after_the_cursors_leaves_the_rows_and_a_rerun_finishes(self):
        with mock.patch.object(retry_parked.state, "save",
                               side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                retry_parked.retry_unparseable(
                    self.base, apply=True, since=SINCE_TEXT, now=NOW,
                    routines=ROUTINES)
        self.assertEqual(self.ledger(), self.before)  # no row lost
        self.assertEqual(
            self.cursors()[f"routine-a:{CH1}"]["last_successful_scan_at"],
            TARGET)
        code, out, _ = self.run_cli("--apply")
        self.assertEqual(code, 0)
        self.assertIn("dropped 7 row(s)", out)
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

    def test_the_channel_query_lists_from_the_cutoff_and_the_rows_are_new(self):
        self.run_cli("--apply")
        checkpoint = state.CursorStore(self.base).checkpoint(
            "routine-a", CH1, "slack_mcp")
        self.assertEqual(checkpoint, TARGET)
        listed_from = slack_mcp.since_for(SOURCE, checkpoint)
        overlap = slack_mcp._seconds(slack_mcp.DEFAULTS["overlap"])
        self.assertEqual(listed_from, slack_mcp._rfc3339(SINCE - overlap))
        processed = state.Store(self.base, dry_run=True)
        self.assertFalse(slack_mcp._already_done(processed, ORD_NEW))
        self.assertFalse(slack_mcp._saved_done(processed, SAVED_A))
        self.assertTrue(slack_mcp._already_done(processed, ORD_DONE))
        self.assertTrue(slack_mcp._already_done(processed, ORD_OLD))
        self.assertTrue(slack_mcp._already_done(processed, ORD_FAILED))
        self.assertTrue(slack_mcp._saved_done(processed, SAVED_STALE))


if __name__ == "__main__":
    unittest.main()
