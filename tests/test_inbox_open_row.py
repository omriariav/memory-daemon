"""Inbox 0.16.1: a key that acts on a row acts on the row the reader has
highlighted, never on another.

The bug: a Slack row's id ends in its newest message (`...:<thread>@<message>`),
so a poll that finds a new message gives the selected row a new id. The queue
could not find the id it kept and put the cursor on the FIRST row; `o` then
opened that row's thread. Now the cursor follows the conversation to its new
id; when a row is gone it stays at its place; and after such a move by a poll,
the first key that acts on a row (`o`, `d`, `a`, `x`, `n`, `E`, `X`, `T`, `m`)
only says so. No test here waits for a time: the hold ends with the reader's
next move or key.

Synthetic data only (invented ids, names and links)."""
import importlib.util
import time
import unittest
from unittest import mock

HAVE_TEXTUAL = importlib.util.find_spec("textual") is not None
if HAVE_TEXTUAL:
    from workspace_daemon.inbox import items as itm, sources
    from workspace_daemon.inbox.actions import FakeActions
    from workspace_daemon.inbox.app import InboxApp
    from workspace_daemon.inbox.screens import ChoicePicker, HelpScreen
    from workspace_daemon.inbox.store import InboxStore
    from workspace_daemon.inbox.widgets import ITEM_PREFIX, Queue

SIZE = (150, 42)
DEFAULTS = {"poll_interval_s": 300.0, "theme": "dark", "bidi_mode": "logical",
            "feed": {"window_h": 48.0, "rules": []}}
TOP, MID, BOTTOM = "Top Person", "Mid Person", "Bottom Person"


def row(rid, who, section="needs_reply", age_min=1, source="slack", meta=None,
        actions=("reply",)):
    return itm.make_item(
        id=rid, source=source, section=section,
        urgency="urgent" if section == "urgent" else "digest",
        sender=who, where="#example", gist=f"gist of {who}",
        ts=time.time() - 60 * age_min,
        link=f"https://example.com/{who.split()[0].lower()}/{rid}",
        thread=[], draft=None, actions=list(actions), meta=meta or {})


def slack(thread, message, who, section="needs_reply", age_min=1):
    return row(f"slack:C0EXAMPLE1:{thread}@{message}", who, section, age_min)


class Fixed:
    """A fetch() returning fixed results; `.set(rows)` swaps them."""

    def __init__(self, rows):
        self.set(rows)

    def set(self, rows):
        self.results = [sources.SourceResult("t", rows, False, None, None)]

    def __call__(self):
        return self.results


async def until(pilot, cond, tries=150, step=0.04):
    for _ in range(tries):
        if cond():
            await pilot.pause()
            return True
        await pilot.pause(step)
    return cond()


def make_app(rows, **kw):
    store = InboxStore(None)
    actions = FakeActions(store=store, draft_delay=0)
    fetch = Fixed(rows)
    app = InboxApp(fetch, store, actions, undo_s=5, leave_s=0, stream_delay=0,
                   settings=dict(DEFAULTS), **kw)
    return app, fetch, actions


def opened(actions):
    return [c[1] for c in actions.calls if c[0] == "open"]


def listed(app):
    q = app.query_one("#queue", Queue)
    return [o.id[len(ITEM_PREFIX):] for o in q.options
            if o.id and o.id.startswith(ITEM_PREFIX)]


def toasts(notify):
    return [str(c.args[0]) for c in notify.call_args_list]


