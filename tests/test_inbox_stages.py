"""Inbox: the staged Tasks view's pure functions (stages.py) and the meta
readers they use (tasks.py). No Textual. Synthetic data only: the names below
are made up."""
import datetime as dt
import math
import tempfile
import time
import unittest

from workspace_daemon.inbox import (items as itm, launcher, settings, stages,
                                    tasks, views)
from workspace_daemon.inbox.models import from_v1
from workspace_daemon.inbox.store import InboxStore

TODAY = dt.date(2030, 1, 10)            # a Thursday
NOW = time.mktime(dt.datetime(2030, 1, 10, 12, 0).timetuple())


def day(offset):
    return (TODAY + dt.timedelta(days=offset)).isoformat()


def at(hour, minute=0, offset=0):
    d = dt.datetime(2030, 1, 10, hour, minute) + dt.timedelta(days=offset)
    return time.mktime(d.timetuple())


def raw(key, section="fyi", ts=1_893_492_000.0, **meta):
    return {"v": 1, "id": key, "source": "other", "section": section,
            "urgency": "urgent" if section == "urgent" else "digest",
            "sender": f"bot {key}", "where": "tasks", "gist": f"gist {key}",
            "ts": ts, "link": None, "thread": [], "draft": None,
            "actions": [], "meta": meta}


def task(n, kind="todo", ts=None, **meta):
    meta = dict({"kind": "task", "task_type": kind, "date": "2030-01-01"},
                **meta)
    return from_v1(itm.parse_item(raw(f"task:{n}", ts=ts or 1_893_492_000.0 + n,
                                      **meta)))


def agent(n, source_key=None, section="fyi", ts=None, **meta):
    meta = dict({"kind": "agent"}, **meta)
    if source_key:
        meta["source_key"] = source_key
    return from_v1(itm.parse_item(raw(f"ag:{n}", section,
                                      ts=ts if ts is not None else NOW - n * 60,
                                      **meta)))


def build(*rows, **kw):
    kw.setdefault("today", TODAY)
    kw.setdefault("now", NOW)
    return stages.build(list(rows), **kw)


def stage_of(works, key):
    return next(w.stage for w in works if w.row.key == key)


def work_of(works, key):
    return next(w for w in works if w.row.key == key)


def keys(works, stage=None):
    return [w.row.key for w in works if stage is None or w.stage == stage]


class TaskReaderTest(unittest.TestCase):
    def test_waiting_on_prefers_the_key_then_the_tags(self):
        self.assertEqual(tasks.waiting_on_of(task(1, waiting_on="Ann")), "Ann")
        self.assertEqual(tasks.waiting_on_of(task(1, tags=["waiting"])),
                         "someone")
        self.assertEqual(tasks.waiting_on_of(
            task(1, tags=["x", "waiting-it-desk"])), "it desk")
        self.assertEqual(tasks.waiting_on_of(
            task(1, waiting_on="Ann", tags=["waiting"])), "Ann")
        self.assertEqual(tasks.waiting_on_of(task(1, tags=["waiter"])), "")
        self.assertEqual(tasks.waiting_on_of(task(1)), "")

    def test_waiting_on_bad_types_are_absent(self):
        for bad in (None, 5, True, ["a"], {"a": 1}, "", "  "):
            self.assertEqual(tasks.waiting_on_of(task(1, waiting_on=bad)), "")
        # a bad value does not hide the tag rule
        self.assertEqual(tasks.waiting_on_of(
            task(1, waiting_on=7, tags=["waiting"])), "someone")

    def test_waiting_on_is_one_clean_short_line(self):
        out = tasks.waiting_on_of(task(1, waiting_on="a\nb\x1b[31m " + "x" * 200))
        self.assertNotIn("\n", out)
        self.assertNotIn("\x1b", out)
        self.assertLessEqual(len(out), tasks.WAITING_ON_MAX)

    def test_closed_on_and_closed_at(self):
        t = task(1, closed_on="2030-01-10", closed_at=at(9, 12))
        self.assertTrue(tasks.is_closed(t))
        self.assertEqual(tasks.closed_on_of(t), TODAY)
        self.assertEqual(tasks.closed_at_of(t), at(9, 12))
        # the day comes from closed_at when closed_on is missing
        only_at = task(2, closed_at=at(9, 12))
        self.assertEqual(tasks.closed_on_of(only_at), TODAY)
        self.assertTrue(tasks.is_closed(only_at))
        self.assertFalse(tasks.is_closed(task(3)))

    def test_closed_bad_types_are_absent(self):
        for bad in (None, 7, True, [], "2030-13-45", "10/01/2030", "2030-1-1"):
            self.assertFalse(tasks.is_closed(task(1, closed_on=bad)), bad)
        for bad in (None, "9", True, False, 0, -5, math.nan, math.inf, [], {}):
            self.assertIsNone(tasks.closed_at_of(task(1, closed_at=bad)), bad)
        self.assertIsNone(tasks.closed_at_of(task(1, closed_at=1e30)))

    def test_a_non_task_is_never_closed(self):
        self.assertFalse(tasks.is_closed(agent(1, closed_on="2030-01-10")))

    def test_outcome_priority_and_delegated_to(self):
        self.assertEqual(tasks.outcome_of(task(1, outcome="a\nb")), "a b")
        self.assertEqual(tasks.outcome_of(task(1, outcome=5)), "")
        self.assertEqual(len(tasks.outcome_of(
            task(1, outcome="y" * 999))), tasks.OUTCOME_MAX)
        for ok in range(5):
            self.assertEqual(tasks.priority_of(task(1, priority=ok)), ok)
        for bad in (5, -1, 1.5, "2", True, None, [1]):
            self.assertIsNone(tasks.priority_of(task(1, priority=bad)), bad)
        self.assertEqual(tasks.delegated_to_of(task(1, delegated_to=" ag:1 ")),
                         "ag:1")
        for bad in (None, 3, [], "", "x" * 301):
            self.assertEqual(tasks.delegated_to_of(
                task(1, delegated_to=bad)), "")

    def test_a_non_dict_meta_reads_as_absent(self):
        t = task(1)
        t.meta = "oops"
        self.assertEqual(tasks.waiting_on_of(t), "")
        self.assertFalse(tasks.is_closed(t))
        self.assertIsNone(tasks.priority_of(t))

    def test_closed_rows_do_not_count_as_due(self):
        due = task(1, due=day(-1))
        shut = task(2, due=day(-1), closed_on=day(0))
        self.assertEqual(tasks.due_count([due, shut], TODAY), 1)
        self.assertFalse(tasks.is_due_by(shut, TODAY))


