"""Pilot tests for the staged Tasks view (`tasks: {layout: stages}`): the
groups and their order, the work rows (stage cell, agent chip, closed rows),
agents folded into their task row in view 3 only, the `f` workstream picker
and its saved choice, the two numbers on the tab, the detail pane, a closed
row that takes no write keys, the midnight rollover, and the date layout
left as it was. A fake command source lists the items. Synthetic data only.
Skipped when Textual is not installed. Every wait polls a condition."""
import contextlib
import datetime as dt
import importlib.util
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import inbox_acts_support as support  # noqa: E402

HAVE_TEXTUAL = importlib.util.find_spec("textual") is not None

if HAVE_TEXTUAL:
    from workspace_daemon.inbox import items as itm, settings, sources, views
    from workspace_daemon.inbox.actions import LocalActions
    from workspace_daemon.inbox.app import CLOSED_ROW_TOAST, InboxApp
    from workspace_daemon.inbox.screens import ChoicePicker
    from workspace_daemon.inbox.store import InboxStore
    from workspace_daemon.inbox.widgets import (ITEM_PREFIX, Queue,
                                                task_detail)

SIZE = (150, 42)
DEFAULTS = {"poll_interval_s": 300.0, "theme": "dark", "bidi_mode": "logical"}
STAGES_ON = dict(DEFAULTS, tasks={"layout": "stages", "workstreams": [],
                                  "stall_min": 30})
TODAY = dt.date(2030, 1, 10)       # a Thursday
CLOSED_AT = time.mktime(dt.datetime(2030, 1, 10, 9, 12).timetuple())


def day(offset):
    return (TODAY + dt.timedelta(days=offset)).isoformat()


def agent_item(n, section="fyi", source_key=None, **meta):
    """A synthetic agent row (v1 dict) of a command source."""
    base = {"kind": "agent", "bucket": "working" if section == "fyi"
            else "needs_you"}
    if source_key:
        base["source_key"] = source_key
    base.update(meta)
    return {"v": 1, "id": f"ag:{n}", "source": "other", "section": section,
            "urgency": "urgent" if section == "urgent" else "digest",
            "sender": f"helper-{n}", "where": "agents", "gist": f"agent {n}",
            "ts": 1893492000.0 + n, "link": None, "thread": [], "draft": None,
            "actions": [], "meta": base}


def rows():
    return [
        support.task_item(1, due=day(-2), tags=["alpha"]),         # MINE, late
        support.task_item(2, "decision", tags=["alpha", "beta"]),   # decide
        support.task_item(3, tags=["beta"], due=day(2)),            # delegated
        support.task_item(4, tags=["alpha"], people=["Ann Example"]),
        support.task_item(5, waiting_on="Bo Sample", date="2030-01-04"),
        support.task_item(6, closed_on=day(0), closed_at=CLOSED_AT,
                          outcome="Shipped it"),
        support.task_item(8, due=day(0)),
        agent_item(3, source_key="task:3", live_state="working",
                   step="reading page 4", display="Researcher-1",
                   role="researcher", model="sonnet", state_at=1893492000.0),
        agent_item(4, source_key="task:4", state="completed", bucket="needs_you",
                   output="3 findings, 1 open question", display="Analyst-3",
                   role="analyst", model="opus", effort="high"),
        agent_item(7, "urgent", live_state="blocked", blocked_kind="permission",
                   display="Watcher", step="waiting on a prompt"),
    ]


class FromSource:
    def __init__(self, src, name="tasks"):
        self.src, self.name = src, name

    def __call__(self):
        found = [itm.parse_item(r) for r in self.src.items()]
        return [sources.SourceResult(self.name, found, False, None, None)]


async def wait_for(pilot, cond, tries=200, step=0.03):
    for _ in range(tries):
        try:
            ok = cond()
        except Exception:
            ok = False
        if ok:
            await pilot.pause()
            return True
        await pilot.pause(step)
    return cond()


async def settle(pilot, app):
    await wait_for(pilot, lambda: app.polled_once and app.current_key
                   is not None)


def keys_of(app):
    return [i.key for i in app.visible()]


def titles_of(app):
    return [g.title for g in app.view_groups()]


async def go(pilot, app, key):
    q = app.query_one("#queue", Queue)
    q.highlighted = q.get_option_index(ITEM_PREFIX + key)
    assert await wait_for(pilot, lambda: app.current_key == key), key


def row_text(app, key):
    q = app.query_one("#queue", Queue)
    return q.get_option_at_index(q.get_option_index(
        ITEM_PREFIX + key)).prompt.plain


def toasts(app):
    return [n.message for n in app._notifications]


