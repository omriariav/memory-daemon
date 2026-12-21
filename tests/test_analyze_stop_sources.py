"""A stopped model call is really tried again, and a setting that stops every
call parks nothing (follow-up to #213).

Two faults in the first version:
- the `analyze_error` row a first stop leaves was read as "done" by the
  sources that decide from the ledger (slack_mcp, gmail_mcp, zoom, mi,
  whatsapp, mila), so the promised second try never came and nothing parked;
- a budget set too low stopped every call, parked the whole backlog in two
  runs, and `retry-parked` cannot bring a cursor source's rows back.
"""
import datetime
import json
import unittest
from unittest import mock

import test_analyze_stop as base
import test_gmail_mcp as g
from workspace_daemon import (
    claude_bridge, config, count_only, local_triage, memory_sink, mi_source,
    mila_source, retry_parked, runner, slack_mcp, state, whatsapp_source,
)

BUDGET = base.BUDGET
STOP_ROW = {
    "rule_id": "r", "source_kind": "x", "source_id": "s",
    "processed_at": "2026-07-28T10:15:00Z",
    "analyze_error": "claude run failed: result subtype " + BUDGET,
    "analyze_attempts": 1,
    "analyze_first_attempt_at": "2026-07-28T10:15:00Z"}


class StopRowIsNotDoneTest(unittest.TestCase):
    """Every reader of the ledger agrees with the runner: the row is retried."""

    def setUp(self):
        self.ledger = mock.Mock(get=lambda item_id: dict(STOP_ROW))

    def test_the_shared_check_of_the_connector_sources(self):
        # slack_mcp, gmail_mcp and zoom list from this one
        self.assertFalse(slack_mcp._already_done(self.ledger, "id"))
        self.assertFalse(slack_mcp._saved_done(self.ledger, "id"))

    def test_mi_keeps_the_session_open(self):
        self.assertFalse(mi_source._done(self.ledger, "id"))

    def test_whatsapp_lists_the_chat_day_again_and_keeps_its_archive(self):
        self.assertFalse(whatsapp_source._settled(dict(STOP_ROW)))

    def test_mila_still_has_pending_work(self):
        self.assertFalse(mila_source._settled(dict(STOP_ROW)))

    def test_a_preview_counts_it_as_work_to_do(self):
        self.assertTrue(count_only._is_new(self.ledger, "id"))

    def test_the_triage_report_calls_it_an_error(self):
        self.assertEqual(local_triage.outcome_of(dict(STOP_ROW)), "error")

    def test_a_settled_row_is_still_done(self):
        done = mock.Mock(get=lambda item_id: {
            "rule_id": "r", "memory": "created", "processed_at": "t"})
        self.assertTrue(slack_mcp._already_done(done, "id"))
        self.assertTrue(mi_source._done(done, "id"))
        self.assertTrue(whatsapp_source._settled(done.get("id")))
        self.assertTrue(mila_source._settled(done.get("id")))
        self.assertFalse(count_only._is_new(done, "id"))

    def test_retry_parked_says_what_the_row_is_waiting_for(self):
        self.assertIn("tried again on the next run",
                      retry_parked.row_state(dict(STOP_ROW)))