class AgentFactsTest(unittest.TestCase):
    def test_a_full_row(self):
        a = agent(1, display="Analyst-3", name="a3", role="analyst",
                  model="opus", effort="high", live_state="blocked",
                  blocked_kind="permission", step="reading", state_at=NOW - 30,
                  output="3 findings", pane=True, returnable=True,
                  state="in_progress")
        f = stages.agent_facts(a)
        self.assertEqual((f.display, f.role, f.model, f.effort),
                         ("Analyst-3", "analyst", "opus", "high"))
        self.assertEqual((f.live, f.blocked_kind, f.step, f.output),
                         ("blocked", "permission", "reading", "3 findings"))
        self.assertEqual(f.state_at, NOW - 30)
        self.assertEqual(f.since, NOW - 30)
        self.assertTrue(f.pane and f.returnable)
        self.assertEqual(f.state, "in progress")

    def test_display_falls_back_to_name_then_sender(self):
        self.assertEqual(stages.display_of(agent(1, display="D", name="N")), "D")
        self.assertEqual(stages.display_of(agent(1, name="N")), "N")
        self.assertEqual(stages.display_of(agent(1)), "bot ag:1")
        self.assertEqual(stages.display_of(agent(1, display=5, name=[])),
                         "bot ag:1")
        self.assertEqual(stages.display_of(agent(1, display="  ")),
                         "bot ag:1")
        self.assertEqual(len(stages.display_of(agent(1, display="d" * 99))),
                         stages.DISPLAY_MAX)

    def test_bad_types_are_absent(self):
        a = agent(1, live_state=5, blocked_kind=["x"], step=7, state_at="soon",
                  output={"a": 1}, pane="yes", returnable=1, display=None,
                  role=3, model=[], effort=False)
        f = stages.agent_facts(a)
        self.assertEqual((f.live, f.blocked_kind, f.step, f.output), ("",) * 4)
        self.assertIsNone(f.state_at)
        self.assertEqual(f.since, a.ts)
        self.assertFalse(f.pane or f.returnable)
        self.assertEqual((f.role, f.model, f.effort), ("",) * 3)

    def test_unknown_words_are_absent(self):
        f = stages.agent_facts(agent(1, live_state="exploding",
                                     blocked_kind="mood"))
        self.assertEqual((f.live, f.blocked_kind), ("", ""))

    def test_bad_state_at_values(self):
        for bad in (True, math.nan, math.inf, -1, 0, "1700000000", [1]):
            self.assertIsNone(stages.agent_facts(
                agent(1, state_at=bad)).state_at, bad)

    def test_text_is_one_clean_line(self):
        f = stages.agent_facts(agent(1, step="a\nb\x1b[31mred\x1b[0m\x07",
                                     output="z" * 999))
        self.assertEqual(f.step, "a bred")
        self.assertEqual(len(f.output), stages.OUTPUT_MAX)

    def test_closed_and_completed(self):
        self.assertTrue(stages.agent_facts(agent(1, bucket="done")).closed)
        # only the bucket says closed; other spellings are not read
        self.assertFalse(stages.agent_facts(agent(1, state="closed")).closed)
        self.assertFalse(stages.agent_facts(agent(1, closed=True)).closed)
        self.assertFalse(stages.agent_facts(agent(1, bucket="needs_you")).closed)
        for state in ("completed", "done"):
            self.assertTrue(stages.agent_facts(agent(1, state=state)).completed)
        # a closed card is not "finished and waiting": the bucket is not state
        self.assertFalse(stages.agent_facts(agent(1, bucket="done")).completed)
        self.assertFalse(stages.agent_facts(agent(1, state="x")).completed)

    def test_a_non_dict_meta_reads_as_absent(self):
        a = agent(1)
        a.meta = None
        f = stages.agent_facts(a)
        self.assertEqual(f.live, "")
        self.assertEqual(f.display, "bot ag:1")
        self.assertEqual(stages.source_key_of(a), "")


