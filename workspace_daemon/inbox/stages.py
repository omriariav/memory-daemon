"""The staged Tasks view (`tasks: {layout: stages}`): who holds the next move.

No Textual import. Pure functions of the rows already fetched, "today" and
"now" (both injected, so the stages are testable across midnight). The
sources know nothing about stages: the inbox builds the work rows.

A **work row** is one of
- a task row (a todo or a decision), with the agent row it was handed to
  folded in, or
- an agent row that no task row claims (a lone agent row).

Stage rules run top to bottom, the first match wins:

 1  closed today (a closed task row, or an agent row closed today)  DONE TODAY
 2  a joined or lone agent that is blocked or in error              NEEDS ME
 3  a joined or lone agent that finished and is not closed, or a
    pending note an agent queued (`meta.kind: agent_note`)          NEEDS ME
 4  a decision                                                      NEEDS ME
 5  a joined agent that is still running                            DELEGATED
 6  a task that waits (`meta.waiting_on`, or a `waiting` tag)       WAITING ON OTHERS
 7  any other task                                                  MINE
 8  a lone agent that is running                                    DELEGATED

An agent "waits for you" in rules 2 and 3 also when the source sent no
`live_state` and the Agents view puts the row under NEEDS YOU (`meta.bucket`
`needs_you`, else the section `urgent` or `needs_reply`). With a `live_state`
other than `working`, only an explicit `bucket: needs_you` counts.

The join (agent row to task row) is `agent.meta.source_key == task.key`, the
key the task launcher writes, then `task.meta.delegated_to == agent.key`.
Per task the newest open card wins, else the newest finished one (the rule of
`launcher.index_cards`); a closed card joins only a closed row. A card that
waits for you is never folded away or dropped: when it is not the card shown
on its task row it is a work row of its own.

Every reader below treats a missing or wrong-typed `meta` key as absent. Text
from `meta` is untrusted display text and is cleaned to one line.
"""
import datetime as dt
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Optional

from . import items as itm
from . import tasks
from . import views
from .models import fmt_age

# The stages, in the order the view lists them: (key, title).
NEEDS, MINE, DELEGATED, WAITING, DONE = (
    "needs", "mine", "delegated", "waiting", "done")
STAGES = ((NEEDS, "NEEDS ME"), (MINE, "MINE"), (DELEGATED, "DELEGATED"),
          (WAITING, "WAITING ON OTHERS"), (DONE, "DONE TODAY"))
STAGE_TITLES = dict(STAGES)

LIVE_STATES = ("working", "blocked", "done", "error", "idle")
BLOCKED_KINDS = ("permission", "question", "auth")
COMPLETED_STATES = ("completed", "done")
AGENT_KINDS = ("agent", "agent_note")
STALL_MIN_DEFAULT = 30       # minutes an idle, unfinished agent may sit
STALL_MIN_RANGE = (1, 1440)
DISPLAY_MAX = 40
STEP_MAX = 120
OUTPUT_MAX = 300
LABEL_MAX = 40

# Why an agent waits for you (the order of the NEEDS ME sort).
STOPPED, SIGNOFF = "stopped", "signoff"

_INF = float("inf")


# --- the agent facts ---------------------------------------------------------

def _line(meta, key, limit):
    value = meta.get(key)
    if not isinstance(value, str):
        return ""
    return itm.truncate(itm.clean_line(value), limit)


def _flag(meta, key):
    return meta.get(key) is True


@dataclass(frozen=True)
class AgentFacts:
    """What the staged view reads from an agent row's `meta` (all optional).

    `display` is the name to show, else the card's `name`, else the row's
    sender. `live` is `working`, `blocked`, `done`, `error`, `idle` or "".
    `since` is when the state last changed (`state_at`), else the row's time.
    """
    display: str
    role: str
    model: str
    effort: str
    live: str
    blocked_kind: str
    step: str
    state_at: Optional[float]
    stalled: bool           # the source says it has had no update for a while
    since: float
    output: str
    pane: bool
    returnable: bool
    state: str              # the card's state as words (`in progress`)
    completed: bool         # the card is finished (and may still be open)
    closed: bool
    closed_at: Optional[float]
    note: bool              # a pending note an agent queued for your approval


