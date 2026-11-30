"""Inbox 0.13.7: tags on task rows and the `tag` act (`#`).

The pure parts (`tasks.tags_of`, `tags_compact`, `parse_tag_input`,
`apply_tags`) run without Textual. The pilot tests drive the real app against
the fake command source of tests/inbox_fake_source.py (which applies a `tag`
op to its task list): the chips on the row, the Detail pane, the key offered
only when the source lists `tag`, the typed input, the pending mark until the
list catches up, a conflict, a retry, and a source that sends no `tags` at all.
Synthetic data only. Skipped (the pilot part) when Textual is not installed."""
import contextlib
import datetime as dt
import importlib.util
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import inbox_acts_support as support  # noqa: E402

from workspace_daemon.inbox import acts, items as itm, tasks  # noqa: E402
from workspace_daemon.inbox.models import from_v1  # noqa: E402

HAVE_TEXTUAL = importlib.util.find_spec("textual") is not None

if HAVE_TEXTUAL:
    from workspace_daemon.inbox import sources
    from workspace_daemon.inbox.actions import ActOutcome, LocalActions
    from workspace_daemon.inbox.app import (ACTS_OFF, TAG_TASK_ONLY,
                                            TASK_CONFLICT_TOAST,
                                            TASK_KEYS_TOAST, InboxApp)
    from workspace_daemon.inbox.screens import (HelpScreen, RowMenu,
                                                TagScreen)
    from workspace_daemon.inbox.store import InboxStore
    from workspace_daemon.inbox.widgets import (ITEM_PREFIX, Queue,
                                                task_detail)

SIZE = (150, 42)
DEFAULTS = {"poll_interval_s": 300.0, "theme": "dark", "bidi_mode": "logical"}
TAG_ACTS = support.TASK_ACTS + ["tag"]


def make_item(meta):
    return from_v1(itm.parse_item(support.task_item(1, **meta)))