class RuleTest(unittest.TestCase):
    """Each rule alone, with the cell text it gives."""

    def test_rule_1_a_task_closed_today(self):
        t = task(1, closed_on=day(0), closed_at=at(9, 12), outcome="shipped")
        w = work_of(build(t), "task:1")
        self.assertEqual((w.stage, w.cell), (stages.DONE, "closed 09:12"))

    def test_rule_1_a_closed_task_without_a_time(self):
        w = work_of(build(task(1, closed_on=day(0))), "task:1")
        self.assertEqual((w.stage, w.cell), (stages.DONE, "closed"))

    def test_rule_1_a_lone_agent_closed_today(self):
        a = agent(1, bucket="done", closed_at=at(8, 5))
        w = work_of(build(a), "ag:1")
        self.assertEqual((w.stage, w.cell, w.lone),
                         (stages.DONE, "closed 08:05", True))

    def test_rule_1_wins_over_everything(self):
        t = task(1, "decision", closed_on=day(0), closed_at=at(9),
                 tags=["waiting"], due=day(-3))
        a = agent(1, "task:1", live_state="blocked", bucket="done",
                  closed_at=at(9))
        works = build(t, a)
        self.assertEqual(keys(works), ["task:1"])
        self.assertEqual(works[0].stage, stages.DONE)

    def test_closed_on_another_day_is_not_listed(self):
        self.assertEqual(build(task(1, closed_on=day(-1), closed_at=at(9, 0, -1))), [])
        self.assertEqual(build(agent(1, bucket="done", closed_at=at(9, 0, -1))), [])
        # no closed_at: the row's own time is the day
        self.assertEqual(build(agent(1, bucket="done", ts=at(9, 0, -1))), [])
        w = work_of(build(agent(1, bucket="done", ts=at(7, 30))), "ag:1")
        self.assertEqual((w.stage, w.cell), (stages.DONE, "closed 07:30"))
        self.assertEqual(stages.agent_facts(
            agent(1, bucket="done", ts=at(7, 30), closed_at="soon")).closed_at,
            at(7, 30))

    def test_rule_2_blocked_and_error(self):
        t = task(1)
        for kind in ("permission", "question", "auth"):
            a = agent(1, "task:1", live_state="blocked", blocked_kind=kind)
            w = work_of(build(t, a), "task:1")
            self.assertEqual((w.stage, w.cell), (stages.NEEDS, f"blocked: {kind}"))
        w = work_of(build(t, agent(1, "task:1", live_state="blocked")), "task:1")
        self.assertEqual(w.cell, "blocked")
        w = work_of(build(t, agent(1, "task:1", live_state="error")), "task:1")
        self.assertEqual((w.stage, w.cell), (stages.NEEDS, "error"))

    def test_rule_2_for_a_lone_agent(self):
        w = work_of(build(agent(1, live_state="blocked",
                                blocked_kind="permission")), "ag:1")
        self.assertEqual((w.stage, w.cell, w.lone),
                         (stages.NEEDS, "blocked: permission", True))

    def test_rule_3_sign_off(self):
        t = task(1)
        for a in (agent(1, "task:1", state="completed"),
                  agent(1, "task:1", live_state="done", state="done")):
            w = work_of(build(t, a), "task:1")
            self.assertEqual((w.stage, w.cell), (stages.NEEDS, "sign off"))
        lone = work_of(build(agent(2, state="completed")), "ag:2")
        self.assertEqual((lone.stage, lone.cell), (stages.NEEDS, "sign off"))

    def test_a_closed_card_is_not_a_sign_off(self):
        w = work_of(build(agent(1, state="completed", bucket="done")), "ag:1")
        self.assertEqual(w.stage, stages.DONE)

    def test_rule_4_a_decision(self):
        w = work_of(build(task(1, "decision")), "task:1")
        self.assertEqual((w.stage, w.cell), (stages.NEEDS, "decide"))

    def test_rule_5_a_running_agent(self):
        t = task(1, due=day(2))
        for live in ("working", "idle", ""):
            a = agent(1, "task:1", live_state=live) if live else \
                agent(1, "task:1")
            w = work_of(build(t, a), "task:1")
            self.assertEqual((w.stage, w.cell), (stages.DELEGATED, "Sat"))
        self.assertEqual(work_of(build(task(2), agent(2, "task:2")),
                                 "task:2").cell, "-")

    def test_rule_6_waiting(self):
        t = task(1, waiting_on="Ann", date=day(-6))
        w = work_of(build(t), "task:1")
        self.assertEqual((w.stage, w.cell), (stages.WAITING, "waiting 6d"))
        w = work_of(build(task(2, tags=["waiting-it-desk"])), "task:2")
        self.assertEqual(w.stage, stages.WAITING)

    def test_rule_7_mine(self):
        for n, due, cell in ((1, day(-2), "2d late"), (2, day(0), "today"),
                             (3, None, "-"), (4, day(3), "Sun")):
            w = work_of(build(task(n, due=due)), f"task:{n}")
            self.assertEqual((w.stage, w.cell), (stages.MINE, cell))

    def test_rule_7_uses_the_week_start(self):
        # Thursday: Saturday is in the week, the next Sunday starts the next
        w = work_of(build(task(1, due=day(2)), week_start="sunday"), "task:1")
        self.assertEqual(w.cell, "Sat")
        w = work_of(build(task(1, due=day(3)), week_start="sunday"), "task:1")
        self.assertEqual(w.cell, "13 Jan")

    def test_rule_8_a_lone_running_agent(self):
        for kw in ({"live_state": "working"}, {}, {"live_state": "idle"}):
            w = work_of(build(agent(1, **kw)), "ag:1")
            self.assertEqual((w.stage, w.lone), (stages.DELEGATED, True))

    def test_a_local_due_date_decides_the_cell(self):
        t = task(1, due=day(5))
        t.local_due = (day(-1),)
        w = work_of(build(t), "task:1")
        self.assertEqual(w.cell, "1d late")


class OrderOfRulesTest(unittest.TestCase):
    def stage(self, *rows):
        return stage_of(build(*rows), "task:1")

    def test_closed_beats_blocked(self):
        t = task(1, closed_on=day(0), closed_at=at(9))
        a = agent(1, "task:1", live_state="blocked", bucket="done",
                  closed_at=at(9))
        self.assertEqual(self.stage(t, a), stages.DONE)

    def test_blocked_beats_sign_off_beats_decide(self):
        t = task(1, "decision")
        both = agent(1, "task:1", live_state="blocked", state="completed")
        self.assertEqual(work_of(build(t, both), "task:1").cell, "blocked")
        done = agent(1, "task:1", state="completed")
        self.assertEqual(work_of(build(t, done), "task:1").cell, "sign off")
        self.assertEqual(work_of(build(t), "task:1").cell, "decide")

    def test_a_blocked_agent_on_a_decision_is_one_row(self):
        works = build(task(1, "decision"),
                      agent(1, "task:1", live_state="blocked",
                            blocked_kind="question"))
        self.assertEqual(keys(works), ["task:1"])
        self.assertEqual(works[0].cell, "blocked: question")

    def test_decide_beats_a_running_agent(self):
        t = task(1, "decision")
        self.assertEqual(work_of(build(t, agent(1, "task:1",
                                                live_state="working")),
                                 "task:1").cell, "decide")

    def test_a_running_agent_beats_waiting_and_mine(self):
        t = task(1, tags=["waiting"], due=day(-1))
        w = work_of(build(t, agent(1, "task:1", live_state="working")),
                    "task:1")
        self.assertEqual(w.stage, stages.DELEGATED)

    def test_waiting_beats_mine(self):
        self.assertEqual(self.stage(task(1, waiting_on="Bo", due=day(-1))),
                         stages.WAITING)