def agent_facts(item):
    """The `AgentFacts` of an agent row. Never raises: a bad type is absent."""
    meta = item.meta if isinstance(item.meta, dict) else {}
    live = meta.get("live_state")
    live = live if isinstance(live, str) and live in LIVE_STATES else ""
    kind = meta.get("blocked_kind")
    kind = kind if isinstance(kind, str) and kind in BLOCKED_KINDS else ""
    state_at = tasks.epoch_of(meta.get("state_at"))
    state = _line(meta, "state", LABEL_MAX)
    # A closed card is one the Agents view lists under DONE: `bucket: done`.
    # A finished card that waits for a sign-off is not closed.
    bucket = meta.get("bucket")
    closed = bucket == "done"
    completed = state in COMPLETED_STATES
    if not state:
        state = {"needs_you": "needs you", "working": "working",
                 "done": "done"}.get(bucket if isinstance(bucket, str) else "", "")
    name = (_line(meta, "display", DISPLAY_MAX) or _line(meta, "name", LABEL_MAX)
            or itm.truncate(itm.clean_line(getattr(item, "who", "") or ""),
                            LABEL_MAX))
    return AgentFacts(
        display=name, role=_line(meta, "role", LABEL_MAX),
        model=_line(meta, "model", LABEL_MAX),
        effort=_line(meta, "effort", LABEL_MAX), live=live, blocked_kind=kind,
        step=_line(meta, "step", STEP_MAX),
        state_at=state_at, stalled=_flag(meta, "stalled"),
        since=state_at if state_at is not None else float(item.ts),
        output=_line(meta, "output", OUTPUT_MAX),
        pane=_flag(meta, "pane"), returnable=_flag(meta, "returnable"),
        state=state.replace("_", " "), completed=completed, closed=closed,
        # The day it closed: `closed_at` when sent, else the row's own time
        # (the card's last update, which a close sets).
        closed_at=(tasks.epoch_of(meta.get("closed_at"))
                   or (float(item.ts) if closed else None)),
        note=meta.get("kind") == "agent_note")


def is_agent_row(item):
    """An agent row for the stage rules: `meta.kind` is `agent`, or
    `agent_note` (a note an agent queued for your approval)."""
    meta = item.meta if isinstance(item.meta, dict) else {}
    return meta.get("kind") in AGENT_KINDS


def agent_behind(item, work=None):
    """The agent row behind a row, or None. An agent row is its own agent. A
    task row uses the agent row folded into it (`work.agent`, the staged
    view's join), else the card started from it (`item.task[0]`). Any other
    row (a Slack ask, a mail row, even one a task was started from) has none.
    No filter: a closed task row, a closed or unreturnable agent and an agent
    without a pane all come back; the caller applies its own rule."""
    if item is None:
        return None
    if is_agent_row(item):
        return item
    if not tasks.is_task(item):
        return None
    agent = getattr(work, "agent", None)
    if agent is None:
        started = getattr(item, "task", None)
        agent = started[0] if started else None
    return agent


def display_of(item):
    """The name to show for an agent row: `meta.display`, else `meta.name`,
    else the row's sender. Cleaned, one line, at most 40 characters."""
    return agent_facts(item).display


def agent_need(facts, item):
    """Why the agent waits for you: `(kind, cell)` or None. `kind` is
    STOPPED (blocked, error, or the source says it needs you) or SIGNOFF
    (finished, not closed). A closed card never waits."""
    if facts.closed:
        return None
    if facts.note:
        return SIGNOFF, "approve note"
    if facts.live == "blocked":
        cell = (f"blocked: {facts.blocked_kind}" if facts.blocked_kind
                else "blocked")
        return STOPPED, cell
    if facts.live == "error":
        return STOPPED, "error"
    if facts.completed:
        return SIGNOFF, "sign off"
    meta = item.meta if isinstance(item.meta, dict) else {}
    if not facts.live:
        asks = views.agent_bucket(item) == "needs_you"
    else:
        asks = facts.live != "working" and meta.get("bucket") == "needs_you"
    return (STOPPED, "needs you") if asks else None


