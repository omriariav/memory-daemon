"""One invalid routine is skipped and reported; the others still run.

Synthetic fixtures only: the routine ids, files and paths are made up in a
temporary directory.
"""
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import daemon as daemon_cli  # noqa: E402
import preflight_off  # noqa: E402
import test_status  # noqa: E402  (its launchd probe stub, not its tests)
from test_guards import EMPTY_TOTALS, StubbedRunnerBase, routine  # noqa: E402
from test_mi_source import example_routine  # noqa: E402
from workspace_daemon import (  # noqa: E402
    alerts, config, invalid_routines, runner, state, status, tui,
)

BAD = "mi-check"
GOOD = "other"


def tick_args(**kw):
    values = dict(dry_run=False, refresh_labels=False, group="all")
    values.update(kw)
    return SimpleNamespace(**values)


class IsolationBase(StubbedRunnerBase):
    """A base directory with real routine files: `mi-check` names a Claude
    config file (its mode is set per test) and `other` is a plain routine."""

    def setUp(self):
        super().setUp()
        preflight_off.disable(self)
        (self.base / "routines").mkdir()
        self.claude = self.base / "claude.json"
        self.claude.write_text(json.dumps({"mcpServers": {"example-mi": {
            "type": "stdio", "command": "/bin/example"}}}))
        os.chmod(self.claude, 0o600)
        mi = example_routine()
        mi.update(id=BAD, enabled=True)
        mi["source"]["mcp_server_from"] = {
            "file": str(self.claude), "server": "example-mi"}
        self.write_routine(BAD, mi)
        self.write_routine(GOOD, routine(self.vault, rid=GOOD))
        for patch in (
            mock.patch.object(daemon_cli, "BASE_DIR", self.base),
            mock.patch.object(daemon_cli, "LOG_FILE", self.base / "run.log"),
            mock.patch.object(daemon_cli, "set_log_file"),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def write_routine(self, rid, data):
        (self.base / "routines" / f"{rid}.yaml").write_text(
            yaml.safe_dump(data, sort_keys=False))

    def loosen(self):
        os.chmod(self.claude, 0o644)

    def tick(self, run=None, **kw):
        """cmd_tick with the logged lines; the runner is the real one unless
        `run` replaces it."""
        with mock.patch.object(daemon_cli, "log") as log:
            if run is None:
                code = daemon_cli.cmd_tick(tick_args(**kw))
            else:
                with mock.patch.object(daemon_cli.runner, "run", run):
                    code = daemon_cli.cmd_tick(tick_args(**kw))
        return code, [c.args[0] for c in log.call_args_list]


class SkipTest(IsolationBase):
    def test_both_routines_run_while_the_file_is_private(self):
        run = mock.Mock(return_value=dict(EMPTY_TOTALS))
        code, _ = self.tick(run)
        self.assertEqual(code, 0)
        self.assertEqual(run.call_args.kwargs["active_ids"], {BAD, GOOD})
        self.assertEqual(run.call_args.kwargs["invalid"], set())
        self.assertEqual(invalid_routines.read(self.base), {})
        self.assertFalse(invalid_routines.path(self.base).exists())

    def test_an_invalid_routine_is_skipped_and_the_other_runs(self):
        self.loosen()
        code, logged = self.tick()          # the real runner, Gmail stubbed
        self.assertEqual(code, 0)
        # the other routine ran: one item analyzed and captured
        self.assertEqual([s for s in self.scopes if s[0] == "analyze"],
                         [("analyze", GOOD)])
        self.assertEqual(len(self.ledger()), 1)
        # it is the only one due, attempted and logged
        self.assertIn(f"due={GOOD}", " ".join(logged))
        self.assertEqual(set(state.ScheduleStore(self.base).entries), {GOOD})
        # the bad one is named, and nothing is logged as an error of a run
        text = "\n".join(logged)
        self.assertIn(f"invalid routine: {BAD}: source.mcp_server_from", text)
        self.assertIn(f"skipping invalid routine(s) {BAD}", text)
        self.assertRegex(logged[-1], r" done: 1 processed, 0 already-seen, "
                                     r"0 error\(s\)$")
        self.assertNotIn("FATAL", text)

    def test_the_safety_rule_still_refuses_the_routine(self):
        self.loosen()
        found = config.routine_problems(config.discover(self.base))
        self.assertEqual(list(found), [BAD])
        self.assertTrue(any("accessible to others; chmod 600 it" in p
                            for p in found[BAD]), found)
        # and the routine is never handed to the runner as runnable
        run = mock.Mock(return_value=dict(EMPTY_TOTALS))
        self.tick(run)
        self.assertEqual(run.call_args.kwargs["active_ids"], {GOOD})
        self.assertEqual(run.call_args.kwargs["invalid"], {BAD})

    def test_the_error_is_recorded_with_a_fix_hint(self):
        self.loosen()
        self.tick(mock.Mock(return_value=dict(EMPTY_TOTALS)))
        record = invalid_routines.read(self.base)
        self.assertEqual(list(record), [BAD])
        entry = record[BAD]
        self.assertTrue(any("chmod 600 it" in p for p in entry["problems"]))
        self.assertEqual(entry["hint"], f"chmod 600 {self.claude}")
        self.assertTrue(entry["since"])
        mode = stat.S_IMODE(invalid_routines.path(self.base).stat().st_mode)
        self.assertEqual(mode, 0o600)

    def test_since_is_kept_while_it_stays_invalid(self):
        invalid_routines.record(
            self.base, {BAD: ["x"]}, now_iso="2099-01-01T00:00:00Z")
        invalid_routines.record(
            self.base, {BAD: ["y"]}, now_iso="2099-02-02T00:00:00Z")
        entry = invalid_routines.read(self.base)[BAD]
        self.assertEqual(entry["since"], "2099-01-01T00:00:00Z")
        self.assertEqual(entry["problems"], ["y"])
        # cleared, then invalid again: a new episode
        invalid_routines.record(self.base, {})
        invalid_routines.record(
            self.base, {BAD: ["y"]}, now_iso="2099-03-03T00:00:00Z")
        self.assertEqual(invalid_routines.read(self.base)[BAD]["since"],
                         "2099-03-03T00:00:00Z")

    def test_the_record_clears_on_the_first_tick_that_finds_it_valid(self):
        self.loosen()
        run = mock.Mock(return_value=dict(EMPTY_TOTALS))
        self.tick(run)
        self.assertEqual(list(invalid_routines.read(self.base)), [BAD])
        os.chmod(self.claude, 0o600)
        self.tick(run)
        self.assertEqual(invalid_routines.read(self.base), {})
        # `other` was attempted by the first tick and is not due again; the
        # fixed routine, never attempted, runs now
        self.assertEqual(run.call_args.kwargs["active_ids"], {BAD})
        self.assertEqual(run.call_args.kwargs["invalid"], set())

    def test_an_unreadable_record_reads_as_empty(self):
        invalid_routines.path(self.base).write_text("{not json")
        self.assertEqual(invalid_routines.read(self.base), {})

    def test_a_dry_run_skips_but_records_nothing(self):
        self.loosen()
        run = mock.Mock(return_value=dict(EMPTY_TOTALS))
        code, logged = self.tick(run, dry_run=True)
        self.assertEqual(code, 0)
        self.assertEqual(run.call_args.kwargs["active_ids"], {GOOD})
        self.assertFalse(invalid_routines.path(self.base).exists())
        self.assertTrue(any(f"invalid routine: {BAD}" in m for m in logged))

    def test_a_disabled_invalid_routine_is_not_reported(self):
        self.loosen()
        data = yaml.safe_load((self.base / "routines" / f"{BAD}.yaml")
                              .read_text())
        data["enabled"] = False
        self.write_routine(BAD, data)
        run = mock.Mock(return_value=dict(EMPTY_TOTALS))
        code, _ = self.tick(run)
        self.assertEqual(code, 0)
        self.assertEqual(invalid_routines.read(self.base), {})
        self.assertEqual(run.call_args.kwargs["active_ids"], {GOOD})

    def test_every_routine_invalid_runs_nothing_and_reports_all(self):
        self.loosen()
        data = yaml.safe_load((self.base / "routines" / f"{GOOD}.yaml")
                              .read_text())
        data["bogus_key"] = 1
        self.write_routine(GOOD, data)
        run = mock.Mock()
        code, logged = self.tick(run)
        run.assert_not_called()
        self.assertEqual(code, 0)
        self.assertEqual(sorted(invalid_routines.read(self.base)),
                         sorted([BAD, GOOD]))
        self.assertTrue(any("no routines due" in m for m in logged))

    def test_a_validator_crash_skips_that_routine_only(self):
        real = config.validate

        def crash(r):
            if r.get("id") == GOOD:
                raise TypeError("boom")
            return real(r)

        run = mock.Mock(return_value=dict(EMPTY_TOTALS))
        with mock.patch.object(daemon_cli.config, "validate", crash):
            self.tick(run)
        record = invalid_routines.read(self.base)
        self.assertEqual(list(record), [GOOD])
        self.assertIn("validation crashed: TypeError: boom",
                      record[GOOD]["problems"][0])
        self.assertEqual(run.call_args.kwargs["active_ids"], {BAD})


class GlobalErrorTest(IsolationBase):
    """What cannot be pinned on one routine still fails the whole tick."""

    def assert_global(self, message):
        run = mock.Mock()
        with mock.patch.object(daemon_cli, "log") as log, \
                mock.patch.object(daemon_cli.runner, "run", run):
            code = daemon_cli.main(["tick"])
        self.assertEqual(code, 1)
        run.assert_not_called()
        logged = " ".join(c.args[0] for c in log.call_args_list)
        self.assertIn("global config error, no routine can run", logged)
        self.assertIn(message, logged)
        # recorded for the inbox, with no per-routine entry
        self.assertIn("global config error", invalid_routines.read_global(
            self.base))
        self.assertIn(message, invalid_routines.read_global(self.base))
        self.assertEqual(invalid_routines.read(self.base), {})

    def test_a_file_that_is_not_yaml_fails_the_tick(self):
        (self.base / "routines" / "broken.yaml").write_text("a: [unclosed\n")
        self.assert_global("broken.yaml: invalid YAML")

    def test_a_file_that_is_not_a_mapping_fails_the_tick(self):
        (self.base / "routines" / "list.yaml").write_text("- a\n- b\n")
        self.assert_global("list.yaml: top level must be a mapping")

    def test_a_duplicate_id_fails_the_tick(self):
        (self.base / "routines" / "twin.yaml").write_text(
            yaml.safe_dump(routine(self.vault, rid=GOOD)))
        self.assert_global(f"duplicate routine id '{GOOD}'")

    def test_a_routine_with_no_usable_id_fails_the_tick(self):
        (self.base / "routines" / "noid.yaml").write_text(
            yaml.safe_dump(dict(routine(self.vault), id=5)))
        self.assert_global("noid.yaml: id must be a non-empty string")

    def test_a_global_error_still_fails_with_an_invalid_routine_present(self):
        self.loosen()
        (self.base / "routines" / "broken.yaml").write_text("a: [unclosed\n")
        self.assert_global("broken.yaml")


class AlertTest(IsolationBase):
    def events(self):
        path = self.base / "state" / "events.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]

    def test_the_tick_alerts_once_and_the_alert_clears_with_the_fix(self):
        self.loosen()
        run = mock.Mock(return_value=dict(EMPTY_TOTALS))
        self.tick(run)
        seen = json.loads((self.base / "state" / "alerts.json").read_text())
        self.assertIn(f"invalid:{BAD}", seen)
        sent = [e for e in self.events()
                if e.get("details", {}).get("key") == f"invalid:{BAD}"]
        self.assertEqual(len(sent), 1)
        details = sent[0]["details"]
        self.assertEqual(
            sent[0]["title"],
            f"{BAD} is not running: source.mcp_server_from: the "
            "mcp_server_from file is accessible to others; chmod 600 it")
        self.assertEqual(details["routine"], BAD)
        self.assertEqual(details["cause"], "invalid_config")
        self.assertEqual(
            details["remedy"],
            "chmod 600 the routine's MCP config file; see Health")
        self.assertLessEqual(len(details["remedy"]), alerts.MAX_REMEDY_CHARS)
        self.assertIn("chmod 600 it", details["last_error"])
        # no file path anywhere in the event (the path stays on Health)
        raw = json.dumps(sent[0])
        self.assertNotIn(str(self.claude), raw)
        self.assertNotIn(self.base.name, raw)
        self.assertNotIn("claude.json", raw)
        self.assertNotIn("server example-mi", raw)
        # the next tick does not send it again
        self.tick(run)
        sent = [e for e in self.events()
                if e.get("details", {}).get("key") == f"invalid:{BAD}"]
        self.assertEqual(len(sent), 1)
        # fixed: the condition goes away
        os.chmod(self.claude, 0o600)
        self.tick(run)
        seen = json.loads((self.base / "state" / "alerts.json").read_text())
        self.assertNotIn(f"invalid:{BAD}", seen)

    def test_invalid_conditions_read_the_record(self):
        invalid_routines.record(
            self.base, {BAD: [f"{BAD}: source.x: broken"]}, hints={BAD: ""},
            now_iso="2026-01-01T00:00:00Z")
        found = alerts.invalid_conditions(self.base)
        message, details = found[f"invalid:{BAD}"]
        self.assertEqual(message, f"{BAD} is not running: source.x: broken")
        self.assertIn("daemon.py validate", details["remedy"])
        # a path inside a reason is masked too
        found = alerts.invalid_conditions(self.base, {BAD: {
            "problems": [f"{BAD}: file /opt/example/x.json is bad "
                         "(/opt/example/x.json, server s)"],
            "hint": "", "since": ""}})
        text = found[f"invalid:{BAD}"][0]
        self.assertNotIn("/opt/example", text)
        self.assertIn("<path>", text)
        # a path with spaces goes to the closing bracket or the line end
        found = alerts.invalid_conditions(self.base, {BAD: {
            "problems": [f"{BAD}: file /opt/my example/dir/x.json"],
            "hint": "", "since": ""}})
        text = found[f"invalid:{BAD}"][0]
        self.assertNotIn("example", text)
        self.assertNotIn("dir", text)
        # the file-mode remedy says MCP only for an MCP file
        for problem, remedy in (
            (f"{BAD}: source.mcp_config: x; chmod 600 it",
             "chmod 600 the routine's MCP config file; see Health"),
            (f"{BAD}: source.watch: run chmod 600 on it",
             "chmod 600 the routine's config file; see Health"),
        ):
            found = alerts.invalid_conditions(self.base, {BAD: {
                "problems": [problem], "hint": "chmod 600 x", "since": ""}})
            self.assertEqual(found[f"invalid:{BAD}"][1]["remedy"], remedy)
        self.assertEqual(details["since"], "2026-01-01T00:00:00Z")


class FixHintTest(unittest.TestCase):
    def test_names_the_file_of_a_mode_error(self):
        r = {"id": "x", "source": {
            "kind": "mi", "mcp_config": "/tmp/an example/mcp.json"}}
        hint = config.fix_hint(r, [
            "x: source.mcp_config: the mcp_config file is accessible to "
            "others; chmod 600 it"])
        self.assertEqual(hint, "chmod 600 '/tmp/an example/mcp.json'")

    def test_picks_the_source_that_the_error_names(self):
        r = {"id": "x", "sources": [
            {"kind": "mi", "mcp_config": "/tmp/a.json"},
            {"kind": "mi", "mcp_server_from": {"file": "/tmp/b.json",
                                               "server": "s"}}]}
        hint = config.fix_hint(r, [
            "x: sources[1].mcp_server_from: the file is accessible to "
            "others; chmod 600 it"])
        self.assertEqual(hint, "chmod 600 /tmp/b.json")

    def test_a_mode_error_it_cannot_place_gets_a_generic_hint(self):
        hint = config.fix_hint({"id": "x"}, ["x: watch: run chmod 600 on it"])
        self.assertEqual(hint, "chmod 600 the file the error names")

    def test_other_problems_have_no_hint(self):
        self.assertEqual(config.fix_hint({"id": "x"}, ["x: bad key"]), "")


class RunnerBarrierTest(StubbedRunnerBase):
    """`runner.run(invalid=...)`: never runs them, never counts an error, and
    keeps them as ownership barriers so a fallback cannot take their items."""

    def run_with(self, routines, **kw):
        with mock.patch.object(runner, "log") as log:
            totals = runner.run(self.base, routines, **kw)
        return totals, [c.args[0] for c in log.call_args_list]

    def pair(self):
        return [routine(self.vault, rid="domain"),
                routine(self.vault, rid="general", routing={"fallback": True})]

    def test_control_the_domain_routine_takes_the_item(self):
        totals, _ = self.run_with(self.pair())
        self.assertEqual(totals["processed"], 1)
        self.assertEqual(self.scopes, [("analyze", "domain")])

    def test_an_invalid_owner_is_a_barrier_not_an_error(self):
        totals, logged = self.run_with(
            self.pair(), active_ids={"domain", "general"}, invalid={"domain"})
        self.assertEqual(self.scopes, [])          # nobody took the item
        self.assertEqual(totals["processed"], 0)
        self.assertEqual(totals["errors"], 0)
        self.assertEqual(self.ledger(), {})
        self.assertTrue(any(
            "routine=domain skipped: invalid config" in m for m in logged))
        self.assertFalse(any("FATAL" in m or "ERROR" in m for m in logged))

    def test_an_invalid_routine_is_never_read_for_its_config(self):
        broken = dict(routine(self.vault, rid="broken"),
                      schedule={"every": "banana"},
                      budget={"daily_usd": "lots"})
        totals, _ = self.run_with(
            [broken, routine(self.vault, rid="fine")],
            active_ids={"broken", "fine"}, invalid={"broken"})
        self.assertEqual(totals["errors"], 0)


class MalformedScopeTest(unittest.TestCase):
    """A malformed channel or space list must never end a run or narrow a
    barrier (yesterday's failure mode: one bad routine stopping all)."""

    def test_only_lists_and_tuples_are_read_item_by_item(self):
        for source, kind in (
            ({"kind": "gchat", "spaces": 7}, "gchat"),
            ({"kind": "gchat", "spaces": "spaces/OWNED"}, "gchat"),
            ({"kind": "gchat", "spaces": None}, "gchat"),
            ({"kind": "slack_mcp", "channels": 5}, "slack_mcp"),
            ({"kind": "slack_mcp", "channels": "chan-owned"}, "slack_mcp"),
            ({"kind": "slack", "channels": 5}, "slack"),
            ({"kind": "slack", "channels": "chan-owned"}, "slack"),
            ({"kind": "slack", "channels": ["CA"], "ada_channels": 9},
             "slack"),
            ({"kind": "slack", "channels": ["CA"], "direct_channels": "D1"},
             "slack"),
        ):
            self.assertEqual(runner._source_scopes(source), {(kind, "*")},
                             source)

    def test_well_formed_lists_still_narrow_the_scope(self):
        self.assertEqual(
            runner._source_scopes({"kind": "gchat", "spaces": ["spaces/A"]}),
            {("gchat", "spaces/A")})
        self.assertEqual(
            runner._source_scopes({"kind": "slack_mcp",
                                   "channels": ("CA", "CB")}),
            {("slack_mcp", "CA"), ("slack_mcp", "CB")})
        self.assertEqual(
            runner._source_scopes({"kind": "slack", "channels": ["CA"],
                                   "private_channels": ["CB"]}),
            {("slack", "CA"), ("slack", "CB")})

    def test_a_barrier_keeps_the_scopes_of_a_well_formed_source(self):
        routine = {"id": "x", "sources": [
            {"kind": "gchat", "spaces": ["spaces/A"]},
            {"kind": "slack", "channels": ["chan-a"]},
            {"kind": "slack_mcp", "channels": "chan-b"}]}
        scopes = [f["scopes"] for f in runner._routine_failures(routine)]
        self.assertEqual(scopes, [{("gchat", "spaces/A")},
                                  {("slack", "chan-a")},
                                  {("slack_mcp", "*")}])   # malformed: any

    def test_a_barrier_is_built_whatever_is_odd(self):
        everything = {(kind, "*") for kind in config.VALID_SOURCE_KINDS}
        for odd in (
            {"id": "x", "sources": 7},
            {"id": "x", "sources": [7, None]},
            {"id": "x", "source": {"kind": ["unhashable"]}},
            {"id": "x", "source": {"kind": "slack", "channels": 5}},
            {"id": ["bad"], "source": "text", "routing": 3},
            {"id": "x"},
        ):
            failures = runner._routine_failures(odd)
            self.assertTrue(failures, odd)
            union = set().union(*(f["scopes"] for f in failures))
            self.assertTrue(union, odd)
        failures = runner._routine_failures({"id": "x", "sources": 7})
        self.assertEqual(failures[-1]["scopes"], everything)
        failures = runner._routine_failures(
            {"id": "x", "source": {"kind": "slack", "channels": 5}})
        self.assertEqual(failures[0]["scopes"], {("slack", "*")})
        for kind in (["gmail"], {"a": 1}, 5):
            failures = runner._routine_failures(
                {"id": "x", "source": {"kind": kind}})
            self.assertEqual(failures[-1]["scopes"], everything, kind)


class MalformedRunTest(StubbedRunnerBase):
    def test_malformed_invalid_routines_do_not_end_the_run(self):
        broken = [
            {"id": "chat-int", "source": {"kind": "gchat", "spaces": 7}},
            {"id": "slack-int", "source": {"kind": "slack", "channels": 5}},
            {"id": "slack-str", "source": {"kind": "slack_mcp",
                                           "channels": "chan-owned"}},
        ]
        fine = routine(self.vault, rid="fine")
        with mock.patch.object(runner, "log") as log:
            totals = runner.run(
                self.base, [*broken, fine], active_ids={"fine", *[
                    b["id"] for b in broken]},
                invalid={b["id"] for b in broken})
        self.assertEqual(totals["errors"], 0)
        self.assertEqual(totals["processed"], 1)     # the gmail routine ran
        self.assertEqual(self.scopes, [("analyze", "fine")])
        logged = " ".join(c.args[0] for c in log.call_args_list)
        self.assertNotIn("FATAL", logged)

    def test_a_list_or_dict_kind_does_not_end_the_run(self):
        for kind in (["gmail"], {"name": "gmail"}):
            broken = routine(self.vault, rid="broken")
            broken["source"] = dict(broken["source"], kind=kind)
            self.assertTrue(config.routine_problems([broken]))
            fine = routine(self.vault, rid="fine")
            self.scopes.clear()
            with mock.patch.object(runner, "log") as log:
                totals = runner.run(
                    self.base, [broken, fine],
                    active_ids={"broken", "fine"}, invalid={"broken"})
            self.assertEqual(totals["errors"], 0, kind)
            logged = " ".join(c.args[0] for c in log.call_args_list)
            self.assertNotIn("FATAL", logged)
            # its kind is unknown, so it is a barrier for every kind: the
            # valid routine is held back, not crashed
            self.assertEqual(totals["processed"], 0, kind)
        # without the barrier question: a valid routine alone still runs
        self.scopes.clear()
        with mock.patch.object(runner, "log"):
            totals = runner.run(self.base, [fine], active_ids={"fine"})
        self.assertEqual(totals["processed"], 1)

    def test_a_non_mapping_source_does_not_end_the_run(self):
        for sources in ([5], ["slack"], [None, {"kind": "gmail"}]):
            broken = {"id": "broken", "sources": sources}
            fine = routine(self.vault, rid="fine")
            with mock.patch.object(runner, "log") as log:
                totals = runner.run(
                    self.base, [broken, fine],
                    active_ids={"fine", "broken"}, invalid={"broken"})
            self.assertEqual(totals["errors"], 0, sources)
            logged = " ".join(c.args[0] for c in log.call_args_list)
            self.assertNotIn("FATAL", logged)

    def sweep_routines(self, extra=()):
        sweep = routine(self.vault, rid="sweep")
        sweep["analyze"] = dict(sweep["analyze"], connector_sweep=True,
                                instruction_from_connector="gmail")
        return [sweep, *extra]

    def mark(self, routines):
        """`_mark_connector_sweeps` with the sweep routine valid and
        covered; returns (mark-pulled calls, log lines)."""
        calls = []
        with mock.patch.object(runner.memory_sink, "memory_cfg",
                               return_value={"store": "example-store"}), \
                mock.patch.object(
                    runner.memory_sink, "mark_connector_pulled",
                    side_effect=lambda r, w, dry_run=False: calls.append(w)), \
                mock.patch.object(runner, "log") as log:
            runner._mark_connector_sweeps(
                routines, {"sweep"}, {"sweep"}, "2026-12-15T10:00:00Z",
                False, {"errors": 0},
                state.CursorStore(self.base, dry_run=True),
                {("sweep", 0): None}, {})
        return calls, [c.args[0] for c in log.call_args_list]

    def test_a_non_mapping_source_holds_the_connector_watermark(self):
        calls, _ = self.mark(self.sweep_routines())
        self.assertEqual(calls, ["2026-12-15T10:00:00Z"])      # control
        for odd in ({"sources": [5]}, {"sources": ["slack"]},
                    {"source": 7}, {"source": "slack"}, {"sources": 7},
                    {"sources": "slack"}, {"source": None}):
            calls, logged = self.mark(self.sweep_routines(
                [dict(odd, id="broken")]))
            self.assertEqual(calls, [], odd)                   # held
            self.assertTrue(any("broken invalid" in m for m in logged),
                            logged)

    def test_a_disabled_routine_with_a_malformed_source_is_logged_once(self):
        runner._LOGGED_MALFORMED_DISABLED.discard("off")
        self.addCleanup(runner._LOGGED_MALFORMED_DISABLED.discard, "off")
        odd = {"id": "off", "enabled": False, "source": 7}
        calls, logged = self.mark(self.sweep_routines([odd]))
        self.assertEqual(calls, [])
        self.assertEqual(
            [m for m in logged if "(disabled)" in m],
            ["routine off (disabled) has a malformed source; holding the "
             "gmail watermark"])
        calls, logged = self.mark(self.sweep_routines([odd]))
        self.assertEqual(calls, [])                  # still held
        self.assertEqual([m for m in logged if "(disabled)" in m], [])
        # a well-formed disabled routine is not reported this way
        ok = {"id": "off2", "enabled": False,
              "source": {"kind": "gmail", "query": "x"}}
        _, logged = self.mark(self.sweep_routines([ok]))
        self.assertEqual([m for m in logged if "(disabled)" in m], [])

    def test_an_odd_invalid_routine_is_a_barrier_for_every_kind(self):
        odd = {"id": "odd", "sources": [7, {"kind": "slack",
                                            "channels": None}]}
        fine = routine(self.vault, rid="fine")
        with mock.patch.object(runner, "log"):
            totals = runner.run(self.base, [odd, fine],
                                active_ids={"fine", "odd"}, invalid={"odd"})
        self.assertEqual(totals["errors"], 0)      # no crash, no error
        self.assertEqual(totals["processed"], 0)   # nothing may be claimed

    def test_a_routine_that_fails_validation_in_the_runner_is_isolated_too(self):
        # not reported by a caller: the runner's own validation path
        broken = {"id": "chat-int",
                  "source": {"kind": "gchat", "spaces": 7}}
        fine = routine(self.vault, rid="fine")
        with mock.patch.object(runner, "log"):
            totals = runner.run(self.base, [broken, fine],
                                active_ids={"fine", "chat-int"})
        self.assertEqual(totals["errors"], 1)        # counted, as before
        self.assertEqual(totals["processed"], 1)


class FallbackBarrierTest(IsolationBase):
    """An invalid owner plus a due fallback: the fallback takes nothing in the
    owner's scope, even when the owner's space list is malformed."""

    def setUp(self):
        super().setUp()
        for rid in (BAD, GOOD):
            (self.base / "routines" / f"{rid}.yaml").unlink()
        saved = runner.SOURCES["gchat"]
        self.addCleanup(runner.SOURCES.__setitem__, "gchat", saved)

        def candidate(space):
            short = space.split("/")[-1]
            return {"id": f"gchat:{short}:thread@1", "title": short,
                    "raw": {"source_id": f"gchat:{short}:thread",
                            "space": space}}

        def candidates(source):
            if source.get("all_spaces"):
                return [candidate("spaces/OWNED"), candidate("spaces/OTHER")]
            return [candidate("spaces/OWNED")]

        def fetch(routine, source, cand):
            return {"id": cand["id"], "source_kind": "gchat",
                    "source_id": cand["raw"]["source_id"],
                    "title": cand["title"], "date": "2026-07-27",
                    "body": "A durable decision.", "frontmatter": {}}

        runner.SOURCES["gchat"] = (candidates, fetch)

    def chat_routine(self, rid, **source):
        r = routine(self.vault, rid=rid)
        r["source"] = dict({"kind": "gchat"}, **source)
        if source.get("all_spaces"):
            r["routing"] = {"fallback": True}
        return r

    def write(self, *routines):
        for r in routines:
            self.write_routine(r["id"], r)

    def tick_real(self):
        code, logged = self.tick()
        return code, logged

    def test_control_with_a_valid_owner_each_routine_takes_its_space(self):
        self.write(self.chat_routine("domain", spaces=["spaces/OWNED"]),
                   self.chat_routine("sweep", all_spaces=True))
        code, logged = self.tick_real()
        self.assertEqual(invalid_routines.read(self.base), {}, logged)
        self.assertEqual(code, 0)
        self.assertEqual(sorted(s[1] for s in self.scopes if s[0] == "analyze"),
                         ["domain", "sweep"])

    def test_an_invalid_owner_blocks_the_fallback_in_its_scope(self):
        # a string where a list belongs: per character, it would read as the
        # scopes "s", "p", "a", ... and leave the owner's space to the sweep
        for spaces in ("spaces/OWNED", 7):
            self.setUp_clean()
            self.write(self.chat_routine("domain", spaces=spaces),
                       self.chat_routine("sweep", all_spaces=True))
            code, logged = self.tick_real()
            self.assertEqual(list(invalid_routines.read(self.base)),
                             ["domain"], (spaces, logged))
            self.assertEqual(code, 0)
            # the fallback ran (listed) but took nothing in the owner's kind
            taken = [s for s in self.scopes if s[0] == "analyze"]
            self.assertEqual(taken, [], spaces)
            self.assertEqual(self.ledger(), {}, spaces)

    def test_a_well_formed_invalid_owner_blocks_only_its_own_space(self):
        runner_candidates = runner.SOURCES["gchat"]
        _, fetch = runner_candidates

        def candidate(space):
            short = space.split("/")[-1]
            return {"id": f"gchat:{short}:thread@1", "title": short,
                    "raw": {"source_id": f"gchat:{short}:thread",
                            "space": space}}

        def candidates(source):
            if source.get("all_spaces"):
                return [candidate("spaces/OWNED"), candidate("spaces/OTHER")]
            return [candidate(sp) for sp in source.get("spaces", [])]

        runner.SOURCES["gchat"] = (candidates, fetch)
        bad = self.chat_routine("domain", spaces=["spaces/OWNED"])
        bad["bogus_key"] = 1        # invalid for a reason unrelated to scope
        self.write(bad, self.chat_routine("peer", spaces=["spaces/OTHER"]),
                   self.chat_routine("sweep", all_spaces=True))
        code, logged = self.tick_real()
        self.assertEqual(list(invalid_routines.read(self.base)), ["domain"])
        self.assertEqual(code, 0)
        taken = sorted(s[1] for s in self.scopes if s[0] == "analyze")
        self.assertEqual(taken, ["peer"], logged)   # OTHER by its owner
        ledger = json.dumps(self.ledger())
        self.assertNotIn("OWNED", ledger)           # nobody took OWNED

    def setUp_clean(self):
        """Forget what an earlier pass of the test left behind."""
        self.scopes.clear()
        for name in ("processed.json", "schedule.json", "invalid-routines.json",
                     "alerts.json"):
            path = self.base / "state" / name
            if path.exists():
                path.unlink()


class RunTargetTest(IsolationBase):
    """`run --routine X` answers for X only."""

    def args(self, **kw):
        values = dict(dry_run=False, refresh_labels=False, routine=GOOD,
                      include_disabled=False, ignore_pause=False)
        values.update(kw)
        return SimpleNamespace(**values)

    def run_cmd(self, **kw):
        run = mock.Mock(return_value=dict(EMPTY_TOTALS))
        with mock.patch.object(daemon_cli, "log") as log, \
                mock.patch.object(daemon_cli.runner, "run", run):
            code = daemon_cli.cmd_run(self.args(**kw))
        return code, run, [c.args[0] for c in log.call_args_list]

    def test_another_routines_invalid_config_does_not_stop_the_target(self):
        self.loosen()
        code, run, logged = self.run_cmd()
        self.assertEqual(code, 0)
        self.assertEqual(run.call_args.kwargs["active_ids"], {GOOD})
        self.assertEqual(run.call_args.kwargs["invalid"], {BAD})
        self.assertTrue(any(
            f"invalid routine (not part of this run): {BAD}:" in m
            for m in logged))

    def test_the_targets_own_problem_still_refuses_it(self):
        self.loosen()
        code, run, logged = self.run_cmd(routine=BAD)
        self.assertEqual(code, 1)
        run.assert_not_called()
        self.assertTrue(any(f"invalid routine: {BAD}:" in m for m in logged))

    def test_a_bare_run_is_still_refused_for_any_invalid_routine(self):
        self.loosen()
        code, run, _ = self.run_cmd(routine=None)
        self.assertEqual(code, 1)
        run.assert_not_called()

    def test_all_valid_passes_no_invalid_set(self):
        code, run, _ = self.run_cmd()
        self.assertEqual(code, 0)
        self.assertNotIn("invalid", run.call_args.kwargs)


class HoldsAllTest(IsolationBase):
    """An invalid routine whose barrier covers every kind says so."""

    def test_the_reason_says_it_holds_back_every_source(self):
        odd = {"id": "odd", "sources": [5]}
        well = {"id": "well", "source": {"kind": "gchat",
                                         "spaces": ["spaces/OWNED"]}}
        self.assertTrue(runner.holds_all_kinds(odd))
        self.assertFalse(runner.holds_all_kinds(well))
        entries = invalid_routines.entries(
            self.base, {"odd": ["odd: sources: bad"], "well": ["well: bad"]},
            holds_all={"odd"})
        self.assertTrue(entries["odd"]["holds_all"])
        self.assertFalse(entries["well"]["holds_all"])
        suffix = "(holds back capture of every source until fixed)"
        text = invalid_routines.lines(entries)
        self.assertEqual(text, [
            f"odd is not running: sources: bad {suffix}",
            "well is not running: bad"])
        found = alerts.invalid_conditions(self.base, entries)
        self.assertTrue(found["invalid:odd"][0].endswith(suffix))
        self.assertNotIn("holds back", found["invalid:well"][0])

    def test_a_tick_records_it_and_health_shows_it(self):
        from workspace_daemon.inbox import health
        self.write_routine("odd", {"id": "odd", "sources": [5]})
        self.tick(mock.Mock(return_value=dict(EMPTY_TOTALS)))
        record = invalid_routines.read(self.base)
        self.assertTrue(record["odd"]["holds_all"])
        snap = health.HealthReader(self.base, launchd=False).read(
            2_000_000_000.0)
        (item,) = [i for i in snap["invalid"] if i["routine"] == "odd"]
        self.assertIn("holds back capture of every source until fixed",
                      item["reason"])


class AlertKeepTest(IsolationBase):
    def test_check_uses_the_ticks_entries_not_the_file(self):
        entries = invalid_routines.entries(
            self.base, {BAD: [f"{BAD}: source.x: broken"]},
            hints={BAD: ""}, now_iso="2026-01-01T00:00:00Z")
        self.assertFalse(invalid_routines.path(self.base).exists())
        sent = alerts.check(self.base, [], invalid=entries)
        self.assertEqual(sent, [f"invalid:{BAD}"])

    def test_alerts_of_a_skipped_routine_are_kept_not_read_as_recovered(self):
        path = self.base / "state" / "alerts.json"
        path.write_text(json.dumps({
            f"attention:{BAD}": "2026-01-01T00:00:00Z",
            f"interrupted:{BAD}": "2026-01-01T00:00:00Z",
            f"hold:{BAD}:2026-01-01": "2026-01-01T00:00:00Z",
            f"attention:{GOOD}": "2026-01-01T00:00:00Z"}))
        entries = invalid_routines.entries(
            self.base, {BAD: [f"{BAD}: bad"]}, hints={BAD: ""})
        alerts.check(self.base, [], invalid=entries)
        kept = json.loads(path.read_text())
        self.assertIn(f"attention:{BAD}", kept)
        self.assertIn(f"interrupted:{BAD}", kept)
        self.assertIn(f"hold:{BAD}:2026-01-01", kept)
        self.assertIn(f"invalid:{BAD}", kept)
        self.assertNotIn(f"attention:{GOOD}", kept)   # a valid one clears


class ReportingTest(IsolationBase):
    """`daemon.py status` and the TUI say so, and status exits non-zero."""

    LAUNCHD = {"loaded": True, "label": "com.memory-daemon",
               "state": "not running", "pid": None, "runs": 4,
               "last_exit": 0, "interval_seconds": 900}

    def render(self, routines):
        now = 2_000_000_000.0
        log = self.base / "logs"
        log.mkdir(exist_ok=True)
        stamp = "2033-05-18T03:32:20Z"
        (log / "run.log").write_text(
            f"{stamp} tick[a](capture): no routines due\n"
            f"{stamp} tick[b](maintenance): no routines due\n")
        probe = test_status.RenderStatusTest.probe(self.LAUNCHD)
        with mock.patch.object(status, "probe_launchd", side_effect=probe):
            return status.render(self.base, routines, now=now)

    def test_status_is_healthy_when_every_routine_is_valid(self):
        text, healthy = self.render(config.discover(self.base))
        self.assertNotIn("is not running", text)
        self.assertTrue(healthy, text)

    def test_status_names_a_skipped_routine_and_is_unhealthy(self):
        self.loosen()
        self.tick(mock.Mock(return_value=dict(EMPTY_TOTALS)))
        text, healthy = self.render(config.discover(self.base))
        self.assertFalse(healthy)
        self.assertRegex(
            text, rf"ATTENTION: {BAD} is not running: "
                  r"source\.mcp_server_from: ")
        row = next(l for l in text.splitlines() if l.startswith(BAD))
        self.assertIn("invalid", row)
        self.assertIn("not running", row)
        self.assertIn(GOOD, text)

    def test_a_skipped_routine_with_a_broken_schedule_does_not_end_status(self):
        data = yaml.safe_load((self.base / "routines" / f"{BAD}.yaml")
                              .read_text())
        data["schedule"] = {"every": "banana"}
        self.write_routine(BAD, data)
        self.tick(mock.Mock(return_value=dict(EMPTY_TOTALS)))
        self.assertEqual(list(invalid_routines.read(self.base)), [BAD])
        text, healthy = self.render(config.discover(self.base))
        self.assertFalse(healthy)
        self.assertIn(f"ATTENTION: {BAD} is not running", text)

    def test_the_stale_record_of_a_disabled_routine_is_ignored(self):
        self.loosen()
        self.tick(mock.Mock(return_value=dict(EMPTY_TOTALS)))
        routines = config.discover(self.base)
        for r in routines:
            if r["id"] == BAD:
                r["enabled"] = False
        text, healthy = self.render(routines)
        self.assertNotIn("is not running", text)

    def test_the_tui_flags_it(self):
        self.loosen()
        self.tick(mock.Mock(return_value=dict(EMPTY_TOTALS)))
        with mock.patch.dict(os.environ, {"PATH": "/nonexistent"}):
            snap = tui.Collector(self.base).snapshot(2_000_000_000.0)
        self.assertFalse(snap["healthy"])
        self.assertTrue(any(
            p.startswith(f"{BAD} is not running: source.mcp_server_from")
            for p in snap["problems"]), snap["problems"])
        rows = {r["id"]: r for r in snap["rows"]}
        self.assertEqual(rows[BAD]["status"], "invalid")
        self.assertEqual(rows[BAD]["flags"], ["not running"])
        self.assertEqual(rows[GOOD]["flags"], [])

    def test_the_tui_is_healthy_with_valid_routines(self):
        with mock.patch.dict(os.environ, {"PATH": "/nonexistent"}):
            snap = tui.Collector(self.base).snapshot(2_000_000_000.0)
        self.assertFalse(any("is not running" in p for p in snap["problems"]))


class AwakeSecondsTest(unittest.TestCase):
    def test_only_short_gaps_count(self):
        cap = status.AWAKE_GAP_CAP_SECONDS
        ticks = [100, 400, 700, 700 + cap + 1, 700 + cap + 301]
        # 100->400->700 awake, a long gap (sleep), then 300 s awake
        self.assertEqual(status.awake_seconds(100, 700 + cap + 301, ticks),
                         600 + 300)
        # now itself closes the last gap
        self.assertEqual(status.awake_seconds(700 + cap + 1, 700 + cap + 301,
                                              ticks), 300)

    def test_a_long_trailing_gap_is_not_awake(self):
        self.assertEqual(status.awake_seconds(100, 100 + 16 * 3600, [100]), 0)

    def test_history_lists_the_tick_times(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "run.log"
            log.write_text(
                "2026-12-14T10:00:00Z tick[a]: due=x\n"
                "2026-12-14T10:00:05Z tick[a] done: 0 processed, "
                "0 already-seen, 0 error(s)\n"
                "2026-12-14T10:05:00Z tick[b]: no routines due\n")
            history = status.read_tick_history(log)
        self.assertEqual(len(history["tick_epochs"]), 3)
        self.assertEqual(history["tick_epochs"],
                         sorted(history["tick_epochs"]))


if __name__ == "__main__":
    unittest.main()