def note(n, **meta):
    meta = dict({"kind": "agent_note", "name": f"bot-{n}", "sha256": "ab" * 32,
                 "title": "Use the retry helper", "note_kind": "decision",
                 "people": [], "card_open": True}, **meta)
    row = from_v1(itm.parse_item(raw(f"agent-note:bot-{n}:abab", "needs_reply",
                                     ts=NOW - 600, **meta)))
    return row


class AgentNoteTest(unittest.TestCase):
    def test_a_pending_note_waits_for_you(self):
        w = work_of(build(note(1)), "agent-note:bot-1:abab")
        self.assertEqual((w.stage, w.cell, w.lone, w.need),
                         (stages.NEEDS, "approve note", True, stages.SIGNOFF))
        self.assertEqual(w.facts.display, "bot-1")

    def test_a_note_is_an_agent_row_for_the_stage_rules_only(self):
        n = note(1)
        self.assertTrue(stages.is_agent_row(n))
        self.assertFalse(views.is_agent(n))
        self.assertFalse(stages.is_agent_row(task(1)))

    def test_a_note_never_joins_a_task(self):
        t = task(1, delegated_to="agent-note:bot-1:abab")
        n = note(1, source_key="task:1")
        works = build(t, n)
        self.assertEqual(stage_of(works, "task:1"), stages.MINE)
        self.assertIsNone(work_of(works, "task:1").agent)
        self.assertEqual(stage_of(works, "agent-note:bot-1:abab"), stages.NEEDS)

    def test_notes_sort_with_sign_offs_oldest_first(self):
        old, new = note(1), note(2)
        new.ts = NOW - 10
        works = build(new, task(5, "decision", due=day(5)), old)
        self.assertEqual(keys(works, stages.NEEDS), [
            "agent-note:bot-1:abab", "agent-note:bot-2:abab", "task:5"])

    def test_a_muted_note_is_left_out(self):
        n = note(1)
        n.feed = "hide"
        self.assertEqual(build(n), [])

    def test_a_note_with_junk_meta_does_not_raise(self):
        works = build(note(1, name=5, title=[], people=7, card_open="x"))
        self.assertEqual(works[0].stage, stages.NEEDS)


class NoLiveStateTest(unittest.TestCase):
    """Without `live_state` the Agents view's own rule decides."""

    def test_bucket_needs_you_waits_for_you(self):
        w = work_of(build(task(1), agent(1, "task:1", bucket="needs_you")),
                    "task:1")
        self.assertEqual((w.stage, w.cell), (stages.NEEDS, "needs you"))

    def test_the_section_decides_without_a_bucket(self):
        for section in ("urgent", "needs_reply"):
            w = work_of(build(agent(1, section=section)), "ag:1")
            self.assertEqual(w.stage, stages.NEEDS)
        self.assertEqual(stage_of(build(agent(1, section="fyi")), "ag:1"),
                         stages.DELEGATED)

    def test_a_working_state_beats_a_needs_you_bucket(self):
        a = agent(1, bucket="needs_you", live_state="working")
        self.assertEqual(stage_of(build(a), "ag:1"), stages.DELEGATED)

    def test_idle_with_a_needs_you_bucket_waits_for_you(self):
        a = agent(1, bucket="needs_you", live_state="idle")
        self.assertEqual(stage_of(build(a), "ag:1"), stages.NEEDS)

    def test_with_a_live_state_the_section_alone_does_not_count(self):
        a = agent(1, section="urgent", live_state="idle")
        self.assertEqual(stage_of(build(a), "ag:1"), stages.DELEGATED)


class AgentBehindTest(unittest.TestCase):
    """`agent_behind` is the one lookup of the agent row behind a row. It
    applies no filter."""

    def test_an_agent_row_is_its_own_agent(self):
        a = agent(1)
        self.assertIs(stages.agent_behind(a), a)
        self.assertIs(stages.agent_behind(a, None), a)
        note_row = note(2)                      # an `agent_note` is one too
        self.assertIs(stages.agent_behind(note_row), note_row)

    def test_it_applies_no_filter_to_an_agent_row(self):
        closed = agent(1, bucket="done", returnable=False, pane=False)
        self.assertIs(stages.agent_behind(closed), closed)

    def test_a_task_row_uses_the_agent_folded_into_it(self):
        t, a = task(1), agent(1, "task:1", live_state="working")
        work = work_of(build(t, a), "task:1")
        self.assertIs(stages.agent_behind(t, work), a)

    def test_the_folded_agent_beats_the_started_card(self):
        t, folded, started = task(1), agent(1), agent(2)
        t.task = (started, object())
        work = stages.Work(row=t, stage=stages.MINE, cell="", tone="", key=(),
                           age="", agent=folded)
        self.assertIs(stages.agent_behind(t, work), folded)

    def test_a_task_row_falls_back_to_the_started_card(self):
        t, started = task(1), agent(2)
        t.task = (started, object())
        self.assertIs(stages.agent_behind(t, None), started)
        work = stages.Work(row=t, stage=stages.MINE, cell="", tone="", key=(),
                           age="", agent=None)
        self.assertIs(stages.agent_behind(t, work), started)

    def test_a_task_row_with_neither_has_none(self):
        t = task(1)
        self.assertIsNone(stages.agent_behind(t, None))
        t.task = ()
        self.assertIsNone(stages.agent_behind(t, None))

    def test_a_closed_task_row_still_has_its_agent(self):
        t = task(1, closed_on=day(0))
        a = agent(1, "task:1", bucket="done")
        self.assertTrue(tasks.is_closed(t))
        work = work_of(build(t, a), "task:1")
        self.assertIs(stages.agent_behind(t, work), a)
        t.task = (a, object())
        self.assertIs(stages.agent_behind(t, None), a)

    def test_a_row_that_is_neither_has_none_even_with_a_started_task(self):
        slack = from_v1(itm.parse_item(raw("s:1", "fyi")))
        slack.task = (agent(1), object())
        self.assertIsNone(stages.agent_behind(slack, None))
        self.assertIsNone(stages.agent_behind(None, None))


