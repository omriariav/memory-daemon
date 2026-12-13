"""The app side of the pane helper: `V` (peek) and `J` (jump).

A mixin for `InboxApp`, so the app module only wires it in. `pane.py` runs the
helper command; this module decides when. The rules:

- One helper call at a time, ever. A peek that is running is stopped (SIGTERM
  to its process group, SIGKILL after the grace period) when the selection
  changes, the pane closes, the terminal loses focus, a jump wants the slot,
  or the inbox quits. Nothing is queued: the next call starts when the slot
  is free and the pane still needs it.
- A peek refreshes on a timer (`pane.refresh_s`) only while the pane is open,
  the terminal has focus and the same row stays selected. A failed peek is
  retried at most every PANE_ERROR_RETRY_S.
- The screen text lives in `_pane_state`, in memory, for the selected row
  only. It is dropped when the selection changes, the pane closes or the
  terminal loses focus. It is never written anywhere and never reaches a model
  call: `i`, `I`, `D`, `P` and the outcome pre-fill read the item and the
  context sections, not this state.
- `J` only focuses. It has no confirm, no undo window, no ops-log row and no
  mark: nothing it does is a write.
"""
import threading
import time

from textual.css.query import NoMatches

from . import pane as panemod
from . import views

PANE_OFF = "Pane not configured (set pane: in inbox.yaml)"
PANE_NONE = "No pane for this row"
PANE_DEBOUNCE_S = 0.4        # a new selection waits this long before a peek
PANE_ERROR_RETRY_S = 10.0    # a failed peek is retried at most this often
PANE_TICK_S = 0.25           # the refresh timer's resolution


