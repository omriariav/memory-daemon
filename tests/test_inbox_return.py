"""The `return` act (a one-line comment sent back to an agent, key `B`).

Two layers. The act layer (no Textual): `acts:` validation, the request, the
ops log that keeps no comment text, the pending file that never holds a
`return`, a refusal or a timeout that is not retried, no inverse. The pilot
layer (skipped when Textual is not installed): the prompt (required, one line,
esc), undo, quitting inside the undo window, routing to the joined agent row's
source, the `returning…` mark, and `B` hidden when the row is not
`returnable`. Fake command sources only; every comment here is invented text.
Every wait polls a condition.
"""
import contextlib
import datetime as dt
import importlib.util
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import inbox_acts_support as support  # noqa: E402

from workspace_daemon.inbox import acts, items as itm, settings  # noqa: E402
from workspace_daemon.inbox import rowmenu  # noqa: E402
from workspace_daemon.inbox.models import from_v1  # noqa: E402
from workspace_daemon.inbox.actions import LocalActions  # noqa: E402
from workspace_daemon.inbox.store import InboxStore  # noqa: E402

HAVE_TEXTUAL = importlib.util.find_spec("textual") is not None

if HAVE_TEXTUAL:
    from textual import events
    from workspace_daemon.inbox import sources
    from workspace_daemon.inbox.app import InboxApp, RETURN_NOT_NOW
    from workspace_daemon.inbox.screens import ReturnScreen
    from workspace_daemon.inbox.widgets import ITEM_PREFIX, Queue

SIZE = (150, 42)
COMMENT = "quokka marmalade seven"        # invented; must never be logged
TODAY = dt.date(2030, 1, 10)
DEFAULTS = {"poll_interval_s": 300.0, "theme": "dark", "bidi_mode": "logical"}
STAGES_ON = dict(DEFAULTS, tasks={"layout": "stages", "workstreams": [],
                                  "stall_min": 30})
CLOSED_AT = time.mktime(dt.datetime(2030, 1, 10, 9, 12).timetuple())


def agent_dict(n, source_key=None, section="fyi", **meta):
    """A synthetic agent row (v1 dict). Returnable by default."""
    base = {"kind": "agent", "bucket": "working", "live_state": "idle",
            "display": f"Analyst-{n}", "role": "analyst", "returnable": True}
    if source_key:
        base["source_key"] = source_key
    base.update(meta)
    return {"v": 1, "id": f"ag:{n}", "source": "other", "section": section,
            "urgency": "digest", "sender": f"helper-{n}", "where": "agents",
            "gist": f"agent {n}", "ts": 1893492000.0 + n, "link": None,
            "thread": [], "draft": None, "actions": [], "meta": base}


def agent_row(n, **kw):
    """The same row as an `Item`, for the act layer."""
    row = from_v1(itm.parse_item(agent_dict(n, **kw)))
    row.origin = "agents"
    return row


