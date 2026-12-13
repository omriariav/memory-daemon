"""A run of failed `memory add`s is one explicit store-health condition."""
import datetime
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from workspace_daemon import alerts, events, state, status

NOW = datetime.datetime(
    2026, 3, 10, 20, 0, tzinfo=datetime.timezone.utc).timestamp()
STORE = "/srv/stores/example-store"
A = {"id": "alpha", "memory": {"store": STORE, "type": "note"}}
B = {"id": "beta", "memory": {"store": STORE, "type": "note"}}
OTHER_STORE = {"id": "gamma",
               "memory": {"store": "/srv/stores/other-store", "type": "note"}}
NO_MEMORY = {"id": "plain"}
HEALTHY_ROW = {"routine": "alpha", "armed": "yes", "issues": "-"}


def stamp(minutes_ago):
    return datetime.datetime.fromtimestamp(
        NOW - minutes_ago * 60, datetime.timezone.utc
    ).strftime("%Y-%m-%dT%H:%M:%SZ")


def failed(rule, minutes_ago):
    return {"rule_id": rule, "processed_at": stamp(minutes_ago),
            "memory_error": "memory add failed (exit 1): boom"}


def ok(rule, minutes_ago, verdict="created"):
    return {"rule_id": rule, "processed_at": stamp(minutes_ago),
            "memory": verdict, "memory_entry_id": "2026-03-10-example"}


class StreakTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        (self.base / "state").mkdir()

    def ledger(self, rows):
        state.save(self.base, {f"id{n}": row for n, row in enumerate(rows)})

    def streaks(self, routines=(A, B, OTHER_STORE, NO_MEMORY), **kw):
        return status.memory_add_streaks(
            self.base, list(routines), NOW, **kw)

    def test_five_failures_in_a_row_make_a_streak(self):
        self.ledger([failed("alpha", 50 - n) for n in range(5)])
        [streak] = self.streaks()
        self.assertEqual(streak["failures"], 5)
        self.assertEqual(streak["since"], stamp(50))
        self.assertEqual(streak["store"], "example-store")  # never the path
        self.assertEqual(streak["routines"], ["alpha"])
        self.assertNotIn("/srv", repr(streak))

    def test_one_real_path_is_one_store_however_it_is_spelled(self):
        real = self.base / "stores" / "example-store"
        real.mkdir(parents=True)
        link = self.base / "link-to-store"
        link.symlink_to(real)
        a = {"id": "alpha", "memory": {"store": str(real)}}
        b = {"id": "beta", "memory": {"store": str(link)}}
        c = {"id": "gamma", "memory": {"store": f"{real}/../example-store"}}
        rows = [failed("alpha", 50 - n) for n in range(2)]
        rows += [failed("beta", 40 - n) for n in range(2)]
        rows += [failed("gamma", 30)]
        self.ledger(rows)
        [streak] = self.streaks(routines=(a, b, c))
        self.assertEqual(streak["failures"], 5)
        self.assertEqual(streak["routines"], ["alpha", "beta", "gamma"])
        self.assertNotIn(str(self.base), repr(streak))

    def test_same_folder_name_in_two_places_is_two_streaks_and_keys(self):
        one = {"id": "alpha",
               "memory": {"store": "/srv/one/example-store"}}
        two = {"id": "beta",
               "memory": {"store": "/srv/two/example-store"}}
        rows = [failed("alpha", 50 - n) for n in range(5)]
        rows += [failed("beta", 40 - n) for n in range(5)]
        self.ledger(rows)
        streaks = self.streaks(routines=(one, two))
        self.assertEqual(len(streaks), 2)
        self.assertEqual({s["store"] for s in streaks}, {"example-store"})
        self.assertEqual(len({s["id"] for s in streaks}), 2)
        self.assertNotIn("/srv", repr(streaks))

    def test_four_failures_are_not_enough(self):
        self.ledger([failed("alpha", 50 - n) for n in range(4)])
        self.assertEqual(self.streaks(), [])

    def test_a_success_ends_the_streak(self):
        rows = [failed("alpha", 60 - n) for n in range(6)]
        rows.append(ok("alpha", 30))
        rows += [failed("alpha", 20 - n) for n in range(3)]
        self.ledger(rows)
        self.assertEqual(self.streaks(), [])

    def test_only_failures_after_the_last_success_count(self):
        rows = [failed("alpha", 60), ok("alpha", 50, "updated")]
        rows += [failed("alpha", 40 - n) for n in range(5)]
        self.ledger(rows)
        [streak] = self.streaks()
        self.assertEqual((streak["failures"], streak["since"]),
                         (5, stamp(40)))

    def test_routines_of_one_store_share_a_streak(self):
        rows = [failed("alpha", 50 - n) for n in range(3)]
        rows += [failed("beta", 40 - n) for n in range(2)]
        self.ledger(rows)
        [streak] = self.streaks()
        self.assertEqual(streak["failures"], 5)
        self.assertEqual(streak["routines"], ["alpha", "beta"])

    def test_a_success_in_another_store_does_not_end_it(self):
        rows = [failed("alpha", 50 - n) for n in range(5)]
        rows.append(ok("gamma", 1))
        self.ledger(rows)
        [streak] = self.streaks()
        self.assertEqual(streak["store"], "example-store")

    def test_rows_that_never_reached_an_add_are_neutral(self):
        rows = [failed("alpha", 50 - n) for n in range(5)]
        rows.insert(2, {"rule_id": "alpha", "processed_at": stamp(47),
                        "memory": "skipped_not_worthy"})
        rows.insert(3, {"rule_id": "alpha", "processed_at": stamp(46),
                        "memory": "duplicate_skipped",
                        "memory_entry_id": None})
        self.ledger(rows)
        [streak] = self.streaks()
        self.assertEqual(streak["failures"], 5)

    def test_parked_captures_count_as_failed_adds(self):
        rows = [{"rule_id": "alpha", "processed_at": stamp(50 - n),
                 "memory": "memory_error_parked"} for n in range(5)]
        self.ledger(rows)
        self.assertEqual(len(self.streaks()), 1)

    def test_a_reset_row_waiting_for_retry_is_not_a_fresh_failure(self):
        rows = [failed("alpha", 50 - n) for n in range(5)]
        for row in rows:
            row["memory_retry_requested_at"] = stamp(1)
        self.ledger(rows)
        self.assertEqual(self.streaks(), [])

    def test_an_old_streak_goes_quiet(self):
        self.ledger([failed("alpha", 25 * 60 + n) for n in range(5)])
        self.assertEqual(self.streaks(), [])

    def test_no_memory_routine_or_unreadable_ledger_reports_nothing(self):
        self.ledger([failed("plain", 50 - n) for n in range(5)])
        self.assertEqual(self.streaks(routines=(NO_MEMORY,)), [])
        (self.base / "state" / "cursors.json").write_text("not json")
        self.assertEqual(self.streaks(), [])


class StatusAndAlertTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        (self.base / "state").mkdir()
        (self.base / "logs").mkdir()
        state.save(self.base, {
            f"id{n}": failed("alpha", 50 - n) for n in range(5)})

    def render(self, rows=None):
        launchd = {"loaded": True, "label": "com.memory-daemon",
                   "state": "not running", "pid": None, "runs": 4,
                   "last_exit": 0, "interval_seconds": 900}

        def probe(label=status.DEFAULT_LAUNCHD_LABEL, **_):
            if label == status.LEGACY_LAUNCHD_LABEL:
                return {"loaded": False, "detail": "not loaded"}
            return dict(launchd, label=label)

        real_rows = status.routine_rows

        def clean_rows(*args, **kw):
            # Routine issues cleared: only the streak can fail the run.
            return [dict(row, issues="-", status="waiting")
                    for row in real_rows(*args, **kw)]

        patches = [mock.patch.object(status, "probe_launchd",
                                     side_effect=probe)]
        if rows is not None:
            patches.append(mock.patch.object(
                status, "routine_rows", side_effect=clean_rows))
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        (self.base / "state" / "PAUSED").write_text("x\n")
        return status.render(self.base, [A], now=NOW)

    def test_status_prints_the_streak_and_is_unhealthy_by_itself(self):
        # The routine rows are clean, so only the streak can fail the run.
        text, healthy = self.render(rows=[HEALTHY_ROW])
        self.assertIn(
            f"ATTENTION: memory sink: 5 consecutive add failures since "
            f"{stamp(50)}", text)
        self.assertFalse(healthy, text)

    def test_status_without_a_streak_stays_healthy_on_clean_rows(self):
        state.save(self.base, {"x": ok("alpha", 1)})
        text, healthy = self.render(rows=[HEALTHY_ROW])
        self.assertNotIn("consecutive add failures", text)
        self.assertTrue(healthy, text)

    def test_the_alert_names_cause_since_and_remedy_and_fires_once(self):
        def run():
            with mock.patch.object(alerts.status, "routine_rows",
                                   return_value=[HEALTHY_ROW]):
                return alerts.check(self.base, [A], now=NOW)

        [key] = run()
        self.assertRegex(key, r"^memory-adds:example-store-[0-9a-f]{6}$")
        self.assertEqual(run(), [])
        path = self.base / "state" / events.FILE_NAME
        [event] = [json.loads(line) for line in path.read_text().splitlines()]
        details = event["details"]
        self.assertEqual(details["key"], key)
        self.assertEqual(details["cause"], "memory_add_streak")
        self.assertEqual(details["since"], stamp(50))
        self.assertEqual(details["failures"], 5)
        self.assertEqual(details["routines"], ["alpha"])
        self.assertIn("consecutive add failures", event["title"])
        self.assertNotIn("/srv", json.dumps(event))
        self.assertTrue(details["remedy"])

    def test_the_alert_clears_when_an_add_succeeds(self):
        with mock.patch.object(alerts.status, "routine_rows",
                               return_value=[HEALTHY_ROW]):
            [key] = alerts.check(self.base, [A], now=NOW)
            state.save(self.base, {"x": ok("alpha", 1)})
            self.assertEqual(alerts.check(self.base, [A], now=NOW), [])
            saved = json.loads(
                (self.base / "state" / alerts.ALERT_FILE).read_text())
        self.assertNotIn(key, saved)


if __name__ == "__main__":
    unittest.main()