@unittest.skipUnless(HAVE_TEXTUAL, "Textual not installed")
class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.src = support.FakeSource()
        self.src.set_items(rows())
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.store = InboxStore(self.base)
        self.today = TODAY
        self.addCleanup(self.src.cleanup)
        self.addCleanup(self.tmp.cleanup)

    def actions(self):
        cfg = support.acts_cfg(self.src, name="tasks", acts=support.TASK_ACTS)
        return LocalActions(self.store, base_dir=self.base, acts=cfg)

    def app(self, view="tasks", settings_=None, store=None, **kw):
        return InboxApp(FromSource(self.src), store or self.store,
                        self.actions(), settings=dict(settings_ or STAGES_ON),
                        undo_s=0.15, leave_s=0, stream_delay=0, view=view,
                        today=lambda: self.today, **kw)

    @contextlib.asynccontextmanager
    async def session(self, app):
        async with app.run_test(size=SIZE) as pilot:
            yield pilot
            await wait_for(pilot, lambda: not app.running
                           and not app._inverse_running, tries=400)

    def header(self, app):
        return app.query_one("#hdr").render_header(app, app.pal, 150).plain


class LayoutTest(Base):
    async def test_groups_and_order(self):
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            self.assertEqual(titles_of(app), [
                "NEEDS ME", "MINE", "DELEGATED", "WAITING ON OTHERS",
                "DONE TODAY"])
            self.assertEqual(keys_of(app), [
                "ag:7", "task:4", "task:2",        # needs me
                "task:1", "task:8",                # mine
                "task:3",                          # delegated
                "task:5",                          # waiting
                "task:6"])                         # done today
            self.assertEqual(app.query_one("#left").border_title, "Tasks")

    async def test_empty_stages_are_hidden(self):
        self.src.set_items([support.task_item(1, due=day(1))])
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            self.assertEqual(titles_of(app), ["MINE"])

    async def test_the_tab_shows_both_counts(self):
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            # ag:7, task:4 and task:2 need me; task:1 (late) and task:8
            # (today) are due; the closed row counts as neither
            self.assertIn("3 Tasks 3 · 2 due", self.header(app))
            counts = app.view_counts()
            self.assertEqual((counts["tasks"], counts["tasks_due"]), (3, 2))

    async def test_a_zero_needs_me_count_still_shows_the_due_count(self):
        self.src.set_items([support.task_item(1, due=day(-1))])
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            self.assertIn("3 Tasks 0 · 1 due", self.header(app))

    async def test_nothing_due_and_nothing_needed_shows_no_count(self):
        self.src.set_items([support.task_item(1)])
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            self.assertIn("3 Tasks", self.header(app))
            self.assertNotIn("due", self.header(app))

    async def test_row_text(self):
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            blocked = row_text(app, "ag:7")
            self.assertIn("Watcher", blocked)
            self.assertIn("blocked: permission", blocked)
            self.assertIn("waiting on a prompt", blocked)
            signoff = row_text(app, "task:4")
            self.assertIn("sign off", signoff)
            self.assertIn("▶ Analyst-3 · analyst · completed", signoff)
            self.assertIn('"3 fin', signoff)       # the chip is cut to fit
            self.assertIn("Ann", signoff)
            self.assertIn("#alpha", signoff)
            self.assertIn("◇", row_text(app, "task:2"))
            self.assertIn("decide", row_text(app, "task:2"))
            self.assertIn("2d late", row_text(app, "task:1"))
            delegated = row_text(app, "task:3")
            self.assertIn("▶ Researcher-1 · researcher · working", delegated)
            self.assertIn("Sat", delegated)
            self.assertIn("waiting", row_text(app, "task:5"))
            closed = row_text(app, "task:6")
            self.assertIn("✓", closed)
            self.assertIn("closed 09:12", closed)

    async def test_a_folded_agent_is_in_the_agents_view_not_twice_in_tasks(self):
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            self.assertNotIn("ag:3", keys_of(app))
            self.assertNotIn("ag:4", keys_of(app))
            agents = [i.key for i in views.view_rows(app._views["agents"])]
            for key in ("ag:3", "ag:4", "ag:7"):
                self.assertIn(key, agents)
            # the lone blocked agent waits for me: it is in the Inbox as well
            inbox = [i.key for i in views.view_rows(app._views["inbox"])]
            self.assertIn("ag:7", inbox)
            self.assertNotIn("ag:3", inbox)

    async def test_selecting_a_lone_agent_row_shows_its_thread(self):
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await go(pilot, app, "ag:7")
            self.assertEqual(app.query_one("#thread").border_title, "Thread")

    async def test_the_detail_pane_of_a_task_with_an_agent(self):
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await go(pilot, app, "task:4")
            self.assertEqual(app.query_one("#thread").border_title, "Detail")
            work = app.work_by_key["task:4"]
            text = task_detail(app.current, app.pal, 70, False, TODAY,
                               work=work, now=time.time()).plain
            for want in ("NEEDS ME · sign off", "Analyst-3 · analyst",
                         "opus high", "3 findings, 1 open question"):
                self.assertIn(want, text)
            self.assertIn("Output", text)
            self.assertNotIn("Closed", text)
            self.assertNotIn("Waiting on", text)

    async def test_the_detail_pane_parts_hide_when_empty(self):
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await go(pilot, app, "task:1")
            text = task_detail(app.current, app.pal, 70, False, TODAY,
                               work=app.work_by_key["task:1"]).plain
            self.assertIn("MINE · 2d late", text)
            for absent in ("Agent", "Output", "Waiting on", "Closed", "Model"):
                self.assertNotIn(absent, text)
            await go(pilot, app, "task:5")
            text = task_detail(app.current, app.pal, 70, False, TODAY,
                               work=app.work_by_key["task:5"]).plain
            self.assertIn("Waiting on Bo Sample", text)
            await go(pilot, app, "task:6")
            text = task_detail(app.current, app.pal, 70, False, TODAY,
                               work=app.work_by_key["task:6"]).plain
            self.assertIn("Closed", text)
            self.assertIn("2030-01-10 09:12", text)
            self.assertIn("Shipped it", text)

    async def test_the_detail_card_without_a_work_row_is_as_before(self):
        item = itm.parse_item(support.task_item(1))
        from workspace_daemon.inbox.models import from_v1
        text = task_detail(from_v1(item), {"muted": "white", "urgent": "red",
                                           "primary": "blue", "link": "blue"},
                           60, False, TODAY).plain
        for absent in ("Stage", "Agent", "Closed"):
            self.assertNotIn(absent, text)


