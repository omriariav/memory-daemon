"""The `new-builtin:` alert: one key, a state per kind of call, the failures
it covered, and its record for the inbox (issue 216)."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_alert_streaks import LogBuilder, ROUTINE, stamp
from workspace_daemon import alerts, events

# The values below are the usage log's and the state files' own (what
# claude_bridge writes and the inbox reads), spelled out on purpose.
KEY = "new-builtin:cli"
RECORD = "alerts-builtin.json"
MARKER = "unexpected built-in tool(s) visible: "
# Two CLI binaries as the usage log names them (claude_bridge.cli_id).
DAEMON_CLI, INBOX_CLI = "1a2b3c4d", "5e6f7a8b"
LIST_TOOL = "mcp__srv_a__list"
T0 = 1773165600  # 2026-03-10T18:00:00Z


class BuiltinBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        (self.base / "logs").mkdir()
        (self.base / "state").mkdir()
        self.at = T0

    def row(self, outcome, *, routine="alpha", tools=(LIST_TOOL,),
            cli=DAEMON_CLI, mcp="default", init=None,
            at=None):
        """Append one usage row a minute after the last (or at `at`)."""
        self.at = self.at + 60 if at is None else at
        entry = {"ts": stamp(self.at), "tools": sorted(tools),
                 "outcome": outcome, "total_cost_usd": 0, "routine": routine,
                 "cli": cli, "mcp": mcp, "init": init}
        with (self.base / "state" / "claude-usage.jsonl").open("a") as handle:
            handle.write(json.dumps(
                {k: v for k, v in entry.items() if v is not None}) + "\n")

    def refuse(self, names="NewTool", **who):
        self.row("error: " + MARKER + names, **who)

    def passed(self, outcome="ok", **who):
        """A call that got past the init check, whatever its outcome."""
        self.row(outcome, init="ok", **who)

    def check(self, routines=()):
        return alerts.check(self.base, list(routines), now=self.at + 30)

    def saved(self):
        try:
            return json.loads(
                (self.base / "state" / "alerts.json").read_text())
        except FileNotFoundError:
            return {}

    def record(self):
        try:
            return json.loads(
                (self.base / "state" / RECORD).read_text())
        except FileNotFoundError:
            return {}

    def emitted(self):
        path = self.base / "state" / events.FILE_NAME
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]


class KindOfCallTest(BuiltinBase):
    """Point 1: the state must not depend on which row is the newest."""

    STRICT = {"routine": "beta", "tools": (), "mcp": "none"}

    def test_alternating_callers_send_it_once(self):
        sent = []
        for tick in range(6):
            if tick % 2:
                self.passed(**self.STRICT)  # a strict-MCP completion is fine
            else:
                self.refuse()               # a tool-using run is refused
            sent += self.check()
        self.assertEqual(sent, [KEY])
        self.assertIn(KEY, self.saved())

    def test_a_success_as_the_newest_row_does_not_hide_the_refusal(self):
        sent = []
        for _tick in range(3):
            self.refuse()
            self.passed(**self.STRICT)
            sent += self.check()
        self.assertEqual(sent, [KEY])
        self.assertIn(KEY, self.saved())

    def test_the_inbox_cli_passing_says_nothing_about_the_daemons(self):
        self.refuse()
        self.assertEqual(self.check(), [KEY])
        self.passed(routine="inbox-polish", cli=INBOX_CLI)
        self.assertEqual(self.check(), [])
        self.assertIn(KEY, self.saved())
        # and the other way round
        self.refuse(routine="inbox-polish", cli=INBOX_CLI)
        self.passed(routine="beta")
        self.check()
        self.assertEqual(self.record()["active"]["details"]["since"],
                         stamp(T0 + 180))
        self.assertIn(KEY, self.saved())

    def test_the_same_kind_of_call_clears_it_for_every_routine(self):
        self.refuse(routine="alpha")
        self.refuse(routine="beta", tools=("mcp__srv_b__get",))
        self.assertEqual(self.check(), [KEY])
        self.passed(routine="gamma", tools=("mcp__srv_c__find",))
        self.assertEqual(self.check(), [])
        self.assertEqual(self.saved(), {})
        self.assertEqual(self.record(), {})
        self.refuse()
        self.assertEqual(self.check(), [KEY])  # a new episode alerts again

    def test_the_refused_call_passing_on_another_cli_clears_it(self):
        # the remedy "pin an earlier CLI": the old binary never runs again
        self.refuse(routine="alpha")
        self.refuse(routine="beta")
        self.assertEqual(self.check(), [KEY])
        self.passed(routine="alpha", cli=INBOX_CLI)
        self.assertEqual(self.check(), [])
        self.assertIn(KEY, self.saved())  # beta has not run again
        self.passed(routine="beta", cli=INBOX_CLI, mcp="config")
        self.check()
        self.assertIn(KEY, self.saved())  # not the call that was refused
        self.passed(routine="beta", cli=INBOX_CLI)
        self.check()
        self.assertEqual(self.saved(), {})

    def test_a_refusal_after_a_success_in_the_same_second_stays(self):
        self.passed(at=T0)
        self.refuse(at=T0)
        self.assertEqual(self.check(), [KEY])


class PassedInitTest(BuiltinBase):
    """Point 5: the proof is the init check, not the run's outcome."""

    def test_a_failure_that_got_past_the_check_clears_it(self):
        for outcome in ("missing_results",
                        "error: tool returned an error: " + LIST_TOOL,
                        "error: claude run failed: result subtype "
                        "error_max_turns", "partial"):
            with self.subTest(outcome=outcome):
                self.refuse()
                self.assertEqual(self.check(), [KEY])
                self.passed(outcome, routine="beta")
                self.assertEqual(self.check(), [])
                self.assertEqual(self.saved(), {})

    def test_a_row_without_the_proof_clears_nothing(self):
        self.refuse()
        self.assertEqual(self.check(), [KEY])
        self.row("error: claude run timed out after 180s")
        self.row("missing_results")
        self.row("ok")  # its init event did not list the tools
        self.assertEqual(self.check(), [])
        self.assertIn(KEY, self.saved())