def resting(facts):
    """An unfinished agent that is idle, or reports `done` without its card
    being completed (its turn ended; nobody signed anything off)."""
    return facts.live in ("idle", "done") and not facts.completed


def is_stalled(facts, now, stall_min=STALL_MIN_DEFAULT):
    """An open, unfinished agent the source flags as stalled (`meta.stalled`),
    or a resting one whose state is older than `stall_min`."""
    if facts.completed or facts.closed:
        return False
    if facts.stalled:
        return True
    return (resting(facts) and facts.state_at is not None
            and now - facts.state_at >= stall_min * 60)


def source_key_of(item):
    """`meta.source_key` of an agent row, or ""."""
    meta = item.meta if isinstance(item.meta, dict) else {}
    key = meta.get("source_key")
    if isinstance(key, str) and key and len(key) <= 300:
        return key
    return ""


def chip_text(facts, now):
    """The agent chip: `▶ name · role · live state · "step or output"`."""
    state = facts.live or facts.state
    if resting(facts) and facts.state_at is not None:
        state = f"idle {fmt_age(now - facts.state_at)}"
    quote = facts.output if (facts.completed and facts.output) \
        else (facts.step or facts.output)
    parts = [p for p in (facts.display, facts.role, state) if p]
    if quote:
        parts.append(f'"{quote}"')
    return "▶ " + " · ".join(parts)


# --- the work row ------------------------------------------------------------

@dataclass
class Work:
    """One row of the staged view. `row` is the item listed (the task row, or
    the agent row when `lone`); `agent` is the agent row folded into a task
    row, or `row` itself for a lone one."""
    row: object
    stage: str
    cell: str               # the stage cell: `sign off`, `Thu`, `waiting 6d`
    tone: str               # palette key of the cell
    key: tuple              # the sort key inside the stage
    age: str
    agent: object = None
    facts: Optional[AgentFacts] = None
    chip: str = ""
    warn: bool = False      # the chip is drawn in the warning colour (stalled)
    lone: bool = False
    need: str = ""          # STOPPED, SIGNOFF or ""


def _due_num(day):
    return day.toordinal() if day is not None else _INF


def _closed_cell(at):
    if at is None:
        return "closed"
    return "closed " + time.strftime("%H:%M", time.localtime(at))


def _prio(item):
    value = tasks.priority_of(item)
    return value if value is not None else tasks.PRIORITY_MAX + 1


def _mine_key(item, today):
    due, created = tasks.due_of(item), tasks.created_of(item)
    prio, made = _prio(item), _due_num(created)
    if due is not None and due < today:
        return (0, due.toordinal(), prio, made, item.key)
    if due is not None and due == today:
        return (1, prio, made, item.key)
    return (2, prio, _due_num(due), made, item.key)