class JoinTest(unittest.TestCase):
    def test_the_agent_is_folded_into_its_task(self):
        works = build(task(1), agent(1, "task:1", live_state="working"))
        self.assertEqual(keys(works), ["task:1"])
        self.assertEqual(works[0].agent.key, "ag:1")
        self.assertFalse(works[0].lone)
        self.assertIn("▶", works[0].chip)

    def test_an_agent_with_no_task_is_a_lone_row(self):
        works = build(agent(1, "task:gone", live_state="working"),
                      agent(2, live_state="working"))
        self.assertEqual(sorted(keys(works)), ["ag:1", "ag:2"])
        self.assertTrue(all(w.lone for w in works))

    def test_the_newest_open_card_wins(self):
        t = task(1)
        old = agent(1, "task:1", live_state="working", ts=NOW - 900)
        new = agent(2, "task:1", live_state="working", ts=NOW - 60)
        for order in ((old, new), (new, old)):
            works = build(t, *order)
            self.assertEqual(keys(works), ["task:1"])
            self.assertEqual(works[0].agent.key, "ag:2")

    def test_an_open_card_beats_a_newer_finished_one(self):
        t = task(1)
        running = agent(1, "task:1", live_state="working", ts=NOW - 900)
        done = agent(2, "task:1", state="completed", ts=NOW - 60)
        works = build(t, running, done)
        self.assertEqual(work_of(works, "task:1").agent.key, "ag:1")
        # the finished card waits for a sign-off: a row of its own
        self.assertEqual(work_of(works, "ag:2").stage, stages.NEEDS)

    def test_the_newest_finished_card_when_none_is_open(self):
        t = task(1)
        old = agent(1, "task:1", state="completed", ts=NOW - 900)
        new = agent(2, "task:1", state="completed", ts=NOW - 60)
        works = build(t, old, new)
        self.assertEqual(work_of(works, "task:1").agent.key, "ag:2")
        # the older one still waits for a sign-off
        self.assertEqual(work_of(works, "ag:1").cell, "sign off")

    def test_two_cards_a_blocked_one_is_never_dropped(self):
        t = task(1)
        blocked = agent(1, "task:1", live_state="blocked",
                        blocked_kind="permission", ts=NOW - 900)
        fresh = agent(2, "task:1", live_state="working", ts=NOW - 60)
        works = build(t, blocked, fresh)
        self.assertEqual(work_of(works, "task:1").stage, stages.DELEGATED)
        self.assertEqual(work_of(works, "ag:1").cell, "blocked: permission")

    def test_a_second_running_card_is_not_listed_twice(self):
        t = task(1)
        works = build(t, agent(1, "task:1", live_state="working", ts=NOW - 900),
                      agent(2, "task:1", live_state="working", ts=NOW - 60))
        self.assertEqual(keys(works), ["task:1"])

    def test_a_closed_card_does_not_join_an_open_task(self):
        t = task(1)
        a = agent(1, "task:1", bucket="done", closed_at=at(8))
        works = build(t, a)
        self.assertEqual(keys(works), ["task:1"])
        self.assertIsNone(works[0].agent)
        self.assertEqual(works[0].stage, stages.MINE)

    def test_a_closed_row_folds_a_closed_card(self):
        t = task(1, closed_on=day(0), closed_at=at(9))
        a = agent(1, "task:1", bucket="done", closed_at=at(9))
        works = build(t, a)
        self.assertEqual(keys(works), ["task:1"])
        self.assertEqual(works[0].agent.key, "ag:1")

    def test_a_closed_row_never_folds_a_live_card(self):
        t = task(1, closed_on=day(0), closed_at=at(9))
        for kw, stage in (({"live_state": "blocked"}, stages.NEEDS),
                          ({"live_state": "error"}, stages.NEEDS),
                          ({"state": "completed"}, stages.NEEDS),
                          ({"live_state": "working"}, stages.DELEGATED)):
            works = build(t, agent(1, "task:1", **kw))
            self.assertEqual(sorted(keys(works)), ["ag:1", "task:1"], kw)
            self.assertEqual(stage_of(works, "task:1"), stages.DONE)
            self.assertEqual(stage_of(works, "ag:1"), stage, kw)
            self.assertIsNone(work_of(works, "task:1").agent)

    def test_delegated_to_joins_by_agent_key(self):
        t = task(1, delegated_to="ag:7")
        a = agent(7, live_state="working")
        works = build(t, a)
        self.assertEqual(keys(works), ["task:1"])
        self.assertEqual(works[0].stage, stages.DELEGATED)

    def test_source_key_wins_over_delegated_to(self):
        a = agent(7, "task:1", live_state="working")
        t1, t2 = task(1), task(2, delegated_to="ag:7")
        works = build(t1, t2, a)
        self.assertEqual(work_of(works, "task:1").agent.key, "ag:7")
        self.assertIsNone(work_of(works, "task:2").agent)

    def test_two_tasks_naming_one_agent_open_first_then_key(self):
        a = agent(7, live_state="working")
        shut = task(1, delegated_to="ag:7", closed_on=day(0), closed_at=at(9))
        open_b = task(3, delegated_to="ag:7")
        open_a = task(2, delegated_to="ag:7")
        for order in ((shut, open_b, open_a, a), (a, open_a, open_b, shut)):
            works = build(*order)
            self.assertEqual(work_of(works, "task:2").agent.key, "ag:7")
            self.assertIsNone(work_of(works, "task:3").agent)
            self.assertIsNone(work_of(works, "task:1").agent)
            # the running card went to the open task, so no lone row
            self.assertEqual(sum(1 for w in works if w.row.key == "ag:7"), 0)

    def test_a_delegated_to_naming_nothing_is_ignored(self):
        w = work_of(build(task(1, delegated_to="ag:404")), "task:1")
        self.assertEqual(w.stage, stages.MINE)

    def test_a_muted_agent_row_is_left_out(self):
        a = agent(1, "task:1", live_state="working")
        a.feed = "hide"
        works = build(task(1), a)
        self.assertEqual(work_of(works, "task:1").stage, stages.MINE)
        self.assertEqual(keys(build(a)), [])

    def test_the_rank_is_the_one_of_index_cards(self):
        """Over many shapes the card a task shows is the one `index_cards`
        picks (open before finished, then the newest)."""
        shapes = [("working", False), ("working", True), ("", False),
                  ("", True)]
        rows = []
        for n, (live, done) in enumerate(shapes * 2):
            kw = {"state": "completed"} if done else {}
            if live:
                kw["live_state"] = live
            rows.append(agent(n, "task:1", ts=NOW - 1000 + n * 37, **kw))
        picked = launcher.index_cards(rows)["task:1"][0]
        works = build(task(1), *rows)
        self.assertEqual(work_of(works, "task:1").agent.key, picked.key)


