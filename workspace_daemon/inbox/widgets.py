"""Widgets: header, queue, thread view, draft pane, hint bar."""
import datetime as dt
import time

from rich.cells import cell_len
from rich.style import Style
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Input, OptionList, Static, TextArea
from textual.widgets.option_list import Option

from . import __version__, bidi, slackfmt
from . import health as healthmod
from . import launcher
from . import stages
from . import tasks as tasksmod
from .items import STATUS_MAX
from .models import (OWE_QUOTE_CHARS, OWE_QUOTE_LINES, SOURCES, fmt_age,
                     owe_action, owe_message, owes, thread_fixed, thread_note)
from .views import VIEWS, is_agent


class WordInput(Input):
    """`Input` with the macOS word keys. iTerm2 sends Option+Left as
    `alt+left`, and Textual binds a word jump to `ctrl+left` only."""
    BINDINGS = [
        Binding("alt+left", "cursor_left_word", show=False),
        Binding("alt+right", "cursor_right_word", show=False),
        Binding("alt+shift+left", "cursor_left_word(True)", show=False),
        Binding("alt+shift+right", "cursor_right_word(True)", show=False),
        # Textual binds alt+backspace to delete_right_word on an Input
        Binding("alt+backspace", "delete_left_word", show=False),
        Binding("alt+delete", "delete_right_word", show=False),
    ]


class LineInput(WordInput):
    """A one-line `Input` that keeps all of a pasted text, not only its first
    line: the lines are joined with a space. `max_length` still refuses an
    insert that would make the line too long."""

    def _on_paste(self, event):
        text = " ".join((event.text or "").split())
        if text:
            selection = self.selection
            if selection.is_empty:
                self.insert_text_at_cursor(text)
            else:
                self.replace(text, *selection)
        event.prevent_default()      # Input's own handler keeps one line only
        event.stop()


class WordTextArea(TextArea):
    """`TextArea` with the same Option word jumps. Textual already binds
    alt+backspace and alt+delete to the word deletes, so they are not here."""
    BINDINGS = [
        Binding("alt+left", "cursor_word_left", show=False),
        Binding("alt+right", "cursor_word_right", show=False),
        Binding("alt+shift+left", "cursor_word_left(True)", show=False),
        Binding("alt+shift+right", "cursor_word_right(True)", show=False),
    ]


SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
SAVED_GLYPH = "◆"  # an item in memory (saved here with m, or by the daemon)
THREAD_GLYPH = "◇"  # only the item's Slack thread is in memory
PEOPLE_MIN = 8     # cells of people a task row keeps before its tag chips take the rest
ITEM_PREFIX = "i:"  # Option id of an item row; item ids are arbitrary text


def palette(app):
    from textual.color import Color
    v = app.get_css_variables()
    g = v.get
    muted = Color.parse(g("foreground", "#ffffff")).blend(
        Color.parse(g("background", "#000000")), 0.42).hex
    return {
        "fg": g("foreground", "#ffffff"), "muted": muted,
        "primary": g("primary", "#5588ff"), "urgent": g("error", "#ff5555"),
        "warn": g("warning", "#ffaa00"), "ok": g("success", "#55dd77"),
        "accent": g("accent", "#55ccff"), "bg": g("background", "#000000"),
        "panel": g("panel", "#222222"), "mine": g("secondary", "#bb99ff"),
        "link": g("accent", "#55ccff"), "chip_fg": g("background", "#000000"),
        "chip_bg": g("primary", "#5588ff"), "code_bg": g("panel", "#222222"),
        "code_fg": g("warning", "#ffaa00"),
    }


def rel(now, ts):
    """`3m ago` for the past, `in 2h` for a time ahead (an invite's start)."""
    if ts > now + 60:
        return "in " + fmt_age(ts - now)
    return f"{fmt_age(now - ts)} ago"


def ago(now, ts):
    """`just now` under a minute, else `3m ago`."""
    return "just now" if now - ts < 60 else f"{fmt_age(now - ts)} ago"


def fit(s, width):
    """Truncate to `width` cells with an ellipsis (logical order)."""
    if width <= 0:
        return ""
    if cell_len(s) <= width:
        return s
    while s and cell_len(s) > width - 1:
        s = s[:-1]
    return s + "…"


def vis(s, visual):
    """Single-line version of s for display: visual order when `visual`."""
    return bidi.visual_lines(s, 10**6, visual)[0]


def fuzzy(query, hay):
    """Subsequence match score (higher is better), None when no match."""
    q, h = query.lower(), hay.lower()
    pos, score, prev = 0, 0, -2
    for ch in q:
        i = h.find(ch, pos)
        if i < 0:
            return None
        score += 3 if i == prev + 1 else 1
        if i == 0 or h[i - 1] in " #-_:":
            score += 2
        prev, pos = i, i + 1
    return score


def body_text(item, text, pal, width, visual):
    """A thread message body: Slack mrkdwn for Slack, plain otherwise."""
    if item.source == "slack":
        return slackfmt.render(text, pal, width, visual)
    return slackfmt.render_plain(text, pal, width, visual)


class SelectableText(Static):
    """Static text with Textual's mouse selection (a drag starting here stays
    inside this widget's parent pane; ctrl+c copies it).

    Off in visual bidi mode: the displayed Hebrew is already reordered, so a
    selection would copy backwards text. `y`/`Y` copy the logical text.
    """

    @property
    def allow_select(self):
        return not getattr(self.app, "bidi", False)