def _task_work(task, agent, facts, today, now, week_start, stall_min):
    """The work row of a task row (`agent` is the folded agent row or None);
    None when it has no place in the view (closed on an earlier day)."""
    created = tasks.created_of(task)
    age = tasks.age_label(created, today)
    due = tasks.due_of(task)
    chip = chip_text(facts, now) if facts is not None else ""
    stalled = facts is not None and is_stalled(facts, now, stall_min)
    base = dict(row=task, age=age, agent=agent, facts=facts, chip=chip,
                warn=stalled)
    # 1: closed today
    if tasks.is_closed(task):
        if tasks.closed_on_of(task) != today:
            return None
        at = tasks.closed_at_of(task)
        return Work(stage=DONE, cell=_closed_cell(at), tone="muted",
                    key=(-(at or 0.0), task.key), **base)
    need = agent_need(facts, agent) if facts is not None else None
    # 2 and 3: the agent waits for you
    if need is not None:
        kind, cell = need
        tone = "urgent" if kind == STOPPED else "ok"
        key = ((0, facts.since, task.key) if kind == STOPPED
               else (2, facts.since, task.key))
        return Work(stage=NEEDS, cell=cell, tone=tone, key=key, need=kind,
                    **base)
    # 4: a decision
    if tasks.task_type(task) == tasks.DECISION:
        late = due is not None and due <= today
        key = ((1, _due_num(due), _due_num(created), task.key) if late
               else (3, _due_num(due), _due_num(created), task.key))
        return Work(stage=NEEDS, cell="decide", tone="warn", key=key, **base)
    # 5: handed to an agent that is still running
    if facts is not None:
        cell = tasks.due_cell(due, today, week_start)
        return Work(stage=DELEGATED, cell=cell, tone="muted",
                    key=(1 if not stalled else 0, facts.since,
                         -float(agent.ts), task.key), **base)
    # 6: waits on someone
    who = tasks.waiting_on_of(task)
    if who:
        days = tasks.age_label(created, today)
        return Work(stage=WAITING,
                    cell="waiting" + ("" if days == "-" else f" {days}"),
                    tone="muted", key=(_due_num(created), task.key), **base)
    # 7: mine
    overdue = due is not None and due < today
    tone = "urgent" if overdue else "warn" if due == today else "muted"
    return Work(stage=MINE, cell=tasks.due_cell(due, today, week_start),
                tone=tone, key=_mine_key(task, today), **base)


def _lone_work(agent, facts, today, now, stall_min):
    """The work row of an agent row no task row shows; None when it has no
    place (closed on an earlier day, or closed with no known day)."""
    age = fmt_age(now - float(agent.ts))
    chip = chip_text(facts, now)
    stalled = is_stalled(facts, now, stall_min)
    base = dict(row=agent, age=age, agent=agent, facts=facts, chip=chip,
                warn=stalled, lone=True)
    if facts.closed:
        at = facts.closed_at
        if at is None or dt.date.fromtimestamp(at) != today:
            return None
        return Work(stage=DONE, cell=_closed_cell(at), tone="muted",
                    key=(-at, agent.key), **base)
    need = agent_need(facts, agent)
    if need is not None:
        kind, cell = need
        tone = "urgent" if kind == STOPPED else "ok"
        key = ((0, facts.since, agent.key) if kind == STOPPED
               else (2, facts.since, agent.key))
        return Work(stage=NEEDS, cell=cell, tone=tone, key=key, need=kind,
                    **base)
    cell = facts.live or facts.state or "working"
    if resting(facts) and facts.state_at is not None:
        cell = f"idle {fmt_age(now - facts.state_at)}"
    return Work(stage=DELEGATED, cell=cell, tone="muted",
                key=(1 if not stalled else 0, facts.since, -float(agent.ts),
                     agent.key), **base)


def _rank(agent, facts):
    """Which card a task row shows: the newest open one, else the newest (the
    rule of `launcher.index_cards`; the key only settles a tie)."""
    return (not facts.completed, float(agent.ts), agent.key)