class DatesLayoutTest(Base):
    """The date layout stays, and is the default."""

    async def check(self, settings_):
        app = self.app(settings_=settings_)
        async with self.session(app) as pilot:
            await settle(pilot, app)
            self.assertEqual(titles_of(app), [
                "OVERDUE", "DUE TODAY", "THIS WEEK", "DECIDE", "NO DATE"])
            ks = keys_of(app)
            self.assertNotIn("task:6", ks)      # a closed row has no section
            self.assertFalse([k for k in ks if k.startswith("ag:")])
            self.assertIn("3 Tasks 2", self.header(app))
            self.assertNotIn("due", self.header(app))
            self.assertFalse(app.works)

    async def test_the_default_is_dates(self):
        await self.check(DEFAULTS)

    async def test_dates_can_be_set_explicitly(self):
        await self.check(dict(DEFAULTS, tasks={"layout": "dates"}))

    async def test_f_still_cycles_the_sources_there(self):
        app = self.app(settings_=DEFAULTS)
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await pilot.press("f")
            await pilot.pause()
            self.assertNotIsInstance(app.screen, ChoicePicker)

    async def test_settings_validate_and_default(self):
        self.assertEqual(settings.validate({})["tasks"]["layout"], "dates")
        got = settings.validate({"tasks": {"layout": "stages"}})["tasks"]
        self.assertEqual(got["layout"], "stages")