@unittest.skipUnless(HAVE_TEXTUAL, "Textual not installed")
class Base(unittest.IsolatedAsyncioTestCase):
    def rows(self):
        return [slack("1.0", "1.5", TOP, "urgent", 1),
                slack("2.0", "2.5", MID, age_min=2),
                slack("3.0", "3.5", BOTTOM, age_min=3)]

    async def start(self, pilot, app):
        for _ in range(200):
            if app.polled_once:
                break
            await pilot.pause(0.02)
        await pilot.pause(0.25)

    async def select(self, pilot, app, who):
        for _ in range(8):
            if app.current is not None and app.current.who == who:
                return
            await pilot.press("j")
            await pilot.pause(0.1)
        self.fail(f"could not select {who}")

    async def poll(self, pilot, app, fetch, rows):
        """The reader's `r` (a poll): the list is the new rows when it is
        redrawn."""
        fetch.set(rows)
        await pilot.press("r")
        await self.landed(pilot, app, rows)

    async def landed(self, pilot, app, rows):
        self.assertTrue(await until(
            pilot, lambda: {i.key for i in app.items} == {r["id"] for r in rows}))
        await pilot.pause(0.2)

    async def acted(self, pilot, app, key):
        await pilot.press(key)
        await pilot.pause(0.3)


