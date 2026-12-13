"""The inbox's pane helper: a configured command that shows or focuses the
live pane of an agent row (`V` peeks at its screen, `J` jumps to it).

No Textual import; every failure becomes an outcome. The command is any
program, run without a shell with one JSON request on stdin and nothing else
(item text is never put in argv), under the same process-group, timeout and
output-cap handling as the context command: a timeout or a cancel asks the
group to stop with SIGTERM and kills it TERM_GRACE_S later.

Two calls, `peek` (read-only: the last lines of the pane's screen) and `jump`
(focus the pane; types nothing, changes nothing). Everything the command
prints is untrusted display text: `parse_peek_response` cleans it to one line
per entry and cuts it to fixed caps before any widget sees it. The text is
shown and then dropped; it is never cached on disk, never logged, and never
given to a model (`i`, `D`, `P` and the outcome pre-fill build their prompts
from the item alone).
"""
import json
from collections import namedtuple

from . import items as itm
from . import sources
from . import stages
from . import tasks

PROTOCOL_VERSION = 1
ACTIONS = ("peek", "jump")
LINE_MAX = 200
TITLE_MAX = 80
MESSAGE_MAX = 300
MAX_RAW_BYTES = 256 * 1024
TERM_GRACE_S = 5
LINES_DEFAULT = 40
LINES_RANGE = (10, 80)

PeekOutcome = namedtuple("PeekOutcome", "ok lines title message")
JumpOutcome = namedtuple("JumpOutcome", "ok message")


def pane_request(action, item):
    """The stdin of the command: `{"v": 1, "action": "peek"|"jump", "item": ...}`."""
    return {"v": PROTOCOL_VERSION, "action": action, "item": item}


def clean_screen_line(value):
    """One line of screen text: ANSI and OSC escapes, control characters and
    bidi overrides removed, as `items.clean_line` does, but leading and inner
    spaces kept (a screen is indented and in columns) and tabs turned into
    spaces to the next multiple of 4 (so tab-aligned columns stay aligned).
    Only the end of the line is stripped."""
    text = itm._ANSI.sub("", value)
    text = text.replace("\n", " ").replace("\r", " ")
    return itm._CONTROLS.sub("", text).expandtabs(4).rstrip()


# --- which row has a pane ----------------------------------------------------

def row_has_pane(item):
    """True for an agent row whose source says a pane exists (`meta.pane:
    true`). The id of the pane is never sent to the inbox: the helper finds it
    again from the row."""
    return (item is not None and stages.is_agent_row(item)
            and stages.agent_facts(item).pane)


def target_of(item, work=None):
    """The agent row whose pane `V` and `J` use for the selected `item`, or
    None. The row itself when it is an agent row with a pane; a task row uses
    the agent row folded into it (the staged view's `work.agent`, else the
    agent row started from it, `item.task`) when that one has a pane. Any
    other row (a Slack ask, a mail row, even one a task was started from) has
    none."""
    if item is None:
        return None
    if row_has_pane(item):
        return item
    if not tasks.is_task(item):      # a Slack or mail row has no pane of its own
        return None
    agent = getattr(work, "agent", None)
    if agent is None:
        started = getattr(item, "task", None)
        agent = started[0] if started else None
    return agent if row_has_pane(agent) else None


def label_of(item):
    """The name shown for an agent row in a toast."""
    name = stages.display_of(item)
    return name or "the agent"


# --- the answers -------------------------------------------------------------

def _loads(text):
    try:
        doc = json.loads(text)
    except ValueError as exc:
        raise itm.ItemError(f"response is not JSON ({exc})") from None
    if not isinstance(doc, dict):
        raise itm.ItemError("response is not a JSON object")
    if doc.get("v") != PROTOCOL_VERSION or isinstance(doc.get("v"), bool):
        raise itm.ItemError(f"response 'v' must be {PROTOCOL_VERSION}")
    if not isinstance(doc.get("ok"), bool):
        raise itm.ItemError("response needs ok (bool)")
    message = doc.get("message")
    if message is not None and not isinstance(message, str):
        raise itm.ItemError("response message must be a string or null")
    return doc