def everything_under(base):
    """The text of every file under `base`: nothing the inbox keeps may hold
    the comment."""
    out = []
    for path in sorted(Path(base).rglob("*")):
        if path.is_file():
            out.append(path.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(out)


class FakeEcho:
    """A command source script whose `act` refuses and echoes the comment back
    in its message (a careless source): the inbox must still not keep it."""

    def __init__(self, root):
        self.script = Path(root) / "echo_source.py"
        self.script.write_text(
            "import json, sys\n"
            "req = json.load(sys.stdin)\n"
            "note = (req.get('args') or {}).get('note', '')\n"
            "print(json.dumps({'ok': False, 'shadow': False, "
            "'conflict': False, 'message': 'cannot paste: ' + note}))\n")
        self.argv = [sys.executable, str(self.script)]


class FakeScript:
    """A command source script made of `code`, which reads the request as
    `req` and `note` (the comment) and may print and exit."""

    def __init__(self, root, name, code):
        self.script = Path(root) / name
        self.script.write_text(
            "import json, sys\n"
            "req = json.load(sys.stdin)\n"
            "note = (req.get('args') or {}).get('note', '')\n" + code)
        self.argv = [sys.executable, str(self.script)]


class ActLayerBase(unittest.TestCase):
    def setUp(self):
        self.src = support.FakeSource()
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.store = InboxStore(self.base)
        self.addCleanup(self.src.cleanup)
        self.addCleanup(self.tmp.cleanup)

    def actions(self, acts_list=("return",), name="agents", timeout_s=15.0):
        cfg = support.acts_cfg(self.src, name=name, acts=list(acts_list),
                               timeout_s=timeout_s)
        return LocalActions(self.store, base_dir=self.base, acts=cfg)

    def send(self, a, row=None, note=COMMENT):
        return a.send_act(row or agent_row(1), "return", {"note": note})

    def pending(self):
        return acts.PendingOps(self.base).all()


class ValidationTest(unittest.TestCase):
    def source(self, **extra):
        return {"sources": [dict({"name": "c", "type": "command",
                                  "argv": ["x"]}, **extra)]}

    def test_the_act_name_is_accepted_by_acts_validation(self):
        self.assertIn("return", acts.ACT_SETTINGS)
        out = settings.validate(self.source(acts=["return"]))["sources"][0]
        self.assertEqual(out["acts"], ["return"])
        out = settings.validate(
            self.source(acts=["close", "return"]))["sources"][0]
        self.assertEqual(out["acts"], ["close", "return"])

    def test_it_is_listed_once_and_nothing_near_it_is_accepted(self):
        for bad in (["return", "return"], ["returns"], ["Return"], ["back"]):
            with self.assertRaises(settings.SettingsError, msg=repr(bad)):
                settings.validate(self.source(acts=bad))

    def test_a_source_may_be_asked_for_it(self):
        self.assertIn("return", itm.ACT_NAMES)
        request = json.dumps({"v": 1, "action": "return", "id": "ag:1",
                              "meta": {}, "args": {"note": "hello"},
                              "op_id": "x"})
        self.assertEqual(itm.parse_act_request(request)["action"], "return")

    def test_the_key_b_is_reserved_so_an_action_cannot_take_it(self):
        self.assertIn("B", settings.RESERVED_KEYS)
        self.assertNotIn("B", settings.ACTION_KEY_CHOICES)


class ActLayerTest(ActLayerBase):
    def test_the_request_carries_the_comment_to_the_agents_source(self):
        a = self.actions()
        out = self.send(a)
        self.assertEqual(out.status, acts.OK)
        (req,) = self.src.requests()
        self.assertEqual((req["action"], req["id"], req["args"]),
                         ("return", "ag:1", {"note": COMMENT}))
        self.assertEqual(req["meta"]["kind"], "agent")

    def test_the_ops_log_has_no_comment_text(self):
        a = self.actions()
        self.send(a)
        (row,) = [r for r in a.ops_rows() if r["action"] == "return"]
        self.assertEqual(row["result"], acts.OK)
        self.assertEqual(row["args"], {"note_chars": len(COMMENT)})
        self.assertNotIn(COMMENT, json.dumps(row))
        self.assertNotIn("marmalade", everything_under(self.base))

    def test_log_args_keep_other_acts_as_they_were(self):
        self.assertEqual(acts.log_args("relay", {"note": "x"}), {"note": "x"})
        self.assertEqual(acts.log_args("return", {"note": "abc"}),
                         {"note_chars": 3})
        self.assertEqual(acts.log_args("return", {}), {"note_chars": 0})
        self.assertEqual(acts.log_args("return", None), {"note_chars": 0})

    def test_it_is_never_written_to_the_pending_file_not_even_during_the_call(
            self):
        a = self.actions()
        with mock.patch.object(acts.PendingOps, "add",
                               side_effect=AssertionError("kept")):
            out = self.send(a)
        self.assertEqual(out.status, acts.OK)
        self.assertEqual(self.pending(), [])
        # the same patch does trip a retryable act: the guard is real
        b = self.actions(acts_list=("relay",))
        with mock.patch.object(acts.PendingOps, "add",
                               side_effect=AssertionError("kept")):
            with self.assertRaises(AssertionError):
                b.send_act(agent_row(1), "relay", {"note": "x"})

    def test_a_failed_op_is_not_left_in_the_pending_file(self):
        a = self.actions()
        want = {"fail": acts.FAILED, "badjson": acts.UNKNOWN,
                "exit": acts.UNKNOWN}
        for mode in ("fail", "badjson", "exit"):
            self.src.configure(mode)
            out = self.send(a)
            self.assertEqual(out.status, want[mode], mode)
            self.assertEqual(self.pending(), [], mode)
            self.assertEqual(a.pending_count(), 0, mode)
        self.assertNotIn("marmalade", everything_under(self.base))
        results = [r["result"] for r in a.ops_rows()]
        # newest first: the refusal came first, then the two unreadable
        self.assertEqual(results, ["unknown", "unknown", "failed"])

    def test_a_timeout_is_a_failure_that_is_not_retried(self):
        self.src.configure("ok", sleep=3)
        a = self.actions(timeout_s=0.5)
        out = self.send(a)
        self.assertEqual(out.status, acts.UNKNOWN)
        self.assertIn("timed out", out.message)
        self.assertEqual(self.pending(), [])
        self.assertEqual(a.retry_pending(now=time.time() + 10 ** 6).results, [])

    def test_a_conflict_is_reported_as_one_and_not_kept(self):
        self.src.configure("conflict")
        a = self.actions()
        out = self.send(a)
        self.assertEqual(out.status, acts.CONFLICT)
        self.assertEqual(self.pending(), [])

    def test_a_source_that_echoes_the_comment_does_not_get_it_logged(self):
        echo = FakeEcho(self.tmp.name)
        cfg = {"agents": {"argv": echo.argv, "timeout_s": 15.0,
                          "acts": ["return"]}}
        a = LocalActions(self.store, base_dir=self.base, acts=cfg)
        out = self.send(a)
        self.assertEqual(out.status, acts.FAILED)
        self.assertNotIn("marmalade", out.message)
        self.assertIn("cannot paste", out.message)
        self.assertNotIn("marmalade", everything_under(self.base).replace(
            echo.script.read_text(), ""))

    def source_of(self, code, name="s.py"):
        script = FakeScript(self.tmp.name, name, code)
        cfg = {"agents": {"argv": script.argv, "timeout_s": 15.0,
                          "acts": ["return"]}}
        return LocalActions(self.store, base_dir=self.base, acts=cfg)

    def assertNoLeak(self, note, *texts):
        """No 8-character window of `note` is in any of `texts`, nor in the
        files under the state directory (the script itself is excluded)."""
        files = everything_under(self.base)
        for text in texts + (files,):
            for i in range(max(1, len(note) - 7)):
                self.assertNotIn(note[i:i + 8], text)

    def test_a_stderr_echo_cut_at_its_start_is_not_kept(self):
        note = "please rerun the smoke tests on the staging box"
        a = self.source_of(
            "sys.stderr.write('Traceback ' + 'x' * 300 + ' ValueError: ' "
            "+ repr(note))\nsys.exit(1)\n")
        out = self.send(a, note=note)
        self.assertEqual(out.status, acts.UNKNOWN)
        self.assertEqual(out.message, "exit 1")        # only the fixed class
        (row,) = a.ops_rows()
        self.assertEqual((row["result"], row["message"]),
                         ("unknown", "exit 1"))
        self.assertNoLeak(note, out.message, json.dumps(row))

    def test_a_json_escaped_echo_in_a_refusal_is_withheld(self):
        note = "שלום עולם, בדקו שוב את הבדיקות"
        a = self.source_of(
            "print(json.dumps({'ok': False, 'shadow': False, "
            "'conflict': False, 'message': 'cannot paste: ' + "
            "json.dumps(note)}))\n")
        out = self.send(a, note=note)
        self.assertEqual(out.status, acts.FAILED)
        self.assertEqual(out.message, acts.WITHHELD)
        (row,) = a.ops_rows()
        self.assertEqual(row["message"], acts.WITHHELD)
        self.assertNotIn("\\u05", json.dumps(row))
        self.assertNoLeak(note, out.message, json.dumps(row))

    def test_a_one_letter_comment_does_not_mangle_a_reason(self):
        a = self.source_of(
            "print(json.dumps({'ok': False, 'shadow': False, "
            "'conflict': False, 'message': 'agent is working'}))\n")
        out = self.send(a, note="a")
        self.assertEqual(out.status, acts.FAILED)
        self.assertNotIn("…gent", out.message)           # not `…gent is working`
        self.assertEqual(out.message, acts.WITHHELD)
        (row,) = a.ops_rows()
        self.assertEqual(row["message"], acts.WITHHELD)
        # a reason that holds none of the comment is kept as it is
        out = self.send(a, note="zzzzzzzzzz")
        self.assertEqual(out.message, "agent is working")

    def test_scrub_and_leaks(self):
        args = {"note": "quokka marmalade seven"}
        self.assertEqual(acts.scrub("x: quokka marmalade seven", args), "x: …")
        self.assertEqual(acts.scrub("x: kka marmal", args), acts.WITHHELD)
        self.assertEqual(acts.scrub("agent is working", args),
                         "agent is working")
        self.assertEqual(acts.scrub("anything", {}), "anything")
        self.assertEqual(acts.scrub("anything", {"note": "   "}), "anything")

    def test_the_ops_log_keeps_no_meta_for_it(self):
        a = self.actions()
        self.send(a)
        (row,) = a.ops_rows()
        self.assertEqual(row["meta"], {})
        self.assertNotIn("Analyst", json.dumps(row))      # the agent's name
        # other acts still log their meta
        b = self.actions(acts_list=("relay",))
        b.send_act(agent_row(1), "relay", {"note": "x"})
        relay = [r for r in b.ops_rows() if r["action"] == "relay"][0]
        self.assertEqual(relay["meta"]["kind"], "agent")

    def test_quitting_never_queues_it(self):
        a = self.actions()
        self.assertFalse(a.queue_act(agent_row(1), "return",
                                     {"note": COMMENT}))
        self.assertEqual(self.pending(), [])
        self.assertEqual(a.ops_rows(), [])
        # a retryable act is queued the same way, so the refusal is specific
        b = self.actions(acts_list=("relay",))
        self.assertTrue(b.queue_act(agent_row(1), "relay", {"note": "x"}))

    def test_a_return_found_in_the_pending_file_is_dropped_unsent(self):
        a = self.actions()
        request = acts.build_request("op-planted", "return", "ag:1", {}, 1.0,
                                     {"note": COMMENT})
        acts.PendingOps(self.base).add({
            "op_id": "op-planted", "request": request, "source": "agents",
            "action": "return", "id": "ag:1", "who": "w", "where": "x",
            "queued_at": time.time(), "last_try": 0, "tries": 0,
            "message": ""})
        self.assertEqual(len(self.pending()), 1)
        report = a.retry_pending(now=time.time() + acts.RETRY_EVERY_S + 1)
        self.assertEqual(report.results, [])
        self.assertEqual(self.src.requests(), [])        # nothing was sent
        self.assertEqual(self.pending(), [])

    def test_it_has_no_inverse(self):
        self.assertNotIn("return", acts.INVERSE)
        a = self.actions()
        self.send(a)
        (row,) = a.ops_rows()
        self.assertIsNone(a.invertible(row))
        out = a.send_inverse(row)
        self.assertEqual(out.status, "unavailable")
        self.assertEqual(len(self.src.requests()), 1)    # nothing was sent

    def test_a_source_that_does_not_list_it_is_not_called(self):
        a = self.actions(acts_list=("close",))
        out = self.send(a)
        self.assertEqual(out.status, "unavailable")
        self.assertEqual(self.src.requests(), [])


class UnknownOutcomeTest(ActLayerBase):
    """A parsed `ok` false reply with `"outcome": "unknown"` is the same result
    as a timeout (UNKNOWN); every other reply is as before (a refusal)."""

    def source_of(self, code, name="u.py"):
        script = FakeScript(self.tmp.name, name, code)
        cfg = {"agents": {"argv": script.argv, "timeout_s": 15.0,
                          "acts": ["return", "relay"]}}
        return LocalActions(self.store, base_dir=self.base, acts=cfg)

    def reply(self, message="x", note=COMMENT, **fields):
        """Send a return to a source that answers `{"ok": false, ...}` with
        `message` plus `fields`."""
        doc = dict({"ok": False, "shadow": False, "conflict": False,
                    "message": message}, **fields)
        a = self.source_of("print(%r)\n" % json.dumps(doc))
        return a, self.send(a, note=note)

    # the fake source script sits in `self.base` too and holds the reply it
    # prints, so the leak checks read only the state directory

    def assertNothingKept(self, a):
        self.assertEqual(self.pending(), [])
        self.assertEqual(a.pending_count(), 0)
        self.assertEqual(a.retry_pending(now=time.time() + 10 ** 6).results,
                         [])

    def test_the_old_reply_shape_is_still_a_refusal(self):
        a, out = self.reply(message="agent is working")
        self.assertEqual((out.status, out.message),
                         (acts.FAILED, "agent is working"))
        self.assertNothingKept(a)
        (row,) = a.ops_rows()
        self.assertEqual(row["result"], "failed")

    def test_outcome_unknown_is_the_unknown_result_and_nothing_is_kept(self):
        a, out = self.reply(message="may have sent: check the pane",
                            outcome="unknown")
        self.assertEqual(out.status, acts.UNKNOWN)
        self.assertNothingKept(a)
        (row,) = a.ops_rows()
        self.assertEqual((row["result"], row["args"]),
                         ("unknown", {"note_chars": len(COMMENT)}))
        self.assertNotIn("marmalade", everything_under(self.base / "state"))

    def test_each_safe_message_is_shown_as_it_is(self):
        self.assertEqual(len(acts.UNKNOWN_SAFE_MESSAGES), 3)
        self.assertEqual(set(acts.UNKNOWN_SAFE_MESSAGES), {
            "pasted, NOT sent: check the pane",
            "enter unsure: check the pane",
            "may have sent: check the pane"})
        for n, msg in enumerate(acts.UNKNOWN_SAFE_MESSAGES):
            a, out = self.reply(message=msg, outcome="unknown")
            self.assertEqual((out.status, out.message),
                             (acts.UNKNOWN, msg), msg)
            self.assertEqual(a.ops_rows()[0]["message"], msg)
            self.assertNothingKept(a)

    def test_a_safe_message_that_is_also_the_comment_is_still_shown(self):
        msg = "may have sent: check the pane"
        _a, out = self.reply(message=msg, outcome="unknown", note=msg)
        self.assertEqual((out.status, out.message), (acts.UNKNOWN, msg))

    def test_any_other_message_is_replaced_by_the_fixed_class(self):
        for msg in ("pasted, not sent: check the pane",      # case differs
                    "may have sent: check the pane.",        # extra text
                    "may have sent: check the pane " + COMMENT,
                    "enter unsure", "", "agent is working",
                    "cannot paste: " + COMMENT,
                    "\u05e9\u05dc\u05d5\u05dd"):
            a, out = self.reply(message=msg, outcome="unknown")
            self.assertEqual((out.status, out.message),
                             (acts.UNKNOWN, acts.UNKNOWN_CLASS), repr(msg))
            row = a.ops_rows()[0]          # newest first
            self.assertEqual(row["message"], acts.UNKNOWN_CLASS)
            self.assertNotIn("marmalade", json.dumps(row))
            self.assertNotIn("marmalade", everything_under(self.base / "state"))
            self.assertNothingKept(a)

    def test_an_unknown_outcome_value_is_a_refusal_as_before(self):
        for value in ("Unknown", "UNKNOWN", " unknown", "unsure", "failed",
                      "", None, True, 1, ["unknown"], {"v": "unknown"}):
            a, out = self.reply(message="agent is working",
                                outcome=value)
            self.assertEqual((out.status, out.message),
                             (acts.FAILED, "agent is working"), repr(value))
            self.assertNothingKept(a)
        # the comment scrub still applies to such a refusal
        _a, out = self.reply(message="cannot paste: " + COMMENT,
                             outcome="maybe")
        self.assertEqual(out.status, acts.FAILED)
        self.assertNotIn("marmalade", out.message)

    def test_outcome_unknown_on_an_ok_reply_is_still_ok(self):
        a, out = self.reply(message="done", ok=True, outcome="unknown")
        self.assertEqual((out.status, out.message), (acts.OK, "done"))

    def test_outcome_unknown_wins_over_a_conflict(self):
        # a contradictory reply: the safe side of a double send is "check"
        _a, out = self.reply(message="may have sent: check the pane",
                             outcome="unknown", conflict=True)
        self.assertEqual(out.status, acts.UNKNOWN)

    def test_a_conflict_without_the_outcome_is_still_a_conflict(self):
        _a, out = self.reply(message="newer", conflict=True)
        self.assertEqual(out.status, acts.CONFLICT)

    def test_other_acts_ignore_the_outcome_and_keep_their_retry(self):
        a = self.source_of(
            "print(json.dumps({'ok': False, 'shadow': False, "
            "'conflict': False, 'message': 'try later', "
            "'outcome': 'unknown'}))\n")
        out = a.send_act(agent_row(1), "relay", {"note": "x"})
        self.assertEqual((out.status, out.message),
                         (acts.PENDING, "try later"))
        self.assertEqual(len(self.pending()), 1)

    def test_the_fixed_texts_hold_no_comment_text_to_scrub(self):
        self.assertFalse(acts.leaks(acts.UNKNOWN_CLASS, {"note": COMMENT}))
        for msg in acts.UNKNOWN_SAFE_MESSAGES:
            self.assertEqual(acts.unknown_message(msg), msg)
        self.assertEqual(acts.unknown_message("x"), acts.UNKNOWN_CLASS)
        self.assertTrue(acts.unknown_outcome({"ok": False,
                                              "outcome": "unknown"}))
        self.assertFalse(acts.unknown_outcome({"ok": True,
                                               "outcome": "unknown"}))
        self.assertFalse(acts.unknown_outcome({"ok": False}))
        self.assertFalse(acts.unknown_outcome({"ok": False,
                                               "outcome": "other"}))


# ---------------------------------------------------------------- pilot layer

if HAVE_TEXTUAL:
    class FromSources:
        """Two sources: the task source and the agents source."""

        def __init__(self, tasks, agents):
            self.tasks, self.agents = tasks, agents

        def __call__(self):
            out = []
            for name, src in (("tasks", self.tasks), ("agents", self.agents)):
                found = [itm.parse_item(r) for r in src.items()]
                out.append(sources.SourceResult(name, found, False, None, None))
            return out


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


async def go(pilot, app, key):
    q = app.query_one("#queue", Queue)
    q.highlighted = q.get_option_index(ITEM_PREFIX + key)
    assert await wait_for(pilot, lambda: app.current_key == key), key


def row_text(app, key):
    q = app.query_one("#queue", Queue)
    return q.get_option_at_index(q.get_option_index(
        ITEM_PREFIX + key)).prompt.plain


def toasts(app):
    return [(n.title or "") + " " + n.message for n in app._notifications]


def hint_keys(app):
    return [k for k, _label in app.hints()]


def menu_keys(app):
    return {e.key for e in app.row_menu_entries()}


@unittest.skipUnless(HAVE_TEXTUAL, "Textual not installed")
class PilotBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tsrc = support.FakeSource()      # the task source
        self.asrc = support.FakeSource()      # the agents source
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.store = InboxStore(self.base)
        self.today = TODAY
        for src in (self.tsrc, self.asrc):
            self.addCleanup(src.cleanup)
        self.addCleanup(self.tmp.cleanup)
        self.tsrc.set_items([
            support.task_item(1, due=(TODAY + dt.timedelta(days=3)).isoformat()),
            support.task_item(6, closed_on=TODAY.isoformat(),
                              closed_at=CLOSED_AT, outcome="Shipped it"),
        ])
        self.asrc.set_items([
            agent_dict(1, source_key="task:1"),             # folded into task:1
            agent_dict(2),                                  # a lone agent
            agent_dict(3, returnable=False),                # not returnable
            agent_dict(4, returnable="yes"),                # wrong type
            agent_dict(5, source_key="task:6", bucket="done",
                       state="completed"),                  # a closed row's card
        ])

    def actions(self, agent_acts=("return",)):
        cfg = {}
        cfg.update(support.acts_cfg(self.tsrc, name="tasks",
                                    acts=support.TASK_ACTS))
        if agent_acts:
            cfg.update(support.acts_cfg(self.asrc, name="agents",
                                        acts=list(agent_acts)))
        return LocalActions(self.store, base_dir=self.base, acts=cfg)

    def app(self, view="agents", settings_=None, undo_s=0.15, actions=None):
        return InboxApp(FromSources(self.tsrc, self.asrc), self.store,
                        actions or self.actions(),
                        settings=dict(settings_ or DEFAULTS), undo_s=undo_s,
                        leave_s=0, stream_delay=0, view=view,
                        today=lambda: self.today)

    @contextlib.asynccontextmanager
    async def session(self, app):
        async with app.run_test(size=SIZE) as pilot:
            yield pilot
            # the undo window ends and the commit finishes before the temp
            # directory goes: nothing writes into it during its removal
            await wait_for(pilot, lambda: not app.pending and not app.running,
                           tries=400)

    async def ask(self, pilot, app, text=COMMENT):
        """B, then the text, then enter."""
        await pilot.press("B")
        self.assertTrue(await wait_for(
            pilot, lambda: isinstance(app.screen, ReturnScreen)))
        app.screen.query_one("#note-input").value = text
        await pilot.press("enter")

    def leaked(self, app):
        """Where the comment might have leaked besides the source's own
        files: every toast, the audit rows, the state directory."""
        found = []
        if COMMENT in json.dumps(toasts(app)):
            found.append("toast")
        if COMMENT in json.dumps(app.audit):
            found.append("audit")
        if COMMENT in everything_under(self.base):
            found.append("state files")
        return found


class PromptTest(PilotBase):
    async def test_b_opens_a_prompt_that_names_the_agent(self):
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await go(pilot, app, "ag:2")
            await pilot.press("B")
            self.assertTrue(await wait_for(
                pilot, lambda: isinstance(app.screen, ReturnScreen)))
            self.assertEqual(app.screen.title_text, "Comment to")
            self.assertEqual(app.screen.who, "Analyst-2:")
            self.assertEqual(app.screen.max_len, acts.NOTE_MAX)
            await pilot.press("escape")

    async def test_the_comment_is_required(self):
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await go(pilot, app, "ag:2")
            await pilot.press("B")
            self.assertTrue(await wait_for(
                pilot, lambda: isinstance(app.screen, ReturnScreen)))
            for text in ("", "   "):
                app.screen.query_one("#note-input").value = text
                await pilot.press("enter")
                await pilot.pause(0.1)
                self.assertIsInstance(app.screen, ReturnScreen)
                self.assertIn("required", str(
                    app.screen.query_one("#note-hint").render()))
            await pilot.press("escape")
            self.assertEqual(self.asrc.requests(), [])

    async def test_the_comment_is_one_line_of_plain_text(self):
        app = self.app(undo_s=0.3)
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await go(pilot, app, "ag:2")
            await pilot.press("B")
            self.assertTrue(await wait_for(
                pilot, lambda: isinstance(app.screen, ReturnScreen)))
            for bad in ("ok\x07text", "ok\x1b[31mtext", "ok‮text",
                        "ok​text"):
                app.screen.query_one("#note-input").value = bad
                await pilot.press("enter")
                await pilot.pause(0.1)
                self.assertIsInstance(app.screen, ReturnScreen, repr(bad))
                self.assertIn("plain text", str(
                    app.screen.query_one("#note-hint").render()))
            # a line break or tab in the text is one space, never a second line
            app.screen.query_one("#note-input").value = "first\nsecond\tthird"
            await pilot.press("enter")
            self.assertTrue(await wait_for(pilot, lambda: self.asrc.requests()))
            (req,) = self.asrc.requests()
            self.assertEqual(req["args"], {"note": "first second third"})

    async def test_it_is_cut_at_the_note_limit(self):
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await go(pilot, app, "ag:2")
            await pilot.press("B")
            self.assertTrue(await wait_for(
                pilot, lambda: isinstance(app.screen, ReturnScreen)))
            app.screen.query_one("#note-input").value = "x" * 301
            await pilot.press("enter")
            self.assertTrue(await wait_for(pilot, lambda: self.asrc.requests()))
            self.assertLessEqual(len(self.asrc.requests()[0]["args"]["note"]),
                                 acts.NOTE_MAX)

    async def test_a_refresh_that_makes_the_agent_not_returnable_stops_it(self):
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await go(pilot, app, "ag:2")
            await pilot.press("B")
            self.assertTrue(await wait_for(
                pilot, lambda: isinstance(app.screen, ReturnScreen)))
            self.asrc.set_items([agent_dict(2, returnable=False)])
            app.action_refresh()
            self.assertTrue(await wait_for(
                pilot, lambda: app._rows["ag:2"].meta["returnable"] is False))
            app.screen.query_one("#note-input").value = COMMENT
            await pilot.press("enter")
            await pilot.pause(0.5)       # negative check: it must not happen
            self.assertEqual(self.asrc.requests(), [])
            self.assertTrue(any(RETURN_NOT_NOW in t for t in toasts(app)))
            self.assertFalse([p for p in app.pending if p.kind == "return"])
        self.assertEqual(self.leaked(app), [])

    async def test_the_request_carries_the_row_as_it_is_after_a_refresh(self):
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await go(pilot, app, "ag:2")
            await pilot.press("B")
            self.assertTrue(await wait_for(
                pilot, lambda: isinstance(app.screen, ReturnScreen)))
            newer = agent_dict(2, step="newer step")     # still returnable
            newer["ts"] += 500
            self.asrc.set_items([newer])
            app.action_refresh()
            self.assertTrue(await wait_for(pilot, lambda: app._rows["ag:2"]
                                           .meta.get("step") == "newer step"))
            app.screen.query_one("#note-input").value = COMMENT
            await pilot.press("enter")
            self.assertTrue(await wait_for(pilot, lambda: self.asrc.requests()))
            (req,) = self.asrc.requests()
            self.assertEqual(req["meta"]["step"], "newer step")
            self.assertEqual(req["seen"]["ts"], newer["ts"])

    async def test_a_different_agent_after_a_refresh_is_refused(self):
        app = self.app(view="tasks", settings_=STAGES_ON)
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await go(pilot, app, "task:1")
            await pilot.press("B")
            self.assertTrue(await wait_for(
                pilot, lambda: isinstance(app.screen, ReturnScreen)))
            self.assertEqual(app.screen.who, "Analyst-1:")
            # task:1 now holds another card (ag:7), also returnable
            self.asrc.set_items([agent_dict(7, source_key="task:1")])
            app.action_refresh()
            self.assertTrue(await wait_for(pilot, lambda: "ag:7" in app._rows))
            self.assertEqual(app.return_target(app._rows["task:1"]).key, "ag:7")
            app.screen.query_one("#note-input").value = COMMENT
            await pilot.press("enter")
            await pilot.pause(0.5)       # negative check: it must not happen
            self.assertEqual(self.asrc.requests(), [])
            self.assertTrue(any(RETURN_NOT_NOW in t for t in toasts(app)))
            self.assertFalse([p for p in app.pending if p.kind == "return"])

    async def test_a_pasted_text_of_several_lines_is_joined_with_spaces(self):
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await go(pilot, app, "ag:2")
            await pilot.press("B")
            self.assertTrue(await wait_for(
                pilot, lambda: isinstance(app.screen, ReturnScreen)))
            field = app.screen.query_one("#note-input")
            field.post_message(events.Paste("line one\nline two\r\n\nline "
                                            "three\n"))
            self.assertTrue(await wait_for(
                pilot, lambda: field.value == "line one line two line three"))
            await pilot.press("enter")
            self.assertTrue(await wait_for(pilot, lambda: self.asrc.requests()))
            self.assertEqual(self.asrc.requests()[0]["args"],
                             {"note": "line one line two line three"})

    async def test_a_paste_that_is_too_long_is_refused(self):
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await go(pilot, app, "ag:2")
            await pilot.press("B")
            self.assertTrue(await wait_for(
                pilot, lambda: isinstance(app.screen, ReturnScreen)))
            field = app.screen.query_one("#note-input")
            field.post_message(events.Paste("word " * 100))     # 500 chars
            await pilot.pause(0.3)
            self.assertLessEqual(len(field.value), acts.NOTE_MAX)
            await pilot.press("escape")

    async def test_esc_sends_nothing(self):
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await go(pilot, app, "ag:2")
            await pilot.press("B")
            self.assertTrue(await wait_for(
                pilot, lambda: isinstance(app.screen, ReturnScreen)))
            app.screen.query_one("#note-input").value = COMMENT
            await pilot.press("escape")
            await pilot.pause(0.5)       # negative check: it must not happen
            self.assertEqual(self.asrc.requests(), [])
            self.assertEqual(len(app.screen_stack), 1)
            self.assertTrue(any("Nothing sent" in t for t in toasts(app)))
        self.assertEqual(self.leaked(app), [])
        self.assertFalse([p for p in app.pending if p.kind == "return"])


class SendTest(PilotBase):
    async def test_it_goes_to_the_agents_source_after_the_undo_window(self):
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await go(pilot, app, "ag:2")
            await self.ask(pilot, app)
            self.assertTrue(await wait_for(pilot, lambda: self.asrc.requests()))
            (req,) = self.asrc.requests()
            self.assertEqual((req["action"], req["id"], req["args"]),
                             ("return", "ag:2", {"note": COMMENT}))
            self.assertEqual(self.tsrc.requests(), [])
            self.assertTrue(await wait_for(pilot, lambda: any(
                "✓ synced" in t for t in toasts(app))))
            await wait_for(pilot, lambda: any(
                r["status"] == "synced" for r in app.audit))
            # the app does not keep the text once it was sent
            self.assertEqual(app.last_committed.kind, "return")
            self.assertEqual(app.last_committed.act_args, {})
        self.assertEqual(self.leaked(app), [])
        rows = [r for r in app.actions.ops_rows() if r["action"] == "return"]
        self.assertEqual([(r["id"], r["result"], r["args"]) for r in rows],
                         [("ag:2", "ok", {"note_chars": len(COMMENT)})])
        self.assertEqual(acts.PendingOps(self.base).all(), [])

    async def test_nothing_is_sent_inside_the_window(self):
        app = self.app(undo_s=1.5)
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await go(pilot, app, "ag:2")
            await self.ask(pilot, app)
            await pilot.pause(0.4)
            self.assertEqual(self.asrc.requests(), [])
            self.assertTrue(any(p.kind == "return" for p in app.pending))
            self.assertTrue(await wait_for(pilot, lambda: self.asrc.requests(),
                                           tries=200))

    async def test_a_failed_return_says_so_and_is_not_kept(self):
        self.asrc.configure("fail")
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await go(pilot, app, "ag:2")
            await self.ask(pilot, app)
            self.assertTrue(await wait_for(pilot, lambda: any(
                "not returned" in t for t in toasts(app))))
            await pilot.pause(0.3)
            self.assertFalse(any("not synced" in t for t in toasts(app)))
        self.assertEqual(acts.PendingOps(self.base).all(), [])
        self.assertEqual(app.act_pending, 0)
        self.assertEqual(self.leaked(app), [])
        self.assertTrue(any(r["status"] == "not returned" for r in app.audit))
        # a refresh and the retry timer never send it again
        self.assertEqual(len(self.asrc.requests()), 1)

    async def test_no_answer_says_it_may_have_reached_the_agent(self):
        for mode in ("exit", "badjson"):
            self.asrc.configure(mode)
            app = self.app()
            async with self.session(app) as pilot:
                await settle(pilot, app)
                await go(pilot, app, "ag:2")
                await self.ask(pilot, app)
                self.assertTrue(await wait_for(pilot, lambda: any(
                    "no answer" in t for t in toasts(app))), mode)
                text = " ".join(toasts(app))
                self.assertIn("it may have reached the agent, check the pane",
                              text)
                self.assertNotIn("not returned", text)
                await wait_for(pilot, lambda: any(
                    r["status"] == "unknown" for r in app.audit))
                self.assertTrue(any(r["status"] == "unknown"
                                    for r in app.audit), mode)
            self.assertEqual(acts.PendingOps(self.base).all(), [], mode)
            self.assertEqual(self.leaked(app), [], mode)
            self.assertEqual(len(self.asrc.requests()), 1 if mode == "exit"
                             else 2)       # never sent again (badjson adds 1)
            self.asrc.configure("ok")

    def unknown_reply(self, message, outcome="unknown"):
        (self.asrc.root / "config.json").write_text(json.dumps(
            {"mode": "unknown", "message": message, "outcome": outcome}))

    async def test_outcome_unknown_says_it_may_have_reached_the_agent(self):
        for msg in acts.UNKNOWN_SAFE_MESSAGES:
            self.unknown_reply(msg)
            app = self.app()
            async with self.session(app) as pilot:
                await settle(pilot, app)
                await go(pilot, app, "ag:2")
                await self.ask(pilot, app)
                self.assertTrue(await wait_for(pilot, lambda: any(
                    f"return: {msg}" in t for t in toasts(app))), msg)
                text = " ".join(toasts(app))
                self.assertIn(f"return: {msg}", text)
                # the generic text would contradict "NOT sent"
                self.assertNotIn("it may have reached the agent", text)
                self.assertNotIn("no answer (", text)
                self.assertNotIn("not returned", text)
                await wait_for(pilot, lambda: any(
                    r["status"] == "unknown" for r in app.audit))
                self.assertTrue(any(r["status"] == "unknown"
                                    for r in app.audit), msg)
                await pilot.pause(0.3)
                self.assertFalse(any("not synced" in t for t in toasts(app)))
            # no retry prompt, nothing pending, never sent again
            self.assertEqual(acts.PendingOps(self.base).all(), [], msg)
            self.assertEqual(app.act_pending, 0, msg)
            self.assertEqual(len([r for r in self.asrc.requests()
                                  if r["action"] == "return"]), 1, msg)
            self.assertEqual(self.leaked(app), [], msg)
            rows = [r for r in app.actions.ops_rows()
                    if r["action"] == "return"]
            self.assertEqual([r["result"] for r in rows][:1], ["unknown"])
            (self.asrc.root / "requests.jsonl").unlink()

    async def test_outcome_unknown_with_an_unsafe_message_shows_the_class(
            self):
        self.unknown_reply("cannot paste: " + COMMENT)
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await go(pilot, app, "ag:2")
            await self.ask(pilot, app)
            self.assertTrue(await wait_for(pilot, lambda: any(
                "no answer" in t for t in toasts(app))))
            text = " ".join(toasts(app))
            self.assertIn(f"no answer ({acts.UNKNOWN_CLASS}); it may have "
                          "reached the agent, check the pane", text)
            self.assertNotIn("cannot paste", text)
            await pilot.pause(0.3)
        self.assertEqual(self.leaked(app), [])
        self.assertEqual(acts.PendingOps(self.base).all(), [])
        self.assertTrue(any(r["status"] == "unknown" for r in app.audit))

    async def test_an_unknown_outcome_value_is_shown_as_not_returned(self):
        self.unknown_reply("agent is working", outcome="maybe")
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await go(pilot, app, "ag:2")
            await self.ask(pilot, app)
            self.assertTrue(await wait_for(pilot, lambda: any(
                "not returned" in t for t in toasts(app))))
            self.assertNotIn("no answer", " ".join(toasts(app)))
        self.assertTrue(any(r["status"] == "not returned" for r in app.audit))
        self.assertEqual(acts.PendingOps(self.base).all(), [])

    async def test_a_conflict_says_the_agent_changed(self):
        self.asrc.configure("conflict")
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await go(pilot, app, "ag:2")
            await self.ask(pilot, app)
            self.assertTrue(await wait_for(pilot, lambda: any(
                "agent changed" in t for t in toasts(app))))
        self.assertEqual(acts.PendingOps(self.base).all(), [])
        self.assertEqual(self.leaked(app), [])

    async def test_the_row_says_returning_while_it_waits_and_stops_after(self):
        app = self.app(undo_s=1.0)
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await go(pilot, app, "ag:2")
            self.assertNotIn("returning", row_text(app, "ag:2"))
            await self.ask(pilot, app)
            self.assertTrue(await wait_for(
                pilot, lambda: "returning…" in row_text(app, "ag:2")))
            self.assertEqual(app.current_key, "ag:2")      # the row did not move
            self.assertTrue(await wait_for(
                pilot, lambda: "returning" not in row_text(app, "ag:2"),
                tries=300))

    async def test_a_second_comment_to_the_same_agent_waits_for_the_first(self):
        app = self.app(undo_s=1.5)
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await go(pilot, app, "ag:2")
            await self.ask(pilot, app)
            await pilot.pause(0.2)
            await pilot.press("B")
            await pilot.pause(0.2)
            self.assertNotIsInstance(app.screen, ReturnScreen)
            self.assertTrue(any("already in progress" in t
                                for t in toasts(app)))
            await wait_for(pilot, lambda: self.asrc.requests(), tries=200)
        self.assertEqual(len(self.asrc.requests()), 1)


class UndoAndQuitTest(PilotBase):
    async def test_u_inside_the_window_cancels_it(self):
        app = self.app(undo_s=1.2)
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await go(pilot, app, "ag:2")
            await self.ask(pilot, app)
            await wait_for(pilot, lambda: any(
                p.kind == "return" for p in app.pending))
            await pilot.press("u")
            self.assertTrue(await wait_for(pilot, lambda: not any(
                p.kind == "return" and not p.done for p in app.pending)))
            await pilot.pause(1.6)       # negative check: it must not happen
            self.assertEqual(self.asrc.requests(), [])
            self.assertNotIn("returning", row_text(app, "ag:2"))
            self.assertTrue(any(r["action"] == "undo" for r in app.audit))
        self.assertEqual(self.leaked(app), [])
        self.assertEqual(app.actions.ops_rows(), [])

    async def test_quitting_inside_the_window_cancels_it(self):
        app = self.app(undo_s=5)
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await go(pilot, app, "ag:2")
            with mock.patch.object(app, "exit") as leave:
                await self.ask(pilot, app)
                await wait_for(pilot, lambda: any(
                    p.kind == "return" for p in app.pending))
                await pilot.press("q")
                await pilot.pause(0.5)
            self.assertIn("pending action(s) cancelled",
                          leave.call_args.kwargs["message"])
        self.assertEqual(self.asrc.requests(), [])
        self.assertEqual(acts.PendingOps(self.base).all(), [])     # not kept
        self.assertEqual(app.actions.ops_rows(), [])                # not logged
        self.assertEqual(self.leaked(app), [])
        self.assertTrue(any(r["status"] == "cancelled on quit"
                            for r in app.audit))


class RoutingTest(PilotBase):
    async def test_a_task_row_sends_to_its_folded_agents_source(self):
        app = self.app(view="tasks", settings_=STAGES_ON)
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await go(pilot, app, "task:1")
            self.assertEqual(app.return_target(app.current).key, "ag:1")
            await pilot.press("B")
            self.assertTrue(await wait_for(
                pilot, lambda: isinstance(app.screen, ReturnScreen)))
            self.assertEqual(app.screen.who, "Analyst-1:")
            app.screen.query_one("#note-input").value = COMMENT
            await pilot.press("enter")
            self.assertTrue(await wait_for(pilot, lambda: self.asrc.requests()))
            (req,) = self.asrc.requests()
            # the agent row's id and meta, not the task row's
            self.assertEqual((req["action"], req["id"]), ("return", "ag:1"))
            self.assertEqual(req["meta"]["kind"], "agent")
            self.assertEqual(req["args"], {"note": COMMENT})
            self.assertEqual(self.tsrc.requests(), [])      # the task source
        self.assertEqual(self.leaked(app), [])
        (row,) = [r for r in app.actions.ops_rows() if r["action"] == "return"]
        self.assertEqual((row["id"], row["source"]), ("ag:1", "agents"))

    async def test_a_task_row_in_the_date_layout_routes_the_same_way(self):
        app = self.app(view="tasks")
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await go(pilot, app, "task:1")
            await self.ask(pilot, app)
            self.assertTrue(await wait_for(pilot, lambda: self.asrc.requests()))
            self.assertEqual(self.asrc.requests()[0]["id"], "ag:1")
            self.assertEqual(self.tsrc.requests(), [])

    async def test_the_task_row_says_returning_too(self):
        app = self.app(view="tasks", settings_=STAGES_ON, undo_s=1.2)
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await go(pilot, app, "task:1")
            await self.ask(pilot, app)
            self.assertTrue(await wait_for(
                pilot, lambda: "returning…" in row_text(app, "task:1")))
            await wait_for(pilot, lambda: self.asrc.requests(), tries=300)

    async def test_a_lone_agent_row_in_the_staged_view_sends_to_itself(self):
        app = self.app(view="tasks", settings_=STAGES_ON)
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await go(pilot, app, "ag:2")
            await self.ask(pilot, app)
            self.assertTrue(await wait_for(pilot, lambda: self.asrc.requests()))
            self.assertEqual(self.asrc.requests()[0]["id"], "ag:2")


class HiddenTest(PilotBase):
    def assertHidden(self, app, key=None):
        it = app.current
        self.assertIsNone(app.return_target(it), key)
        self.assertNotIn("B", hint_keys(app), key)
        self.assertNotIn("B", menu_keys(app), key)

    async def test_b_is_hidden_when_the_row_is_not_returnable(self):
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            for key in ("ag:3", "ag:4"):       # false, and a wrong type
                await go(pilot, app, key)
                self.assertHidden(app, key)
                await pilot.press("B")
                await pilot.pause(0.15)
                self.assertNotIsInstance(app.screen, ReturnScreen)
                self.assertTrue(any(RETURN_NOT_NOW in t for t in toasts(app)))
            await go(pilot, app, "ag:2")       # and it shows when it is
            self.assertIn("B", hint_keys(app))
            self.assertIn("B", menu_keys(app))
        self.assertEqual(self.asrc.requests(), [])

    async def test_the_footer_keeps_enter_and_help(self):
        app = self.app()
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await go(pilot, app, "ag:2")
            hints = app.hints()
            self.assertEqual(hints[-2:], [("⏎", "more"), ("?", "help")])
            self.assertLessEqual(len(hints), rowmenu.FOOTER_MAX)

    async def test_a_task_row_with_no_returnable_agent_hides_it(self):
        self.asrc.set_items([agent_dict(1, source_key="task:1",
                                        returnable=False)])
        app = self.app(view="tasks", settings_=STAGES_ON)
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await go(pilot, app, "task:1")
            self.assertHidden(app, "task:1")

    async def test_a_task_row_with_no_agent_hides_it(self):
        self.asrc.set_items([])
        app = self.app(view="tasks")
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await go(pilot, app, "task:1")
            self.assertHidden(app, "task:1")

    async def test_a_row_closed_today_does_not_offer_it(self):
        app = self.app(view="tasks", settings_=STAGES_ON)
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await go(pilot, app, "task:6")
            self.assertHidden(app, "task:6")

    async def test_a_source_that_does_not_list_the_act_hides_it(self):
        app = self.app(actions=self.actions(agent_acts=("close",)))
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await go(pilot, app, "ag:2")       # returnable, but not listed
            self.assertHidden(app, "ag:2")
            await pilot.press("B")
            await pilot.pause(0.15)
            self.assertNotIsInstance(app.screen, ReturnScreen)
            self.assertEqual(self.asrc.requests(), [])

    async def test_without_acts_the_key_does_nothing_and_the_row_is_as_before(
            self):
        app = self.app(actions=self.actions(agent_acts=()))
        async with self.session(app) as pilot:
            await settle(pilot, app)
            await go(pilot, app, "ag:2")
            self.assertHidden(app, "ag:2")
            await pilot.press("B")
            await pilot.pause(0.15)
            self.assertEqual(len(app.screen_stack), 1)


@unittest.skipUnless(HAVE_TEXTUAL, "Textual not installed")
class ReturnTargetRuleTest(unittest.TestCase):
    """`return_target` is `stages.agent_behind` plus its own filter. Calls it
    on a bare stand-in, so no screen runs."""

    @staticmethod
    def target(row, work=None, acts_on=True):
        me = SimpleNamespace(work_by_key={row.key: work} if work else {},
                             _acts_on=lambda _it, _act: acts_on)
        return InboxApp.return_target(me, row)

    @staticmethod
    def task_row(**meta):
        meta = dict({"kind": "task", "task_type": "todo",
                     "date": "2030-01-01"}, **meta)
        return from_v1(itm.parse_item(
            {"v": 1, "id": "task:1", "source": "other", "section": "fyi",
             "urgency": "digest", "sender": "bot", "where": "tasks",
             "gist": "gist", "ts": 1893492000.0, "link": None, "thread": [],
             "draft": None, "actions": [], "meta": meta}))

    def test_a_started_card_counts_when_no_staged_view_joined_it(self):
        task, card = self.task_row(), agent_row(1)
        task.task = (card, object())
        self.assertIs(self.target(task), card)

    def test_a_staged_task_with_no_joined_agent_has_none(self):
        # the card started from it is not used when the staged view found
        # no agent for the row (as before the shared lookup)
        task, card = self.task_row(), agent_row(1)
        task.task = (card, object())
        work = SimpleNamespace(agent=None)
        self.assertIsNone(self.target(task, work))

    def test_the_joined_agent_wins_over_the_started_card(self):
        task, joined, card = self.task_row(), agent_row(1), agent_row(2)
        task.task = (card, object())
        self.assertIs(self.target(task, SimpleNamespace(agent=joined)), joined)

    def test_a_closed_task_row_has_none(self):
        task = self.task_row(closed_on="2030-01-09")
        task.task = (agent_row(1), object())
        self.assertIsNone(self.target(task, SimpleNamespace(agent=agent_row(1))))

    def test_the_filter_stays_on_top(self):
        self.assertIsNone(self.target(agent_row(1, returnable=False)))
        self.assertIsNone(self.target(agent_row(1, bucket="done")))
        self.assertIsNone(self.target(agent_row(1), acts_on=False))
        row = agent_row(1)
        self.assertIs(self.target(row), row)


@unittest.skipUnless(HAVE_TEXTUAL, "Textual not installed")
class KeyMapTest(unittest.TestCase):
    def test_b_is_bound_once_and_refresh_stays_on_r(self):
        keys = []
        for b in InboxApp.BINDINGS:
            keys += b.key.split(",")
        self.assertEqual(len(keys), len(set(keys)))
        actions = {k: b.action for b in InboxApp.BINDINGS
                   for k in b.key.split(",")}
        self.assertEqual(actions["B"], "return_to_agent")
        self.assertEqual(actions["r"], "refresh")
        self.assertTrue(hasattr(InboxApp, "action_return_to_agent"))
        letters = {k for k in keys if len(k) == 1 and k.isalpha()}
        self.assertEqual(letters, set(settings.RESERVED_KEYS))


if __name__ == "__main__":
    unittest.main()