class GmailMcpSecondTryTest(unittest.TestCase):
    """The real runner and the real gmail_mcp listing, with a fake connector:
    this source lists from the ledger, and used to skip the thread for good
    after one stop."""

    setUp = g.RunnerTest.setUp
    utc_now = g.RunnerTest.utc_now
    stop = True

    def analyze(self, routine_, prompt):
        self.prompts.append(prompt)
        if self.stop:
            raise claude_bridge.BridgeLimitStop(BUDGET)
        return "A compact summary."

    def ledger(self):
        return json.loads(
            (self.base / "state" / "processed.json").read_text())

    def test_the_second_run_tries_again_and_the_second_stop_parks(self):
        spec = g.routine(self.base / "vault")
        key = f"gmail:{g.hexid(1)}@{g.hexid(3)}"
        first = runner.run(self.base, [spec])
        self.assertEqual(first["errors"], 1)
        self.assertEqual(self.ledger()[key]["analyze_attempts"], 1)
        self.clock[0] += 900
        second = runner.run(self.base, [spec])
        self.assertEqual(second["errors"], 1)
        self.assertEqual(len(self.prompts), 2)  # tried again
        row = self.ledger()[key]
        self.assertEqual(row["memory"], runner.MEMORY_PARKED)
        self.assertEqual(row["memory_parked_stage"], "analyze")
        self.assertNotIn("analyze_error", row)
        self.clock[0] += 900
        third = runner.run(self.base, [spec])
        self.assertEqual(third["errors"], 0)
        self.assertEqual(len(self.prompts), 2)  # parked: no third call

    def test_a_second_try_that_works_is_an_ordinary_capture(self):
        spec = g.routine(self.base / "vault")
        key = f"gmail:{g.hexid(1)}@{g.hexid(3)}"
        runner.run(self.base, [spec])
        self.stop = False
        self.clock[0] += 900
        with mock.patch.object(
                memory_sink, "capture",
                return_value={"memory": "created", "memory_entry_id": "e1"}):
            totals = runner.run(self.base, [spec])
        self.assertEqual(totals["errors"], 0)
        self.assertEqual(len(self.prompts), 2)
        row = self.ledger()[key]
        self.assertNotIn("analyze_error", row)
        self.assertNotIn("analyze_attempts", row)


class ManyCandidates:
    """The gchat harness of test_analyze_stop with several candidates; a
    candidate whose name starts with `big` is the one the model stops on."""

    setUp = base.AnalyzeStopTest.setUp
    log_text = base.AnalyzeStopTest.log_text
    names = ("big-one", "big-two", "big-three")
    stop_all = False
    budget = None
    subtype = BUDGET
    settle_fails = False
    # The memory step's own model call stops for "all" candidates, or for
    # those whose id holds this text.
    sink_stop = None
    sink_settle_fails = False
    forced_ok = None  # captures whose own forced summary came back
    sink_fail = None  # captures that fail in the ordinary way
    hold = False  # the capture is held by a budget or pause stop

    def routine(self):
        routine = base.AnalyzeStopTest.routine(self)
        if self.budget is not None:
            routine["analyze"]["max_budget_usd"] = self.budget
        return routine

    def ids(self):
        return [f"gchat:example-{name}:daily:2026-07-28@v1"
                for name in self.names]

    def run_once(self, after=datetime.timedelta(minutes=15)):
        def candidates(source):
            return [{"id": item_id, "title": item_id.split(":")[1],
                     "raw": {"source_id": item_id.split("@")[0]}}
                    for item_id in self.ids()]

        def fetch(routine_, source, value):
            return {"id": value["id"], "source_id": value["raw"]["source_id"],
                    "source_kind": "gchat", "title": value["title"],
                    "date": "2026-07-28",
                    "body": f"Complete daily context of {value['title']}.",
                    "frontmatter": {}}

        def analyze(routine_, prompt):
            self.calls += 1
            if self.stop_all or "example-big" in prompt:
                raise claude_bridge.BridgeLimitStop(self.subtype)
            return "A compact summary."

        def capture(routine, item, summary, dry_run=False):
            if self.hold:
                raise claude_bridge.GUARD_STOPS[0]("held")
            if self.sink_stop == "all" or (
                    self.sink_stop and self.sink_stop in item["id"]):
                self.sink_calls += 1
                raise claude_bridge.BridgeLimitStop(self.subtype)
            if self.forced_ok and self.forced_ok in item["id"]:
                # a forced summary of this capture came back
                memory_sink._FORCED_SUMMARIES[0] += 1
            if self.sink_fail and self.sink_fail in item["id"]:
                raise RuntimeError(f"memory add failed for {item['id']}")
            self.captured.append(item["id"])
            return {"memory": "created", "memory_entry_id": "e1"}

        runner.SOURCES["gchat"] = (candidates, fetch)
        self.clock += after
        stamp = self.clock.strftime("%Y-%m-%dT%H:%M:%SZ")
        self.logs = []
        settle = runner._settle_analyze_stops
        if self.settle_fails:  # the run ends before its last step
            settle = mock.Mock(side_effect=RuntimeError("run cut short"))
        sink_settle = runner._settle_sink_stops
        if self.sink_settle_fails:
            sink_settle = mock.Mock(side_effect=RuntimeError("run cut short"))
        with mock.patch.object(memory_sink, "capture", side_effect=capture), \
                mock.patch.object(config, "validate", return_value=[]), \
                mock.patch.object(runner.llm, "analyze", analyze), \
                mock.patch.object(runner, "_settle_analyze_stops", settle), \
                mock.patch.object(runner, "_settle_sink_stops", sink_settle), \
                mock.patch.object(runner, "utc_now_iso", return_value=stamp), \
                mock.patch.object(runner, "log", side_effect=self.logs.append):
            return runner.run(self.base, [self.routine()])

    def rows(self):
        return state.load(self.base)

    def parked(self):
        return sorted(item_id for item_id, row in self.rows().items()
                      if row.get("memory") == runner.MEMORY_PARKED)


