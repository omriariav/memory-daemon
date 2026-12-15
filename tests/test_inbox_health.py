"""The Health snapshot and the health strip (synthetic fixtures)."""
import json
import os
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

from workspace_daemon import events
from workspace_daemon.inbox import health, items as itm, sources
from workspace_daemon.inbox.models import from_v1

NOW = 1_700_000_000.0
H = 3600.0
MIN = 60.0


def local(year, month, day, hour, minute=0):
    """Epoch of a local wall-clock time (the window is in local time)."""
    return datetime(year, month, day, hour, minute).timestamp()


def row(routine, status="waiting", issues="-", every="5m", last="8m ago",
        capture="14m ago"):
    return {"routine": routine, "status": status, "issues": issues,
            "every": every, "last_attempt": last, "last_capture": capture}


def ok_tick(ago_s=180):
    return {"state": "ok", "at": time.strftime(
        "%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - ago_s))}


def epoch_of(text):
    return NOW - 180


class RoutineStateTest(unittest.TestCase):
    def build(self, rows, ticks, alerts=()):
        return health.build_routines(rows, ticks, list(alerts), epoch_of)

    def state_of(self, routines, rid):
        return next(r for r in routines if r["id"] == rid)["state"]

    def test_group_is_the_text_before_the_first_separator(self):
        self.assertEqual(health.routine_group("slack-mcp"), "slack")
        self.assertEqual(health.routine_group("calendar_cache"), "calendar")
        self.assertEqual(health.routine_group("zoom"), "zoom")

    def test_states_from_status_rows(self):
        rows = [
            row("slack-mcp"),
            row("zoom-meetings", issues="1 last-run error"),
            row("mila-meetings", issues="1 meeting match"),
            row("fibery-inbound", issues="overlap"),
            row("calendar-cache", status="in-tick"),
            row("gmail-mcp", status="disabled"),
            row("drive-watch", status="paused"),
        ]
        ticks = {"slack-mcp": ok_tick(), "zoom-meetings": {"state": "error",
                 "at": ok_tick()["at"]}}
        routines, groups = self.build(rows, ticks)
        got = {r["id"]: r["state"] for r in routines}
        self.assertEqual(got, {
            "slack-mcp": "ok", "zoom-meetings": "fail",
            "mila-meetings": "warn", "fibery-inbound": "busy",
            "calendar-cache": "busy", "gmail-mcp": "off",
            "drive-watch": "warn"})
        names = {g["name"]: g for g in groups}
        self.assertNotIn("gmail", names)          # a disabled routine is off
        self.assertEqual(names["slack"]["state"], "ok")
        self.assertEqual(names["slack"]["good_at"], NOW - 180)
        self.assertEqual(names["zoom"]["state"], "fail")

    def test_a_group_is_as_bad_as_its_worst_routine(self):
        rows = [row("slack-direct"), row("slack-mcp", issues="1 last-run error")]
        ticks = {"slack-direct": ok_tick()}
        _routines, groups = self.build(rows, ticks)
        (group,) = groups
        self.assertEqual((group["name"], group["state"], group["count"]),
                         ("slack", "fail", 2))

    def test_an_attention_alert_marks_the_routine_failing(self):
        rows = [row("zoom-meetings")]
        alerts = [{"key": "attention:zoom-meetings",
                   "routine": "zoom-meetings", "since": NOW - 600}]
        routines, _ = self.build(rows, {"zoom-meetings": ok_tick()}, alerts)
        self.assertEqual(self.state_of(routines, "zoom-meetings"), "fail")

    def test_a_budget_hold_alert_is_attention_not_failing(self):
        rows = [row("zoom-meetings")]
        alerts = [{"key": "hold:zoom-meetings:2030-01-01",
                   "routine": "zoom-meetings", "since": NOW - 600}]
        routines, _ = self.build(rows, {"zoom-meetings": ok_tick()}, alerts)
        self.assertEqual(self.state_of(routines, "zoom-meetings"), "warn")

    def test_table_columns(self):
        routines, _ = self.build([row("slack-mcp", every="5m", last="8m ago",
                                      capture="14m ago")],
                                 {"slack-mcp": ok_tick()})
        r = routines[0]
        self.assertEqual((r["every"], r["last_run"], r["last_capture"]),
                         ("5m", "8m", "14m"))


class InvalidAndStaleTest(unittest.TestCase):
    """A routine the scheduler skipped, and one that stopped running while
    its last result still says ok."""

    def build(self, rows, ticks, **kw):
        return health.build_routines(rows, ticks, [], epoch_of, **kw)

    def by_id(self, routines):
        return {r["id"]: r for r in routines}

    def test_a_skipped_routine_fails_with_its_reason_whatever_its_last_tick(self):
        rows = [row("mi-check"), row("slack-mcp")]
        ticks = {"mi-check": ok_tick(), "slack-mcp": ok_tick()}
        routines, groups = self.build(
            rows, ticks, invalid={"mi-check": "source.x: broken"},
            intervals={"mi-check": 300, "slack-mcp": 300}, now=NOW)
        got = self.by_id(routines)
        self.assertEqual(got["mi-check"]["state"], "fail")
        self.assertEqual(got["mi-check"]["note"],
                         "not running: source.x: broken")
        self.assertEqual(got["slack-mcp"]["state"], "ok")
        names = {g["name"]: g["state"] for g in groups}
        self.assertEqual(names["mi"], "fail")

    def test_a_disabled_routine_stays_off(self):
        routines, _ = self.build(
            [row("mi-check", status="disabled")], {}, invalid={"mi-check": "x"})
        self.assertEqual(routines[0]["state"], "off")

    def test_stale_is_judged_in_awake_time_when_given(self):
        tick = ok_tick(16 * H)
        for awake, state in ((10 * MIN, "ok"), (2 * H, "warn")):
            routines, _ = health.build_routines(
                [row("slack-mcp")], {"slack-mcp": tick}, [],
                lambda v: NOW - 16 * H, intervals={"slack-mcp": 5 * MIN},
                now=NOW, awake=lambda since, a=awake: a)
            self.assertEqual(routines[0]["state"], state, awake)
            if state == "warn":   # the note still says the wall time
                self.assertEqual(routines[0]["note"],
                                 "stale: last ok 16h ago")

    def test_an_ok_routine_older_than_three_intervals_is_stale(self):
        rows = [row("slack-mcp"), row("zoom-meetings")]
        ticks = {"slack-mcp": ok_tick(16 * H), "zoom-meetings": ok_tick(180)}
        times = {ticks["slack-mcp"]["at"]: NOW - 16 * H,
                 ticks["zoom-meetings"]["at"]: NOW - 180}
        routines, groups = health.build_routines(
            rows, ticks, [], lambda v: times[v],
            intervals={"slack-mcp": 5 * MIN, "zoom-meetings": 5 * MIN},
            now=NOW)
        got = self.by_id(routines)
        self.assertEqual(got["slack-mcp"]["state"], "warn")
        self.assertEqual(got["slack-mcp"]["note"], "stale: last ok 16h ago")
        self.assertEqual(got["zoom-meetings"]["state"], "ok")
        self.assertEqual(
            {g["name"]: g["state"] for g in groups},
            {"slack": "warn", "zoom": "ok"})

    def test_three_intervals_is_the_edge(self):
        for age, state in ((3 * 5 * MIN, "ok"), (3 * 5 * MIN + 1, "warn")):
            tick = ok_tick(age)
            routines, _ = health.build_routines(
                [row("slack-mcp")], {"slack-mcp": tick}, [],
                lambda v: NOW - age, intervals={"slack-mcp": 5 * MIN},
                now=NOW)
            self.assertEqual(routines[0]["state"], state, age)

    def test_a_slow_routine_is_judged_by_its_own_interval(self):
        tick = ok_tick(20 * H)
        routines, _ = health.build_routines(
            [row("census", every="1d")], {"census": tick}, [],
            lambda v: NOW - 20 * H, intervals={"census": 24 * H}, now=NOW)
        self.assertEqual(routines[0]["state"], "ok")

    def test_no_interval_or_no_good_run_is_not_stale(self):
        # never ran, or the interval is unknown: nothing to compare
        routines, _ = self.build(
            [row("a"), row("b")], {"b": ok_tick(16 * H)},
            intervals={"a": 300}, now=NOW)
        self.assertEqual([r["state"] for r in routines], ["ok", "ok"])

    def test_stale_does_not_hide_a_worse_state(self):
        tick = {"state": "error", "at": ok_tick(16 * H)["at"]}
        routines, _ = self.build(
            [row("slack-mcp", issues="1 last-run error")],
            {"slack-mcp": tick}, intervals={"slack-mcp": 300}, now=NOW)
        self.assertEqual(routines[0]["state"], "fail")
        self.assertEqual(routines[0]["note"], "1 last-run error")

    def test_the_needs_you_entry_says_what_and_how_to_fix_it(self):
        snap = {"invalid": [
            {"routine": "mi-check", "reason": "source.x: chmod 600 it",
             "hint": "chmod 600 /tmp/example/claude.json",
             "since": NOW - 3600},
            {"routine": "zoom-meetings", "reason": "bad key", "hint": "",
             "since": None}]}
        first, second = health.invalid_needs(snap)
        self.assertEqual(first["key"], "invalid:mi-check")
        self.assertEqual(first["routine"], "mi-check")
        self.assertEqual(first["info"]["title"],
                         "mi-check is not running: source.x: chmod 600 it")
        self.assertEqual(first["info"]["remedy"],
                         "chmod 600 /tmp/example/claude.json")
        self.assertEqual(first["since"], NOW - 3600)
        self.assertNotIn("remedy", second["info"])
        self.assertEqual(health.invalid_needs({}), [])

    def test_an_invalid_alert_key_names_its_routine(self):
        self.assertEqual(health._routine_of_key("invalid:mi-check"),
                         "mi-check")


class StripTest(unittest.TestCase):
    def snap(self, **kw):
        base = {"groups": [], "routines": [], "spend": {}, "heartbeats": []}
        base.update(kw)
        return base

    def test_cells_for_each_state_and_spend(self):
        routines, groups = health.build_routines(
            [row("slack-mcp"), row("zoom-meetings", issues="1 last-run error"),
             row("mila-meetings", issues="1 meeting match"),
             row("fibery-inbound", issues="overlap")],
            {"slack-mcp": ok_tick(), "zoom-meetings": {
                "state": "error", "at": ok_tick()["at"]}}, [], epoch_of)
        snap = self.snap(groups=groups, routines=routines,
                         spend={"total": 6.2, "cap": 20.0})
        cells = dict((t.split()[0], (s, t))
                     for s, t in health.strip_cells(snap, NOW))
        self.assertEqual(cells["slack"], ("ok", "slack ✓3m"))
        self.assertEqual(cells["zoom"], ("fail", "zoom ✗ failing"))
        self.assertEqual(cells["mila"], ("warn", "mila ⚠ 1 meeting match"))
        self.assertEqual(cells["fibery"], ("busy", "fibery ◌ busy"))
        self.assertEqual(cells["$6/$20"], ("ok", "$6/$20"))

    def test_spend_over_the_cap_warns(self):
        cells = health.strip_cells(
            self.snap(spend={"total": 20.0, "cap": 20.0}), NOW)
        self.assertEqual(cells, [("warn", "$20/$20")])

    def test_spend_without_a_cap(self):
        self.assertEqual(health.strip_cells(
            self.snap(spend={"total": 3.0, "cap": None}), NOW),
            [("ok", "$3")])

    def test_the_cause_of_an_alert_words_a_failing_cell(self):
        routines, groups = health.build_routines(
            [row("zoom-meetings", issues="1 last-run error")],
            {"zoom-meetings": {"state": "error", "at": ok_tick()["at"]}}, [],
            epoch_of)
        snap = self.snap(groups=groups, routines=routines)
        infos = {"zoom-meetings": {"key": "attention:zoom-meetings",
                                   "cause": "connector_auth"}}
        (cell,) = health.strip_cells(snap, NOW, infos)
        self.assertEqual(cell, ("fail", "zoom ✗ connector sign-in expired"))

    def test_heartbeat_cells(self):
        snap = self.snap(heartbeats=[
            {"name": "poller", "state": "ok", "age_s": 120.0, "note": ""},
            {"name": "sync", "state": "warn", "age_s": None,
             "note": "no heartbeat file"},
            {"name": "late", "state": "ok", "age_s": None,
             "note": "off hours"}])
        self.assertEqual(health.strip_cells(snap, NOW), [
            ("ok", "poller ✓2m"), ("warn", "sync ⚠ no heartbeat file"),
            ("ok", "late ✓ off hours")])


def alert_row(key, **meta):
    base = {"key": key, "kind": "alert"}
    base.update(meta)
    return from_v1(itm.make_item(
        id=f"events:alert-active:{key}", source="alert", section="urgent",
        urgency="urgent", sender="daemon", where="daemon", gist="alert",
        ts=NOW - 600, meta=base, actions=["ack"]))


class AlertInfoTest(unittest.TestCase):
    def test_details_are_read_when_present(self):
        info = health.alert_info([alert_row(
            "attention:zoom", routine="zoom", cause="connector_auth",
            remedy="sign in again", last_error="401", since=NOW - 3600,
            connector="zoom-server")])
        got = info["zoom"]
        self.assertEqual((got["cause"], got["remedy"], got["last_error"],
                          got["connector"]),
                         ("connector_auth", "sign in again", "401",
                          "zoom-server"))
        self.assertEqual(health.cause_text(got), "connector sign-in expired")

    def test_missing_details_degrade_to_the_title(self):
        info = health.alert_info([alert_row("attention:zoom", routine="zoom")])
        self.assertNotIn("cause", info["zoom"])
        self.assertEqual(health.cause_text(info["zoom"]), "")
        self.assertEqual(info["zoom"]["title"], "alert")

    def test_resolved_and_benign_alerts_are_left_out(self):
        rows = [alert_row("attention:a", routine="a", resolved=True),
                alert_row("attention:b", routine="b", benign=True),
                alert_row("attention:c", routine="c")]
        self.assertEqual(list(health.alert_info(rows)), ["c"])

    def test_an_unknown_cause_reads_as_words(self):
        self.assertEqual(health.cause_text({"cause": "new_thing_x"}),
                         "new thing x")

    def test_event_details_flow_into_the_item_and_thread(self):
        with tempfile.TemporaryDirectory() as base:
            state = Path(base) / "state"
            state.mkdir()
            details = {"key": "attention:zoom", "routine": "zoom",
                       "issues": ["last run failed"],
                       "cause": "connector_auth",
                       "last_error": "token refused",
                       "remedy": "sign in again",
                       "since": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                              time.gmtime(NOW - 7200)),
                       "connector": "zoom-server"}
            ev = events.build("zoom", "alert", None, "daemon:attention:zoom",
                              "zoom: connector sign-in expired", [],
                              ts=time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                               time.gmtime(NOW - 600)),
                              details=details)
            (state / "events.jsonl").write_text(json.dumps(ev) + "\n")
            (item,) = sources.load_events(base, now=NOW).items
        meta = item["meta"]
        self.assertEqual(meta["cause"], "connector_auth")
        self.assertEqual(meta["remedy"], "sign in again")
        self.assertAlmostEqual(meta["since"], NOW - 7200, delta=1)
        thread = {m["who"]: m["text"] for m in item["thread"]}
        self.assertEqual(thread["cause"],
                         "connector sign-in expired (zoom-server)")
        self.assertEqual(thread["last error"], "token refused")
        self.assertEqual(thread["remedy"], "sign in again")
        stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(NOW - 7200))
        self.assertEqual(thread["active since"], stamp)   # local time

    def test_an_invalid_routine_alert_is_urgent_and_names_its_routine(self):
        with tempfile.TemporaryDirectory() as base:
            state = Path(base) / "state"
            state.mkdir()
            details = {"key": "invalid:mi-check", "routine": "mi-check",
                       "cause": "invalid_config",
                       "last_error": "source.x: chmod 600 it",
                       "remedy": "chmod 600 /tmp/example/claude.json"}
            ev = events.build("daemon", "alert", None,
                              "daemon:invalid:mi-check",
                              "mi-check is not running: source.x", [],
                              ts=time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                               time.gmtime(NOW - 600)),
                              details=details)
            (state / "events.jsonl").write_text(json.dumps(ev) + "\n")
            (item,) = sources.load_events(base, now=NOW).items
        self.assertEqual(item["section"], "urgent")
        self.assertEqual(item["meta"]["cause"], "invalid_config")
        self.assertEqual(sources.cause_label("invalid_config"),
                         "not running: invalid config")
        self.assertEqual(sources._key_routine("invalid:mi-check"), "mi-check")

    def test_an_alert_without_the_fields_keeps_the_old_thread(self):
        with tempfile.TemporaryDirectory() as base:
            state = Path(base) / "state"
            state.mkdir()
            ev = events.build("zoom", "alert", None, "daemon:attention:zoom",
                              "zoom needs attention", [],
                              ts=time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                               time.gmtime(NOW - 600)),
                              details={"key": "attention:zoom",
                                       "routine": "zoom",
                                       "issues": ["last run failed"]})
            (state / "events.jsonl").write_text(json.dumps(ev) + "\n")
            (item,) = sources.load_events(base, now=NOW).items
        who = [m["who"] for m in item["thread"]]
        self.assertNotIn("cause", who)
        self.assertNotIn("remedy", who)
        self.assertIn("active since", who)
        self.assertEqual(who[-1], "hint")


