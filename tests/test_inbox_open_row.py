"""Inbox 0.16.1: `o` opens the row the reader has highlighted, never another.

The bug: a Slack row's id ends in its newest message (`...:<thread>@<message>`),
so a poll that finds a new message gives the selected row a new id. The queue
could not find the id it kept and put the cursor on the FIRST row; `o` then
opened that row's thread. Now the cursor follows the thread to its new id, stays
at its place when a row is gone, and `o` waits for a second press when the
cursor moved by itself.

Synthetic data only (invented ids, names and links)."""
import importlib.util
import time
import unittest

HAVE_TEXTUAL = importlib.util.find_spec("textual") is not None
if HAVE_TEXTUAL:
    from workspace_daemon.inbox import items as itm, sources
    from workspace_daemon.inbox.actions import FakeActions
    from workspace_daemon.inbox.app import InboxApp
    from workspace_daemon.inbox.store import InboxStore
    from workspace_daemon.inbox.widgets import ITEM_PREFIX, Queue

SIZE = (150, 42)
DEFAULTS = {"poll_interval_s": 300.0, "theme": "dark", "bidi_mode": "logical"}
TOP, MID, BOTTOM = "Top Person", "Mid Person", "Bottom Person"


def row(thread, message, who, section="needs_reply"):
    return itm.make_item(
        id=f"slack:C0EXAMPLE1:{thread}@{message}", source="slack",
        section=section, urgency="urgent" if section == "urgent" else "digest",
        sender=who, where="#example", gist=f"gist of {who}", ts=time.time() - 60,
        link=f"https://example.com/{who.split()[0].lower()}/{message}",
        thread=[], draft=None, actions=["reply"], meta={})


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


def make_app(rows):
    store = InboxStore(None)
    actions = FakeActions(store=store, draft_delay=0)
    fetch = Fixed(rows)
    app = InboxApp(fetch, store, actions, undo_s=0.15, leave_s=0,
                   stream_delay=0, settings=dict(DEFAULTS))
    return app, fetch, actions


def opened(actions):
    return [c[1] for c in actions.calls if c[0] == "open"]


def listed(app):
    q = app.query_one("#queue", Queue)
    return [o.id[len(ITEM_PREFIX):] for o in q.options
            if o.id and o.id.startswith(ITEM_PREFIX)]