class OldRowsTest(BuiltinBase):
    """Rows written before the bridge logged `cli`, `mcp` and `init`."""

    def old(self, outcome, **who):
        self.row(outcome, cli=None, mcp=None, **who)

    def test_an_old_success_clears_an_old_refusal_only(self):
        self.old("error: " + MARKER + "NewTool")
        self.old("ok", routine="beta", tools=())
        self.assertEqual(self.check(), [])  # as when both were written
        self.refuse()
        self.assertEqual(self.check(), [KEY])
        self.old("ok")  # an inbox still running the earlier version
        self.old("partial")
        self.assertEqual(self.check(), [])
        self.assertIn(KEY, self.saved())

    def test_an_old_refusal_needs_the_same_call_to_pass(self):
        self.old("error: " + MARKER + "NewTool")
        self.assertEqual(self.check(), [KEY])
        self.passed(routine="beta")              # another routine
        self.passed(tools=("mcp__srv_b__get",))  # another call of this one
        self.assertEqual(self.check(), [])
        self.assertIn(KEY, self.saved())
        self.passed("missing_results")
        self.check()
        self.assertEqual(self.saved(), {})

    def test_an_old_refusal_outside_any_scope_waits_for_an_old_success(self):
        self.old("error: " + MARKER + "NewTool", routine=None)
        self.assertEqual(self.check(), [KEY])
        self.passed(routine=None)
        self.assertEqual(self.check(), [])
        self.assertIn(KEY, self.saved())