class HoursTest(unittest.TestCase):
    def test_parse(self):
        days, start, end = health.parse_hours("sun-thu 09:00-19:00")
        self.assertEqual(days, {6, 0, 1, 2, 3})
        self.assertEqual((start, end), (540, 1140))
        self.assertEqual(health.parse_hours("09:00-17:30")[0], set(range(7)))
        self.assertEqual(health.parse_hours("mon,wed 08:00-09:00")[0], {0, 2})
        self.assertEqual(health.parse_hours("fri-mon 08:00-09:00")[0],
                         {4, 5, 6, 0})
        for bad in ("", "soon", "sun-xyz 09:00-19:00", "9-17", "25:00-26:00",
                    "mon-wed,fri 09:00-10:00", None):
            self.assertIsNone(health.parse_hours(bad), bad)

    def test_window(self):
        window = health.parse_hours("sun-thu 09:00-19:00")
        # 2030-01-06 is a Sunday, 2030-01-11 a Friday
        self.assertTrue(health.in_hours(window, local(2030, 1, 6, 10)))
        self.assertFalse(health.in_hours(window, local(2030, 1, 6, 19)))
        self.assertFalse(health.in_hours(window, local(2030, 1, 6, 8, 59)))
        self.assertFalse(health.in_hours(window, local(2030, 1, 11, 10)))
        self.assertTrue(health.in_hours(None, local(2030, 1, 11, 3)))

    def test_a_window_may_cross_midnight(self):
        window = health.parse_hours("mon 22:00-02:00")
        self.assertTrue(health.in_hours(window, local(2030, 1, 7, 23)))  # Mon
        self.assertTrue(health.in_hours(window, local(2030, 1, 8, 1)))   # Tue
        self.assertFalse(health.in_hours(window, local(2030, 1, 8, 3)))
        self.assertFalse(health.in_hours(window, local(2030, 1, 7, 1)))


class HeartbeatTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = self.tmp.name
        self.path = os.path.join(self.base, "hb")

    def beat(self, mtime=None, **kw):
        if mtime is not None:
            Path(self.path).write_text("x")
            os.utime(self.path, (mtime, mtime))
        hb = {"name": "poller", "path": self.path, "stale_min": 10}
        hb.update(kw)
        return hb

    def test_fresh_file_is_ok(self):
        now = local(2030, 1, 6, 12)
        got = health.heartbeat_state(self.beat(now - 5 * MIN), self.base, now)
        self.assertEqual((got["state"], got["note"]), ("ok", ""))
        self.assertAlmostEqual(got["age_s"], 300, delta=1)

    def test_stale_file_warns(self):
        now = local(2030, 1, 6, 12)
        got = health.heartbeat_state(self.beat(now - 11 * MIN), self.base, now)
        self.assertEqual((got["state"], got["note"]), ("warn", "stale"))

    def test_missing_file_warns(self):
        now = local(2030, 1, 6, 12)
        got = health.heartbeat_state(self.beat(), self.base, now)
        self.assertEqual((got["state"], got["note"], got["age_s"]),
                         ("warn", "no heartbeat file", None))

    def test_hours_window_decides_whether_stale_matters(self):
        hours = "sun-thu 09:00-19:00"
        inside = local(2030, 1, 6, 12)            # Sunday noon
        got = health.heartbeat_state(
            self.beat(inside - H, hours=hours), self.base, inside)
        self.assertEqual(got["state"], "warn")
        outside = local(2030, 1, 11, 12)          # a Friday
        got = health.heartbeat_state(
            self.beat(outside - H, hours=hours), self.base, outside)
        self.assertEqual((got["state"], got["note"]), ("ok", "off hours"))
        night = local(2030, 1, 6, 22)
        got = health.heartbeat_state(self.beat(hours=hours), self.base, night)
        self.assertEqual(got["state"], "ok")      # no file, but off hours

    def test_a_fresh_file_outside_hours_is_plain_ok(self):
        now = local(2030, 1, 11, 12)
        got = health.heartbeat_state(
            self.beat(now - MIN, hours="sun-thu 09:00-19:00"), self.base, now)
        self.assertEqual((got["state"], got["note"]), ("ok", ""))

    def test_relative_path_is_under_the_base(self):
        Path(self.path).write_text("x")
        got = health.heartbeat_state(
            {"name": "p", "path": "hb", "stale_min": 5}, self.base,
            time.time())
        self.assertEqual(got["state"], "ok")