def build(items, today, now=None, week_start=None,
          stall_min=STALL_MIN_DEFAULT):
    """The work rows of the staged view: every task row and every agent row
    that is not folded into one, with their stage, cell and sort key, in the
    order the view lists them (stage order, then the stage's sort key)."""
    now = time.time() if now is None else now
    task_rows = [i for i in items if tasks.is_task(i)]
    agent_rows = [i for i in items if is_agent_row(i) and i.feed != "hide"]
    facts = {a.key: agent_facts(a) for a in agent_rows}

    # The candidates of each task: the cards whose source_key is its key, then
    # the agent its `delegated_to` names (open tasks first, then by key, so
    # two tasks naming one agent are settled the same way every time).
    by_source = {}
    for a in agent_rows:
        sk = source_key_of(a)
        if sk and not facts[a.key].note:
            by_source.setdefault(sk, []).append(a)
    cands = {t.key: list(by_source.get(t.key, ())) for t in task_rows}
    claimed = {a.key for rows in cands.values() for a in rows}
    by_id = {a.key: a for a in agent_rows if not facts[a.key].note}
    for t in sorted(task_rows, key=lambda t: (tasks.is_closed(t), t.key)):
        agent = by_id.get(tasks.delegated_to_of(t))
        if agent is not None and agent.key not in claimed:
            cands[t.key].append(agent)
            claimed.add(agent.key)

    works, shown_agents, hidden_agents = [], set(), set()
    for t in task_rows:
        closed = tasks.is_closed(t)
        # An open row joins an open card; a closed row joins a closed one.
        pool = [a for a in cands[t.key] if facts[a.key].closed == closed]
        best = max(pool, key=lambda a: _rank(a, facts[a.key]), default=None)
        if best is not None:
            shown_agents.add(best.key)
        for a in cands[t.key]:
            if a is not best:
                # Not the card on the row. A card that waits for you, or one
                # that works on for a closed row, is listed on its own; the
                # others stay in the Agents view.
                if not (agent_need(facts[a.key], a) or
                        (closed and not facts[a.key].closed)):
                    hidden_agents.add(a.key)
        work = _task_work(t, best, facts[best.key] if best else None, today,
                          now, week_start, stall_min)
        if work is not None:
            works.append(work)
    for a in agent_rows:
        if a.key in shown_agents or a.key in hidden_agents:
            continue
        work = _lone_work(a, facts[a.key], today, now, stall_min)
        if work is not None:
            works.append(work)
    order = {key: n for n, (key, _t) in enumerate(STAGES)}
    works.sort(key=lambda w: (order[w.stage], w.key))
    return works


def stage_groups(works):
    """`views.Group`s of the work rows' items, in stage order, empty stages
    left out. NEEDS ME is drawn like an urgent group."""
    buckets = OrderedDict((key, []) for key, _t in STAGES)
    for w in works:
        buckets[w.stage].append(w.row)
    return [views.Group(key, STAGE_TITLES[key], rows, hot=key == NEEDS)
            for key, rows in buckets.items() if rows]


def needs_count(works):
    """The rows in NEEDS ME: the first number on the tab."""
    return sum(1 for w in works if w.stage == NEEDS)


# --- workstreams (a tag, for now) -------------------------------------------

def work_tags(work):
    """The tags of a work row: those of its task row. A lone agent row has
    none."""
    return [] if work.lone else tasks.tags_of(work.row)


def workstream_counts(works, configured=()):
    """`[(tag, rows, listed)]` for the picker: the tags of the task rows with
    how many rows carry each. The `configured` tags (`tasks.workstreams`) come
    first, in that order, and only when a row has them (`listed` True); the
    others follow by count (then name) with `listed` False."""
    counts = {}
    for w in works:
        for tag in work_tags(w):
            counts[tag] = counts.get(tag, 0) + 1
    out = [(t, counts[t], True) for t in configured if t in counts]
    rest = sorted((t for t in counts if t not in configured),
                  key=lambda t: (-counts[t], t))
    return out + [(t, counts[t], False) for t in rest]


def in_workstream(works, tag):
    """The work rows with `tag` on their task row (all of them for None)."""
    if tag is None:
        return list(works)
    return [w for w in works if tag in work_tags(w)]


def workstream_choices(works, configured=()):
    """The `f` picker's choices (`ChoicePicker` dicts): `All`, then the tags.
    A tag that is not in `tasks.workstreams` reads `other` when some are."""
    counts = workstream_counts(works, configured)
    out = [{"id": "", "label": "All", "detail": f"{len(works)} rows"}]
    for tag, n, listed in counts:
        detail = f"{n} row" + ("" if n == 1 else "s")
        if configured and not listed:
            detail += " · other"
        out.append({"id": tag, "label": "#" + tag, "detail": detail})
    return out