class OneKeyTest(BuiltinBase):
    """Point 4: the tools are in the text, never in the key."""

    def test_one_more_tool_changes_the_text_and_sends_nothing(self):
        self.refuse("NewTool")
        self.assertEqual(self.check(), [KEY])
        self.assertEqual(self.record()["active"]["details"]["tools"],
                         ["NewTool"])
        self.refuse("NewTool, OtherTool", routine="beta")
        with mock.patch.object(alerts, "log") as log:
            self.assertEqual(self.check(), [])
        [event] = self.emitted()
        self.assertEqual(event["details"]["key"], KEY)
        self.assertEqual(event["details"]["tools"], ["NewTool"])
        self.assertEqual(list(self.saved()), [KEY])
        text = ("Claude Code added built-in NewTool, OtherTool; Claude "
                "routines are paused until it is reviewed")
        log.assert_called_once_with(f"alert {KEY} now: {text}")
        live = self.record()["active"]
        self.assertEqual(live["key"], KEY)
        self.assertEqual(live["message"], text)
        self.assertEqual(live["details"]["tools"], ["NewTool", "OtherTool"])
        self.assertEqual(live["details"]["since"], stamp(T0 + 60))
        with mock.patch.object(alerts, "log") as log:
            self.assertEqual(self.check(), [])  # nothing changed: no line
        log.assert_not_called()

    def test_a_tool_that_is_hidden_again_leaves_the_text(self):
        self.refuse("NewTool")
        self.refuse("OtherTool", mcp="config")
        self.assertEqual(self.check(), [KEY])
        self.passed(routine="beta")
        self.assertEqual(self.check(), [])
        self.assertEqual(self.record()["active"]["details"]["tools"],
                         ["OtherTool"])
        self.assertEqual(len(self.emitted()), 1)

    def test_the_key_of_an_earlier_version_becomes_the_one_key(self):
        self.refuse("NewTool")
        (self.base / "state" / "alerts.json").write_text(json.dumps({
            "new-builtin:NewTool": "2026-03-10T17:00:00Z",
            "new-builtin:NewTool+OtherTool": {
                "pending": "2026-03-10T16:00:00Z"}}))
        self.assertEqual(self.check(), [])  # sent under its earlier key
        self.assertEqual(self.saved(), {KEY: "2026-03-10T17:00:00Z"})
        self.assertEqual(self.emitted(), [])

    def test_an_earlier_key_of_a_cleared_alert_is_dropped(self):
        self.refuse("NewTool")
        self.passed(routine="beta")
        (self.base / "state" / "alerts.json").write_text(json.dumps({
            "new-builtin:NewTool": "2026-03-10T17:00:00Z"}))
        self.assertEqual(self.check(), [])
        self.assertEqual(self.saved(), {})

    def test_the_record_is_private_and_removed_with_the_alert(self):
        self.refuse()
        self.check()
        path = self.base / "state" / RECORD
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.passed()
        self.check()
        self.assertFalse(path.exists())

    def test_an_unreadable_usage_log_keeps_the_record(self):
        self.refuse()
        self.check()
        before = self.record()
        log = self.base / "state" / "claude-usage.jsonl"
        log.rename(log.with_suffix(".bak"))
        log.mkdir()
        self.assertEqual(self.check(), ["usage-unreadable"])
        self.assertEqual(self.record(), before)
        self.assertIn(KEY, self.saved())


