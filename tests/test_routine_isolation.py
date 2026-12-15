"""One invalid routine is skipped and reported; the others still run.

Synthetic fixtures only: the routine ids, files and paths are made up in a
temporary directory.
"""
import json
import os
import stat
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import daemon as daemon_cli  # noqa: E402
import preflight_off  # noqa: E402
from test_guards import EMPTY_TOTALS, StubbedRunnerBase, routine  # noqa: E402
from test_mi_source import example_routine  # noqa: E402
from workspace_daemon import (  # noqa: E402
    alerts, config, invalid_routines, runner, state,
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
        self.assertFalse(invalid_routines.path(self.base).exists())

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
        self.assertTrue(sent[0]["title"].startswith(
            f"{BAD} is not running: source.mcp_server_from"))
        self.assertEqual(details["routine"], BAD)
        self.assertEqual(details["cause"], "invalid_config")
        self.assertEqual(details["remedy"], f"chmod 600 {self.claude}")
        self.assertIn("chmod 600 it", details["last_error"])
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


if __name__ == "__main__":
    unittest.main()