class FollowTest(Base):
    async def test_a_new_message_moves_the_row_and_the_cursor_follows(self):
        rows = self.rows()
        app, fetch, actions = make_app(rows)
        async with app.run_test(size=SIZE) as pilot:
            await self.start(pilot, app)
            await self.select(pilot, app, BOTTOM)
            # The new message makes the thread urgent: the row moves to the
            # top group under a new id. Without the follow the cursor also
            # lands on the first row, so what shows the follow is that no hold
            # is set (a cursor moved by a poll is held).
            newer = slack("3.0", "9.5", BOTTOM, "urgent", 0)
            first = slack("0.5", "0.6", TOP, "urgent", 5)
            await self.poll(pilot, app, fetch, [first, rows[1], newer])
            self.assertEqual(listed(app)[0], newer["id"])
            self.assertEqual(app.current_key, newer["id"])
            self.assertEqual(app._highlighted_key(), newer["id"])
            self.assertIsNone(app._jumped)           # followed: no hold
            await pilot.press("o")
            self.assertTrue(await until(pilot, lambda: opened(actions)))
            self.assertEqual(opened(actions), [newer["id"]])

    async def test_the_cursor_follows_into_another_place_in_the_list(self):
        rows = self.rows()
        app, fetch, actions = make_app(rows)
        async with app.run_test(size=SIZE) as pilot:
            await self.start(pilot, app)
            await self.select(pilot, app, BOTTOM)
            # Bottom's thread gets a new message and moves to the top group,
            # while the first row stays first: the cursor goes with the thread.
            newer = slack("3.0", "9.5", BOTTOM, "urgent", 0)
            top = slack("1.0", "1.5", TOP, "urgent", 9)
            await self.poll(pilot, app, fetch, [top, rows[1], newer])
            self.assertEqual(app.current.who, BOTTOM)
            self.assertEqual(app.current_key, newer["id"])
            self.assertIsNone(app._jumped)

    async def test_two_rows_with_the_same_stem_are_not_followed(self):
        rows = self.rows()
        app, fetch, actions = make_app(rows)
        async with app.run_test(size=SIZE) as pilot:
            await self.start(pilot, app)
            await self.select(pilot, app, BOTTOM)
            old = app.current_key
            a, b = slack("3.0", "8.5", "Twin One"), slack("3.0", "9.5", "Twin Two")
            await self.poll(pilot, app, fetch, [rows[0], rows[1], a, b])
            # A guess could be the wrong one: no follow, and the cursor is
            # held like any move by a poll.
            self.assertEqual(app._follow_key(old, app.visible()), old)
            self.assertEqual(app._jumped, app.current_key)

    async def test_a_gmail_thread_is_followed(self):
        rows = [row("gmail:T1@m1", "Mail One", "needs_reply", 3, "email",
                    actions=("reply",)),
                row("gmail:T2@m1", "Mail Two", "needs_reply", 2, "email")]
        app, fetch, actions = make_app(rows)
        async with app.run_test(size=SIZE) as pilot:
            await self.start(pilot, app)
            await self.select(pilot, app, "Mail One")
            newer = row("gmail:T1@m2", "Mail One", "needs_reply", 0, "email")
            await self.poll(pilot, app, fetch, [newer, rows[1]])
            self.assertEqual(app.current_key, newer["id"])
            self.assertIsNone(app._jumped)

    async def test_a_feed_row_is_followed_by_its_source_id(self):
        def ev(eid, n, who, sid="gcal:E1"):
            return row(f"events:{eid}", who, "fyi", n, "calendar",
                       meta={"source_id": sid, "routine": "cal", "kind": "update",
                             "title": f"Title {eid}"}, actions=("ack",))
        rows = [ev("a", 1, "Cal One", "gcal:E0"), ev("b", 2, "Cal Two"),
                ev("c", 3, "Cal Three", "gcal:E2")]
        app, fetch, actions = make_app(rows, view="feed")
        async with app.run_test(size=SIZE) as pilot:
            await self.start(pilot, app)
            await self.select(pilot, app, "Cal Two")
            # The Feed keeps one row per source_id, the newest event: a new
            # event replaces the row under a new id, at the top.
            newer = ev("d", 0, "Cal Two")
            await self.poll(pilot, app, fetch, [rows[0], newer, rows[2]])
            self.assertEqual(app.current_key, "events:d")
            self.assertIsNone(app._jumped)

    async def test_two_feed_rows_with_one_source_id_are_not_followed(self):
        def ev(eid, n, who, sid):
            return row(f"events:{eid}", who, "fyi", n, "calendar",
                       meta={"source_id": sid, "routine": "cal", "kind": "update",
                             "title": f"Title {eid}"}, actions=("ack",))
        rows = [ev("a", 1, "Cal One", "gcal:E0"), ev("b", 2, "Cal Two", "gcal:E1")]
        app, fetch, actions = make_app(rows, view="feed")
        async with app.run_test(size=SIZE) as pilot:
            await self.start(pilot, app)
            await self.select(pilot, app, "Cal Two")
            new = [ev("c", 0, "Twin One", "gcal:E1"), ev("d", 1, "Twin Two", "gcal:E1")]
            await self.poll(pilot, app, fetch, [rows[0]] + new)
            self.assertEqual(app._follow_key("events:b", app.visible()), "events:b")
            self.assertEqual(app._jumped, app.current_key)

    def test_only_a_conversation_id_has_a_stem(self):
        if not HAVE_TEXTUAL:
            self.skipTest("Textual not installed")
        stem = InboxApp._thread_stem
        self.assertEqual(stem("slack:C0EXAMPLE1:1.0@9.5"), "slack:C0EXAMPLE1:1.0")
        self.assertEqual(stem("slack:C0EXAMPLE1:1.0@2.5"),
                         stem("slack:C0EXAMPLE1:1.0@9.5"))
        self.assertNotEqual(stem("slack:C0EXAMPLE1:1.0@2.5"),
                            stem("slack:C0EXAMPLE1:2.0@2.5"))
        self.assertEqual(stem("gmail:T1@m2"), "gmail:T1")
        self.assertEqual(stem("gmail:T1:followup-open@m2"),
                         "gmail:T1:followup-open")
        self.assertNotEqual(stem("gmail:T1@m2"), stem("gmail:T1:followup-open@m2"))
        self.assertEqual(stem("gchat:S1@m2"), "gchat:S1")
        for key in ("t:1@x", "events:abc", "cal:x@example.com", "", None):
            self.assertIsNone(stem(key), key)

    async def test_a_non_conversation_row_is_not_followed(self):
        rows = [row("t:1", "Plain One", "needs_reply", 1),
                row("t:2", "Plain Two", "needs_reply", 2)]
        app, fetch, actions = make_app(rows)
        async with app.run_test(size=SIZE) as pilot:
            await self.start(pilot, app)
            await self.select(pilot, app, "Plain Two")
            await self.poll(pilot, app, fetch, [row("t:3", "Plain Three", "needs_reply", 2),
                                                rows[0]])
            self.assertEqual(app._jumped, app.current_key)