class CoveredFailuresTest(BuiltinBase):
    """Point 2: what the one alert covered is not announced per routine."""

    REFUSED = MARKER + "NewTool"

    def setUp(self):
        super().setUp()
        self.log = LogBuilder(self.base / "logs" / "run.log")
        self.who = {"routine": ROUTINE["id"]}

    def fail_runs(self, text, times=3):
        # not `fail`: that would replace TestCase.fail, which assertEqual
        # calls for lists and dicts, and every such assertion would pass
        for _ in range(times):
            self.log.tick(text)
        self.at = self.log.t

    def check(self, routines=(ROUTINE,)):
        return alerts.check(self.base, list(routines), now=self.log.t + 30)

    def outage(self):
        """Three refused runs of the routine, announced by the one alert."""
        self.fail_runs(self.REFUSED)
        self.refuse(at=self.log.t, **self.who)
        self.assertEqual(self.check(), [KEY])

    def recover(self):
        """Another routine's call of the same kind passes the check."""
        self.passed(routine="beta", at=self.log.t + 5)

    def test_the_covered_failures_stay_quiet_after_it_clears(self):
        self.outage()
        self.recover()
        self.assertEqual(self.check(), [])
        self.assertEqual(self.saved(), {})
        self.log.other_ticks(3, 300)  # the routine has not run again yet
        self.assertEqual(self.check(), [])
        self.assertEqual([e["details"]["key"] for e in self.emitted()], [KEY])

    def test_a_clean_run_forgets_what_was_covered(self):
        self.outage()
        self.recover()
        self.check()
        self.assertIn(ROUTINE["id"], self.record()["covered"])
        self.log.tick()
        self.assertEqual(self.check(), [])
        self.assertEqual(self.record(), {})

    def test_failing_for_another_reason_after_the_recovery_alerts(self):
        self.outage()
        self.recover()
        self.assertEqual(self.check(), [])
        self.log.tick("tool returned an error: mcp__demo_srv__list_things")
        self.assertEqual(self.check(), ["attention:slack-direct"])
        event = self.emitted()[-1]
        self.assertEqual(event["title"], "slack-direct: connector tool error")
        self.assertEqual(event["details"]["cause"], "tool_error")
        self.assertEqual(event["details"]["issues"], ["4 failed runs in a row"])

    def test_a_refusal_that_never_reached_the_usage_log_alerts(self):
        # the usage write failed: the one alert cannot know about this run
        self.outage()
        self.recover()
        self.assertEqual(self.check(), [])
        self.log.tick(self.REFUSED)
        self.assertEqual(self.check(), ["attention:slack-direct"])
        self.assertEqual(self.emitted()[-1]["details"]["cause"], "new_builtin")

    def test_a_refusal_after_the_recovery_is_the_one_alert_again(self):
        self.outage()
        self.recover()
        self.assertEqual(self.check(), [])
        self.log.tick(self.REFUSED)
        self.refuse(at=self.log.t, **self.who)
        self.assertEqual(self.check(), [KEY])
        self.recover()
        self.assertEqual(self.check(), [])
        self.assertEqual(self.saved(), {})

    def test_an_alert_that_was_never_delivered_covers_nothing(self):
        self.fail_runs(self.REFUSED)
        self.refuse(at=self.log.t, **self.who)
        with mock.patch.object(alerts.events, "emit", return_value=False):
            self.assertEqual(self.check(), [])
        self.assertEqual(self.saved()[KEY], {"pending": stamp(self.log.t + 30)})
        self.recover()
        self.assertEqual(self.check(), ["attention:slack-direct"])

    def test_failures_while_it_is_active_are_covered_as_they_come(self):
        self.outage()
        self.log.tick(self.REFUSED)
        self.refuse(at=self.log.t, **self.who)
        self.assertEqual(self.check(), [])
        self.recover()
        self.assertEqual(self.check(), [])
        self.assertEqual(self.record()["covered"],
                         {ROUTINE["id"]: stamp(self.log.t)})

    def test_a_failure_between_the_last_tick_and_the_recovery_is_covered(self):
        # another scheduler group's check finds the alert cleared before any
        # check saw this refusal while the alert was active
        self.outage()
        self.log.tick(self.REFUSED)
        self.refuse(at=self.log.t, **self.who)
        self.recover()
        self.assertEqual(self.check(), [])
        self.assertEqual(self.saved(), {})
        self.assertEqual(self.record()["covered"],
                         {ROUTINE["id"]: stamp(self.log.t)})
        self.assertEqual(self.check(), [])

    def test_a_refusal_that_aged_out_of_the_log_covers_nothing_new(self):
        # no call cleared the alert: its rows left the 7 day window
        self.outage()
        (self.base / "state" / "claude-usage.jsonl").write_text("")
        self.assertEqual(self.check(), [])  # covered while it was active
        self.assertEqual(self.saved(), {})
        self.log.tick(self.REFUSED)
        self.assertEqual(self.check(), ["attention:slack-direct"])

    def test_an_unreadable_usage_log_keeps_the_routines_covered(self):
        self.outage()
        log = self.base / "state" / "claude-usage.jsonl"
        log.rename(log.with_suffix(".bak"))
        log.mkdir()
        self.log.tick(self.REFUSED)
        self.assertEqual(self.check(), ["usage-unreadable"])
        self.assertEqual(sorted(self.saved()), [KEY, "usage-unreadable"])

    def test_a_malformed_record_covers_nothing(self):
        self.outage()
        self.recover()
        self.assertEqual(self.check(), [])
        (self.base / "state" / RECORD).write_text(
            '{"covered": ["slack-direct"], "active": "x"}')
        self.assertEqual(self.check(), ["attention:slack-direct"])


if __name__ == "__main__":
    unittest.main()