class StallTest(unittest.TestCase):
    def test_idle_shows_its_age_and_warns_after_the_limit(self):
        t = task(1)
        young = agent(1, "task:1", live_state="idle", state_at=NOW - 12 * 60)
        w = work_of(build(t, young), "task:1")
        self.assertIn("idle 12m", w.chip)
        self.assertFalse(w.warn)
        old = agent(1, "task:1", live_state="idle", state_at=NOW - 45 * 60)
        self.assertTrue(work_of(build(t, old), "task:1").warn)
        self.assertFalse(work_of(build(t, old, stall_min=60), "task:1").warn)

    def test_done_without_a_completed_card_is_idle_like(self):
        t = task(1)
        a = agent(1, "task:1", live_state="done", state_at=NOW - 45 * 60)
        w = work_of(build(t, a), "task:1")
        self.assertEqual(w.stage, stages.DELEGATED)
        self.assertIn("idle 45m", w.chip)
        self.assertTrue(w.warn)
        young = agent(1, "task:1", live_state="done", state_at=NOW - 60)
        self.assertFalse(work_of(build(t, young), "task:1").warn)
        lone = work_of(build(agent(2, live_state="done",
                                   state_at=NOW - 45 * 60)), "ag:2")
        self.assertEqual((lone.stage, lone.cell, lone.warn),
                         (stages.DELEGATED, "idle 45m", True))

    def test_done_with_a_completed_card_stays_a_sign_off(self):
        a = agent(1, "task:1", live_state="done", state="completed",
                  state_at=NOW - 99999)
        w = work_of(build(task(1), a), "task:1")
        self.assertEqual((w.stage, w.cell, w.warn),
                         (stages.NEEDS, "sign off", False))

    def test_the_source_stalled_flag_warns(self):
        t = task(1)
        a = agent(1, "task:1", live_state="working", stalled=True)
        self.assertTrue(work_of(build(t, a), "task:1").warn)
        self.assertTrue(work_of(build(agent(2, stalled=True)), "ag:2").warn)
        for kw in ({"stalled": "yes"}, {"stalled": 1}, {"stalled": False}):
            self.assertFalse(work_of(build(t, agent(1, "task:1", **kw)),
                                     "task:1").warn, kw)
        done = agent(1, "task:1", state="completed", stalled=True)
        self.assertFalse(work_of(build(t, done), "task:1").warn)

    def test_only_an_unfinished_idle_agent_stalls(self):
        t = task(1)
        for kw in ({"live_state": "working", "state_at": NOW - 99999},
                   {"live_state": "idle"},                   # no state_at
                   {"live_state": "idle", "state_at": NOW - 99999,
                    "state": "completed"}):
            self.assertFalse(work_of(build(t, agent(1, "task:1", **kw)),
                                     "task:1").warn, kw)

    def test_chip_text(self):
        a = agent(1, "task:1", display="Analyst-3", role="reviewer",
                  live_state="working", step="reading page 4")
        chip = work_of(build(task(1), a), "task:1").chip
        self.assertEqual(chip, '▶ Analyst-3 · reviewer · working · '
                               '"reading page 4"')
        done = agent(1, "task:1", display="A", state="completed",
                     output="3 findings", step="old step")
        chip = work_of(build(task(1), done), "task:1").chip
        self.assertTrue(chip.endswith('"3 findings"'))