class SettingWideStopTest(ManyCandidates, unittest.TestCase):
    def test_when_every_call_stops_nothing_is_counted_or_parked(self):
        for _run in range(3):
            totals = self.run_once()
            self.assertEqual(totals["errors"], 3)
            self.assertEqual(self.parked(), [])
            self.assertIn("catch-up cursor held", self.log_text())
        self.assertEqual(self.calls, 9)  # still tried on every run
        for item_id in self.ids():
            row = self.rows()[item_id]
            self.assertIn("analyze_error", row)
            self.assertNotIn("analyze_attempts", row)
            self.assertEqual(row["analyze_exempt_runs"], 3)
        self.assertIn("treated as a setting problem", self.log_text())
        self.assertIn("analyze.max_budget_usd", self.log_text())

    def test_once_the_setting_is_fixed_the_whole_backlog_is_captured(self):
        self.stop_all = True
        self.names = ("one", "two", "three")
        self.run_once()
        self.run_once()
        self.assertEqual(self.parked(), [])
        self.stop_all = False
        totals = self.run_once()
        self.assertEqual(totals["errors"], 0)
        self.assertEqual(sorted(self.captured), sorted(self.ids()))
        for item_id in self.ids():
            row = self.rows()[item_id]
            for key in runner._ANALYZE_STOP_FIELDS:
                self.assertNotIn(key, row)

    def test_it_is_bounded_by_what_the_stops_have_cost(self):
        # each stop costs about the budget: 4 at the default 0.25 is 1 USD
        for _run in range(3):
            self.run_once()
        self.assertEqual(self.parked(), [])
        self.run_once()
        self.assertEqual(self.parked(), sorted(self.ids()))
        row = self.rows()[self.ids()[0]]
        self.assertEqual(row["memory_parked_reason"],
                         "repeated stop (error_max_budget_usd)")

    def test_a_low_budget_buys_many_more_runs(self):
        self.budget = 0.01
        for _run in range(12):
            self.run_once()
        self.assertEqual(self.parked(), [])
        self.assertEqual(
            self.rows()[self.ids()[0]]["analyze_exempt_runs"], 12)

    def test_it_is_bounded_in_time_like_an_outage(self):
        # memory.max_error_attempts runs (5 by default) over 24 hours or more
        self.budget = 0.01
        self.run_once()
        for _run in range(3):
            self.run_once(after=datetime.timedelta(hours=6))
        self.assertEqual(self.parked(), [])
        self.run_once(after=datetime.timedelta(hours=6, minutes=1))
        self.assertEqual(self.parked(), sorted(self.ids()))
        row = self.rows()[self.ids()[0]]
        self.assertEqual(row["memory_parked_reason"],
                         "repeated stop (error_max_budget_usd)")
        self.assertEqual(row["memory_parked_stage"], "analyze")
        for key in runner._ANALYZE_STOP_FIELDS:
            self.assertNotIn(key, row)
        calls = self.calls
        self.run_once()
        self.assertEqual(self.calls, calls)  # parked: not paid for again

    def test_a_budget_of_a_dollar_or_more_still_gets_its_second_run(self):
        # the money bound never parks before the runs a counted stop gets
        self.budget = 1.5
        self.run_once()
        self.assertEqual(self.parked(), [])
        self.assertIn("not counted", self.log_text())
        self.assertNotIn("PARKED", self.log_text())
        self.run_once()
        self.assertEqual(self.parked(), sorted(self.ids()))
        row = self.rows()[self.ids()[0]]
        self.assertEqual(row["memory_attempts"], 2)
        self.assertEqual(row["memory_parked_reason"],
                         "repeated stop (error_max_budget_usd)")

    def test_raising_a_budget_does_not_reprice_the_earlier_runs(self):
        self.budget = 0.01
        for _run in range(20):
            self.run_once(after=datetime.timedelta(minutes=1))
        self.budget = 0.05  # raised, still too low
        self.run_once(after=datetime.timedelta(minutes=1))
        self.assertEqual(self.parked(), [])
        row = self.rows()[self.ids()[0]]
        self.assertEqual(row["analyze_exempt_runs"], 21)
        self.assertAlmostEqual(row["analyze_exempt_spend_usd"], 0.25)

    def test_a_turn_limit_stop_is_not_blamed_on_the_budget(self):
        self.subtype = "error_max_turns"
        self.run_once()
        self.assertIn("check the routine's instruction", self.log_text())
        self.assertNotIn("max_budget_usd", self.log_text())

    def stop_in_handlers(self, routines, ok):
        """One stop per (candidate, routine) pair, a success for `ok`, then
        the end of the run; the rows."""
        store = state.Store(self.base)
        for item_id, routine in zip(self.ids(), routines):
            runner._analyze_stop(
                routine, {"kind": "gchat"}, {"id": item_id}, store,
                claude_bridge.BridgeLimitStop(BUDGET), {"errors": 0},
                routine.get("_handler_id"))
        for routine in ok:
            runner._RUN_ANALYZE_OK.add(
                ("sweep", runner._analyze_profile(routine)))
        with mock.patch.object(runner, "log"):
            runner._settle_analyze_stops(store, False)
        runner._RUN_ANALYZE_OK.clear()
        return [store.get(item_id) for item_id in self.ids()[:len(routines)]]

    def test_a_handler_with_its_own_budget_is_judged_by_its_own_calls(self):
        # a success of the routine's default settings says nothing about it
        own = dict(self.routine(), _handler_id="digest")
        own["analyze"] = dict(own["analyze"], max_budget_usd=0.02)
        for row in self.stop_in_handlers([own, own], ok=[self.routine()]):
            self.assertNotIn("analyze_attempts", row)
            self.assertEqual(row["analyze_exempt_runs"], 1)

    def test_handlers_sharing_the_routines_settings_are_one_group(self):
        # one stopping item in each of three handlers, under one bad budget
        # (each with its own instruction, as a handler usually has)
        routines = []
        for name in ("one", "two", "three"):
            routine = dict(self.routine(), _handler_id=name)
            routine["analyze"] = dict(routine["analyze"],
                                      instruction=f"Summarise {name}.")
            routines.append(routine)
        for row in self.stop_in_handlers(routines, ok=[]):
            self.assertNotIn("analyze_attempts", row)
            self.assertEqual(row["analyze_exempt_runs"], 1)
        # and a success in any of them makes the stops the candidates' own
        for row in self.stop_in_handlers(routines[:2], ok=[routines[2]]):
            self.assertEqual(row["analyze_attempts"], 1)

    def test_stops_beside_a_call_that_worked_are_the_candidates_own(self):
        self.names = ("big-one", "big-two", "small")
        self.run_once()
        self.assertEqual(self.parked(), [])
        for item_id in self.ids()[:2]:
            self.assertEqual(self.rows()[item_id]["analyze_attempts"], 1)
        self.run_once()
        self.assertEqual(self.parked(), sorted(self.ids()[:2]))
        self.assertEqual(self.captured, [self.ids()[2]])

    def test_one_stop_alone_is_the_candidates_own(self):
        self.names = ("big-one",)
        self.run_once()
        self.assertEqual(self.rows()[self.ids()[0]]["analyze_attempts"], 1)
        self.run_once()
        self.assertEqual(self.parked(), self.ids())