class HoldTest(Base):
    async def test_a_dropped_row_holds_o_until_the_second_press(self):
        rows = self.rows()
        app, fetch, actions = make_app(rows)
        async with app.run_test(size=SIZE) as pilot:
            await self.start(pilot, app)
            await self.select(pilot, app, MID)
            at = listed(app).index(app.current_key)
            with mock.patch.object(app, "notify") as notify:
                await self.poll(pilot, app, fetch, [rows[0], rows[2]])
                now = listed(app)[min(at, 1)]
                # Not the first row: the one now at the dropped row's place,
                # and the reader is told.
                self.assertEqual(app.current_key, now)
                self.assertEqual(app._highlighted_key(), now)
                self.assertTrue(any(f"{MID} left the list; cursor on"
                                    in t for t in toasts(notify)), toasts(notify))
                await pilot.press("o")
                await pilot.pause(0.3)
                self.assertEqual(opened(actions), [])
                self.assertTrue(any("The list changed" in t and "Press again" in t
                                    for t in toasts(notify)), toasts(notify))
            await pilot.press("o")
            self.assertTrue(await until(pilot, lambda: opened(actions)))
            self.assertEqual(opened(actions), [now])

    async def test_d_right_after_the_move_marks_nothing(self):
        rows = self.rows()
        app, fetch, actions = make_app(rows)
        async with app.run_test(size=SIZE) as pilot:
            await self.start(pilot, app)
            await self.select(pilot, app, MID)
            await self.poll(pilot, app, fetch, [rows[0], rows[2]])
            await self.acted(pilot, app, "d")
            # The proven race: `d` used to run on the row the cursor landed on.
            self.assertEqual(app.pending, [])
            self.assertEqual({i.key for i in app.items},
                             {rows[0]["id"], rows[2]["id"]})
            await self.acted(pilot, app, "d")       # the second press acts
            self.assertEqual([p.item.who for p in app.pending], [BOTTOM])

    async def test_the_other_immediate_keys_are_held_too(self):
        rows = self.rows()
        for key in ("a", "n", "x", "E", "X", "T", "m"):
            app, fetch, actions = make_app(rows)
            async with app.run_test(size=SIZE) as pilot:
                await self.start(pilot, app)
                await self.select(pilot, app, MID)
                await self.poll(pilot, app, fetch, [rows[0], rows[2]])
                held = app._jumped
                self.assertIsNotNone(held, key)
                with mock.patch.object(app, "notify") as notify:
                    await pilot.press(key)
                    await pilot.pause(0.2)
                    self.assertTrue(any("The list changed" in t
                                        for t in toasts(notify)), key)
                self.assertIsNone(app._jumped, key)
                self.assertEqual(len(app.screen_stack), 1, key)
                self.assertEqual(app.pending, [], key)

    async def test_a_move_by_the_reader_lifts_the_hold(self):
        rows = self.rows()
        app, fetch, actions = make_app(rows)
        async with app.run_test(size=SIZE) as pilot:
            await self.start(pilot, app)
            await self.select(pilot, app, MID)
            await self.poll(pilot, app, fetch, [rows[0], rows[2]])
            self.assertIsNotNone(app._jumped)
            await pilot.press("k")          # his own choice
            self.assertIsNone(app._jumped)
            await pilot.press("o")
            self.assertTrue(await until(pilot, lambda: opened(actions)))
            self.assertEqual(opened(actions), [app.current_key])

    async def test_d_right_after_a_move_acts_on_the_row_moved_to(self):
        rows = self.rows()
        app, fetch, actions = make_app(rows)
        async with app.run_test(size=SIZE) as pilot:
            await self.start(pilot, app)
            first, second = listed(app)[:2]
            await pilot.press("j")
            await pilot.press("d")          # at once: no pause between
            await pilot.pause(0.3)
            self.assertEqual([p.item.key for p in app.pending], [second])
            self.assertNotEqual(second, first)

    async def test_o_right_after_a_move_opens_the_row_moved_to(self):
        rows = self.rows()
        app, fetch, actions = make_app(rows)
        async with app.run_test(size=SIZE) as pilot:
            await self.start(pilot, app)
            second = listed(app)[1]
            # The cursor moved but its message was not handled yet.
            app.query_one("#queue", Queue).action_cursor_down()
            app.action_open()
            self.assertTrue(await until(pilot, lambda: opened(actions)))
            self.assertEqual(opened(actions), [second])

    async def test_the_hold_survives_a_modal_open_during_the_move(self):
        rows = self.rows()
        app, fetch, actions = make_app(rows)
        async with app.run_test(size=SIZE) as pilot:
            await self.start(pilot, app)
            await self.select(pilot, app, MID)
            await pilot.press("question_mark")
            self.assertTrue(await until(
                pilot, lambda: isinstance(app.screen, HelpScreen)))
            fetch.set([rows[0], rows[2]])
            app.poll(manual=True)
            await self.landed(pilot, app, [rows[0], rows[2]])
            await pilot.pause(2.5)          # the reader is away for a while
            await pilot.press("escape")
            self.assertTrue(await until(pilot, lambda: len(app.screen_stack) == 1))
            self.assertIsNotNone(app._jumped)
            await pilot.press("o")
            await pilot.pause(0.3)
            self.assertEqual(opened(actions), [])
            await pilot.press("o")
            self.assertTrue(await until(pilot, lambda: opened(actions)))