class SortTest(unittest.TestCase):
    def order(self, *rows, stage):
        return keys(build(*rows), stage)

    def test_needs_me_order(self):
        rows = [
            task(1, "decision", due=day(5)),                    # tier 3
            task(2, "decision", due=day(-2)),                   # tier 1
            task(3),                                            # sign off, tier 2
            task(4),                                            # blocked, tier 0
            task(5, "decision", due=day(0)),                    # tier 1, later due
            task(6, "decision"),                                # tier 3, no due
            task(7),                                            # error, older
        ]
        agents = [
            agent(3, "task:3", state="completed", ts=NOW - 500),
            agent(4, "task:4", live_state="blocked", state_at=NOW - 100),
            agent(7, "task:7", live_state="error", state_at=NOW - 900),
            agent(8, live_state="blocked", blocked_kind="auth",
                  state_at=NOW - 50),
        ]
        got = self.order(*rows, *agents, stage=stages.NEEDS)
        self.assertEqual(got, ["task:7", "task:4", "ag:8", "task:2", "task:5",
                               "task:3", "task:1", "task:6"])

    def test_sign_offs_oldest_first(self):
        rows = [task(1), task(2),
                agent(1, "task:1", state="completed", ts=NOW - 60),
                agent(2, "task:2", state="completed", ts=NOW - 600)]
        self.assertEqual(self.order(*rows, stage=stages.NEEDS),
                         ["task:2", "task:1"])

    def test_mine_order(self):
        rows = [
            task(1),                                   # no due, created 01-01
            task(2, due=day(3)),
            task(3, due=day(0)),
            task(4, due=day(-1)),                      # overdue, newer due
            task(5, due=day(-4)),                      # overdue, oldest due
            task(6, due=day(3), priority=0),
            task(7, due=day(0), priority=1),
            task(8, priority=2),
            task(9, due=day(-1), date="2029-12-01"),
        ]
        got = self.order(*rows, stage=stages.MINE)
        self.assertEqual(got, ["task:5", "task:9", "task:4", "task:7",
                               "task:3", "task:6", "task:8", "task:2",
                               "task:1"])

    def test_mine_without_priority_is_due_then_creation(self):
        rows = [task(1, due=day(4), date="2030-01-05"),
                task(2, due=day(4), date="2030-01-02"),
                task(3, due=day(2)), task(4, date="2030-01-03"),
                task(5, date="2030-01-02")]
        self.assertEqual(self.order(*rows, stage=stages.MINE),
                         ["task:3", "task:2", "task:1", "task:5", "task:4"])

    def test_delegated_order(self):
        rows = [task(1), task(2), task(3), task(4)]
        agents = [
            agent(1, "task:1", live_state="working", state_at=NOW - 100),
            agent(2, "task:2", live_state="working", state_at=NOW - 5000),
            agent(3, "task:3", live_state="idle", state_at=NOW - 9000),   # stalled
            agent(5, live_state="working", state_at=NOW - 3000),
        ]
        got = self.order(*rows, *agents, stage=stages.DELEGATED)
        self.assertEqual(got, ["task:3", "task:2", "ag:5", "task:1"])

    def test_waiting_oldest_wait_first(self):
        rows = [task(1, waiting_on="A", date="2030-01-05"),
                task(2, waiting_on="B", date="2029-12-20"),
                task(3, tags=["waiting"], date="2030-01-02")]
        self.assertEqual(self.order(*rows, stage=stages.WAITING),
                         ["task:2", "task:3", "task:1"])

    def test_done_today_newest_first(self):
        rows = [task(1, closed_on=day(0), closed_at=at(8)),
                task(2, closed_on=day(0), closed_at=at(11)),
                task(3, closed_on=day(0)),
                agent(1, bucket="done", closed_at=at(10))]
        self.assertEqual(self.order(*rows, stage=stages.DONE),
                         ["task:2", "ag:1", "task:1", "task:3"])

    def test_equal_keys_are_settled_by_the_row_key(self):
        rows = [task(2), task(1)]
        for t in rows:
            t.ts = 1.0
        self.assertEqual(self.order(*rows, stage=stages.MINE),
                         ["task:1", "task:2"])

    def test_the_stage_order_is_fixed(self):
        rows = [task(1, closed_on=day(0), closed_at=at(8)),
                task(2, waiting_on="x"), task(3),
                task(4), agent(4, "task:4", live_state="working"),
                task(5, "decision")]
        self.assertEqual([w.stage for w in build(*rows)],
                         ["needs", "mine", "delegated", "waiting", "done"])


class MidnightTest(unittest.TestCase):
    def test_a_row_closed_today_leaves_at_midnight(self):
        t = task(1, closed_on=day(0), closed_at=at(23, 59))
        self.assertEqual(stage_of(build(t), "task:1"), stages.DONE)
        tomorrow = TODAY + dt.timedelta(days=1)
        self.assertEqual(build(t, today=tomorrow), [])

    def test_a_lone_agent_closed_today_leaves_at_midnight(self):
        a = agent(1, bucket="done", closed_at=at(23, 59))
        self.assertEqual(len(build(a)), 1)
        self.assertEqual(build(a, today=TODAY + dt.timedelta(days=1)), [])

    def test_due_cells_and_stages_follow_the_date(self):
        t = task(1, due=day(0))
        self.assertEqual(work_of(build(t), "task:1").cell, "today")
        later = build(t, today=TODAY + dt.timedelta(days=1))
        self.assertEqual(work_of(later, "task:1").cell, "1d late")
        self.assertEqual(work_of(later, "task:1").tone, "urgent")

    def test_waiting_age_grows_with_the_date(self):
        t = task(1, waiting_on="x", date=day(-2))
        self.assertEqual(work_of(build(t), "task:1").cell, "waiting 2d")
        later = build(t, today=TODAY + dt.timedelta(days=3))
        self.assertEqual(work_of(later, "task:1").cell, "waiting 5d")


class GroupAndCountTest(unittest.TestCase):
    def rows(self):
        return [task(1, "decision"), task(2), task(3, waiting_on="x"),
                task(4), agent(4, "task:4", live_state="working")]

    def test_groups_in_stage_order_with_empty_ones_left_out(self):
        groups = stages.stage_groups(build(*self.rows()))
        self.assertEqual([g.title for g in groups],
                         ["NEEDS ME", "MINE", "DELEGATED", "WAITING ON OTHERS"])
        self.assertEqual([g.key for g in groups],
                         ["needs", "mine", "delegated", "waiting"])
        self.assertTrue(groups[0].hot)
        self.assertEqual([i.key for i in groups[2].items], ["task:4"])

    def test_a_folded_agent_row_is_not_listed(self):
        groups = stages.stage_groups(build(*self.rows()))
        self.assertNotIn("ag:4", [i.key for g in groups for i in g.items])

    def test_needs_count(self):
        works = build(*self.rows())
        self.assertEqual(stages.needs_count(works), 1)
        self.assertEqual(stages.needs_count([]), 0)

    def test_nothing_gives_no_groups(self):
        self.assertEqual(stages.stage_groups(build()), [])

    def test_non_task_and_non_agent_rows_are_ignored(self):
        other = from_v1(itm.parse_item(raw("x:1")))
        self.assertEqual(build(other), [])