class RunCutShortTest(ManyCandidates, unittest.TestCase):
    """A run that ends before its settle step (killed, or the step failed)."""

    def test_its_stops_are_not_counted_so_the_next_run_parks_nothing(self):
        self.settle_fails = True
        self.run_once()
        for item_id in self.ids():
            row = self.rows()[item_id]
            self.assertIn("analyze_error", row)
            self.assertTrue(row["analyze_unsettled"])
            self.assertNotIn("analyze_attempts", row)
        self.settle_fails = False
        self.run_once()  # every call stops again
        self.assertEqual(self.parked(), [])
        for item_id in self.ids():
            row = self.rows()[item_id]
            self.assertNotIn("analyze_attempts", row)
            self.assertNotIn("analyze_unsettled", row)
            self.assertEqual(row["analyze_exempt_runs"], 2)
            self.assertAlmostEqual(row["analyze_exempt_spend_usd"], 0.5)

    def test_the_same_candidate_twice_in_one_run_is_not_a_run_cut_short(self):
        store = state.Store(self.base)
        item_id = self.ids()[0]
        for _time in range(2):
            runner._analyze_stop(
                self.routine(), {"kind": "gchat"}, {"id": item_id}, store,
                claude_bridge.BridgeLimitStop(BUDGET), {"errors": 0}, None)
        with mock.patch.object(runner, "log"):
            runner._settle_analyze_stops(store, False)
        row = store.get(item_id)
        self.assertEqual(row["analyze_attempts"], 1)
        self.assertNotIn("analyze_exempt_runs", row)

    def test_one_candidate_still_parks_after_two_settled_stops(self):
        self.names = ("big-one",)
        self.settle_fails = True
        self.run_once()
        self.settle_fails = False
        self.run_once()
        self.assertEqual(self.parked(), [])
        self.assertEqual(self.rows()[self.ids()[0]]["analyze_attempts"], 1)
        self.run_once()
        self.assertEqual(self.parked(), self.ids())

    def test_runs_that_never_reach_their_end_are_bounded_by_money(self):
        self.settle_fails = True
        for _run in range(4):
            self.run_once()
        self.assertEqual(self.parked(), [])
        self.run_once()  # the four unsettled stops have cost 1 USD
        self.assertEqual(self.parked(), sorted(self.ids()))
        self.assertEqual(self.calls, 15)
        self.run_once()
        self.assertEqual(self.calls, 15)  # parked: not paid for again