class WorkstreamTest(Base):
    async def open_picker(self, pilot, app):
        await pilot.press("f")
        assert await wait_for(pilot, lambda: isinstance(app.screen,
                                                        ChoicePicker))

    async def test_the_picker_lists_all_and_the_tags_with_counts(self):
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await self.open_picker(pilot, app)
            got = [(c["id"], c["label"], c["detail"])
                   for c in app.screen.choices]
            self.assertEqual(got[0][1], "All")
            self.assertEqual(got[1:], [("alpha", "#alpha", "3 rows"),
                                       ("beta", "#beta", "2 rows")])
            await pilot.press("escape")

    async def test_choosing_a_tag_filters_saves_and_esc_clears(self):
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await self.open_picker(pilot, app)
            await pilot.press("3")                  # All, #alpha, #beta
            assert await wait_for(pilot, lambda: app.workstream == "beta")
            self.assertEqual(keys_of(app), ["task:2", "task:3"])
            self.assertIn("[#beta]", app.query_one("#left").border_title)
            self.assertEqual(self.store.workstream(), "beta")
            # the tab count does not follow the filter
            self.assertIn("3 Tasks 3 · 2 due", self.header(app))
            await pilot.press("escape")
            assert await wait_for(pilot, lambda: app.workstream is None)
            self.assertEqual(len(keys_of(app)), 8)
            self.assertIsNone(self.store.workstream())

    async def test_all_clears_the_filter(self):
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await self.open_picker(pilot, app)
            await pilot.press("2")
            assert await wait_for(pilot, lambda: app.workstream == "alpha")
            await self.open_picker(pilot, app)
            await pilot.press("1")
            assert await wait_for(pilot, lambda: app.workstream is None)
            self.assertIsNone(self.store.workstream())

    async def test_a_joined_agent_follows_its_task_and_a_lone_one_does_not(self):
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await self.open_picker(pilot, app)
            await pilot.press("2")
            assert await wait_for(pilot, lambda: app.workstream == "alpha")
            ks = keys_of(app)
            self.assertEqual(ks, ["task:4", "task:2", "task:1"])
            self.assertNotIn("ag:7", ks)

    async def test_the_choice_is_restored_next_session(self):
        self.store.set_workstream("beta")
        again = InboxStore(self.base)
        app = self.app(store=again)
        async with self.session(app) as pilot:
            await settle(pilot, app)
            self.assertEqual(app.workstream, "beta")
            self.assertEqual(keys_of(app), ["task:2", "task:3"])

    async def test_a_saved_tag_nobody_has_shows_no_matches_and_esc_clears(self):
        self.store.set_workstream("gone")
        app = self.app(store=InboxStore(self.base))
        async with self.session(app) as pilot:
            await settle(pilot, app)
            self.assertEqual(keys_of(app), [])
            self.assertIn("#gone", str(app.query_one("#zero").render()))
            await pilot.press("escape")
            assert await wait_for(pilot, lambda: app.workstream is None)
            self.assertEqual(len(keys_of(app)), 8)

    async def test_no_tags_says_so(self):
        self.src.set_items([support.task_item(1)])
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await pilot.press("f")
            await pilot.pause()
            self.assertNotIsInstance(app.screen, ChoicePicker)
            self.assertIn("No tags on these rows", toasts(app))

    async def test_configured_workstreams_come_first(self):
        cfg = dict(STAGES_ON, tasks={"layout": "stages",
                                     "workstreams": ["beta"],
                                     "stall_min": 30})
        app = self.app(settings_=cfg)
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await self.open_picker(pilot, app)
            self.assertEqual([c["id"] for c in app.screen.choices],
                             ["", "beta", "alpha"])
            self.assertTrue(app.screen.choices[2]["detail"].endswith("other"))
            await pilot.press("escape")


class ClosedRowTest(Base):
    async def test_a_closed_row_refuses_the_write_keys(self):
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await go(pilot, app, "task:6")
            for key in ("d", "D", "x", "s", "number_sign"):
                await pilot.press(key)
                await pilot.pause()
                self.assertNotIsInstance(app.screen, ChoicePicker)
            assert await wait_for(pilot, lambda: CLOSED_ROW_TOAST
                                  in toasts(app))
            self.assertEqual(self.src.requests(), [])
            shown = [k for k, _ in app.hints()]
            for gone in ("d", "s", "#"):
                self.assertNotIn(gone, shown)
            from workspace_daemon.inbox import rowmenu
            self.assertIn("Closed today", rowmenu.task_refusal(app, app.current))

    async def test_an_open_row_keeps_its_keys(self):
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await go(pilot, app, "task:1")
            shown = [k for k, _ in app.hints()]
            self.assertIn("d", shown)
            self.assertIn("s", shown)


class BadBucketTest(Base):
    """A card whose `meta.bucket` is a list read on every refresh."""

    async def check(self, settings_):
        self.src.set_items(rows() + [agent_item(9, source_key="task:1",
                                                bucket=["x"], state={"a": 1})])
        app = self.app(settings_=settings_)
        async with self.session(app) as pilot:
            await settle(pilot, app)
            self.assertTrue(app.polled_once)
            self.assertIn("task:1", keys_of(app))

    async def test_staged_layout(self):
        await self.check(STAGES_ON)

    async def test_date_layout(self):
        await self.check(DEFAULTS)


class DisplayNameTest(Base):
    async def test_the_date_layout_badge_uses_display(self):
        app = self.app(settings_=DEFAULTS)
        async with self.session(app) as pilot:
            await settle(pilot, app)
            self.assertIn("▶ Researcher-1", row_text(app, "task:3"))
            self.assertNotIn("helper-3", row_text(app, "task:3"))


class RenderedPaneTest(Base):
    async def test_the_pane_shows_the_agent_parts(self):
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await go(pilot, app, "task:4")
            assert await wait_for(pilot, lambda: "Analyst-3" in str(
                app.query_one("#thread-body").render()))
            shown = str(app.query_one("#thread-body").render())
            self.assertIn("NEEDS ME · sign off", shown)
            self.assertIn("3 findings", shown)


class MidnightTest(Base):
    async def test_a_row_closed_today_leaves_the_view_at_midnight(self):
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            self.assertIn("task:6", keys_of(app))
            self.today = TODAY + dt.timedelta(days=1)
            app.refilter()
            await pilot.pause()
            self.assertNotIn("task:6", keys_of(app))
            self.assertNotIn("DONE TODAY", titles_of(app))
            # the late row is one day later
            self.assertIn("3d late", row_text(app, "task:1"))
            self.assertIn("1d late", row_text(app, "task:8"))


if __name__ == "__main__":
    unittest.main()