class ReaderTest(unittest.TestCase):
    """HealthReader against a fixture base directory (no launchd)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        (self.base / "routines").mkdir()
        (self.base / "logs").mkdir()
        (self.base / "state").mkdir()
        for rid in ("slack-mcp", "zoom-meetings", "calendar-cache"):
            (self.base / "routines" / f"{rid}.yaml").write_text(
                f"id: {rid}\nschedule:\n  every: 5m\n")
        ts = lambda ago: time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                       time.gmtime(NOW - ago))
        (self.base / "logs" / "run.log").write_text(
            f"{ts(400)} tick: due=slack-mcp, zoom-meetings\n"
            f"{ts(399)} routine=zoom-meetings step ERROR boom\n"
            f"{ts(398)} tick done: 0 processed, 0 already-seen, 1 error(s)\n"
            f"{ts(200)} tick: due=slack-mcp\n"
            f"{ts(199)} tick done: 0 processed, 0 already-seen, 0 error(s)\n")
        (self.base / "state" / "schedule.json").write_text(json.dumps(
            {"slack-mcp": {"last_attempted_epoch": NOW - 200},
             "zoom-meetings": {"last_attempted_epoch": NOW - 400}}))
        (self.base / "state" / "alerts.json").write_text(json.dumps(
            {"attention:zoom-meetings": ts(300)}))
        (self.base / "state" / "claude-usage.jsonl").write_text(
            json.dumps({"ts": ts(100), "total_cost_usd": 1.5,
                        "routine": "slack-mcp", "outcome": "ok",
                        "tools": ["mcp__slackserver__read"]}) + "\n")
        (self.base / "state" / "budget.yaml").write_text("daily_usd: 20\n")

    def test_snapshot(self):
        reader = health.HealthReader(self.base, launchd=False)
        snap = reader.read(NOW)
        self.assertIsNone(snap["error"], snap["error"])
        by_id = {r["id"]: r for r in snap["routines"]}
        self.assertEqual(by_id["slack-mcp"]["state"], "ok")
        self.assertEqual(by_id["zoom-meetings"]["state"], "fail")
        self.assertEqual([a["key"] for a in snap["alerts"]],
                         ["attention:zoom-meetings"])
        self.assertEqual(snap["alerts"][0]["routine"], "zoom-meetings")
        self.assertEqual(snap["spend"]["cap"], 20.0)
        self.assertAlmostEqual(snap["spend"]["total"], 1.5)
        names = {g["name"]: g["state"] for g in snap["groups"]}
        self.assertEqual(names["slack"], "ok")
        self.assertEqual(names["zoom"], "fail")
        self.assertEqual([c["name"] for c in snap["connectors"]],
                         ["slackserver"])

    def test_reading_writes_nothing(self):
        def tree():
            return sorted((str(p), p.stat().st_mtime_ns, p.stat().st_size)
                          for p in self.base.rglob("*") if p.is_file())
        before = tree()
        health.HealthReader(self.base, launchd=False).read(NOW)
        self.assertEqual(tree(), before)

    def test_unchanged_files_hit_the_cache(self):
        reader = health.HealthReader(self.base, launchd=False)
        calls = []
        original = reader._collect
        reader._collect = lambda now: calls.append(now) or original(now)
        reader.read(NOW)
        reader.read(NOW + 30)
        self.assertEqual(len(calls), 1)
        # a changed file refreshes it
        with open(self.base / "logs" / "run.log", "a") as fh:
            fh.write("")
            os.utime(fh.name, (NOW + 40, NOW + 40))
        reader.read(NOW + 45)
        self.assertEqual(len(calls), 2)
        # and so does age (launchd state has no file to watch)
        reader.read(NOW + 45 + health.MAX_AGE_S + 1)
        self.assertEqual(len(calls), 3)

    def test_heartbeats_are_checked_on_every_read(self):
        beat = self.base / "hb"
        beat.write_text("x")
        os.utime(beat, (NOW - 60, NOW - 60))
        reader = health.HealthReader(
            self.base, [{"name": "poller", "path": str(beat),
                         "stale_min": 5}], launchd=False)
        self.assertEqual(reader.read(NOW)["heartbeats"][0]["state"], "ok")
        self.assertEqual(reader.read(NOW + 10 * MIN)["heartbeats"][0]["state"],
                         "warn")

    def test_a_broken_base_gives_an_error_not_an_exception(self):
        reader = health.HealthReader(self.base / "nowhere", launchd=False)
        snap = reader.read(NOW)
        self.assertEqual(snap["routines"], [])
        self.assertIsNone(snap["spend"]["total"])

    def write_invalid(self, rid, reason="source.x: chmod 600 it", hint=""):
        (self.base / "state" / "invalid-routines.json").write_text(json.dumps(
            {"routines": {rid: {"problems": [f"{rid}: {reason}"],
                               "hint": hint,
                               "since": time.strftime(
                                   "%Y-%m-%dT%H:%M:%SZ",
                                   time.gmtime(NOW - 3600))}}}))

    def test_a_skipped_routine_is_failing_with_the_reason(self):
        self.write_invalid("slack-mcp", hint="chmod 600 /tmp/example/c.json")
        snap = health.HealthReader(self.base, launchd=False).read(NOW)
        self.assertIsNone(snap["error"], snap["error"])
        by_id = {r["id"]: r for r in snap["routines"]}
        # its last tick said ok 3 minutes ago; the skip wins
        self.assertEqual(by_id["slack-mcp"]["state"], "fail")
        self.assertEqual(by_id["slack-mcp"]["note"],
                         "not running: source.x: chmod 600 it")
        self.assertEqual(by_id["zoom-meetings"]["state"], "fail")  # its own
        self.assertEqual(by_id["calendar-cache"]["state"], "ok")
        (item,) = snap["invalid"]
        self.assertEqual(item["routine"], "slack-mcp")
        self.assertEqual(item["reason"], "source.x: chmod 600 it")
        self.assertEqual(item["hint"], "chmod 600 /tmp/example/c.json")
        self.assertAlmostEqual(item["since"], NOW - 3600, delta=1)
        # the last attempt still shows how long ago it really ran
        self.assertEqual(by_id["slack-mcp"]["last_run"], "3m")
        names = {g["name"]: g["state"] for g in snap["groups"]}
        self.assertEqual(names["slack"], "fail")

    def test_a_skipped_routine_with_a_broken_schedule_does_not_end_the_read(self):
        (self.base / "routines" / "slack-mcp.yaml").write_text(
            "id: slack-mcp\nschedule:\n  every: banana\n")
        self.write_invalid("slack-mcp", reason="schedule.every: banana")
        snap = health.HealthReader(self.base, launchd=False).read(NOW)
        self.assertIsNone(snap["error"], snap["error"])
        by_id = {r["id"]: r for r in snap["routines"]}
        self.assertEqual(by_id["slack-mcp"]["state"], "fail")
        self.assertEqual(by_id["zoom-meetings"]["state"], "fail")
        self.assertEqual(by_id["calendar-cache"]["state"], "ok")
        self.assertEqual([r["id"] for r in snap["routines"]],
                         ["calendar-cache", "slack-mcp", "zoom-meetings"])

    def test_a_record_for_a_routine_that_is_gone_or_off_is_ignored(self):
        self.write_invalid("deleted-routine")
        snap = health.HealthReader(self.base, launchd=False).read(NOW)
        self.assertEqual(snap["invalid"], [])
        (self.base / "routines" / "calendar-cache.yaml").write_text(
            "id: calendar-cache\nenabled: false\n")
        self.write_invalid("calendar-cache")
        snap = health.HealthReader(self.base, launchd=False).read(NOW)
        self.assertEqual(snap["invalid"], [])

    def test_a_new_record_refreshes_the_cache(self):
        reader = health.HealthReader(self.base, launchd=False)
        self.assertEqual(reader.read(NOW)["invalid"], [])
        self.write_invalid("slack-mcp")
        self.assertEqual(len(reader.read(NOW + 1)["invalid"]), 1)

    def append_ticks(self, start, end, every=5 * MIN):
        """Idle ticks (nothing due) from `start` to `end`: the scheduler is
        alive, but nothing runs the routine."""
        with open(self.base / "logs" / "run.log", "a") as fh:
            t = start
            while t <= end:
                fh.write(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
                         + " tick[idle]: no routines due\n")
                t += every

    def test_a_routine_that_stopped_running_is_stale_though_its_status_is_ok(self):
        # yesterday's case: the last result said ok, ticks went on, and
        # nothing ran the routine for 16 h
        self.append_ticks(NOW, NOW + 16 * H)
        snap = health.HealthReader(self.base, launchd=False).read(NOW + 16 * H)
        by_id = {r["id"]: r for r in snap["routines"]}
        self.assertEqual(by_id["slack-mcp"]["state"], "warn")
        self.assertEqual(by_id["slack-mcp"]["note"], "stale: last ok 16h ago")
        names = {g["name"]: g["state"] for g in snap["groups"]}
        self.assertEqual(names["slack"], "warn")
        # but not while it runs on time
        fresh = health.HealthReader(self.base, launchd=False).read(NOW)
        self.assertEqual(
            {r["id"]: r["state"] for r in fresh["routines"]}["slack-mcp"],
            "ok")

    def test_a_night_of_sleep_is_not_staleness(self):
        # no tick for 16 h (the machine slept): awake time since the last
        # good run is minutes, so the routine is not flagged on waking
        snap = health.HealthReader(self.base, launchd=False).read(NOW + 16 * H)
        by_id = {r["id"]: r for r in snap["routines"]}
        self.assertEqual(by_id["slack-mcp"]["state"], "ok")
        # an awake stretch of an hour on top of that is stale again
        self.append_ticks(NOW + 15 * H, NOW + 16 * H)
        snap = health.HealthReader(self.base, launchd=False).read(NOW + 16 * H)
        by_id = {r["id"]: r for r in snap["routines"]}
        self.assertEqual(by_id["slack-mcp"]["state"], "warn")

    def test_a_global_config_error_is_in_the_snapshot_and_needs_you(self):
        (self.base / "state" / "invalid-routines.json").write_text(json.dumps(
            {"routines": {}, "global": "global config error, no routine "
                                       "can run: noid.yaml: id must be a "
                                       "non-empty string"}))
        snap = health.HealthReader(self.base, launchd=False).read(NOW)
        self.assertIn("noid.yaml", snap["global_error"])
        (entry,) = health.invalid_needs(snap)
        self.assertEqual(entry["key"], "config:global")
        self.assertIn("no routine can run", entry["info"]["title"])
        self.assertTrue(health.title_only(entry["key"]))
        clean = health.HealthReader(self.base / "nowhere", launchd=False)
        self.assertEqual(clean.read(NOW)["global_error"], "")

    def test_malformed_routine_file_is_reported(self):
        (self.base / "routines" / "bad.yaml").write_text("- not\n- a mapping\n")
        snap = health.HealthReader(self.base, launchd=False).read(NOW)
        self.assertIn("routines:", snap["error"])


if __name__ == "__main__":
    unittest.main()