class SinkStopTest(ManyCandidates, unittest.TestCase):
    """The memory step's own model call, stopped on its limit: the same
    end-of-run rule as the analyze step."""

    names = ("one", "two", "three")
    sink_stop = "all"
    sink_calls = 0

    def test_when_every_capture_stops_nothing_is_counted_or_parked(self):
        for _run in range(3):
            totals = self.run_once()
            self.assertEqual(totals["errors"], 3)
            self.assertEqual(self.parked(), [])
        self.assertEqual(self.sink_calls, 9)  # still tried on every run
        for item_id in self.ids():
            row = self.rows()[item_id]
            self.assertIn("error_max_budget_usd", row["memory_error"])
            self.assertNotIn("memory_attempts", row)
            self.assertNotIn("memory_stop_unsettled", row)
            self.assertEqual(row["memory_stop_runs"], 3)
            self.assertNotIn("memory_outage_runs", row)
            self.assertAlmostEqual(row["memory_stop_spend_usd"], 0.75)
        self.assertIn("treated as a setting problem", self.log_text())

    def test_once_the_setting_is_fixed_the_backlog_is_captured(self):
        self.run_once()
        self.run_once()
        self.sink_stop = None
        totals = self.run_once()
        self.assertEqual(totals["errors"], 0)
        self.assertEqual(sorted(self.captured), sorted(self.ids()))
        for item_id in self.ids():
            row = self.rows()[item_id]
            for key in ("memory_error", *runner._SINK_STOP_FIELDS):
                self.assertNotIn(key, row)

    def test_it_is_bounded_by_what_the_stops_have_cost(self):
        for _run in range(3):
            self.run_once()
        self.assertEqual(self.parked(), [])
        self.run_once()  # 4 at the default 0.25 is 1 USD
        self.assertEqual(self.parked(), sorted(self.ids()))
        row = self.rows()[self.ids()[0]]
        self.assertEqual(row["memory_parked_reason"],
                         "repeated stop (error_max_budget_usd)")
        self.assertEqual(row["memory_attempts"], 4)
        for key in runner._SINK_STOP_FIELDS:
            self.assertNotIn(key, row)
        calls = self.sink_calls
        self.run_once()
        self.assertEqual(self.sink_calls, calls)  # parked: not paid again

    def test_a_large_budget_still_gets_its_second_run(self):
        self.budget = 1.5
        self.run_once()
        self.assertEqual(self.parked(), [])
        self.run_once()
        self.assertEqual(self.parked(), sorted(self.ids()))

    def test_stops_beside_a_call_that_came_back_are_the_candidates_own(self):
        self.names = ("heavy-one", "heavy-two", "small")
        self.sink_stop = "heavy"
        self.forced_ok = "small"
        self.run_once()
        self.assertEqual(self.parked(), [])
        for item_id in self.ids()[:2]:
            self.assertEqual(self.rows()[item_id]["memory_attempts"], 1)
        self.run_once()
        self.assertEqual(self.parked(), sorted(self.ids()[:2]))
        row = self.rows()[self.ids()[0]]
        self.assertEqual(row["memory_parked_reason"],
                         "model call stopped (error_max_budget_usd)")
        self.assertEqual(row["memory_attempts"], 2)

    def test_a_call_that_came_back_is_proof_even_if_its_capture_failed(self):
        self.names = ("heavy-one", "heavy-two", "small")
        self.sink_stop = "heavy"
        self.forced_ok = self.sink_fail = "small"
        self.run_once()
        for item_id in self.ids()[:2]:
            row = self.rows()[item_id]
            self.assertEqual(row["memory_attempts"], 1)
            self.assertNotIn("memory_stop_runs", row)

    def test_a_row_parked_another_way_leaves_its_stops_behind(self):
        # uncounted stops, then ordinary failures park the row: the stop
        # counters go with the park, and a retry-parked row starts again
        for _run in range(3):
            self.run_once()
        target = self.ids()[0]
        self.assertEqual(self.rows()[target]["memory_stop_runs"], 3)
        self.sink_stop, self.sink_fail = None, "example-one"
        for _run in range(12):
            self.run_once(after=datetime.timedelta(hours=3))
            if self.parked():
                break
        self.assertEqual(self.parked(), [target])
        row = self.rows()[target]
        for key in runner._SINK_STOP_FIELDS:
            self.assertNotIn(key, row)
        # ... and a row parked before this rule held is cleaned on its reset
        stale = dict(row, memory_stop_runs=3, memory_stop_spend_usd=0.75,
                     memory_stop_first_at="2026-07-28T10:00:00Z",
                     memory_stop_unsettled=True)
        reset = retry_parked.reset_entry(stale)
        for key in runner._SINK_STOP_FIELDS:
            self.assertNotIn(key, reset)
        self.assertIn("memory_error", reset)

    def test_a_capture_that_made_no_such_call_proves_nothing(self):
        # an ordinary capture never raises this stop: only a forced summary
        # that came back shows the limit is workable
        self.names = ("heavy-one", "heavy-two", "small")
        self.sink_stop = "heavy"
        self.run_once()
        self.run_once()
        self.assertEqual(self.parked(), [])
        for item_id in self.ids()[:2]:
            row = self.rows()[item_id]
            self.assertNotIn("memory_attempts", row)
            self.assertEqual(row["memory_stop_runs"], 2)

    def test_runs_of_a_real_outage_bring_no_stop_closer_to_its_bounds(self):
        # five outage runs a day old on each row, then every capture stops
        # at a budget of 1.5: the first stop parks nothing
        self.budget = 1.5
        self.sink_stop = None
        self.run_once()
        rows = self.rows()
        for item_id in self.ids():
            rows[item_id] = {
                "rule_id": "sweep", "source_kind": "gchat",
                "source_id": item_id.split("@")[0],
                "processed_at": "2026-07-28T08:00:00Z",
                "memory_error": "store unreachable",
                "memory_outage_runs": 5,
                "memory_outage_first_at": "2026-07-26T08:00:00Z"}
        state.save(self.base, rows)
        self.captured = []
        self.sink_stop = "all"
        self.run_once()
        self.assertEqual(self.parked(), [])
        row = self.rows()[self.ids()[0]]
        self.assertEqual(row["memory_outage_runs"], 5)  # kept as it was
        self.assertEqual(row["memory_stop_runs"], 1)
        self.run_once()
        self.assertEqual(self.parked(), sorted(self.ids()))

    def test_a_hold_keeps_the_stops_no_run_has_judged(self):
        # runs cut short alternating with holds: still bounded by money
        self.sink_settle_fails = True
        for _round in range(4):
            self.hold = False
            self.run_once()
            self.assertEqual(self.parked(), [])
            self.hold = True
            self.run_once()
            row = self.rows()[self.ids()[0]]
            self.assertTrue(row["memory_held"])
            self.assertTrue(row["memory_stop_unsettled"])
        self.hold = False
        self.run_once()  # the four unjudged stops have cost 1 USD
        self.assertEqual(self.parked(), sorted(self.ids()))
        self.assertEqual(self.sink_calls, 15)

    def test_one_stop_alone_parks_at_two(self):
        self.names = ("one",)
        self.run_once()
        self.assertEqual(self.rows()[self.ids()[0]]["memory_attempts"], 1)
        self.run_once()
        self.assertEqual(self.parked(), self.ids())

    def test_a_run_cut_short_counts_nothing(self):
        self.sink_settle_fails = True
        self.run_once()
        for item_id in self.ids():
            row = self.rows()[item_id]
            self.assertTrue(row["memory_stop_unsettled"])
            self.assertNotIn("memory_attempts", row)
        self.sink_settle_fails = False
        self.run_once()  # every capture stops again
        self.assertEqual(self.parked(), [])
        for item_id in self.ids():
            row = self.rows()[item_id]
            self.assertNotIn("memory_attempts", row)
            self.assertEqual(row["memory_stop_runs"], 2)
            self.assertAlmostEqual(row["memory_stop_spend_usd"], 0.5)

    def test_runs_that_never_reach_their_end_are_bounded_by_money(self):
        self.sink_settle_fails = True
        for _run in range(4):
            self.run_once()
        self.assertEqual(self.parked(), [])
        self.run_once()
        self.assertEqual(self.parked(), sorted(self.ids()))
        self.assertEqual(self.sink_calls, 15)

    def test_another_kind_of_failure_is_counted_as_before(self):
        # only the limit stop is judged at the end of the run
        self.sink_stop = None
        with mock.patch.object(runner, "_RUN_SINK_STOPS", []) as stops:
            store = state.Store(self.base)
            tally, reason = runner._memory_failure(
                self.routine(), store, self.ids()[0], RuntimeError("boom"))
            self.assertEqual((tally["count"], reason, stops), (1, None, []))
        runner._RUN_MEMORY_FAILURES.clear()