class ParseTest(unittest.TestCase):
    def test_a_missing_or_odd_tags_key_is_no_tags(self):
        for meta in ({}, {"tags": None}, {"tags": "ops"}, {"tags": 5},
                     {"tags": {"a": 1}}, {"tags": []}):
            self.assertEqual(tasks.tags_of(make_item(meta)), [], meta)

    def test_tags_are_cleaned_deduped_and_capped(self):
        raw = ["ops", "#ops", "  a\tb  ", 7, None, "", "x\x1b[31my", "ops"]
        self.assertEqual(tasks.tags_of(make_item({"tags": raw})),
                         ["ops", "a b", "xy"])
        many = [f"t{n}" for n in range(40)]
        self.assertEqual(len(tasks.tags_of(make_item({"tags": many}))),
                         tasks.TAGS_MAX)
        long = tasks.tags_of(make_item({"tags": ["a" * 200]}))[0]
        self.assertEqual(len(long), tasks.TAG_MAX)

    def test_a_tag_set_here_wins_over_the_source_ones(self):
        item = make_item({"tags": ["old"]})
        item.local_tags = ("new", "newer")
        self.assertEqual(tasks.tags_of(item), ["new", "newer"])
        item.local_tags = ()
        self.assertEqual(tasks.tags_of(item), [])

    def test_the_compact_line_fits_and_counts_the_rest(self):
        tags = ["alpha", "beta", "gamma", "delta"]
        self.assertEqual(tasks.tags_compact(tags, 60),
                         "#alpha #beta #gamma #delta")
        self.assertEqual(tasks.tags_compact(tags, 17), "#alpha #beta +2")
        self.assertEqual(tasks.tags_compact(tags, 10), "#alpha +3")
        self.assertEqual(tasks.tags_compact(tags, 4), "+4")   # no chip fits: the count
        self.assertEqual(tasks.tags_compact(tags, 2), "+4")
        self.assertEqual(tasks.tags_compact(tags, 1), "")
        self.assertEqual(tasks.tags_compact([], 40), "")
        self.assertEqual(tasks.tags_compact(tags, 0), "")
        cut = tasks.tags_compact(["x" * 40], 40)
        self.assertEqual(cut, "#" + "x" * (tasks.TAG_SHOW - 1) + "…")

    def test_input_forms(self):
        parse = tasks.parse_tag_input
        self.assertEqual(parse("+foo -bar"), (["foo"], ["bar"], None))
        self.assertEqual(parse("foo +Bar  #baz -#qux"),
                         (["foo", "bar", "baz"], ["qux"], None))
        self.assertEqual(parse("+a +a -b -b"), (["a"], ["b"], None))
        self.assertEqual(parse("  -only-remove "), ([], ["only-remove"], None))
        self.assertEqual(parse("a-1 9z"), (["a-1", "9z"], [], None))

    def test_input_refusals(self):
        parse = tasks.parse_tag_input
        for text in ("", "   ", None, "+", "-", "#", "+ foo", "+-x", "+foo_bar",
                     "+a,b", "+a.b", "--x", "+a​b", "+é", "-foo +foo",
                     "+" + "a" * 65,
                     " ".join(f"+t{n}" for n in range(11)),
                     " ".join(f"-t{n}" for n in range(11))):
            add, remove, problem = parse(text)
            self.assertEqual((add, remove), (None, None), text)
            self.assertTrue(problem, text)
        self.assertEqual(parse("+" + "a" * 64)[2], None)
        self.assertEqual(parse(" ".join(f"+t{n}" for n in range(10)))[2], None)

    def test_apply_matches_the_source_rule(self):
        self.assertEqual(tasks.apply_tags(["a", "b"], ["c", "a"], ["b"]),
                         ["a", "c"])
        self.assertEqual(tasks.apply_tags([], ["x"], ["nope"]), ["x"])
        self.assertEqual(tasks.apply_tags(["a"], [], ["a"]), [])

    def test_the_act_is_known_to_settings_and_the_wire_format(self):
        self.assertIn("tag", acts.ACT_SETTINGS)
        self.assertIn("tag", itm.ACT_NAMES)
        self.assertIn("tag", acts.EVENT_ACTS)
        self.assertNotIn("tag", acts.INVERSE)

    def test_a_source_may_list_tag_in_inbox_yaml(self):
        from workspace_daemon.inbox import settings
        problems = []
        self.assertEqual(settings._check_acts(
            ["close", "drop", "due", "tag"], "acts", problems),
            ["close", "drop", "due", "tag"])
        self.assertEqual(problems, [])
        settings._check_acts(["tags"], "acts", problems)
        self.assertIn("unknown act", problems[0])

    def pending_tag(self, pending, op_id, add=(), remove=(), item="task:1",
                    action="tag"):
        entry = {"op_id": op_id, "id": item, "action": action,
                 "queued_at": time.time(),
                 "request": {"op_id": op_id, "action": action, "id": item,
                             "args": {"add": list(add),
                                      "remove": list(remove)}}}
        pending.add(entry)

    def lists(self, pending):
        return {r["op_id"]: (r["request"]["args"]["add"],
                             r["request"]["args"]["remove"])
                for r in pending.all() if r["action"] == "tag"}

    def test_a_newer_tag_op_trims_an_older_pending_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            pending = acts.PendingOps(tmp)
            self.pending_tag(pending, "o1", add=["foo", "keep"], remove=["old"])
            self.pending_tag(pending, "o2", add=["old"], remove=["foo"])
            self.assertEqual(self.lists(pending), {
                "o1": (["keep"], []), "o2": (["old"], ["foo"])})
            self.pending_tag(pending, "o3", remove=["keep"])
            self.assertEqual(set(self.lists(pending)), {"o2", "o3"})  # o1 empty
            self.assertEqual(pending.all()[0]["op_id"], "o2")         # same ids

    def test_trimming_leaves_other_tasks_and_other_acts_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            pending = acts.PendingOps(tmp)
            self.pending_tag(pending, "o1", add=["foo"], item="task:2")
            self.pending_tag(pending, "o2", add=["foo"], item="task:3")
            self.pending_tag(pending, "o3", remove=["foo"], item="task:1")
            self.assertEqual(set(self.lists(pending)), {"o1", "o2", "o3"})
            self.assertEqual(self.lists(pending)["o1"], (["foo"], []))
            row = {"op_id": "o4", "id": "task:1", "action": "due",
                   "queued_at": time.time(), "request": {"args": {"date": None}}}
            pending.add(row)
            self.pending_tag(pending, "o5", add=["foo"], item="task:1")
            self.assertNotIn("o3", self.lists(pending))   # trimmed to nothing
            self.assertEqual(self.lists(pending)["o5"], (["foo"], []))
            self.assertEqual(self.lists(pending)["o1"], (["foo"], []))
            self.assertIn("o4", {r["op_id"] for r in pending.all()})   # the due

    def test_a_pending_tag_op_is_never_replaced_by_a_newer_op(self):
        with tempfile.TemporaryDirectory() as tmp:
            pending = acts.PendingOps(tmp)
            tag = {"op_id": "o1", "request": {}, "id": "task:1",
                   "action": "tag", "queued_at": time.time()}
            due = {"op_id": "o2", "request": {}, "id": "task:1",
                   "action": "due", "queued_at": time.time()}
            tag2 = {"op_id": "o3", "request": {}, "id": "task:1",
                    "action": "tag", "queued_at": time.time()}
            for entry in (tag, due, tag2):
                pending.add(entry)
            self.assertEqual({r["op_id"] for r in pending.all()},
                             {"o1", "o2", "o3"})
            close = {"op_id": "o4", "request": {}, "id": "task:1",
                     "action": "close", "queued_at": time.time()}
            pending.add(close)               # a close drops the stale due only
            self.assertEqual({r["op_id"] for r in pending.all()},
                             {"o1", "o3", "o4"})