class Queue(OptionList):
    """The grouped queue. Rows are Options keyed `i:<item id>`; the group
    headers (a section, a person, a routine) are disabled Options.

    Enter opens the row menu (0.13.0; it used to select, which moved the focus
    to the detail pane of a Feed row: that is tab now). A mouse click still
    selects."""

    BINDINGS = [Binding("enter", "row_menu", show=False)]

    def __init__(self, **kw):
        super().__init__(**kw)
        self.rows = []
        self.first_idx = {}

    def action_row_menu(self):
        self.app.action_row_menu()

    def scroll_to_highlight(self, top=False):
        """As the list does, but the first row also shows its group header
        (Home, g and PgUp stop on the first row, header above it)."""
        super().scroll_to_highlight(top)
        first = next((n for n, o in enumerate(self.options)
                      if not o.disabled), None)
        if first is not None and self.highlighted == first:
            self.scroll_to(y=0, animate=False, immediate=True)

    def on_resize(self, _event):
        # A shorter pane can leave the cursor row below its edge.
        self.call_after_refresh(self.scroll_to_highlight)

    def action_first(self):
        super().action_first()
        self.scroll_to_highlight()      # also when the cursor was on it

    def action_last(self):
        super().action_last()
        self.scroll_to_highlight()

    def _restore_scroll(self, y):
        """After a rebuild: the viewport where it was (a redraw must not move
        what the reader scrolled to), then the least scrolling that shows the
        cursor row."""
        if not self.is_mounted:
            return
        self._update_lines()
        self.scroll_to(y=min(max(0, y), self.max_scroll_y), animate=False,
                       immediate=True)
        hl = self.highlighted
        if hl is None or hl not in self._index_to_line:
            return
        top = self._index_to_line[hl]
        bottom = top + self._heights[hl] - 1
        height = self.scrollable_content_region.height
        cur = self.scroll_offset.y
        if top < cur:
            cur = top
        elif bottom >= cur + height:
            cur = bottom - height + 1
        if cur != self.scroll_offset.y:
            self.scroll_to(y=cur, animate=False, immediate=True)

    def _page(self, step):
        """PgUp/PgDn: a page of lines. A page that lands on a group header
        (a disabled option) must not clear the cursor."""
        before = self.highlighted
        if step > 0:
            super().action_page_down()
        else:
            super().action_page_up()
        if self.highlighted is None and self.options:
            enabled = [n for n, o in enumerate(self.options) if not o.disabled]
            if enabled:
                self.highlighted = enabled[-1 if step > 0 else 0]
            elif before is not None:
                self.highlighted = before

    def action_page_up(self):
        self._page(-1)

    def action_page_down(self):
        self._page(1)

    def build(self, groups, pal, now, keep=None, ghost=None, ghost_group=None,
              ghost_at=None, visual=False, today=None, reset_scroll=False,
              week_start=None, works=None):
        """Draw `groups` (`views.Group`). A group with no rows is skipped,
        unless it is `keep_empty` (then a dash stands in). `ghost` is a row
        that just left `ghost_group` at position `ghost_at`. `today` (a
        `datetime.date`, default the local date) is what a task row's due cell
        counts from. `works` (`{item key: stages.Work}`) draws the rows it
        names as the staged Tasks view's work rows."""
        width = max(24, (self.size.width or 40) - 1)
        # `reset_scroll`: another list (a view or a filter changed), so it
        # starts at the top instead of at the old offset.
        keep_y = self.scroll_y if self.options and not reset_scroll else None
        # Where the kept row was in the old list: if it is gone (a poll
        # dropped it, or gave it a new id), the cursor stays at that place
        # instead of jumping to the top.
        was_at = None
        if keep and not reset_scroll:
            was_at = next((n for n, r in enumerate(self.rows)
                           if r.key == keep), None)
        self.today = today or dt.date.today()
        self.week_start = week_start      # the work week's first day, or None
        self.works = works or {}
        opts = []
        self.rows = []
        first_idx = {}
        for g in groups:
            rows = g.items
            if not rows and not g.keep_empty and not (
                    ghost is not None and ghost_group == g.key):
                continue
            col = pal["urgent"] if g.hot else pal["muted"]
            head = Text()
            head.append(g.title, Style(color=col, bold=True))
            head.append("  " + (g.tail or str(len(rows))),
                        Style(color=col if g.hot else pal["muted"]))
            opts.append(Option(head, disabled=True, id=f"hdr:{g.key}"))
            first_idx[g.key] = len(opts)
            if not rows and ghost is None:
                opts.append(Option(Text("  –", Style(color=pal["muted"])),
                                   disabled=True, id=f"empty:{g.key}"))
                first_idx[g.key] = -1
                continue
            for n, it in enumerate(rows):
                if ghost is not None and ghost_group == g.key and ghost_at == n:
                    opts.append(self._ghost_opt(ghost, width, pal, visual))
                opts.append(Option(self._row(it, width, pal, now, visual),
                                   id=ITEM_PREFIX + it.key))
                self.rows.append(it)
            if (ghost is not None and ghost_group == g.key
                    and ghost_at is not None and ghost_at >= len(rows)):
                opts.append(self._ghost_opt(ghost, width, pal, visual))
        self.first_idx = first_idx
        self.clear_options()
        self.add_options(opts)
        target = None
        if keep:
            try:
                target = self.get_option_index(ITEM_PREFIX + keep)
            except Exception:
                target = None
        if target is None and self.rows:
            near = self.rows[min(was_at, len(self.rows) - 1)
                             if was_at is not None else 0]
            target = self.get_option_index(ITEM_PREFIX + near.key)
        if reset_scroll:
            self.scroll_to(y=0, animate=False, immediate=True)
        self.highlighted = target
        if keep_y is not None:
            # clear_options and the highlight scroll the list on their own:
            # put the viewport back at once (the new rows are already laid
            # out), so no frame is painted at the snapped offset.
            self._restore_scroll(keep_y)

    def _task_row(self, it, width, pal, visual):
        """A task: glyph, title, the due cell and the age on the first line,
        the people (first names, `+n`) under it. An overdue row is drawn like
        an urgent one."""
        today = getattr(self, "today", None) or dt.date.today()
        due = tasksmod.due_of(it)
        overdue = due is not None and due < today
        col = pal["urgent"] if overdue else pal["primary"]
        cell = tasksmod.due_cell(due, today, getattr(self, "week_start", None))
        age = tasksmod.age_label(tasksmod.created_of(it), today)
        right = f"{cell:>7} {age:>4}"
        t = Text(no_wrap=True, overflow="ellipsis")
        t.append(f" {tasksmod.GLYPHS[tasksmod.task_type(it)]} ",
                 Style(color=col, bold=True))
        title = fit(vis(it.gist, visual),
                    max(8, width - 4 - cell_len(right) - 1))
        t.append(title, Style(bold=True, color=pal["urgent"] if overdue else None))
        pad = max(1, width - t.cell_len - cell_len(right))
        t.append(" " * pad)
        t.append(f"{cell:>7}", Style(
            color=pal["urgent"] if overdue else pal["warn"] if due == today
            else pal["muted"], bold=overdue or due == today))
        t.append(f" {age:>4}", Style(color=pal["muted"]))
        t.append("\n")
        people = tasksmod.people_compact(tasksmod.people_of(it))
        badge = task_badge(it)
        room = width - 4 - (cell_len(badge[0]) + 2 if badge else 0)
        tags = tasksmod.tags_of(it)
        # The chips are measured first, with the people kept to PEOPLE_MIN
        # cells (or less when they are shorter); the people get the rest.
        chips = tasksmod.tags_compact(
            tags, room - 2 - min(cell_len(people) or 1, PEOPLE_MIN),
            cell_len) if tags else ""
        people_room = room - cell_len(chips) - 2 if chips else room
        shown = vis(fit(people, max(0, people_room)), visual) or "-"
        t.append("   " + shown, Style(color=pal["muted"]))
        if chips:      # tags the source has not taken yet are italic
            t.append("  " + vis(chips, visual), Style(
                color=pal["accent"], italic=it.tags_syncing))
        if badge:
            t.append("  " + badge[0], Style(color=pal[badge[1]]))
        return t

    def _work_row(self, it, work, width, pal, visual):
        """A row of the staged Tasks view: a marker, the title, the stage cell
        and the age on the first line; under it the agent chip, the people
        and the tags (a lone agent row: its role and what it is doing)."""
        col = pal.get(work.tone, pal["primary"])
        task = tasksmod.is_task(it)
        if work.stage == stages.DONE:
            mark = "✓"
        elif task:
            mark = tasksmod.GLYPHS[tasksmod.task_type(it)]
        else:
            mark = "●"
        title = it.gist if task else work.facts.display
        right = f"{work.cell} {work.age:>4}"
        hot = work.tone == "urgent"
        t = Text(no_wrap=True, overflow="ellipsis")
        t.append(f" {mark} ", Style(color=col, bold=True))
        t.append(fit(vis(title, visual),
                     max(8, width - 4 - cell_len(right) - 1)),
                 Style(bold=True, color=pal["urgent"] if hot else None,
                       dim=work.stage == stages.DONE))
        t.append(" " * max(1, width - t.cell_len - cell_len(right)))
        t.append(work.cell, Style(color=col, bold=hot or work.tone == "warn"))
        t.append(f" {work.age:>4}", Style(color=pal["muted"]))
        t.append("\n")
        room = width - 4
        if not task:
            facts = work.facts
            quote = facts.step or facts.output or it.gist
            line = " · ".join(p for p in (facts.role, quote) if p)
            t.append("   " + vis(fit(line, room), visual),
                     Style(color=pal["muted"]))
            return t
        tags = tasksmod.tags_of(it)
        people = tasksmod.people_compact(tasksmod.people_of(it))
        chips = tasksmod.tags_compact(tags, max(0, min(room // 3, 28)),
                                      cell_len) if tags else ""
        people = fit(people, min(cell_len(people), PEOPLE_MIN * 2))
        rest = (cell_len(chips) + 2 if chips else 0) + (
            cell_len(people) + 2 if people else 0)
        chip = fit(vis(work.chip, visual), max(10, room - rest)) \
            if work.chip else ""
        parts = []              # (text, color, italic)
        if chip:
            ccol = ("warn" if work.warn else
                    "ok" if work.facts and work.facts.completed else "primary")
            parts.append((chip, pal[ccol], False))
        if people:
            parts.append((vis(people, visual), pal["muted"], False))
        if chips:      # tags the source has not taken yet are italic
            parts.append((vis(chips, visual), pal["accent"], it.tags_syncing))
        t.append("   ")
        for n, (text, color, italic) in enumerate(parts or [("-", pal["muted"], False)]):
            t.append(("  " if n else "") + text,
                     Style(color=color, italic=italic))
        return t

    def _row(self, it, width, pal, now, visual):
        t = self._row_body(it, width, pal, now, visual)
        if getattr(it, "returning", False):   # a comment waits or is being sent
            t.append("\n   returning…", Style(color=pal["warn"], italic=True))
        return t

    def _row_body(self, it, width, pal, now, visual):
        work = getattr(self, "works", {}).get(it.key)
        if work is not None:
            return self._work_row(it, work, width, pal, visual)
        if tasksmod.is_task(it):
            return self._task_row(it, width, pal, visual)
        urgent = it.section == "urgent"
        age = rel(now, it.ts) if it.ts > now + 60 else fmt_age(now - it.ts)
        if it.kind == "nudge" and it.draft:
            age = "⏰ " + age
        mark = "●" if urgent else ("↻" if it.kind == "nudge" else ("·" if it.kind == "fyi" else "○"))
        resolved = it.resolved
        if resolved:
            mark = "✓"
        t = Text(no_wrap=True, overflow="ellipsis")
        t.append(f" {mark} ", Style(color=pal["ok"] if resolved else pal["urgent"] if urgent else pal["primary"]))
        glyph, scol, _ = SOURCES.get(it.source, SOURCES["other"])
        t.append(glyph + " ", Style(color=pal[scol], bold=True))
        arrow = it.direction
        if arrow:      # ← waits on you, → you wait on them
            t.append(arrow + " ", Style(color=pal["muted"], bold=True))
        who = fit(vis(it.who, visual), max(8, width // 2 - 2))
        t.append(who, Style(bold=True, color=pal["urgent"] if urgent else None))
        if it.meta.get("kind") == "invite":
            t.append(" · invite", Style(color=pal["muted"]))
        if it.hint:
            t.append(" !", Style(color=pal["warn"], bold=True))
        if it.saved:  # saved to memory (m): a small glyph, the row stays
            t.append(" " + SAVED_GLYPH, Style(color=pal["ok"]))
        elif it.thread_memory_id:  # its thread is in memory, not this message
            t.append(" " + THREAD_GLYPH, Style(color=pal["muted"]))
        marked = it.saved or bool(it.thread_memory_id)
        tags = agent_marks(it)
        tags_w = sum(cell_len(text) + 2 for text, _col in tags)
        where = fit(it.where, max(0, width - cell_len(who) - cell_len(age) - 9
                                  - (2 if arrow else 0)
                                  - (9 if it.meta.get("kind") == "invite" else 0)
                                  - (2 if marked else 0) - (2 if it.hint else 0)
                                  - tags_w))
        if where:
            t.append("  " + where, Style(color=pal["muted"]))
        for text, col in tags:
            t.append("  " + text, Style(color=pal[col], bold=col == "warn"))
        pad = max(1, width - t.cell_len - cell_len(age))
        t.append(" " * pad + age, Style(color=pal["urgent"] if urgent else pal["muted"]))
        t.append("\n")
        badges = row_badges(it, width)
        gist = fit(it.gist, width - 4 - sum(cell_len(b[0]) + 2
                                            for b in badges))
        t.append("   " + vis(gist, visual), Style(color=pal["muted"]))
        for text, col in badges:
            t.append("  " + vis(text, visual), Style(color=pal[col]))
        return t

    def _ghost_opt(self, it, width, pal, visual):
        t = Text(no_wrap=True)
        t.append(" ✓ ", Style(color=pal["ok"], bold=True))
        t.append(fit(vis(it.who, visual), width - 6), Style(color=pal["muted"], strike=True))
        t.append("\n   handled", Style(color=pal["ok"], italic=True))
        return Option(t, disabled=True, id="ghost")


class ThreadView(VerticalScroll):
    can_focus = True
    _shown = None      # (item key, newest_first) of the last drawing
    _drawn_width = None    # the text width of the last drawing
    # Keeping the reader's place when a message lands on top (see `show`):
    # the content size at the last drawing that found the pane laid out.
    # The next layout with another content size uses it up.
    _keep_from = None

    def watch_virtual_size(self, _old, new):
        """The pane was laid out and its content has another size (Textual
        calls this when `virtual_size` changes): move the scroll position by
        what the content grew since `_keep_from`, once.

        This runs at the pane's own layout, whenever that comes (a callback
        after the next refresh ran before it when a modal screen was open,
        and saw no growth). One redraw of the app draws this pane more than
        once (the queue list re-announces its highlighted row), and a second
        drawing can come before the first one's layout: the drawings share
        one baseline, and the layout uses it up, so they do not move the
        reader twice. A layout at another width is a re-wrap, not a message:
        it uses the baseline up and moves nothing."""
        kept, self._keep_from = self._keep_from, None
        if kept is None or new.width != kept.width:
            return
        delta = new.height - kept.height
        if delta and self.scroll_y > 0:
            self.scroll_to(y=max(0, self.scroll_y + delta), animate=False,
                           immediate=True)

    @staticmethod
    def _laid_out(body):
        """True when the layout has caught up with the last drawing: the
        body is as tall as its text needs at the width it has."""
        have = body.content_size
        return have.height == body.get_content_height(
            body.container_size, body.app.size, have.width)

    def compose(self) -> ComposeResult:
        yield SelectableText("", id="thread-body")

    def show(self, item, pal, now, visual, newest_first=False, today=None,
             remind=None, work=None):
        """Draw the item and its thread. The thread is stored oldest first;
        with `newest_first` the latest message is drawn first (the note and
        the item header stay on top) and a dim marker closes the list at the
        thread's first message. A task is drawn as a detail card instead (see
        `task_detail`)."""
        body = self.query_one("#thread-body", Static)
        width = max(30, (self.size.width or 60) - 4)
        # A redraw of the same item (a refresh, a resize) keeps the scroll
        # position; another item, or the other thread order, starts at the top.
        shown = (None if item is None else item.key, newest_first,
                 remind is not None)
        fresh = shown != self._shown
        self._shown = shown
        rewrap = width != self._drawn_width
        self._drawn_width = width
        # The order the thread is drawn in: a fixed list stays top-down.
        newest_first = (newest_first and item is not None
                        and not thread_fixed(item))
        if fresh or rewrap or not newest_first or self.scroll_y <= 0:
            # Another item, a thread drawn top-down, or another width (the
            # change in height is a re-wrap then): nothing to keep.
            self._keep_from = None
        elif self._laid_out(body):
            # Same item, newest message first: a new message lands on top.
            # Keep the reader's place by the change in content height at
            # the pane's next layout (see watch_virtual_size).
            self._keep_from = self.virtual_size
        # Else an earlier drawing still waits for its layout: what it left
        # stands (its baseline, or none after a re-wrap).
        if item is None:
            body.update(Text("Nothing selected.", Style(color=pal["muted"], italic=True)))
            return
        if tasksmod.is_task(item):
            today = today or dt.date.today()
            body.update(remind_card(item, pal, width, visual, today, now,
                                    remind) if remind is not None else
                        task_detail(item, pal, width, visual, today,
                                    work=work, now=now))
            if fresh:
                self.scroll_home(animate=False)
            return
        out = Text()
        out.append(vis(item.who, visual), Style(bold=True, color=pal["urgent"] if item.section == "urgent" else pal["primary"]))
        glyph, scol, label = SOURCES.get(item.source, SOURCES["other"])
        out.append("  " + glyph + " ", Style(color=pal[scol], bold=True))
        out.append(f"{label} · {item.where}  ·  {rel(now, item.ts)}\n", Style(color=pal["muted"]))
        out.append("─" * min(width, 60) + "\n", Style(color=pal["muted"]))
        owing = owes(item)
        if owing:   # I OWE: what is owed first, the thread below it
            out.append_text(owe_block(item, pal, now, width, visual))
        elif item.direction == "←":
            out.append(f"← {vis(item.who, visual)} waits on you · asked "
                       f"{ago(now, item.ts)}\n", Style(color=pal["muted"]))
        elif item.direction == "→":
            out.append(f"→ you wait on {vis(item.who, visual)} · asked "
                       f"{ago(now, item.ts)}\n", Style(color=pal["muted"]))
        if item.hint:  # e.g. an RSVP the calendar never confirmed
            out.append("! " + item.hint + "\n", Style(color=pal["warn"], bold=True))
        if item.away:  # the person is away (meta.away_note / away_until)
            out.append("! " + vis(item.away, visual) + (
                " · nudge held" if item.kind == "nudge" else "") + "\n",
                Style(color=pal["warn"]))
        if item.memory_id:  # already saved to memory (the ◆ of the row)
            out.append(f"{SAVED_GLYPH} In memory: {item.memory_id}\n",
                       Style(color=pal["ok"]))
        elif item.thread_memory_id:
            out.append(f"{THREAD_GLYPH} Thread in memory: "
                       f"{item.thread_memory_id}\n", Style(color=pal["muted"]))
        note = thread_note(item)
        if note:  # one dim line above the thread; alone when the thread is empty
            out.append(vis(note, visual) + "\n", Style(color=pal["muted"], dim=True))
            if item.messages:
                out.append("\n")
        elif not item.messages:
            out.append(vis(item.gist, visual) + "\n", Style(color=pal["fg"]))
        messages = list(reversed(item.messages)) if newest_first \
            else item.messages
        if owing and messages:
            out.append("─ thread ─\n", Style(color=pal["muted"], dim=True))
        for m in messages:
            when = dt.datetime.fromtimestamp(m.ts).strftime("%H:%M")
            out.append(f"{vis(m.who, visual)}", Style(bold=True, color=pal["mine"] if m.mine else pal["fg"]))
            out.append(f"  {when}  {rel(now, m.ts)}\n", Style(color=pal["muted"]))
            out.append_text(body_text(item, m.text, pal, width, visual))
            out.append("\n\n")
        if newest_first and len(messages) > 1 and not note:
            # With a thread note the list may be a cut one (the note says so):
            # the last message drawn is then not known to be the first.
            out.append("─ thread start ─\n", Style(color=pal["muted"], dim=True))
        body.update(out)
        if fresh:
            self.scroll_home(animate=False)


def _quote(item, text, pal, width, visual):
    """`text` (a message) trimmed to a few lines, drawn after a bar."""
    lines = text.strip().split("\n")
    cut = len(lines) > OWE_QUOTE_LINES
    text = "\n".join(lines[:OWE_QUOTE_LINES])
    if len(text) > OWE_QUOTE_CHARS:
        text, cut = text[:OWE_QUOTE_CHARS].rstrip(), True
    if cut:
        text += " …"
    body = body_text(item, text, pal, max(20, width - 4), visual)
    bar = Style(color=pal["warn"])
    out = Text()
    for line in body.split("\n", allow_blank=True):
        out.append("  │ ", bar)
        out.append_text(line)
        out.append("\n")
    return out


def owe_block(item, pal, now, width, visual):
    """The block that opens the Thread pane of an I OWE item: who waits and
    since when, the message that creates the obligation (quoted, a few lines)
    and what is to be done. The full thread follows it."""
    out = Text()
    owed = owe_message(item)
    who, ts, text = owed.who, owed.ts, owed.text
    # Who waits: the item's sender, or the author of the message when that is
    # someone else (the sender said nothing after your reply).
    person = vis(item.who if owed.by_sender else who, visual)
    head = Style(bold=True, color=pal["warn"])
    out.append("YOU OWE", head)
    if (item.meta.get("kind") if isinstance(item.meta, dict) else None) \
            == "invite":
        when = ("starts " + rel(now, ts) if ts > now + 60
                else "started " + rel(now, ts))
        line = f"  an RSVP is due · {when}"
        if item.who and item.who != "calendar invite":
            line = f"  {person} is waiting for your RSVP · {when}"
    else:
        line = f"  {person} waits on you · asked {ago(now, ts)}"
    out.append(line + "\n", Style(color=pal["muted"]))
    if text.strip():
        out.append_text(_quote(item, text, pal, width, visual))
    if owed.nudges:
        gap = owed.nudges[-1] - ts
        later = "right after" if gap < 60 else f"{fmt_age(gap)} later"
        count = "" if len(owed.nudges) == 1 else f" {len(owed.nudges)} times, last"
        out.append(f"  + nudged{count} {later}\n",
                   Style(color=pal["muted"], dim=True))
    action = owe_action(item) or f"Reply to {person}"
    out.append("  To do: ", Style(bold=True, color=pal["fg"]))
    out.append(vis(action, visual) + "\n", Style(color=pal["fg"]))
    out.append("─" * min(width, 60) + "\n", Style(color=pal["muted"]))
    return out


def task_detail(item, pal, width, visual, today, work=None, now=None):
    """The detail card of a task: title, type, due, created date, people,
    the evidence (wrapped) and the source ids. In the staged layout (`work`
    is the task's `stages.Work`) it adds, each only when it has something to
    say: the stage, the agent it was handed to (name, role, model, state and
    its age, step), the agent's output, who the task waits on and, for a row
    closed today, when and with what outcome."""
    out = Text()
    muted = Style(color=pal["muted"])
    due = tasksmod.due_of(item)
    overdue = due is not None and due < today
    kind = tasksmod.task_type(item)
    out.append(f"{tasksmod.GLYPHS[kind]} ", Style(
        color=pal["urgent"] if overdue else pal["primary"], bold=True))
    for line in bidi.visual_lines(item.gist, max(10, width - 2), visual) or [""]:
        out.append(line + "\n", Style(bold=True))
    out.append("─" * min(width, 60) + "\n", muted)

    def field(label, value, style=None):
        out.append(f"{label:<{max(10, len(label) + 1)}}", muted)
        out.append(vis(value, visual) + "\n", style)

    def block(label, text):
        out.append(f"{label}\n", muted)
        for para in text.split("\n"):
            _wrapped(out, para, width, visual, indent="  ")
    field("Type", kind)
    field("Due", tasksmod.due_words(due, today),
          Style(color=pal["urgent"], bold=True) if overdue else None)
    created = tasksmod.created_of(item)
    field("Created", f"{created.isoformat()} ({tasksmod.age_label(created, today)} ago)"
          if created else "-")
    field("People", ", ".join(tasksmod.people_of(item)) or "-")
    tags = tasksmod.tags_of(item)
    if tags or item.local_tags is not None:    # no line for a task with none
        field("Tags", " ".join("#" + t for t in tags) or "-")
        if item.tags_syncing:
            out.append(f"{'':<10}(syncing)\n", muted)
    if work is not None:
        _stage_parts(out, item, work, field, block, now)
    evidence = tasksmod.evidence_of(item)
    out.append(f"{'Evidence':<10}", muted)
    if evidence:
        out.append("\n")
        for para in evidence.split("\n"):
            _wrapped(out, para, width, visual, indent="  ")
    else:
        out.append("-\n")
    sids = tasksmod.source_ids_of(item)
    out.append(f"{'Sources':<10}", muted)
    if sids:
        out.append("\n")
        for sid in sids:
            out.append("  " + vis(sid, visual) + "\n")
    else:
        out.append("-\n")
    if item.link:
        field("Link", item.link, Style(color=pal["link"]))
    else:
        field("Link", "none")
    return out


def _stage_parts(out, item, work, field, block, now):
    """The staged layout's parts of a task's detail card."""
    now = time.time() if now is None else now
    field("Stage", f"{stages.STAGE_TITLES[work.stage]} · {work.cell}")
    facts = work.facts
    if facts is not None:
        name = " · ".join(p for p in (facts.display, facts.role) if p)
        field("Agent", name or "-")
        model = " ".join(p for p in (facts.model, facts.effort) if p)
        if model:
            field("Model", model)
        state = facts.live or facts.state
        if state and facts.state_at is not None:
            state += f" · {fmt_age(now - facts.state_at)}"
        if facts.live == "blocked" and facts.blocked_kind:
            state += f" ({facts.blocked_kind})"
        if state:
            field("State", state)
        if facts.step:
            field("Step", facts.step)
        if facts.output:
            block("Output", facts.output)
    who = tasksmod.waiting_on_of(item)
    if who:
        field("Waiting on", who)
    if tasksmod.is_closed(item):
        day = tasksmod.closed_on_of(item)
        at = tasksmod.closed_at_of(item)
        when = day.isoformat() if day else ""
        if at is not None:
            when += time.strftime(" %H:%M", time.localtime(at))
        field("Closed", when.strip() or "-")
        outcome = tasksmod.outcome_of(item)
        if outcome:
            block("Outcome", outcome)


def remind_card(item, pal, width, visual, today, now, view):
    """"Remind me" for a task (read-only): where it came from, when, who was
    involved, the original words, the last activity and the related items the
    context command found. A missing piece says `not recorded`, never a blank.
    `view` is `{"ctx": {"state": off|loading|ready|error, "sections": [...],
    "message": str}}`."""
    out = Text()
    muted = Style(color=pal["muted"])
    head = Style(bold=True, color=pal["accent"])
    due = tasksmod.due_of(item)
    overdue = due is not None and due < today
    kind = tasksmod.task_type(item)
    out.append(f"{tasksmod.GLYPHS[kind]} ", Style(
        color=pal["urgent"] if overdue else pal["primary"], bold=True))
    for line in bidi.visual_lines(item.gist, max(10, width - 2), visual) or [""]:
        out.append(line + "\n", Style(bold=True))
    out.append(f"REMIND ME  {kind} · due {tasksmod.due_words(due, today)}\n",
               head)
    out.append("─" * min(width, 60) + "\n", muted)

    def label(text):
        out.append(f"{text:<10}", muted)

    def missing(what):
        out.append(f"{what} not recorded\n", Style(color=pal["warn"], italic=True))
    label("Source")
    sources_ = tasksmod.source_lines(item)
    if sources_:
        for n, (what, sid) in enumerate(sources_):
            if n:
                label("")
            out.append(f"{what} · {vis(sid, visual)}\n")
    else:
        missing("source")
    if item.memory_id:
        label("")
        out.append(f"{SAVED_GLYPH} In memory: {item.memory_id}\n",
                   Style(color=pal["ok"]))
    label("Date")
    created = tasksmod.created_of(item)
    if tasksmod.has_created(item) and created is not None:
        out.append(f"{created.isoformat()} "
                   f"({tasksmod.age_label(created, today)} ago)\n")
    else:
        missing("date")
    label("People")
    people = tasksmod.people_of(item)
    if people:
        out.append(vis(", ".join(people), visual) + "\n")
    else:
        missing("people")
    label("Activity")
    last = tasksmod.last_activity_of(item)
    if last:
        out.append(vis(last, visual) + "\n")
    else:
        missing("last activity")
    out.append("\nOriginal words\n", head)
    evidence = tasksmod.evidence_of(item)
    if evidence:
        lines = evidence.split("\n")
        cut = len(lines) > tasksmod.REMIND_QUOTE_LINES
        for line in lines[:tasksmod.REMIND_QUOTE_LINES]:
            for wrapped in (bidi.visual_lines(line, max(10, width - 4), visual)
                            or [""]):
                out.append("  │ ", Style(color=pal["warn"]))
                out.append(wrapped + "\n")
        if cut:
            out.append("  │ …\n", Style(color=pal["warn"]))
    else:
        out.append("  ", muted)
        missing("original words")
    out.append("\nRelated\n", head)
    ctx = view.get("ctx") or {"state": "off"}
    state = ctx.get("state")
    if state == "off":
        out.append("  Related items unavailable: context is not configured "
                   "(set context: in inbox.yaml)\n", muted)
    elif state == "loading":
        out.append("  " + SPINNER[int(now * 10) % len(SPINNER)]
                   + " Loading related items…\n", muted)
    elif state == "error":
        _wrapped(out, "! Related items unavailable: "
                 + (ctx.get("message") or "the context command failed"),
                 width, visual, Style(color=pal["warn"], bold=True), "  ")
    else:
        sections = [sec for sec in ctx.get("sections", []) if sec["lines"]]
        if not sections:
            out.append("  No related items found\n", muted)
        for sec in sections:
            _wrapped(out, sec["title"], width, visual,
                     Style(bold=True), "  ")
            for line in sec["lines"]:
                _wrapped(out, line, width, visual, None, "    ")
    if item.link:
        out.append("\n")
        label("Link")
        out.append(item.link + "\n", Style(color=pal["link"]))
    out.append("\nm closes this view\n", Style(color=pal["muted"], dim=True))
    return out


def _wrapped(out, text, width, visual, style=None, indent=""):
    """Append `text` wrapped to `width` cells (visual order when `visual`)."""
    for line in bidi.visual_lines(text, max(10, width - len(indent)), visual) or [""]:
        out.append(indent + line + "\n", style)


class ContextPane(VerticalScroll):
    """The Context pane: the AI summary on top, then the sections the context
    command returned. It only draws a view built by the app (see
    `InboxApp.context_view`); every string in it is source text and goes in as
    plain `Text`, never markup."""

    can_focus = True

    def __init__(self, **kw):
        super().__init__(**kw)
        self._ident = None

    def compose(self) -> ComposeResult:
        yield SelectableText("", id="context-body")

    def show(self, view, pal, now, visual):
        body = self.query_one("#context-body", Static)
        width = max(30, (self.size.width or 60) - 4)
        out = Text()
        muted = Style(color=pal["muted"])
        head = Style(bold=True, color=pal["accent"])
        summ, ctx = view["summary"], view["context"]
        if summ["state"] != "off":
            out.append("Summary", head)
            if summ["state"] == "loading":
                out.append("  " + SPINNER[int(now * 10) % len(SPINNER)]
                           + " summarising…\n", muted)
            elif summ["state"] == "ready":
                age = ""
                if summ["at"]:
                    age = ("cached, " if summ["cached"] else "") + ago(now, summ["at"])
                out.append(f"  {age}\n", muted)
                for ln in summ["text"].split("\n"):
                    _wrapped(out, ln, width, visual, indent="  ")
                if summ["note"]:
                    out.append("  " + summ["note"] + "\n", Style(color=pal["warn"], italic=True))
            elif summ["state"] == "error":
                out.append("\n")
                _wrapped(out, "! " + summ["detail"], width, visual,
                         Style(color=pal["warn"], bold=True), "  ")
                out.append("  I retries\n", muted)
            else:
                out.append("  press i to summarise\n", muted)
            out.append("\n")
        if view["item"] is None:
            out.append("Nothing selected.\n", Style(color=pal["muted"], italic=True))
        elif ctx["state"] == "off":
            out.append("Context not configured (set context: in inbox.yaml).\n",
                       Style(color=pal["muted"], italic=True))
        elif ctx["state"] == "loading":
            out.append(SPINNER[int(now * 10) % len(SPINNER)] + " Loading context…\n", muted)
        elif ctx["state"] == "idle":
            out.append("Context not loaded. C to load it.\n", muted)
        elif ctx["state"] == "error":
            out.append("Context\n", head)
            _wrapped(out, "! " + ctx["message"], width, visual,
                     Style(color=pal["warn"], bold=True), "  ")
            out.append(f"  failed {ago(now, ctx['at'])}  ·  "
                       + ("retrying…" if ctx.get("refreshing") else "C retries")
                       + "\n", muted)
        else:
            for sec in ctx["sections"]:
                _wrapped(out, sec["title"], width, visual, head)
                for ln in sec["lines"]:
                    _wrapped(out, ln, width, visual, indent="  ")
                out.append("\n")
            if not ctx["sections"]:
                out.append("No context for this item.\n", muted)
                if ctx.get("message"):
                    _wrapped(out, ctx["message"], width, visual, muted)
            if ctx.get("stale"):
                out.append(f"context stale, fetched {ago(now, ctx['at'])}"
                           + ("  ·  refreshing…" if ctx.get("refreshing")
                              else "  ·  C refresh") + "\n",
                           Style(color=pal["warn"], italic=True))
            else:
                out.append(f"context {'cached, ' if now - ctx['at'] >= 60 else ''}"
                           f"fetched {ago(now, ctx['at'])}  ·  C refresh\n", muted)
        body.update(out)
        if view["ident"] != self._ident:
            self._ident = view["ident"]
            self.scroll_home(animate=False)


class PeekPane(VerticalScroll):
    """The Peek pane (`V`): the last lines of an agent's screen, read-only.
    It only draws a view built by the app (see `PaneMixin.pane_view`); every
    line is untrusted display text and goes in as plain `Text`, never markup.
    It has no cursor and takes no input."""

    can_focus = True

    def compose(self) -> ComposeResult:
        yield SelectableText("", id="peek-body")

    def show(self, view, pal, visual):
        body = self.query_one("#peek-body", Static)
        width = max(30, (self.size.width or 60) - 4)
        out = Text()
        muted = Style(color=pal["muted"])
        head = Style(bold=True, color=pal["accent"])
        warn = Style(color=pal["warn"], bold=True)
        state = view["state"]
        if state == "off":
            out.append("Pane not configured (set pane: in inbox.yaml).\n",
                       Style(color=pal["muted"], italic=True))
        elif state == "nopane":
            out.append("This row has no pane.\n", muted)
        elif state == "hidden":
            out.append("Hidden: it reads again when you are back.\n", muted)
        elif state == "paused":
            out.append("Paused: the terminal is not in focus.\n", muted)
        elif state == "loading":
            out.append(SPINNER[int(time.time() * 10) % len(SPINNER)]
                       + " Reading the pane…\n", muted)
        else:
            if view["title"]:
                _wrapped(out, view["title"], width, visual, head)
            if state == "error":
                _wrapped(out, "! " + (view["message"] or "failed"), width,
                         visual, warn, "  ")
            else:
                for ln in view["lines"]:
                    _wrapped(out, ln, width, visual)
                if not view["lines"]:
                    out.append("The pane is empty.\n", muted)
                if view["message"]:
                    _wrapped(out, view["message"], width, visual, muted)
        out.append(f"read-only  ·  every {view['refresh_s']:g}s  ·  V closes\n",
                   muted)
        body.update(out)
        if not self.has_focus:
            self.scroll_end(animate=False)


class DraftPane(Vertical):
    can_focus = True

    def compose(self) -> ComposeResult:
        with Horizontal(id="draft-bar"):
            yield Static("", id="badge")
            yield Static("", id="draft-status")
        with VerticalScroll(id="draft-scroll"):
            yield SelectableText("", id="draft-view")
        yield WordTextArea("", id="draft-edit", soft_wrap=True, show_line_numbers=False, read_only=True)


def agent_marks(it):
    """The marks of an agent row (`meta.kind == "agent"`) as `(text, palette
    key)`: `live` or `no session` from `meta.live` (nothing when it is absent)
    and `old rules` from `meta.rules_stale`."""
    if not is_agent(it):
        return []
    out = []
    live = it.meta.get("live")
    if live is True:
        out.append(("live", "ok"))
    elif live is False:
        out.append(("no session", "warn"))
    if it.meta.get("rules_stale") is True:
        out.append(("old rules", "warn"))
    return out


MIN_GIST = 12      # cells a row's gist keeps before the badges give way


def away_badge(it):
    """`(text, palette key)` of the away note of this row (`meta.away_note`,
    `meta.away_until`; see `models.away_text`), or None. A task row has none."""
    if tasksmod.is_task(it):
        return None
    text = it.away
    return (text, "warn") if text else None


def row_badges(it, width):
    """The badges of a row's second line, in order (task, then away), as
    `(text, palette key)` pairs that fit `width` (the row's width). The gist
    is cut, never a badge. The full away text is kept only while at least
    MIN_GIST cells stay for the gist; otherwise it shrinks to `away` (also
    when it is alone), which is kept while at least one cell stays for the
    gist and is left out below that. The task badge always stays."""
    task, away = task_badge(it), away_badge(it)
    if not away:
        return [task] if task else []
    budget = width - 4 - MIN_GIST
    used = cell_len(task[0]) + 2 if task else 0
    if used + cell_len(away[0]) + 2 > budget:
        away = ("away", away[1])
        if used + cell_len(away[0]) + 2 >= width - 4:   # no cell left for the gist
            away = None
    return [b for b in (task, away) if b]


def task_badge(it):
    """`(text, palette key)` of the task started from this row
    (`▶ <name> · <role> · <state>`), or None. Green once it is finished."""
    card = getattr(it, "task", None)
    if not card:
        return None
    info = card[1]
    return (launcher.badge_text(info), "ok" if info.completed else "primary")


class HintBar(Static):
    def set_hints(self, hints, pal):
        t = Text(no_wrap=True, overflow="ellipsis")
        for k, label in hints:
            t.append(f" {k} ", Style(color=pal["bg"], bgcolor=pal["muted"], bold=True))
            t.append(f" {label}  ", Style(color=pal["muted"]))
        self.update(t)


STATE_COLORS = {healthmod.OK: "ok", healthmod.WARN: "warn",
                healthmod.FAIL: "urgent", healthmod.BUSY: "muted",
                healthmod.OFF: "muted"}


class StatusHeader(Static):
    """The tab bar: the version, the six views with their counts, then the
    freshness and the clock."""

    def render_header(self, app, pal, width):
        now = time.time()
        counts = app.view_counts()
        left = Text(no_wrap=True)
        left.append(" inbox ", Style(color=pal["bg"], bgcolor=pal["primary"], bold=True))
        left.append(f" {__version__} ", Style(color=pal["muted"], dim=True))
        if app.demo:
            left.append(" demo ", Style(color=pal["bg"], bgcolor=pal["warn"], bold=True))
        for n, (key, title) in enumerate(VIEWS, 1):
            on = app.view == key
            count = counts.get(key)
            label = f"{n} {title}" + (f" {count}" if count else "")
            if key == "tasks" and counts.get("tasks_due") is not None \
                    and (count or counts["tasks_due"]):
                # the staged layout: rows that need you, then due or overdue
                label = (f"{n} {title} {count or 0} · "
                         f"{counts['tasks_due']} due")
            if key == "health" and counts.get("health"):
                label = f"{n} {title} ⚠{counts['health']}"
            if on:
                left.append(f" [{label}]", Style(color=pal["primary"], bold=True))
            else:
                hot = key == "health" and counts.get("health")
                left.append(f"  {label}", Style(color=pal["warn"] if hot else pal["muted"]))
        if getattr(app, "show_all", False):
            left.append("  all ", Style(color=pal["bg"], bgcolor=pal["accent"], bold=True))
        hidden = app.resolved_hidden
        if hidden:
            left.append(f"  ✓ {hidden} resolved (R)", Style(color=pal["muted"]))
        mid = Text(no_wrap=True)
        if app.busy:
            mid.append(SPINNER[int(now * 10) % len(SPINNER)] + " ", Style(color=pal["accent"]))
        age = app.oldest_update_age()
        if age is None:
            mid.append("polling…", Style(color=pal["muted"]))
        else:
            mid.append(f"updated {fmt_age(age) if age >= 60 else f'{int(age)}s'} ago", Style(color=pal["muted"]))
        for line in app.source_problems()[:1]:
            mid.append("  ⚠ " + fit(line, 36), Style(color=pal["warn"], bold=True))
        right = Text(no_wrap=True)
        if width >= 150:
            right.append(f"bidi: {app.bidi_mode}  ", Style(color=pal["muted"]))
        right.append(dt.datetime.now().strftime("%H:%M" if width < 120 else "%H:%M:%S") + " ",
                     Style(color=pal["fg"], bold=True))
        gap1 = max(1, (width - left.cell_len - mid.cell_len - right.cell_len) // 2)
        gap2 = max(1, width - left.cell_len - gap1 - mid.cell_len - right.cell_len)
        out = Text(no_wrap=True, overflow="crop")
        out.append_text(left)
        out.append(" " * gap1)
        out.append_text(mid)
        out.append(" " * gap2)
        out.append_text(right)
        return out


class HealthStrip(Static):
    """One line under the tab bar: a cell per routine group, the spend and
    the heartbeats, from the latest health snapshot."""

    @staticmethod
    def act_part(app, pal):
        """The acts part of the strip (0.10.0): `N not synced` while ops wait
        for a retry, and `shadow` when the source's last reply said it only
        logged the op. Empty (and so invisible) without acts."""
        fn = getattr(app, "act_status", None)
        pending, shadow = fn() if fn else (0, False)
        out = Text(no_wrap=True, overflow="crop")
        if pending:
            out.append(f" {pending} not synced",
                       Style(color=pal["warn"], bold=True))
        if shadow:
            out.append(" shadow", Style(color=pal["accent"], bold=True))
        return out

    def render_strip(self, app, pal, width):
        lead = self.act_part(app, pal)
        if not lead.plain:                  # no acts part: the 0.9.0 strip
            return self._render_health(app, pal, width)
        if app.health_fetch is None:
            return lead
        out = Text(no_wrap=True, overflow="crop")
        out.append_text(lead)
        out.append_text(self._render_health(
            app, pal, max(10, width - lead.cell_len)))
        return out

    def _render_health(self, app, pal, width):
        snap = app.health_snap
        out = Text(no_wrap=True, overflow="crop")
        if snap is None:
            out.append(" health: reading…", Style(color=pal["muted"]))
            return out
        cells = healthmod.strip_cells(snap, time.time(), app.alert_infos())
        if not cells:
            msg = snap.get("error") or "no routines found"
            out.append(" health: " + fit(msg, max(10, width - 10)),
                       Style(color=pal["warn"] if snap.get("error") else pal["muted"]))
            return out
        out.append(" ")
        used = 1
        for n, (state, text) in enumerate(cells):
            piece = ("  " if n else "") + text
            if used + cell_len(piece) > width - 1:
                out.append(" …", Style(color=pal["muted"]))
                break
            if n:
                out.append("  ")
            out.append(text, Style(color=pal[STATE_COLORS[state]],
                                   bold=state in (healthmod.WARN, healthmod.FAIL)))
            used += cell_len(piece)
        return out


class SessionsStrip(Static):
    """The sessions strip (0.13.2): the `status` lines the sources sent, pinned
    above the queue in every view. At most `app.strip_lines` lines, then
    `+N more · 6` (the Agents view). In the Agents view itself it shows every
    line (up to `items.STATUS_MAX`). The level only picks the colour. Hidden
    when no source sent a line or when it is switched off (command palette)."""

    LEVEL_COLORS = {"ok": "ok", "warn": "warn", "alert": "urgent"}

    def render_strip(self, app, pal, width):
        """The text to show, or None when the strip has nothing to say."""
        lines = app.status_lines()
        if not lines or not app.strip_on:
            return None
        in_agents = app.view == "agents"
        cap = STATUS_MAX if in_agents else max(1, int(app.strip_lines))
        out = Text(no_wrap=True, overflow="crop")
        room = max(10, width - 4)
        for n, line in enumerate(lines[:cap]):
            col = self.LEVEL_COLORS[line["level"]]
            if n:
                out.append("\n")
            out.append(" ● ", Style(color=pal[col]))
            out.append(fit(vis(line["text"], app.bidi), room),
                       Style(color=pal["fg"] if col == "ok" else pal[col],
                             bold=col == "urgent"))
        more = len(lines) - cap
        if more > 0:
            out.append("\n")
            out.append(f"   +{more} more" + ("" if in_agents else " · 6"),
                       Style(color=pal["muted"]))
        return out


def render_routines(counts, muted, selected, pal, total):
    """The Feed's routine list: `all`, each routine with its count, then the
    muted rows (hidden by a rule)."""
    out = Text(no_wrap=True, overflow="ellipsis")
    mark = lambda on: "▸ " if on else "  "
    out.append(mark(selected is None) + f"{'all':<16}{total:>4}\n",
               Style(bold=selected is None, color=pal["primary"] if selected is None else None))
    for name, n in counts:
        on = name == selected
        out.append(mark(on) + f"{fit(name, 16):<16}{n:>4}\n",
                   Style(bold=on, color=pal["primary"] if on else None))
    if muted:
        out.append("── muted ────────────\n", Style(color=pal["muted"]))
        for label, n in muted:
            out.append(f"  {fit(label, 16):<16}{n:>4} ⊘\n", Style(color=pal["muted"]))
    return out


def _age_since(now, epoch):
    return fmt_age(now - epoch) if epoch else "-"


def render_health(snap, needs, pal, now, width, visual=False):
    """The Health view: NEEDS YOU, the routine table, the connectors, the
    spend and the heartbeats. `needs` is `app.needs_you()`."""
    out = Text()
    muted = Style(color=pal["muted"])
    if snap is None:
        out.append("Reading the daemon state…\n", muted)
        return out
    if snap.get("error"):
        out.append("! " + snap["error"] + "\n", Style(color=pal["warn"], bold=True))
    out.append(f"NEEDS YOU {len(needs)}\n", Style(bold=True, color=pal["urgent"] if needs else pal["muted"]))
    if not needs:
        out.append("  nothing needs you\n", muted)
    from .sources import cause_label
    for entry in needs:
        info = entry["info"]
        name = entry["routine"] or entry["key"]
        why = cause_label(info.get("cause")) if info.get("cause") else ""
        if why and info.get("connector"):
            why += f" ({info['connector']})"
        text = why or info.get("title") or entry["key"]
        since = info.get("since") if isinstance(info.get("since"), float) else entry["since"]
        when = f" (since {_age_since(now, since)} ago)" if since else ""
        out.append("✗ ", Style(color=pal["urgent"], bold=True))
        if healthmod.title_only(entry["key"]):
            # The sentence names the routine: `<routine> is not running: ...`.
            text = info.get("title") or text
            out.append(vis(text, visual) + when + "\n")
        else:
            out.append(f"{fit(vis(name, visual), 22):<22}", Style(bold=True))
            out.append(vis(text, visual) + when + "\n")
        indent = 4 if healthmod.title_only(entry["key"]) else 24
        for label, field in (("last error", "last_error"), ("→", "remedy")):
            if info.get(field):
                lead = " " * indent + (f"{label}: " if label != "→" else "→ ")
                out.append(lead, muted)
                out.append(fit(vis(info[field], visual), max(20, width - len(lead) - 4)) + "\n")
    out.append("\n")
    nw = min(22, max([len(r["id"]) for r in snap["routines"]] + [8]))
    out.append(f"  {'ROUTINES':<{nw}}  {'state':<9} {'every':<12} {'last run':<9} {'last capture':<13} note\n", muted)
    for r in snap["routines"]:
        glyph = healthmod.GLYPHS[r["state"]]
        col = pal[STATE_COLORS[r["state"]]]
        state_word = {"ok": "ok", "warn": "attention", "fail": "failing",
                      "busy": "busy", "off": "off"}[r["state"]]
        out.append(f"{glyph} ", Style(color=col, bold=True))
        out.append(f"{fit(r['id'], nw):<{nw}}  ")
        out.append(f"{state_word:<9} ", Style(color=col))
        out.append(f"{fit(r['every'], 12):<12} {fit(r['last_run'], 9):<9} "
                   f"{fit(r['last_capture'], 13):<13} ")
        out.append((r["note"] or "-") + "\n", muted)
    if not snap["routines"]:
        out.append("  no routines configured\n", muted)
    out.append("\n")
    out.append("CONNECTORS  ", Style(bold=True))
    conns = snap.get("connectors") or []
    if not conns:
        out.append("none seen\n", muted)
    for n, c in enumerate(conns):
        if n:
            out.append(" · ", muted)
        out.append(healthmod.connector_label(c["name"]) + " ")
        out.append(healthmod.GLYPHS[c["state"]], Style(color=pal[STATE_COLORS[c["state"]]], bold=True))
    if conns:
        out.append("\n")
    spend = snap.get("spend") or {}
    out.append("SPEND       ", Style(bold=True))
    if spend.get("total") is None:
        out.append("not recorded\n", muted)
    else:
        out.append(f"${spend['total']:.2f} today"
                   + (f" of ${spend['cap']:g} cap" if spend.get("cap") is not None else "") + "\n")
    beats = snap.get("heartbeats") or []
    if beats:
        out.append("HEARTBEATS  ", Style(bold=True))
        for n, b in enumerate(beats):
            if n:
                out.append(" · ", muted)
            out.append(f"{b['name']} ")
            out.append(healthmod.GLYPHS[b["state"]], Style(color=pal[STATE_COLORS[b["state"]]], bold=True))
            if b.get("age_s") is not None:
                out.append(f" {fmt_age(b['age_s'])}", muted)
            if b.get("note"):
                out.append(f" {b['note']}", muted)
        out.append("\n")
    return out


def scheduler_title(snap, now):
    """The Health pane's title: scheduler state, the last tick and the spend."""
    if snap is None:
        return "Health"
    sch = snap.get("scheduler") or {}
    bits = ["Health"]
    if sch.get("paused"):
        bits.append("PAUSED")
    elif sch.get("armed") is True:
        bits.append("scheduler armed")
    elif sch.get("armed") is False:
        bits.append("scheduler not armed")
    if sch.get("last_tick"):
        bits.append(f"last tick {fmt_age(now - sch['last_tick'])}")
    spend = snap.get("spend") or {}
    if spend.get("total") is not None:
        bits.append(f"spend ${spend['total']:.0f}"
                    + (f" of ${spend['cap']:.0f}" if spend.get("cap") is not None else ""))
    return " · ".join(bits)


class RoutinePane(Static):
    """The Feed's left pane (a list the app draws; `f` moves the marker)."""


class HealthView(VerticalScroll):
    can_focus = True

    def compose(self) -> ComposeResult:
        yield SelectableText("", id="health-body")

    def show(self, text):
        self.query_one("#health-body", Static).update(text)