class ParkedRemedyTest(ManyCandidates, unittest.TestCase):
    names = ("big-one",)

    def test_the_two_lists_of_retryable_sources_agree(self):
        self.assertEqual(set(runner.RETRYABLE_PARKED_KINDS),
                         set(retry_parked._SOURCE_CHECKS))

    def test_a_cursor_source_is_not_told_to_run_retry_parked(self):
        self.run_once()
        self.run_once()
        text = self.log_text()
        self.assertIn("PARKED id=" + self.ids()[0], text)
        self.assertIn("`retry-parked` cannot bring a gchat item back", text)
        self.assertIn("analyze.max_budget_usd", text)
        with self.assertRaises(retry_parked.RetryRefused):
            retry_parked.retry(self.base, self.ids()[0],
                               routines={"sweep": self.routine()})

    def test_a_turn_limit_park_does_not_say_to_raise_the_budget(self):
        self.subtype = "error_max_turns"
        self.run_once()
        self.run_once()
        text = self.log_text()
        self.assertIn("PARKED id=" + self.ids()[0], text)
        self.assertIn("change the routine's instruction so the next ones "
                      "pass", text)
        self.assertNotIn("max_budget_usd", text)

    def test_a_row_an_earlier_run_could_not_settle_parks_at_the_next_stop(self):
        item_id = self.ids()[0]
        state.save(self.base, {item_id: {
            "rule_id": "sweep", "source_kind": "gchat",
            "source_id": item_id.split("@")[0],
            "processed_at": "2026-07-28T08:30:00Z",
            "analyze_error": "claude run failed: result subtype " + BUDGET,
            "analyze_attempts": 2,
            "analyze_first_attempt_at": "2026-07-28T08:15:00Z"}})
        self.run_once()
        row = self.rows()[item_id]
        self.assertEqual(row["memory"], runner.MEMORY_PARKED)
        self.assertEqual(row["memory_attempts"], 3)


if __name__ == "__main__":
    unittest.main()