class NoHoldTest(Base):
    async def test_a_filter_change_does_not_hold_o(self):
        rows = self.rows()
        app, fetch, actions = make_app(rows)
        async with app.run_test(size=SIZE) as pilot:
            await self.start(pilot, app)
            app.filter_text = "bottom"      # the first row is filtered out
            app.redraw()
            await pilot.pause(0.2)
            self.assertEqual(app.current.who, BOTTOM)
            self.assertIsNone(app._jumped)
            await pilot.press("o")
            self.assertTrue(await until(pilot, lambda: opened(actions)))
            self.assertEqual(opened(actions), [rows[2]["id"]])

    async def test_hiding_resolved_alerts_with_r_does_not_hold(self):
        rows = [row("t:1", "Alert One", "urgent", 1, "alert", actions=("ack",)),
                row("t:2", "Alert Two", "fyi", 2, "alert", actions=("ack",),
                    meta={"resolved": True}),
                row("t:3", "Cal Three", "fyi", 3, "calendar", actions=("ack",))]
        app, fetch, actions = make_app(rows)
        async with app.run_test(size=SIZE) as pilot:
            await self.start(pilot, app)
            await pilot.press("R")                    # show the resolved one
            await pilot.press("4")                    # the Feed
            self.assertTrue(await until(
                pilot, lambda: "t:2" in [r.key for r in app.query_one("#queue", Queue).rows]))
            await self.select(pilot, app, "Alert Two")
            await pilot.press("R")                    # hide it again
            self.assertTrue(await until(
                pilot, lambda: "t:2" not in [r.key for r in app.visible()]))
            await pilot.pause(0.2)
            self.assertNotEqual(app.current_key, "t:2")
            self.assertIsNone(app._jumped)

    async def test_muting_a_feed_row_does_not_hold(self):
        def ev(n, kind, who):
            return row(f"t:{n}", who, "fyi", n, "calendar", actions=("ack",),
                       meta={"routine": "cal", "kind": kind, "title": f"T{n}"})
        rows = [ev(1, "rsvp", "Cal One"), ev(2, "update", "Cal Two")]
        app, fetch, actions = make_app(rows, view="feed")
        async with app.run_test(size=SIZE) as pilot:
            await self.start(pilot, app)
            await self.select(pilot, app, "Cal One")
            await pilot.press("x")
            self.assertTrue(await until(
                pilot, lambda: isinstance(app.screen, ChoicePicker)))
            await pilot.press("1")                    # this kind from cal
            self.assertTrue(await until(
                pilot, lambda: isinstance(app.screen, ChoicePicker)))
            await pilot.press("1")                    # for 1 day
            self.assertTrue(await until(
                pilot, lambda: len(app.screen_stack) == 1))
            self.assertEqual([r.key for r in app.visible()], ["t:2"])
            self.assertIsNone(app._jumped)


if __name__ == "__main__":
    unittest.main()