@unittest.skipUnless(HAVE_TEXTUAL, "Textual not installed")
class OpenRowTest(unittest.IsolatedAsyncioTestCase):
    def rows(self):
        return [row("1.0", "1.5", TOP, "urgent"), row("2.0", "2.5", MID),
                row("3.0", "3.5", BOTTOM)]

    async def start(self, pilot, app):
        for _ in range(200):
            if app.polled_once:
                break
            await pilot.pause(0.02)
        await pilot.pause(0.25)

    async def select(self, pilot, app, who):
        for _ in range(6):
            if app.current is not None and app.current.who == who:
                return
            await pilot.press("j")
            await pilot.pause(0.1)
        self.fail(f"could not select {who}")

    async def refresh(self, pilot, app, fetch, rows):
        fetch.set(rows)
        await pilot.press("r")
        self.assertTrue(await until(
            pilot, lambda: app.current_key not in (None,)
            and {i.key for i in app.items} == {r["id"] for r in rows}))
        await pilot.pause(0.2)

    async def test_a_new_message_in_the_selected_thread_keeps_the_cursor(self):
        rows = self.rows()
        app, fetch, actions = make_app(rows)
        async with app.run_test(size=SIZE) as pilot:
            await self.start(pilot, app)
            await self.select(pilot, app, BOTTOM)
            newer = row("3.0", "9.5", BOTTOM)
            await self.refresh(pilot, app, fetch, [rows[0], rows[1], newer])
            # The cursor followed the thread to its new id; it did not jump
            # to the first row.
            self.assertEqual(app.current.who, BOTTOM)
            self.assertEqual(app.current_key, newer["id"])
            self.assertEqual(app._highlighted_key(), newer["id"])
            await pilot.press("o")
            self.assertTrue(await until(pilot, lambda: opened(actions)))
            self.assertEqual(opened(actions), [newer["id"]])

    async def test_a_dropped_row_leaves_the_cursor_at_its_place_and_o_waits(self):
        rows = self.rows()
        app, fetch, actions = make_app(rows)
        async with app.run_test(size=SIZE) as pilot:
            await self.start(pilot, app)
            await self.select(pilot, app, MID)
            await self.refresh(pilot, app, fetch, [rows[0], rows[2]])
            # Not the first row: the one now at the dropped row's place.
            self.assertEqual(app.current.who, BOTTOM)
            self.assertEqual(app._highlighted_key(), app.current_key)
            # The cursor moved by itself: the first `o` opens nothing.
            await pilot.press("o")
            await pilot.pause(0.3)
            self.assertEqual(opened(actions), [])
            # A second press (the reader has seen the row) opens it.
            await pilot.press("o")
            self.assertTrue(await until(pilot, lambda: opened(actions)))
            self.assertEqual(opened(actions), [rows[2]["id"]])

    async def test_a_move_by_the_reader_lifts_the_wait(self):
        rows = self.rows()
        app, fetch, actions = make_app(rows)
        async with app.run_test(size=SIZE) as pilot:
            await self.start(pilot, app)
            await self.select(pilot, app, MID)
            await self.refresh(pilot, app, fetch, [rows[0], rows[2]])
            # The reader moves to the other row: that is his own choice.
            await pilot.press("k")
            await pilot.pause(0.2)
            self.assertEqual(app.current.who, TOP)
            await pilot.press("o")
            self.assertTrue(await until(pilot, lambda: opened(actions)))
            self.assertEqual(opened(actions), [rows[0]["id"]])

    async def test_o_right_after_a_move_opens_the_row_moved_to(self):
        rows = self.rows()
        app, fetch, actions = make_app(rows)
        async with app.run_test(size=SIZE) as pilot:
            await self.start(pilot, app)
            self.assertEqual(app.current.who, TOP)
            # The cursor moved but its message was not handled yet: the app's
            # selection is stale.
            q = app.query_one("#queue", Queue)
            second = listed(app)[1]
            q.action_cursor_down()
            self.assertEqual(app.current.who, TOP)
            app.action_open()
            self.assertTrue(await until(pilot, lambda: opened(actions)))
            self.assertEqual(opened(actions), [second])

    async def test_a_filter_change_does_not_hold_o(self):
        rows = self.rows()
        app, fetch, actions = make_app(rows)
        async with app.run_test(size=SIZE) as pilot:
            await self.start(pilot, app)
            app.filter_text = "bottom"      # the first row is filtered out
            app.redraw()
            await pilot.pause(0.2)
            self.assertEqual(app.current.who, BOTTOM)
            await pilot.press("o")
            self.assertTrue(await until(pilot, lambda: opened(actions)))
            self.assertEqual(opened(actions), [rows[2]["id"]])


class ThreadStemTest(unittest.TestCase):
    @unittest.skipUnless(HAVE_TEXTUAL, "Textual not installed")
    def test_only_a_slack_id_with_a_message_part_has_a_stem(self):
        stem = InboxApp._thread_stem
        self.assertEqual(stem("slack:C0EXAMPLE1:1.0@9.5"), "slack:C0EXAMPLE1:1.0")
        self.assertEqual(stem("slack:C0EXAMPLE1:1.0@2.5"), stem("slack:C0EXAMPLE1:1.0@9.5"))
        self.assertNotEqual(stem("slack:C0EXAMPLE1:1.0@2.5"), stem("slack:C0EXAMPLE1:2.0@2.5"))
        for key in ("slack:C0EXAMPLE1:1.0", "gmail:abc", "cal:x@example.com", "", None):
            self.assertIsNone(stem(key), key)


if __name__ == "__main__":
    unittest.main()