class PaneMixin:
    pane_debounce_s = PANE_DEBOUNCE_S
    pane_error_retry_s = PANE_ERROR_RETRY_S

    def _pane_init(self):
        self.peek_open = False          # V: the Peek pane is showing
        self._pane_state = None         # the last answer for the shown row
        self._pane_shown = None         # key of the agent row the pane follows
        self._pane_call = None          # the one helper call that is running
        self._pane_gen = 0              # bumped on every selection change
        self._pane_timer = None         # the pending debounced peek
        self._pane_sig = None           # what the pane last drew
        self._pane_next = 0.0           # monotonic time of the next peek
        self._pane_blurred = False      # the terminal has lost focus
        self._pane_jump_wait = None     # a jump waiting for the slot

    # ---------- what the selected row offers ----------
    def _pane_on(self):
        return bool(getattr(self.actions, "pane_configured", False))

    def _pane_refresh_s(self):
        try:
            return max(0.05, float(getattr(self.actions, "pane_refresh_s", 3.0)))
        except (TypeError, ValueError):
            return 3.0

    def pane_target(self, it=None):
        """The agent row whose pane `V` and `J` use for the selected row."""
        it = it if it is not None else self.current
        if it is None:
            return None
        return panemod.target_of(it, self.work_by_key.get(it.key))

    def pane_ok(self, it):
        """True when the footer and the row menu offer `V` and `J` on `it`: a
        `pane:` command is configured and the row has a pane."""
        return self._pane_on() and self.pane_target(it) is not None

    def pane_enter_jumps(self, it):
        """True when Enter jumps on this row: `pane.enter: jump`, and an agent
        row that has a pane (a task row with an agent folded into it keeps
        the menu)."""
        return (self._pane_on()
                and getattr(self.actions, "pane_enter", "menu") == "jump"
                and panemod.row_has_pane(it))

    def _pane_keys_ok(self):
        return (self.current is not None and not self.editing
                and self.main_active and self.view in views.QUEUE_VIEWS)

    # ---------- V: peek ----------
    def action_peek(self):
        """V: show or hide the Peek pane (a read-only view of the agent's
        screen) under the detail pane."""
        if self.peek_open:
            self._set_peek_open(False)
            return
        if not self._pane_keys_ok():
            return
        if not self._pane_on():
            self.notify(PANE_OFF, timeout=3, severity="warning", markup=False)
            return
        if self.pane_target() is None:
            self.notify(PANE_NONE, timeout=3, markup=False)
            return
        self._set_peek_open(True)

    def _peek_widget(self):
        """The Peek pane. It lives on the base screen, so look there. This is
        defensive: in Textual 8 `App.query_one` searches the default screen
        and also finds it under a modal one, but the text behind a menu or a
        dialog must always be redrawn or cleared, so the lookup does not
        depend on that."""
        return self.screen_stack[0].query_one("#peek")

    def _set_peek_open(self, on):
        if on == self.peek_open:
            return
        self.peek_open = on
        pane = self._peek_widget()
        pane.display = on
        self._pane_stop_timer()
        self._pane_gen += 1
        self._pane_shown = None
        self._pane_state = None
        self._pane_sig = None
        self._pane_next = 0.0
        if not on:
            self._pane_cancel_peek()
            f = self.focused
            if f is not None and f.id == "peek":
                self.query_one("#queue").focus()
        else:
            self.pane_sync(immediate=True)
        self.update_hints()

    def _pane_stop_timer(self):
        if self._pane_timer is not None:
            self._pane_timer.stop()
            self._pane_timer = None

    def _pane_cancel_peek(self):
        call = self._pane_call
        if call is not None and call["kind"] == "peek":
            call["cancel"].set()

    def pane_sync(self, immediate=False):
        """Make the open pane follow the selection. A new row drops the old
        text and stops the old call at once; its own peek starts after the
        debounce (or when the slot is free)."""
        if not self.peek_open:
            return
        target = self.pane_target()
        ident = target.key if target is not None else None
        if ident == self._pane_shown:
            return self.pane_render()
        self._pane_shown = ident
        self._pane_gen += 1
        self._pane_stop_timer()
        self._pane_cancel_peek()
        self._pane_state = None
        self._pane_next = 0.0
        if target is not None and self._pane_on() and not self._pane_blurred:
            if immediate or self.pane_debounce_s <= 0:
                self._pane_try_start()
            else:
                gen = self._pane_gen
                self._pane_timer = self.set_timer(
                    self.pane_debounce_s, lambda: self._pane_fire(gen))
        self.pane_render()

    def _pane_fire(self, gen):
        self._pane_timer = None
        if gen == self._pane_gen and self.peek_open:
            self._pane_try_start()

    def _pane_visible(self):
        """True when the Peek pane can be seen: a queue view is open and no
        other screen (help, the row menu, a confirm) covers it."""
        return (self.view in views.QUEUE_VIEWS
                and len(self.screen_stack) <= 1)

    def _pane_try_start(self):
        """Start a peek of the shown row if the slot is free."""
        if (self._pane_call is not None or self._pane_blurred
                or not self._pane_visible()):
            return
        target = self.pane_target()
        if target is None or target.key != self._pane_shown:
            return
        self._pane_launch("peek", target)

    def pane_tick(self):
        """Every PANE_TICK_S: follow a selection that changed under the pane
        (a refresh can drop a row's pane), start the next peek when it is
        due, and redraw if the picture changed."""
        if not self.peek_open:
            return
        if not self._pane_visible():
            # hidden (another view, or a screen on top): no peek runs, and the
            # text goes, as it does when the terminal loses focus
            self._pane_cancel_peek()
            self._pane_stop_timer()
            self._pane_state = None
            self._pane_next = 0.0
            self.pane_render()      # clears the widget: "Hidden", no lines
            return
        self.pane_sync()
        if (self._pane_call is None and self._pane_timer is None
                and not self._pane_blurred and self._pane_on()
                and time.monotonic() >= self._pane_next):
            self._pane_try_start()
        self.pane_render()

    # ---------- the one helper call ----------
    def _pane_launch(self, kind, target):
        if self._quitting:      # a helper started now would delay the exit
            return
        cancel = threading.Event()
        self._pane_call = {"kind": kind, "ident": target.key, "cancel": cancel}
        # Not a daemon thread, like the context fetch: quitting sets `cancel`
        # and the command is stopped (SIGTERM, then SIGKILL after the grace),
        # so the exit waits a few seconds at most and no child is left.
        threading.Thread(target=self._pane_thread,
                         args=(kind, target, cancel, self._pane_gen),
                         name="inbox-pane").start()

    def _pane_thread(self, kind, target, cancel, gen):
        try:
            if kind == "peek":
                out = self.actions.pane_peek(target, cancel=cancel)
            else:
                out = self.actions.pane_jump(target, cancel=cancel)
        except Exception as exc:  # a backend bug must not end the session
            why = f"cannot run: {type(exc).__name__}"
            out = (panemod.PeekOutcome(False, [], None, why) if kind == "peek"
                   else panemod.JumpOutcome(False, why))
        if self._quitting:
            return
        self._post(self._pane_done, kind, target, gen, cancel, out)

    def _pane_done(self, kind, target, gen, cancel, out):
        """UI thread: the helper call ended. The slot is free again."""
        self._pane_call = None
        if kind == "jump":
            if out.ok:
                self.notify(out.message
                            or f"Jumped to {panemod.label_of(target)}",
                            timeout=3, markup=False)
            else:
                self.notify(f"Jump failed: {out.message}", timeout=5,
                            severity="warning", markup=False)
        elif (not cancel.is_set() and self.peek_open
                and not self._pane_blurred and gen == self._pane_gen
                and target.key == self._pane_shown):
            now = time.monotonic()
            self._pane_state = {
                "ident": target.key, "ok": out.ok, "lines": list(out.lines),
                "title": out.title, "message": out.message, "at": now}
            self._pane_next = now + (
                self._pane_refresh_s() if out.ok
                else max(self.pane_error_retry_s, self._pane_refresh_s()))
            self.pane_render()
        wait = self._pane_jump_wait
        if wait is not None:
            self._pane_jump_wait = None
            self._pane_launch("jump", wait)
            return
        if self.peek_open:
            self.pane_tick()

    # ---------- J: jump ----------
    def action_jump(self):
        """J: focus the agent's pane in the terminal. It types nothing, asks
        for no confirmation and marks nothing."""
        if not self._pane_keys_ok():
            return
        if not self._pane_on():
            self.notify(PANE_OFF, timeout=3, severity="warning", markup=False)
            return
        target = self.pane_target()
        if target is None:
            self.notify(PANE_NONE, timeout=3, markup=False)
            return
        call = self._pane_call
        if self._pane_jump_wait is not None or (
                call is not None and call["kind"] == "jump"):
            self.notify("A jump is already running", timeout=2, markup=False)
            return
        if call is not None:
            # A peek holds the slot: stop it; the jump starts when it is gone
            # (one helper call at a time, and a jump is never lost).
            call["cancel"].set()
            self._pane_jump_wait = target
            return
        self._pane_launch("jump", target)

    # ---------- the terminal's focus ----------
    def on_app_blur(self, _event):
        """The terminal lost focus: the screen text is dropped and the
        refresh stops until it is back."""
        self._pane_blurred = True
        if not self.peek_open:
            return
        self._pane_cancel_peek()
        self._pane_stop_timer()
        self._pane_state = None
        self.pane_render()

    def on_app_focus(self, _event):
        self._pane_blurred = False
        self._pane_next = 0.0
        if self.peek_open:
            self.pane_tick()

    def _pane_quit(self):
        """Quitting: stop the running helper call (SIGTERM, then SIGKILL)."""
        self._pane_jump_wait = None
        self._pane_state = None
        call = self._pane_call
        if call is not None:
            call["cancel"].set()

    # ---------- drawing ----------
    def pane_view(self):
        """What the pane draws."""
        target = self.pane_target()
        view = {"target": target, "ident": target.key if target else None,
                "state": "ready", "lines": [], "title": None, "message": None,
                "refresh_s": self._pane_refresh_s()}
        if not self._pane_on():
            view["state"] = "off"
        elif not self._pane_visible():
            view["state"] = "hidden"
        elif target is None:
            view["state"] = "nopane"
        elif self._pane_blurred:
            view["state"] = "paused"
        elif self._pane_state is None or self._pane_state["ident"] != target.key:
            view["state"] = "loading"
        else:
            st = self._pane_state
            view.update(state="ready" if st["ok"] else "error",
                        lines=st["lines"], title=st["title"],
                        message=st["message"])
        return view

    def pane_render(self):
        if not self.peek_open:
            return
        try:
            pane = self._peek_widget()
        except (NoMatches, IndexError):  # a timer fired during shutdown
            return
        view = self.pane_view()
        loading = view["state"] == "loading"
        sig = (view["ident"], view["state"], tuple(view["lines"]),
               view["title"], view["message"], view["refresh_s"],
               int(time.time() * 4) if loading else None, self.theme,
               self.bidi_mode, pane.size.width)
        if sig == self._pane_sig:
            return
        try:
            pane.show(view, self.pal, self.bidi)
        except NoMatches:   # the pane's body is already gone (shutting down)
            return
        self._pane_sig = sig