def rows():
    return [
        support.task_item(1, due="2030-01-08", people=["Ann Example"],
                          tags=["ops", "q1-plan"]),
        support.task_item(2, due="2030-01-10"),                 # no tags key
        support.task_item(3, due="2030-01-12", tags=[]),
        support.task_item(4, "decision",
                          tags=["alpha", "beta", "gamma", "delta", "epsilon",
                                "zeta"] + [f"filler-{n}" for n in range(14)]),
        support.task_item(5, tags=["zeta-very-long-tag-name-here"]),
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


def toasts(app):
    return [n.message for n in app._notifications]


async def go(pilot, app, key):
    q = app.query_one("#queue", Queue)
    q.highlighted = q.get_option_index(ITEM_PREFIX + key)
    assert await wait_for(pilot, lambda: app.current_key == key), key


async def type_text(pilot, text):
    for ch in text:
        await pilot.press({" ": "space", "#": "number_sign", "+": "plus",
                           "-": "minus"}.get(ch, ch))


def row_text(app, key):
    q = app.query_one("#queue", Queue)
    return q.get_option_at_index(
        q.get_option_index(ITEM_PREFIX + key)).prompt.plain


@unittest.skipUnless(HAVE_TEXTUAL, "Textual not installed")
class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.src = support.FakeSource()
        self.src.set_items(rows())
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.store = InboxStore(self.base)
        self.addCleanup(self.src.cleanup)
        self.addCleanup(self.tmp.cleanup)

    def actions(self, acts_list=None):
        cfg = support.acts_cfg(self.src, name="tasks",
                               acts=TAG_ACTS if acts_list is None
                               else acts_list)
        return LocalActions(self.store, base_dir=self.base, acts=cfg)

    def app(self, actions=None, undo_s=0.15, size_view="tasks"):
        return InboxApp(FromSource(self.src), self.store,
                        actions or self.actions(),
                        settings=dict(DEFAULTS), undo_s=undo_s, leave_s=0,
                        stream_delay=0, view=size_view,
                        today=lambda: dt.date(2030, 1, 10))

    @contextlib.asynccontextmanager
    async def session(self, app):
        async with app.run_test(size=SIZE) as pilot:
            yield pilot
            await wait_for(pilot, lambda: not app.running
                           and not app._inverse_running, tries=400)

    async def tag(self, pilot, app, text):
        await pilot.press("number_sign")
        self.assertTrue(await wait_for(
            pilot, lambda: isinstance(app.screen, TagScreen)))
        await type_text(pilot, text)
        await pilot.press("enter")

    def tags_of_source(self, n=1):
        return next(i for i in self.src.items()
                    if i["id"] == f"task:{n}")["meta"].get("tags")


class RenderTest(Base):
    async def test_the_row_shows_chips_and_a_row_without_tags_is_unchanged(self):
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            one = row_text(app, "task:1")
            self.assertIn("Ann", one)
            self.assertIn("#ops #q1-plan", one)
            first, second = one.split("\n")[:2]
            self.assertNotIn("#", first)          # the title line is untouched
            self.assertIn("#ops", second)
            for key in ("task:2", "task:3"):
                self.assertNotIn("#", row_text(app, key))

    async def test_many_and_long_tags_are_cut_with_a_count(self):
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            text = row_text(app, "task:4").split("\n")[1]
            self.assertIn("#alpha", text)
            self.assertRegex(text, r"\+\d+")
            long = row_text(app, "task:5").split("\n")[1]
            self.assertIn("#zeta-very-long-…", long)     # cut at 16 characters
            self.assertNotIn("zeta-very-long-tag-name-here", long)

    async def test_the_detail_pane_lists_every_tag_and_has_no_line_without(self):
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            today = dt.date(2030, 1, 10)
            full = task_detail(next(i for i in app.all_rows
                                    if i.key == "task:4"),
                               app.pal, 60, False, today).plain
            self.assertIn("Tags      #alpha #beta #gamma #delta #epsilon "
                          "#zeta #filler-0", full)
            self.assertIn("#filler-13", full)               # all of them
            none = task_detail(next(i for i in app.all_rows
                                    if i.key == "task:2"),
                               app.pal, 60, False, today).plain
            self.assertNotIn("Tags", none)     # no line, as before 0.13.7

    async def test_a_source_that_never_sends_tags_has_no_chips_and_no_error(self):
        plain = [support.task_item(n, due="2030-01-1%d" % n) for n in (1, 2)]
        self.src.set_items(plain)
        app = self.app(actions=self.actions(acts_list=support.TASK_ACTS))
        async with self.session(app) as pilot:
            await settle(pilot, app)
            self.assertNotIn("#", row_text(app, "task:1"))
            self.assertNotIn("#", row_text(app, "task:2"))
            self.assertEqual(self.src.requests(), [])


class OfferedTest(Base):
    async def test_the_key_the_footer_and_the_menu_when_the_source_lists_tag(self):
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            self.assertIn(("#", "tags"), app.hints())
            entries = {e.key: e for e in app.row_menu_entries()}
            self.assertIn("#", entries)
            self.assertEqual(entries["#"].label, "Tags…")
            self.assertIn("Edit tags…", entries["#"].titles)
            await pilot.press("enter")
            self.assertTrue(await wait_for(
                pilot, lambda: isinstance(app.screen, RowMenu)))
            await pilot.press("number_sign")           # the menu runs the key
            self.assertTrue(await wait_for(
                pilot, lambda: isinstance(app.screen, TagScreen)))

    async def test_not_offered_and_only_says_so_without_the_tag_act(self):
        app = self.app(actions=self.actions(acts_list=support.TASK_ACTS))
        async with self.session(app) as pilot:
            await settle(pilot, app)
            self.assertNotIn("#", {k for k, _l in app.hints()})
            self.assertNotIn("#", {e.key for e in app.row_menu_entries()})
            await pilot.press("number_sign")
            self.assertTrue(await wait_for(pilot, lambda: any(
                "does not list the tag act" in t for t in toasts(app))))
            self.assertNotIsInstance(app.screen, TagScreen)
            self.assertEqual(self.src.requests(), [])

    async def test_a_source_with_no_acts_says_acts_off(self):
        app = self.app(actions=self.actions(acts_list=[]))
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await pilot.press("number_sign")
            self.assertTrue(await wait_for(
                pilot, lambda: ACTS_OFF in toasts(app)))
            self.assertEqual(self.src.requests(), [])

    async def test_on_a_row_that_is_not_a_task_it_says_so(self):
        self.src.set_items(rows() + [{
            "v": 1, "id": "slack:1", "source": "slack", "section": "urgent",
            "urgency": "urgent", "sender": "Ann", "where": "#x", "gist": "hi",
            "ts": 1893492000.0, "link": None, "thread": [], "draft": None,
            "actions": ["reply"], "meta": {}}])
        app = self.app(size_view="inbox")
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await go(pilot, app, "slack:1")
            await pilot.press("number_sign")
            self.assertTrue(await wait_for(
                pilot, lambda: TAG_TASK_ONLY in toasts(app)))
            self.assertNotIn("#", {k for k, _l in app.hints()})

    async def test_the_help_and_the_other_task_keys_toast_mention_it(self):
        self.assertIn("# tags", TASK_KEYS_TOAST)
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await pilot.press("question_mark")
            self.assertTrue(await wait_for(
                pilot, lambda: isinstance(app.screen, HelpScreen)))
            body = app.screen.query_one("#help-body").render().plain
            self.assertIn("tags: type +foo to add", body)
            self.assertIn("acts: [close, drop, due, tag]", body)

    async def test_the_key_is_not_taken_from_another_binding(self):
        keys = [b.key for b in InboxApp.BINDINGS]
        self.assertEqual(keys.count("number_sign"), 1)


class SendTest(Base):
    async def test_typed_input_sends_add_and_remove_and_shows_the_tags(self):
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await self.tag(pilot, app, "+Foo -ops bar")
            self.assertTrue(await wait_for(pilot, self.src.requests))
            (req,) = self.src.requests()
            self.assertEqual((req["action"], req["id"], req["args"]),
                             ("tag", "task:1",
                              {"add": ["foo", "bar"], "remove": ["ops"]}))
            self.assertEqual(req["meta"]["kind"], "task")
            self.assertTrue(await wait_for(pilot, lambda: any(
                r["status"] == "synced" for r in app.audit)))
            self.assertEqual(self.tags_of_source(), ["q1-plan", "foo", "bar"])
            self.assertEqual(self.src.applied()[0]["action"], "tag")

    async def test_the_pending_mark_shows_at_once_and_goes_after_a_fresh_list(self):
        self.src.configure("ok", sleep=0.6)
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await self.tag(pilot, app, "+new -ops")
            self.assertTrue(await wait_for(pilot, lambda: app.running))
            self.assertIn("task:1", app._tag_marks)
            second = row_text(app, "task:1").split("\n")[1]
            self.assertIn("#q1-plan #new", second)
            self.assertNotIn("#ops", second)
            row = next(i for i in app.all_rows if i.key == "task:1")
            self.assertEqual(row.local_tags, ("q1-plan", "new"))
            today = dt.date(2030, 1, 10)
            self.assertTrue(row.tags_syncing)
            self.assertIn("(syncing)",
                          task_detail(row, app.pal, 60, False, today).plain)
            app.poll(manual=True)                # the old list arrives first
            self.assertTrue(await wait_for(pilot, lambda: not app.polling))
            self.assertIn("#new", row_text(app, "task:1"))
            self.assertTrue(await wait_for(pilot, lambda: not app.running))
            row = next(i for i in app.all_rows if i.key == "task:1")
            self.assertFalse(row.tags_syncing)   # taken: the note is gone
            self.assertNotIn("(syncing)", task_detail(
                row, app.pal, 60, False, today).plain)
            app.poll(manual=True)                # a list after the ok
            self.assertTrue(await wait_for(
                pilot, lambda: not app.polling and app._tag_marks == {}))
            self.assertIn("#q1-plan #new", row_text(app, "task:1"))
            row = next(i for i in app.all_rows if i.key == "task:1")
            self.assertIsNone(row.local_tags)
            self.assertFalse(row.tags_syncing)

    async def test_removing_every_tag_shows_none(self):
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await self.tag(pilot, app, "-ops -q1-plan")
            self.assertTrue(await wait_for(pilot, self.src.requests))
            self.assertEqual(self.src.requests()[0]["args"],
                             {"add": [], "remove": ["ops", "q1-plan"]})
            self.assertTrue(await wait_for(pilot, lambda: any(
                r["status"] == "synced" for r in app.audit)))
            self.assertEqual(self.tags_of_source(), [])
            app.poll(manual=True)
            self.assertTrue(await wait_for(
                pilot, lambda: not app.polling and app._tag_marks == {}))
            self.assertNotIn("#", row_text(app, "task:1"))

    async def test_bad_input_keeps_the_input_open_and_sends_nothing(self):
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await pilot.press("number_sign")
            await wait_for(pilot, lambda: isinstance(app.screen, TagScreen))
            for text in ("", "+a_b", "-x +x"):
                await type_text(pilot, text)
                await pilot.press("enter")
                await pilot.pause()
                self.assertIsInstance(app.screen, TagScreen)
                hint = str(app.screen.query_one("#note-hint").render())
                self.assertNotIn("enter send", hint)
                field = app.screen.query_one("#note-input")
                field.value = ""
            await pilot.press("escape")
            self.assertTrue(await wait_for(
                pilot, lambda: not isinstance(app.screen, TagScreen)))
            self.assertEqual(self.src.requests(), [])
            self.assertEqual(app._tag_marks, {})

    async def test_the_screen_shows_the_current_tags(self):
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await pilot.press("number_sign")
            await wait_for(pilot, lambda: isinstance(app.screen, TagScreen))
            self.assertIn("now: #ops #q1-plan",
                          str(app.screen.query_one("#note-hint").render()))
            await pilot.press("escape")
            await wait_for(pilot, lambda: not isinstance(app.screen, TagScreen))
            await go(pilot, app, "task:2")
            await pilot.press("number_sign")
            await wait_for(pilot, lambda: isinstance(app.screen, TagScreen))
            self.assertIn("now: no tags",
                          str(app.screen.query_one("#note-hint").render()))
            await pilot.press("escape")

    async def test_esc_cancels(self):
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await pilot.press("number_sign")
            await wait_for(pilot, lambda: isinstance(app.screen, TagScreen))
            await type_text(pilot, "+foo")
            await pilot.press("escape")
            self.assertTrue(await wait_for(
                pilot, lambda: not isinstance(app.screen, TagScreen)))
            self.assertIn("Cancelled. Nothing sent.", toasts(app))
            self.assertEqual(self.src.requests(), [])

    async def test_undo_inside_the_window_sends_nothing_and_takes_the_tags_back(self):
        app = self.app(undo_s=5)
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await self.tag(pilot, app, "+foo")
            self.assertTrue(await wait_for(pilot, lambda: app.pending))
            self.assertIn("#foo", row_text(app, "task:1"))
            await pilot.press("u")
            self.assertTrue(await wait_for(pilot, lambda: not app.pending))
            self.assertEqual(app._tag_marks, {})
            self.assertNotIn("#foo", row_text(app, "task:1"))
            self.assertEqual(self.src.requests(), [])

    async def test_a_second_act_on_the_row_waits_for_the_first(self):
        app = self.app(undo_s=5)
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await self.tag(pilot, app, "+foo")
            self.assertTrue(await wait_for(pilot, lambda: app.pending))
            await pilot.press("number_sign")
            self.assertTrue(await wait_for(pilot, lambda: any(
                "already in progress" in t for t in toasts(app))))
            self.assertNotIsInstance(app.screen, TagScreen)
            await pilot.press("u")

    async def test_a_conflict_takes_the_shown_tags_back(self):
        self.src.configure("conflict")
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await self.tag(pilot, app, "+foo -ops")
            self.assertTrue(await wait_for(pilot, lambda: any(
                r["status"] == "conflict" for r in app.audit)))
            self.assertTrue(await wait_for(
                pilot, lambda: app._tag_marks == {}))
            self.assertIn("#ops", row_text(app, "task:1"))
            self.assertNotIn("#foo", row_text(app, "task:1"))
            self.assertIn(TASK_CONFLICT_TOAST, toasts(app))

    async def test_a_failure_keeps_the_tags_for_a_retry_then_settles(self):
        self.src.configure("fail")
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await self.tag(pilot, app, "+foo")
            self.assertTrue(await wait_for(pilot, lambda: app.act_pending == 1))
            self.assertIn("task:1", app._tag_marks)
            app.poll(manual=True)                # the list still has none
            self.assertTrue(await wait_for(pilot, lambda: not app.polling))
            self.assertIn("#foo", row_text(app, "task:1"))
            self.src.configure("ok")
            with mock.patch.object(acts, "RETRY_EVERY_S", 0):
                app.poll(manual=True)
                self.assertTrue(await wait_for(
                    pilot, lambda: app.act_pending == 0 and not app.polling
                    and app._tag_marks == {}))
            self.assertEqual(self.tags_of_source(), ["ops", "q1-plan", "foo"])

    async def test_a_late_retry_cannot_bring_back_a_tag_a_newer_op_removed(self):
        self.src.configure("fail")
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await self.tag(pilot, app, "+foo")                # op1: kept
            self.assertTrue(await wait_for(pilot, lambda: app.act_pending == 1))
            self.src.configure("ok")
            await go(pilot, app, "task:1")
            await self.tag(pilot, app, "-foo")                # op2: ok
            self.assertTrue(await wait_for(pilot, lambda: any(
                r["action"] == "tag" and r["args"]["remove"] == ["foo"]
                for r in self.src.requests())))
            self.assertTrue(await wait_for(pilot, lambda: not app.running))
            sent = len(self.src.requests())
            with mock.patch.object(acts, "RETRY_EVERY_S", 0):
                app.poll(manual=True)
                self.assertTrue(await wait_for(
                    pilot, lambda: app.act_pending == 0 and not app.polling))
            self.assertEqual(len(self.src.requests()), sent)   # op1 is gone
            self.assertEqual(self.tags_of_source(), ["ops", "q1-plan"])

    async def test_the_mirror_case_a_late_remove_cannot_drop_a_tag_added_since(self):
        self.src.configure("fail")
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await self.tag(pilot, app, "-ops")                # op1: kept
            self.assertTrue(await wait_for(pilot, lambda: app.act_pending == 1))
            self.src.configure("ok")
            await go(pilot, app, "task:1")
            await self.tag(pilot, app, "+ops +new")           # op2: ok
            self.assertTrue(await wait_for(pilot, lambda: not app.running
                                           and len(self.src.requests()) == 2))
            with mock.patch.object(acts, "RETRY_EVERY_S", 0):
                app.poll(manual=True)
                self.assertTrue(await wait_for(
                    pilot, lambda: app.act_pending == 0 and not app.polling))
            self.assertEqual(len(self.src.requests()), 2)
            self.assertEqual(self.tags_of_source(), ["ops", "q1-plan", "new"])

    async def test_a_retry_of_an_older_op_does_not_settle_a_newer_mark(self):
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            row = next(i for i in app.all_rows if i.key == "task:1")
            newer = object()
            app._set_tag_mark(row, ["x"], newer)
            app._tag_marks["task:1"]["op_id"] = "B"
            ok = ActOutcome(acts.OK, "ok", "A", 0, False)
            conflict = ActOutcome(acts.CONFLICT, "no", "A", 0, False)
            older = {"id": "task:1", "action": "tag", "op_id": "A"}
            app._tag_retried(older, ok)
            app._tag_retried(older, conflict)
            mark = app._tag_marks["task:1"]
            self.assertIsNone(mark["settled_at"])             # still waiting
            app._tag_retried({**older, "op_id": "B"}, ok)
            self.assertIsNotNone(app._tag_marks["task:1"]["settled_at"])
            app._tag_retried({**older, "op_id": "B"}, conflict)
            self.assertEqual(app._tag_marks, {})

    async def test_a_pending_tag_survives_a_later_due_move(self):
        self.src.configure("fail")
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await self.tag(pilot, app, "+foo")
            self.assertTrue(await wait_for(pilot, lambda: app.act_pending == 1))
            self.src.configure("ok")
            await go(pilot, app, "task:1")
            await pilot.press("s")
            await wait_for(pilot, lambda: not app.running and not app.pending)
            await pilot.press("1")                       # a newer due op
            self.assertTrue(await wait_for(
                pilot, lambda: any(r["action"] == "due"
                                   for r in self.src.requests())))
            self.assertEqual(
                [e["action"] for e in app.actions._pending_ops.all()],
                ["tag"])                  # the tag op is still waiting
            with mock.patch.object(acts, "RETRY_EVERY_S", 0):
                app.poll(manual=True)
                self.assertTrue(await wait_for(
                    pilot, lambda: app.act_pending == 0 and not app.polling))
            self.assertEqual(self.tags_of_source(), ["ops", "q1-plan", "foo"])

    async def test_quitting_inside_the_window_cancels_the_tag_op(self):
        app = self.app(undo_s=5)
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await self.tag(pilot, app, "+foo")
            self.assertTrue(await wait_for(pilot, lambda: app.pending))
            with mock.patch.object(app, "exit"):
                await app.action_quit()
            self.assertEqual(self.src.requests(), [])
            self.assertEqual(app.actions.pending_count(), 0)

    async def test_the_ops_log_row_carries_the_args_and_has_no_inverse(self):
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await self.tag(pilot, app, "+foo")
            self.assertTrue(await wait_for(pilot, lambda: any(
                r["status"] == "synced" for r in app.audit)))
            (row,) = [r for r in app.actions.ops_rows()
                      if r["action"] == "tag"]
            self.assertEqual(row["args"], {"add": ["foo"], "remove": []})
            self.assertTrue(row["task"])
            self.assertIsNone(app.actions.invertible(row))


if __name__ == "__main__":
    unittest.main()