class WorkstreamTest(unittest.TestCase):
    def rows(self):
        return [task(1, tags=["alpha", "beta"]), task(2, tags=["alpha"]),
                task(3, tags=["gamma"]), task(4), agent(1, "task:2",
                live_state="working"), agent(9, live_state="working")]

    def test_counts_by_tag_then_name(self):
        works = build(*self.rows())
        self.assertEqual(stages.workstream_counts(works),
                         [("alpha", 2, False), ("beta", 1, False),
                          ("gamma", 1, False)])

    def test_configured_tags_come_first_and_only_when_present(self):
        works = build(*self.rows())
        got = stages.workstream_counts(works, ["gamma", "missing", "alpha"])
        self.assertEqual(got, [("gamma", 1, True), ("alpha", 2, True),
                               ("beta", 1, False)])

    def test_a_joined_agent_follows_its_task_and_a_lone_one_has_no_tag(self):
        works = build(*self.rows())
        self.assertEqual(sorted(keys(stages.in_workstream(works, "alpha"))),
                         ["task:1", "task:2"])
        self.assertIn("ag:9", keys(stages.in_workstream(works, None)))
        for tag in ("alpha", "beta", "gamma"):
            self.assertNotIn("ag:9", keys(stages.in_workstream(works, tag)))

    def test_choices(self):
        works = build(*self.rows())
        plain = stages.workstream_choices(works)
        self.assertEqual([c["id"] for c in plain],
                         ["", "alpha", "beta", "gamma"])
        self.assertEqual(plain[0]["label"], "All")
        self.assertEqual(plain[1]["label"], "#alpha")
        self.assertEqual(plain[1]["detail"], "2 rows")
        self.assertEqual(plain[2]["detail"], "1 row")
        marked = stages.workstream_choices(works, ["alpha"])
        self.assertTrue(marked[2]["detail"].endswith("other"))
        self.assertFalse(marked[1]["detail"].endswith("other"))

    def test_local_tags_count(self):
        t = task(1)
        t.local_tags = ("fresh",)
        self.assertEqual(stages.workstream_counts(build(t)),
                         [("fresh", 1, False)])


class DefensiveBuildTest(unittest.TestCase):
    def test_garbage_meta_never_raises(self):
        junk = [None, 5, [], {}, "x", True, math.nan, {"a": [1]}]
        rows = []
        for n, v in enumerate(junk):
            rows.append(task(n, waiting_on=v, closed_on=v, closed_at=v,
                             priority=v, delegated_to=v, outcome=v, due=v,
                             tags=v))
            rows.append(agent(n, f"task:{n}", live_state=v, blocked_kind=v,
                              step=v, state_at=v, output=v, pane=v,
                              returnable=v, display=v, bucket=v, state=v,
                              closed_at=v))
        works = build(*rows)
        self.assertTrue(all(w.stage in dict(stages.STAGES) for w in works))

    def test_the_same_rows_give_the_same_order_twice(self):
        rows = [task(n, due=day(n % 3)) for n in range(8)]
        first = keys(build(*rows))
        self.assertEqual(first, keys(build(*reversed(rows))))


class CardReadTest(unittest.TestCase):
    """launcher.card_of reads every agent row on every refresh."""

    def test_a_bad_bucket_does_not_raise(self):
        for bad in ([], ["x"], {"a": 1}, 5, None, True):
            a = agent(1, "task:1", bucket=bad)
            card = launcher.card_of(a)
            self.assertEqual(card.key, "task:1", bad)
        self.assertEqual(launcher.index_cards(
            [agent(1, "task:1", bucket=["x"])])["task:1"][1].state, "")

    def test_display_wins_over_name_in_the_badge(self):
        a = agent(1, "task:1", display="Analyst-3", name="a3", role="r",
                  state="in_progress")
        card = launcher.card_of(a)
        self.assertEqual(card.name, "Analyst-3")
        self.assertEqual(launcher.badge_text(card),
                         "▶ Analyst-3 · r · in progress")
        for bad in (None, 5, "", "  ", ["x"]):
            self.assertEqual(launcher.card_of(
                agent(1, "task:1", display=bad, name="a3")).name, "a3")


class SettingsTest(unittest.TestCase):
    def tasks(self, raw):
        return settings.validate({"tasks": raw})["tasks"]

    def test_defaults_keep_the_date_layout(self):
        self.assertEqual(settings.validate({})["tasks"], {
            "layout": "dates", "workstreams": [],
            "stall_min": stages.STALL_MIN_DEFAULT})
        self.assertEqual(self.tasks({})["layout"], "dates")
        self.assertEqual(self.tasks(None)["layout"], "dates")

    def test_a_full_block(self):
        got = self.tasks({"layout": "stages", "stall_min": 45,
                          "workstreams": ["Alpha", "#beta", "alpha"]})
        self.assertEqual(got, {"layout": "stages", "stall_min": 45,
                               "workstreams": ["alpha", "beta"]})

    def test_bad_values_are_settings_errors(self):
        bad = [{"layout": "grid"}, {"layout": 3}, {"stall_min": 0},
               {"stall_min": 1441}, {"stall_min": True}, {"stall_min": "9"},
               {"workstreams": "alpha"}, {"workstreams": [3]},
               {"workstreams": ["Bad Tag"]}, {"workstreams": ["a"] * 21},
               {"workstreams": ["x" * 65]}, {"nope": 1}]
        for raw in bad:
            with self.assertRaises(settings.SettingsError, msg=raw):
                settings.validate({"tasks": raw})
        with self.assertRaises(settings.SettingsError):
            settings.validate({"tasks": "stages"})


class WorkstreamPrefTest(unittest.TestCase):
    def test_saved_and_cleared(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = InboxStore(tmp)
            self.assertIsNone(store.workstream())
            store.set_workstream("alpha")
            self.assertEqual(InboxStore(tmp).workstream(), "alpha")
            store.set_workstream(None)
            self.assertIsNone(InboxStore(tmp).workstream())
            store.set_workstream(None)           # clearing twice is fine

    def test_bad_values_are_refused_and_never_read_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = InboxStore(tmp)
            for bad in ("Bad Tag", "", "x" * 65, 5, ["a"]):
                with self.assertRaises(ValueError):
                    store.set_workstream(bad)
            store.set_workstream("alpha")
            path = store.path
            doc = path.read_text().replace('"alpha"', '"Not A Tag"')
            path.write_text(doc)
            self.assertIsNone(InboxStore(tmp).workstream())

    def test_it_lives_beside_the_other_prefs(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = InboxStore(tmp)
            store.set_pref("thread_order", "oldest")
            store.set_workstream("alpha")
            again = InboxStore(tmp)
            self.assertEqual(again.get_pref("thread_order"), "oldest")
            self.assertEqual(again.workstream(), "alpha")


if __name__ == "__main__":
    unittest.main()