def _message(doc):
    message = doc.get("message")
    return (itm.truncate(itm.clean_line(message), MESSAGE_MAX)
            if message else None)


def parse_peek_response(text, keep=LINES_DEFAULT):
    """Validate and clean the `peek` answer.

    `{"v": 1, "ok": bool, "lines": [str], "title": str|null,
    "message": str|null}`. `lines`, `title` and `message` may be left out.
    Every line is cleaned to one line (`clean_screen_line`: ANSI and OSC
    escapes, control characters and bidi overrides removed, spaces kept) and
    cut at LINE_MAX; blank lines at
    the end are dropped (a screen has many) and only the last `keep` lines are
    kept. Returns a `PeekOutcome`. Raises `ItemError` when the answer does not
    follow the format."""
    doc = _loads(text)
    title = doc.get("title")
    if title is not None and not isinstance(title, str):
        raise itm.ItemError("response title must be a string or null")
    title = (itm.truncate(itm.clean_line(title), TITLE_MAX) or None
             if title else None)
    raw = doc.get("lines", [])
    if raw is None:
        raw = []
    if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
        raise itm.ItemError("response lines must be a list of strings")
    end = len(raw)
    while end and not itm.clean_line(raw[end - 1]):
        end -= 1
    lines = [itm.truncate(clean_screen_line(x), LINE_MAX)
             for x in raw[max(0, end - keep):end]]
    return PeekOutcome(doc["ok"], lines, title, _message(doc))


def parse_jump_response(text):
    """Validate and clean the `jump` answer: `{"v": 1, "ok": bool,
    "message": str|null}`. Returns a `JumpOutcome`. Raises `ItemError`."""
    doc = _loads(text)
    return JumpOutcome(doc["ok"], _message(doc))


# --- running the command -----------------------------------------------------

def _call(cfg, action, item, cancel):
    """Run the command once. `(None, text)` on success, else `(reason, None)`.
    Never raises."""
    try:
        payload = json.dumps(pane_request(action, item)).encode("utf-8")
        status, code, out, err = sources._run_capped(
            sources._expand(cfg["argv"]), cfg["timeout_s"],
            stdin_bytes=payload, term_grace_s=TERM_GRACE_S,
            max_bytes=MAX_RAW_BYTES, cancel=cancel)
    except (OSError, ValueError, TypeError) as exc:
        return ("cannot run: "
                f"{getattr(exc, 'strerror', None) or exc}"), None
    if status == "cancelled":
        return "cancelled", None
    if status == "timeout":
        return f"timed out after {cfg['timeout_s']:g}s", None
    if status == "overflow":
        return "response is too large", None
    if code != 0:
        detail = sources._stderr_tail(err)
        return f"exit {code}" + (f": {detail}" if detail else ""), None
    return None, out.decode("utf-8", "replace")


def run_peek(cfg, item, cancel=None):
    """Run `peek` on one v1 item dict: a `PeekOutcome`. `ok` with the cleaned
    last lines, or not ok with a one-line reason in `message`. `cancel` (a
    `threading.Event`) stops the command (SIGTERM, then SIGKILL after
    TERM_GRACE_S). Never raises."""
    why, text = _call(cfg, "peek", item, cancel)
    if why is not None:
        return PeekOutcome(False, [], None, why)
    try:
        res = parse_peek_response(text, cfg.get("lines", LINES_DEFAULT))
    except itm.ItemError as exc:
        return PeekOutcome(False, [], None, f"bad response: {exc}")
    if res.ok:
        return res
    return PeekOutcome(False, [], res.title, res.message
                       or "the pane helper reported a failure")


def run_jump(cfg, item, cancel=None):
    """Run `jump` on one v1 item dict: a `JumpOutcome` whose `message` is the
    helper's one-line answer, or the reason it failed. Never raises."""
    why, text = _call(cfg, "jump", item, cancel)
    if why is not None:
        return JumpOutcome(False, why)
    try:
        res = parse_jump_response(text)
    except itm.ItemError as exc:
        return JumpOutcome(False, f"bad response: {exc}")
    if res.ok:
        return res
    return JumpOutcome(False, res.message
                       or "the pane helper reported a failure")
