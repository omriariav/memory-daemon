"""Inbox settings: `<base>/inbox.yaml` (gitignored) with safe defaults.

A missing file means defaults (the built-in events source only). A broken
file raises SettingsError with every problem listed, so the CLI can print it
and exit instead of silently ignoring a typo.
"""
import json
import os
import re
from pathlib import Path

import yaml

from . import (acts, feedrules, health, invites, sources, stages, tasks,
               themes)
from .views import DEFAULT_WINDOW_H

FILE_NAME = "inbox.yaml"
BIDI_MODES = ("logical", "visual", "auto")
THREAD_ORDERS = ("newest", "oldest")
URGENT_RULE_KEYS = ("source", "kind", "key_prefix", "title_regex",
                    "starts_within_h")
TOP_KEYS = ("poll_interval_s", "watch_interval_s", "theme", "bidi_mode", "thread_order",
            "gmail_account",
            "alert_urgent_max_age_h", "sources", "rsvp", "save", "context",
            "summary", "actions", "send", "react", "polish", "copy", "team",
            "slack_open", "show_rsvp_replies", "feed", "health",
            "done_reaction", "nudge_template", "open_with", "strip_lines",
            "task_launcher", "work_week", "tasks", "pane")
FEED_KEYS = ("window_h", "rules")
TASKS_KEYS = ("layout", "workstreams", "stall_min")
TASK_LAYOUTS = ("dates", "stages")
WORKSTREAMS_MAX = 20
HEALTH_KEYS = ("heartbeats",)
HEARTBEAT_KEYS = ("name", "path", "stale_min", "hours")
HEARTBEAT_NAME = re.compile(r"^[\w.-]{1,24}$")
RSVP_KEYS = ("tool", "args", "timeout_s", "model")
RSVP_ARG_KEYS = ("event_id", "calendar_id", "response")
SAVE_KEYS = ("argv", "timeout_s", "mark_done")
SEND_KEYS = ("tool", "args", "timeout_s", "model", "precheck",
             "allow_channel_posts", "mode", "draft_tool")
SEND_MODES = ("send", "draft", "both")
SLACK_OPEN_KEYS = ("url_template",)
# The placeholders a `slack_open.url_template` may use.
SLACK_OPEN_FIELDS = ("channel", "thread_ts", "message_ts", "team")
SLACK_OPEN_SCHEMES = ("slack://", "https://")
SLACK_OPEN_MAX = 500
OPEN_WITH_KEYS = ("host", "app")
OPEN_WITH_MAX = 20
# \Z, not $: a trailing newline must not pass.
OPEN_WITH_HOST = re.compile(r"^[A-Za-z0-9.*-]{1,253}\Z")
OPEN_WITH_APP = re.compile(r"^[A-Za-z0-9 ._-]{1,64}\Z")
TEAM_ID = re.compile(r"\A[T][A-Z0-9]{6,12}\Z")
PRECHECK_KEYS = ("argv", "timeout_s")
SEND_ARG_KEYS = ("channel", "thread_ts", "text")
REACT_KEYS = ("tool", "args", "emojis", "timeout_s", "model", "mark_done",
              "allow_suggested")
REACT_ARG_KEYS = ("channel", "timestamp", "name")
POLISH_KEYS = ("mcp_config", "tone_tool", "tone_args", "model", "timeout_s",
               "max_budget_usd", "cache_h")
ACTION_KEYS = ("key", "label", "argv", "timeout_s", "mark_done")
TASK_LAUNCHER_KEYS = ("argv", "timeout_s", "draft_timeout_s", "roles",
                      "models", "efforts")
# A role, model or effort chip: a short lowercase word, never a flag.
CHIP_NAME = re.compile(r"\A[a-z0-9][a-z0-9_.-]{0,39}\Z")
MAX_ROLE_CHIPS = 9          # the modal's role keys are 1-9
MAX_PICK_CHIPS = 6
DEFAULT_TASK_MODELS = ("haiku", "sonnet", "opus")
DEFAULT_TASK_EFFORTS = ("low", "medium", "high")
DEFAULT_TASK_TIMEOUT_S = 30
DEFAULT_TASK_DRAFT_TIMEOUT_S = 90
CONTEXT_KEYS = ("argv", "timeout_s")
PANE_KEYS = ("argv", "timeout_s", "refresh_s", "lines", "enter")
PANE_ENTER = ("menu", "jump")
SUMMARY_KEYS = ("model", "timeout_s", "max_budget_usd")
# Every letter the inbox binds to a key of its own (app.InboxApp.BINDINGS; a
# test keeps this list equal to it). An `actions:` key must be another letter.
RESERVED_KEYS = frozenset("jkgGfaedsnortLbyYRXTmcCiIASquvEPxMwD"
                          "VJB")
# Bound keys that are not letters (an `actions:` key must be a letter, so
# these can never clash; listed so the docs and a test can name them).
RESERVED_NONLETTER_KEYS = frozenset("!><.")
ACTION_KEY_CHOICES = tuple(sorted(
    c for c in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
    if c not in RESERVED_KEYS))
MAX_ACTIONS = 8
ACTION_LABEL_MAX = 40
# A connector tool as Claude Code names it. The mcp__ prefix keeps a built-in
# (Bash, Write, ...) from ever being configured as the RSVP tool.
TOOL_NAME = re.compile(r"^mcp__[A-Za-z0-9_.-]{1,120}$")
PARAM_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}$")
# No leading "-": a model name must never read as a command-line flag.
MODEL_NAME = re.compile(r"^[A-Za-z0-9_.:\[\]][A-Za-z0-9_.:\[\]-]{0,63}$")
DEFAULT_RSVP_TIMEOUT_S = 60
DEFAULT_SEND_TIMEOUT_S = 90
DEFAULT_PRECHECK_TIMEOUT_S = 10
DEFAULT_REACT_TIMEOUT_S = 60
DEFAULT_REACT_EMOJIS = ("eyes", "white_check_mark", "+1", "pray")
MAX_REACT_EMOJIS = 9          # the picker's quick keys are 1-9
# A Slack emoji name as the react call may carry it (no colons, no skin tone).
EMOJI_NAME = re.compile(r"\A[a-z0-9_+\-]{1,64}\Z")
DEFAULT_POLISH_TIMEOUT_S = 120
DEFAULT_POLISH_BUDGET_USD = 0.05
DEFAULT_POLISH_CACHE_H = 24
MAX_TONE_ARGS_CHARS = 4000
DEFAULT_SAVE_TIMEOUT_S = 30
DEFAULT_CONTEXT_TIMEOUT_S = 20
DEFAULT_PANE_TIMEOUT_S = 10
DEFAULT_PANE_REFRESH_S = 3
DEFAULT_PANE_LINES = 40
DEFAULT_ACTION_TIMEOUT_S = 60
DEFAULT_SUMMARY_TIMEOUT_S = 90
DEFAULT_SUMMARY_BUDGET_USD = 0.05
SOURCE_KEYS = {
    "events": ("name", "type", "window_h", "urgent", "invites_days",
               "saved_days", "email_require_label"),
    "command": ("name", "type", "argv", "timeout_s", "supports_all",
                "watch", "acts", "close_outcome"),
}
DEFAULT_TIMEOUT_S = 20
MAX_WATCH = 50
DEFAULTS = {
    "poll_interval_s": 600.0,
    "watch_interval_s": 3.0,
    "theme": themes.DEFAULT,
    "bidi_mode": "auto",
    "thread_order": "newest",
    "gmail_account": 0,
    "alert_urgent_max_age_h": sources.DEFAULT_ALERT_MAX_AGE_H,
    "rsvp": None,   # no default: RSVP stays off until configured
    "save": None,   # no default: save stays off until configured
    "context": None,   # no default: the Context pane needs a command
    "pane": None,      # no default: peek (V) and jump (J) need a command
    "summary": None,   # no default: the AI summary stays off until configured
    "actions": [],     # no default: no custom action until configured
    "send": None,      # no default: replies and nudges are demo-only until set
    "react": None,     # no default: no emoji reaction until configured
    "polish": None,    # no default: no draft polishing until configured
    "done_reaction": None,   # no default: `d` adds no emoji reaction
    "nudge_template": acts.DEFAULT_NUDGE_TEMPLATE,   # `n` with no draft (acts sources)
    "copy": False,     # true: "Copy for Slack" without `send:`
    "show_rsvp_replies": False,   # true: list other people's RSVP answers
    "team": None,      # the Slack workspace id for slack_open (T...)
    "slack_open": None,   # no default: `o` opens the item's link
    "open_with": [],   # no default: `o` uses the default browser
    "feed": {"window_h": DEFAULT_WINDOW_H, "rules": []},
    "strip_lines": 4,   # sessions strip: status lines shown before "+N more"
    "work_week": None,   # no default: THIS WEEK is the next 7 days
    "tasks": {"layout": "dates", "workstreams": [],
              "stall_min": stages.STALL_MIN_DEFAULT},
    "task_launcher": None,   # no default: `t` says "no task launcher configured"
    "health": {"heartbeats": []},
}


class SettingsError(ValueError):
    def __init__(self, problems):
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


def _num(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def default_settings():
    return validate({})


def load(base_dir, path=None):
    path = Path(path) if path else Path(base_dir) / FILE_NAME
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return default_settings()
    except OSError as exc:
        raise SettingsError([f"cannot read {path}: {exc.strerror or exc}"])
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise SettingsError([f"{path.name}: invalid YAML: {exc}"])
    return validate(raw if raw is not None else {})


def _check_work_week(raw, problems):
    """`work_week: {start: <weekday>, days: 1-7}`: `start` is required, `days`
    defaults to 5. Returns `{"start": name, "days": n}` or None."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        problems.append("work_week must be a mapping: "
                        "{start: <weekday>, days: <1-7>}")
        return None
    bad = False
    for key in raw:
        if key not in ("start", "days"):
            problems.append(f"work_week: unknown key '{key}'")
            bad = True
    start = raw.get("start")
    name = start.strip().lower() if isinstance(start, str) else None
    if name not in tasks.WEEKDAYS:
        problems.append(f"work_week.start must be one of "
                        f"{', '.join(tasks.WEEKDAYS)}")
        bad = True
    days = raw.get("days", 5)
    if not isinstance(days, int) or isinstance(days, bool) \
            or not 1 <= days <= 7:
        problems.append("work_week.days must be an integer from 1 to 7")
        bad = True
    return None if bad else {"start": name, "days": days}


def _check_tasks(raw, problems):
    """`tasks: {layout: dates|stages, workstreams: [tag, ...], stall_min: n}`.
    Every key is optional. `workstreams` are lower-kebab tags (a leading `#`
    is dropped, the case is folded, a repeat counts once)."""
    out = {"layout": "dates", "workstreams": [],
           "stall_min": stages.STALL_MIN_DEFAULT}
    if raw is None:
        return out
    if not isinstance(raw, dict):
        problems.append("tasks must be a mapping: "
                        "{layout: dates|stages, workstreams: [...], "
                        "stall_min: <minutes>}")
        return out
    for key in raw:
        if key not in TASKS_KEYS:
            problems.append(f"tasks: unknown key '{key}'")
    layout = raw.get("layout", "dates")
    if layout not in TASK_LAYOUTS:
        problems.append(f"tasks.layout must be one of "
                        f"{', '.join(TASK_LAYOUTS)}")
    else:
        out["layout"] = layout
    low, high = stages.STALL_MIN_RANGE
    stall = raw.get("stall_min", stages.STALL_MIN_DEFAULT)
    if not isinstance(stall, int) or isinstance(stall, bool) \
            or not low <= stall <= high:
        problems.append(f"tasks.stall_min must be an integer from {low} "
                        f"to {high}")
    else:
        out["stall_min"] = stall
    names = raw.get("workstreams", [])
    if not isinstance(names, list) or len(names) > WORKSTREAMS_MAX:
        problems.append(f"tasks.workstreams must be a list of at most "
                        f"{WORKSTREAMS_MAX} tags")
        return out
    tags = []
    for name in names:
        tag = (name.strip().lstrip("#").lower()
               if isinstance(name, str) else None)
        if (tag is None or len(tag) > tasks.TAG_MAX
                or not tasks._TAG.match(tag)):
            problems.append("tasks.workstreams: each entry must be a tag "
                            "(lower-case letters, digits and -)")
            return out
        if tag not in tags:
            tags.append(tag)
    out["workstreams"] = tags
    return out


def validate(raw):
    """Normalised settings from a parsed document, or SettingsError."""
    if not isinstance(raw, dict):
        raise SettingsError(["inbox.yaml must be a mapping"])
    problems = []
    for key in raw:
        if key not in TOP_KEYS:
            problems.append(f"unknown key '{key}'")
    out = dict(DEFAULTS)

    poll = raw.get("poll_interval_s", DEFAULTS["poll_interval_s"])
    if not _num(poll) or not 30 <= poll <= 3600:
        problems.append("poll_interval_s must be a number from 30 to 3600")
    else:
        out["poll_interval_s"] = float(poll)

    watch_s = raw.get("watch_interval_s", DEFAULTS["watch_interval_s"])
    if not _num(watch_s) or not 1 <= watch_s <= 30:
        problems.append("watch_interval_s must be a number from 1 to 30")
    else:
        out["watch_interval_s"] = float(watch_s)

    theme = raw.get("theme", DEFAULTS["theme"])
    if theme not in themes.NAMES:
        problems.append(f"theme must be one of {', '.join(themes.NAMES)}")
    else:
        out["theme"] = theme

    bidi = raw.get("bidi_mode", DEFAULTS["bidi_mode"])
    if bidi not in BIDI_MODES:
        problems.append(f"bidi_mode must be one of {', '.join(BIDI_MODES)}")
    else:
        out["bidi_mode"] = bidi

    order = raw.get("thread_order", DEFAULTS["thread_order"])
    if order not in THREAD_ORDERS:
        problems.append(
            f"thread_order must be one of {', '.join(THREAD_ORDERS)}")
    else:
        out["thread_order"] = order

    lines = raw.get("strip_lines", DEFAULTS["strip_lines"])
    if not isinstance(lines, int) or isinstance(lines, bool) \
            or not 1 <= lines <= 12:
        problems.append("strip_lines must be an integer from 1 to 12")
    else:
        out["strip_lines"] = lines

    out["work_week"] = _check_work_week(raw.get("work_week"), problems)
    out["tasks"] = _check_tasks(raw.get("tasks"), problems)

    account = raw.get("gmail_account", DEFAULTS["gmail_account"])
    if not isinstance(account, int) or isinstance(account, bool) or account < 0:
        problems.append("gmail_account must be an integer >= 0")
    else:
        out["gmail_account"] = account

    max_age = raw.get("alert_urgent_max_age_h",
                      DEFAULTS["alert_urgent_max_age_h"])
    if not _num(max_age) or not 1 <= max_age <= 168:
        problems.append("alert_urgent_max_age_h must be a number from 1 to 168")
    else:
        out["alert_urgent_max_age_h"] = float(max_age)

    out["rsvp"] = _check_rsvp(raw.get("rsvp"), problems)
    out["save"] = _check_save(raw.get("save"), problems)
    out["context"] = _check_context(raw.get("context"), problems)
    out["pane"] = _check_pane(raw.get("pane"), problems)
    out["summary"] = _check_summary(raw.get("summary"), problems)
    out["actions"] = _check_actions(raw.get("actions"), problems)
    out["send"] = _check_send(raw.get("send"), problems)
    out["react"] = _check_react(raw.get("react"), problems)
    out["polish"] = _check_polish(raw.get("polish"), problems)
    out["task_launcher"] = _check_task_launcher(raw.get("task_launcher"),
                                                problems)
    done = raw.get("done_reaction")
    if done is not None:
        if not isinstance(done, str) or not EMOJI_NAME.match(done):
            problems.append("done_reaction must be an emoji name "
                            "(a-z, 0-9, _ + -, no colons) or omitted")
        elif out["react"] is None:
            problems.append("done_reaction needs a valid react: block "
                            "(it uses the react tool)")
        else:
            out["done_reaction"] = done
    template = raw.get("nudge_template", DEFAULTS["nudge_template"])
    why = acts.template_problem(template)
    if why:
        problems.append(f"nudge_template {why}")
    else:
        out["nudge_template"] = template
    copy = raw.get("copy", DEFAULTS["copy"])
    if not isinstance(copy, bool):
        problems.append("copy must be true or false")
    else:
        out["copy"] = copy
    show_rsvp = raw.get("show_rsvp_replies", DEFAULTS["show_rsvp_replies"])
    if not isinstance(show_rsvp, bool):
        problems.append("show_rsvp_replies must be true or false")
    else:
        out["show_rsvp_replies"] = show_rsvp
    team = raw.get("team")
    if team is not None:
        if not isinstance(team, str) or not TEAM_ID.match(team):
            problems.append("team must be a Slack workspace id "
                            "(T followed by 6 to 12 capital letters or digits)")
            team = None
        out["team"] = team
    out["slack_open"] = _check_slack_open(raw.get("slack_open"), team,
                                          problems)
    out["open_with"] = _check_open_with(raw.get("open_with"), problems)

    out["feed"] = _check_feed(raw.get("feed"), problems)
    out["health"] = _check_health(raw.get("health"), problems)

    raw_sources = raw.get("sources")
    if raw_sources is None:
        raw_sources = [{"name": "events", "type": "events"}]
    if not isinstance(raw_sources, list) or not raw_sources:
        problems.append("sources must be a non-empty list")
        raw_sources = []
    names, built = set(), []
    for i, src in enumerate(raw_sources):
        label = f"sources[{i}]"
        if not isinstance(src, dict):
            problems.append(f"{label} must be a mapping")
            continue
        stype = src.get("type")
        if stype not in SOURCE_KEYS:
            problems.append(f"{label}.type must be 'events' or 'command'")
            continue
        for key in src:
            if key not in SOURCE_KEYS[stype]:
                problems.append(f"{label}: unknown key '{key}' for {stype}")
        name = src.get("name", stype)
        if not isinstance(name, str) or not re.match(r"^[\w.-]{1,40}$", name):
            problems.append(f"{label}.name must be 1-40 chars of [\\w.-]")
            continue
        if name in names:
            problems.append(f"{label}.name '{name}' is used twice")
        names.add(name)
        if stype == "events":
            window = src.get("window_h", sources.DEFAULT_WINDOW_H)
            if not _num(window) or not 1 <= window <= 24 * 30:
                problems.append(f"{label}.window_h must be 1 to 720 hours")
                window = sources.DEFAULT_WINDOW_H
            rules = src.get("urgent")
            rules = (list(sources.DEFAULT_URGENT_RULES) if rules is None
                     else _check_rules(rules, f"{label}.urgent", problems))
            invites_days = src.get("invites_days", invites.DEFAULT_DAYS)
            if not _num(invites_days) or not 0 <= invites_days <= 60:
                problems.append(f"{label}.invites_days must be 0 (off) to 60")
                invites_days = invites.DEFAULT_DAYS
            saved_days = src.get("saved_days", sources.DEFAULT_SAVED_DAYS)
            if not _num(saved_days) or not 1 <= saved_days <= 30:
                problems.append(f"{label}.saved_days must be 1 to 30")
                saved_days = sources.DEFAULT_SAVED_DAYS
            require = src.get("email_require_label")
            if require is not None and (
                    not isinstance(require, str) or not require.strip()
                    or len(require) > 100
                    or re.search(r"[\x00-\x1f\x7f]", require)):
                problems.append(f"{label}.email_require_label must be null or "
                                "a label name (one line, up to 100 chars)")
                require = None
            built.append({"name": name, "type": "events",
                          "window_h": float(window), "urgent": rules,
                          "invites_days": float(invites_days),
                          "saved_days": float(saved_days),
                          "email_require_label": (
                              require.strip() if require else None)})
        else:
            argv = src.get("argv")
            if (not isinstance(argv, list) or not argv
                    or not all(isinstance(a, str) and a for a in argv)):
                problems.append(f"{label}.argv must be a non-empty list of "
                                "strings (no shell)")
                continue
            timeout = src.get("timeout_s")
            if timeout is None:  # default, kept under the poll interval
                timeout = min(DEFAULT_TIMEOUT_S, out["poll_interval_s"] - 1)
            if not _num(timeout) or not 1 <= timeout <= 120:
                problems.append(f"{label}.timeout_s must be 1 to 120")
                timeout = DEFAULT_TIMEOUT_S
            elif timeout >= out["poll_interval_s"]:
                # A slow source would still be running when the next poll
                # is due, and polls do not overlap.
                problems.append(
                    f"{label}.timeout_s ({timeout:g}) must be below "
                    f"poll_interval_s ({out['poll_interval_s']:g})")
            supports_all = src.get("supports_all", False)
            if not isinstance(supports_all, bool):
                problems.append(f"{label}.supports_all must be true or false")
                supports_all = False
            watch = src.get("watch", [])
            if (not isinstance(watch, list) or len(watch) > MAX_WATCH
                    or not all(isinstance(w, str) and w.strip()
                               and not re.search(r"[\x00-\x1f\x7f]", w)
                               for w in watch)):
                problems.append(f"{label}.watch must be a list of up to "
                                f"{MAX_WATCH} paths (strings)")
                watch = []
            source = {"name": name, "type": "command",
                      "argv": list(argv), "timeout_s": float(timeout),
                      "supports_all": supports_all,
                      "watch": [w.strip() for w in watch]}
            listed = _check_acts(src.get("acts"), f"{label}.acts", problems)
            if listed:        # no `acts:` leaves the source exactly as before
                source["acts"] = listed
            close_outcome = src.get("close_outcome", False)
            if not isinstance(close_outcome, bool):
                problems.append(f"{label}.close_outcome must be true or false")
            elif close_outcome and "close" not in listed:
                problems.append(f"{label}.close_outcome needs close in "
                                f"{label}.acts")
            elif close_outcome:
                source["close_outcome"] = True
            built.append(source)
    out["sources"] = built
    if problems:
        raise SettingsError(problems)
    return out


def _check_acts(raw, label, problems):
    """A command source's `acts:` list: names from acts.ACT_SETTINGS, each at
    most once. Missing or empty means no acts."""
    if raw is None:
        return []
    if (not isinstance(raw, list)
            or not all(isinstance(a, str) for a in raw)):
        problems.append(f"{label} must be a list of act names "
                        f"({', '.join(acts.ACT_SETTINGS)})")
        return []
    bad = [a for a in raw if a not in acts.ACT_SETTINGS]
    if bad:
        problems.append(f"{label}: unknown act {bad[0]!r}; the acts are "
                        f"{', '.join(acts.ACT_SETTINGS)}")
        return []
    if len(set(raw)) != len(raw):
        problems.append(f"{label} names an act twice")
        return []
    return list(raw)


def _check_feed(raw, problems):
    """The `feed:` block: `window_h` and the `rules` list."""
    out = {"window_h": DEFAULT_WINDOW_H, "rules": []}
    if raw is None:
        return out
    if not isinstance(raw, dict):
        problems.append("feed must be a mapping")
        return out
    for key in raw:
        if key not in FEED_KEYS:
            problems.append(f"feed: unknown key '{key}'")
    window = raw.get("window_h", DEFAULT_WINDOW_H)
    if not _num(window) or not 1 <= window <= 24 * 30:
        problems.append("feed.window_h must be 1 to 720 hours")
    else:
        out["window_h"] = float(window)
    out["rules"] = feedrules.check_rules(raw.get("rules"), "feed.rules",
                                         problems)
    return out


def _check_health(raw, problems):
    """The `health:` block: the `heartbeats` list."""
    out = {"heartbeats": []}
    if raw is None:
        return out
    if not isinstance(raw, dict):
        problems.append("health must be a mapping")
        return out
    for key in raw:
        if key not in HEALTH_KEYS:
            problems.append(f"health: unknown key '{key}'")
    beats = raw.get("heartbeats")
    if beats is None:
        return out
    if not isinstance(beats, list) or len(beats) > health.MAX_HEARTBEATS:
        problems.append("health.heartbeats must be a list of up to "
                        f"{health.MAX_HEARTBEATS} entries")
        return out
    names = set()
    for n, beat in enumerate(beats):
        label = f"health.heartbeats[{n}]"
        if not isinstance(beat, dict):
            problems.append(f"{label} must be a mapping")
            continue
        start = len(problems)
        for key in beat:
            if key not in HEARTBEAT_KEYS:
                problems.append(f"{label}: unknown key '{key}'")
        name, path = beat.get("name"), beat.get("path")
        stale = beat.get("stale_min")
        hours = beat.get("hours")
        if not isinstance(name, str) or not HEARTBEAT_NAME.match(name):
            problems.append(f"{label}.name must be 1-24 chars of [\\w.-]")
        elif name in names:
            problems.append(f"{label}.name '{name}' is used twice")
        else:
            names.add(name)
        if (not isinstance(path, str) or not path.strip()
                or re.search(r"[\x00-\x1f\x7f]", path)):
            problems.append(f"{label}.path must be a file path (a string)")
        if not _num(stale) or not 1 <= stale <= 7 * 24 * 60:
            problems.append(f"{label}.stale_min must be 1 to 10080 minutes")
        if hours is not None and health.parse_hours(hours) is None:
            problems.append(f"{label}.hours must look like "
                            "'sun-thu 09:00-19:00' (days optional)")
        if len(problems) == start:
            entry = {"name": name, "path": path.strip(),
                     "stale_min": float(stale)}
            if hours is not None:
                entry["hours"] = hours.strip()
            out["heartbeats"].append(entry)
    return out


def _check_rsvp(raw, problems):
    """The `rsvp:` block as a clean dict, or None (absent or invalid)."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        problems.append("rsvp must be a mapping")
        return None
    start = len(problems)
    for key in raw:
        if key not in RSVP_KEYS:
            problems.append(f"rsvp: unknown key '{key}'")
    tool = raw.get("tool")
    if not isinstance(tool, str) or not TOOL_NAME.match(tool):
        problems.append("rsvp.tool must be a connector tool name "
                        "(mcp__<server>__<tool>, letters, digits, _ . -)")
    args = raw.get("args")
    names = {}
    if not isinstance(args, dict):
        problems.append("rsvp.args must be a mapping of event_id, "
                        "calendar_id and response to the tool's parameter names")
    else:
        for key in args:
            if key not in RSVP_ARG_KEYS:
                problems.append(f"rsvp.args: unknown key '{key}'")
        for key in RSVP_ARG_KEYS:
            val = args.get(key)
            if not isinstance(val, str) or not PARAM_NAME.match(val):
                problems.append(f"rsvp.args.{key} must be a parameter name "
                                "(letters, digits, _ . -)")
            else:
                names[key] = val
        if len(set(names.values())) != len(names):
            problems.append("rsvp.args must name three different parameters")
    timeout = raw.get("timeout_s", DEFAULT_RSVP_TIMEOUT_S)
    # The bridge waits CONNECT_DELAY_SECONDS (6) for connectors inside the
    # timeout, so anything much lower cannot finish.
    if not _num(timeout) or not 30 <= timeout <= 300:
        problems.append("rsvp.timeout_s must be 30 to 300")
    model = raw.get("model", "haiku")
    if not isinstance(model, str) or not MODEL_NAME.match(model):
        problems.append("rsvp.model must be a model name (default haiku)")
    if len(problems) > start:
        return None
    return {"tool": tool, "args": names, "timeout_s": float(timeout),
            "model": model}


def _check_save(raw, problems):
    """The `save:` block as a clean dict, or None (absent or invalid)."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        problems.append("save must be a mapping")
        return None
    start = len(problems)
    for key in raw:
        if key not in SAVE_KEYS:
            problems.append(f"save: unknown key '{key}'")
    argv = raw.get("argv")
    if (not isinstance(argv, list) or not argv
            or not all(isinstance(a, str) and a for a in argv)):
        problems.append("save.argv must be a non-empty list of strings "
                        "(no shell)")
    timeout = raw.get("timeout_s", DEFAULT_SAVE_TIMEOUT_S)
    if not _num(timeout) or not 5 <= timeout <= 120:
        problems.append("save.timeout_s must be 5 to 120")
    mark_done = raw.get("mark_done", True)
    if not isinstance(mark_done, bool):
        problems.append("save.mark_done must be true or false")
    if len(problems) > start:
        return None
    return {"argv": list(argv), "timeout_s": float(timeout),
            "mark_done": mark_done}


def _check_context(raw, problems):
    """The `context:` block as a clean dict, or None (absent or invalid)."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        problems.append("context must be a mapping")
        return None
    start = len(problems)
    for key in raw:
        if key not in CONTEXT_KEYS:
            problems.append(f"context: unknown key '{key}'")
    argv = raw.get("argv")
    if (not isinstance(argv, list) or not argv
            or not all(isinstance(a, str) and a for a in argv)):
        problems.append("context.argv must be a non-empty list of strings "
                        "(no shell)")
    timeout = raw.get("timeout_s", DEFAULT_CONTEXT_TIMEOUT_S)
    if not _num(timeout) or not 2 <= timeout <= 60:
        problems.append("context.timeout_s must be 2 to 60")
    if len(problems) > start:
        return None
    return {"argv": list(argv), "timeout_s": float(timeout)}


def _check_pane(raw, problems):
    """The `pane:` block as a clean dict, or None (absent or invalid)."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        problems.append("pane must be a mapping")
        return None
    start = len(problems)
    for key in raw:
        if key not in PANE_KEYS:
            problems.append(f"pane: unknown key '{key}'")
    argv = raw.get("argv")
    if (not isinstance(argv, list) or not argv
            or not all(isinstance(a, str) and a for a in argv)):
        problems.append("pane.argv must be a non-empty list of strings "
                        "(no shell)")
    timeout = raw.get("timeout_s", DEFAULT_PANE_TIMEOUT_S)
    if not _num(timeout) or not 2 <= timeout <= 60:
        problems.append("pane.timeout_s must be 2 to 60")
    refresh = raw.get("refresh_s", DEFAULT_PANE_REFRESH_S)
    if not _num(refresh) or not 1 <= refresh <= 30:
        problems.append("pane.refresh_s must be 1 to 30")
    lines = raw.get("lines", DEFAULT_PANE_LINES)
    if (not isinstance(lines, int) or isinstance(lines, bool)
            or not 10 <= lines <= 80):
        problems.append("pane.lines must be an integer from 10 to 80")
    enter = raw.get("enter", "menu")
    if not isinstance(enter, str) or enter not in PANE_ENTER:
        problems.append("pane.enter must be menu or jump")
    if len(problems) > start:
        return None
    return {"argv": list(argv), "timeout_s": float(timeout),
            "refresh_s": float(refresh), "lines": lines, "enter": enter}


def _check_summary(raw, problems):
    """The `summary:` block as a clean dict, or None (absent or invalid).
    An empty mapping (`summary: {}`) turns it on with every default."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        problems.append("summary must be a mapping")
        return None
    start = len(problems)
    for key in raw:
        if key not in SUMMARY_KEYS:
            problems.append(f"summary: unknown key '{key}'")
    model = raw.get("model", "haiku")
    if not isinstance(model, str) or not MODEL_NAME.match(model):
        problems.append("summary.model must be a model name (default haiku)")
    timeout = raw.get("timeout_s", DEFAULT_SUMMARY_TIMEOUT_S)
    if not _num(timeout) or not 30 <= timeout <= 300:
        problems.append("summary.timeout_s must be 30 to 300")
    budget = raw.get("max_budget_usd", DEFAULT_SUMMARY_BUDGET_USD)
    if not _num(budget) or not 0.005 <= budget <= 2:
        problems.append("summary.max_budget_usd must be a number from "
                        "0.005 to 2")
    if len(problems) > start:
        return None
    return {"model": model, "timeout_s": float(timeout),
            "max_budget_usd": float(budget)}


def _check_tool_args(raw, label, keys, problems):
    """`{key: parameter name}` for a pinned connector call, or None. Every
    one of `keys` is required; the names must differ and nothing else may
    be there."""
    if not isinstance(raw, dict):
        problems.append(f"{label} must be a mapping of "
                        f"{', '.join(keys)} to the tool's parameter names")
        return None
    start = len(problems)
    names = {}
    for key in raw:
        if key not in keys:
            problems.append(f"{label}: unknown key '{key}'")
    for key in keys:
        val = raw.get(key)
        if not isinstance(val, str) or not PARAM_NAME.match(val):
            problems.append(f"{label}.{key} must be a parameter name "
                            "(letters, digits, _ . -)")
        else:
            names[key] = val
    if len(set(names.values())) != len(names):
        problems.append(f"{label} must name {len(keys)} different parameters")
    return names if len(problems) == start else None


def _check_tool(raw, key, required, problems):
    """`send.<key>` as a connector tool name, or None when it is absent and
    not required."""
    value = raw.get(key)
    if value is None and not required:
        return None
    if not isinstance(value, str) or not TOOL_NAME.match(value):
        problems.append(f"send.{key} must be a connector tool name "
                        "(mcp__<server>__<tool>, letters, digits, _ . -)"
                        + ("" if required else " or left out"))
        return None
    return value


def _check_slack_open(raw, team, problems):
    """The `slack_open:` block as `{url_template}`, or None. The template
    starts with slack:// or https://, uses only the known placeholders, and
    `{team}` needs the top-level `team:`."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        problems.append("slack_open must be a mapping with url_template")
        return None
    start = len(problems)
    for key in raw:
        if key not in SLACK_OPEN_KEYS:
            problems.append(f"slack_open: unknown key '{key}'")
    tpl = raw.get("url_template")
    if not isinstance(tpl, str) or not tpl.startswith(SLACK_OPEN_SCHEMES):
        problems.append("slack_open.url_template must be a string starting "
                        "with slack:// or https://")
    elif len(tpl) > SLACK_OPEN_MAX or re.search(r"[^\x21-\x7e]", tpl):
        problems.append(f"slack_open.url_template must be printable ASCII on "
                        f"one line, without spaces, up to {SLACK_OPEN_MAX} "
                        "characters")
    else:
        for name in re.findall(r"\{([^{}]*)\}", tpl):
            if name not in SLACK_OPEN_FIELDS:
                problems.append(
                    f"slack_open.url_template: unknown placeholder "
                    f"{{{name}}} (use {', '.join('{' + f + '}' for f in SLACK_OPEN_FIELDS)})")
        stripped = re.sub(r"\{(?:%s)\}" % "|".join(SLACK_OPEN_FIELDS), "", tpl)
        if "{" in stripped or "}" in stripped:
            problems.append("slack_open.url_template has a stray brace")
        if "{team}" in tpl and team is None:
            problems.append("slack_open.url_template uses {team}: set team: "
                            "to your workspace id (T...)")
    if len(problems) > start:
        return None
    return {"url_template": tpl}


def _check_open_with(raw, problems):
    """The `open_with:` list as `[{host, app}]` (empty: off). `host` is a
    glob of hostname characters and `*`; `app` is an application name for
    `open -a`. Nothing else is accepted, so no flag or path can get in."""
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > OPEN_WITH_MAX:
        problems.append(f"open_with must be a list of up to {OPEN_WITH_MAX} "
                        "{host, app} entries")
        return []
    out, start = [], len(problems)
    for i, entry in enumerate(raw):
        label = f"open_with[{i}]"
        if not isinstance(entry, dict):
            problems.append(f"{label} must be a mapping with host and app")
            continue
        for key in entry:
            if key not in OPEN_WITH_KEYS:
                problems.append(f"{label}: unknown key '{key}'")
        host, app = entry.get("host"), entry.get("app")
        host_ok = isinstance(host, str) and bool(OPEN_WITH_HOST.match(host))
        app_ok = (isinstance(app, str) and bool(OPEN_WITH_APP.match(app))
                  and not app.startswith("-") and bool(app.strip(" .")))
        if not host_ok:
            problems.append(f"{label}.host must be a host name glob "
                            "(letters, digits, . - and *), such as "
                            "*.example-chat.com")
        if not app_ok:
            problems.append(f"{label}.app must be an application name "
                            "(letters, digits, space . _ -, up to 64, not "
                            "starting with '-', not only dots or spaces)")
        if host_ok and app_ok:
            out.append({"host": host, "app": app})
    return [] if len(problems) > start else out


def _check_send(raw, problems):
    """The `send:` block as a clean dict, or None (absent or invalid)."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        problems.append("send must be a mapping")
        return None
    start = len(problems)
    for key in raw:
        if key not in SEND_KEYS:
            problems.append(f"send: unknown key '{key}'")
    mode = raw.get("mode", "send")
    if mode not in SEND_MODES:
        problems.append(f"send.mode must be one of {', '.join(SEND_MODES)} "
                        "(default send)")
        mode = "send"
    tool = _check_tool(raw, "tool", mode in ("send", "both"), problems)
    draft_tool = _check_tool(raw, "draft_tool", mode in ("draft", "both"),
                             problems)
    if (tool is not None and draft_tool is not None and tool == draft_tool):
        problems.append("send.tool and send.draft_tool must be different "
                        "tools")
    names = _check_tool_args(raw.get("args"), "send.args", SEND_ARG_KEYS,
                             problems)
    timeout = raw.get("timeout_s", DEFAULT_SEND_TIMEOUT_S)
    if not _num(timeout) or not 30 <= timeout <= 300:
        problems.append("send.timeout_s must be 30 to 300")
    model = raw.get("model", "haiku")
    if not isinstance(model, str) or not MODEL_NAME.match(model):
        problems.append("send.model must be a model name (default haiku)")
    precheck = _check_precheck(raw.get("precheck"), problems)
    allow_channel = raw.get("allow_channel_posts", False)
    if not isinstance(allow_channel, bool):
        problems.append("send.allow_channel_posts must be true or false")
    if len(problems) > start:
        return None
    return {"tool": tool, "args": names, "timeout_s": float(timeout),
            "model": model, "precheck": precheck,
            "allow_channel_posts": allow_channel, "mode": mode,
            "draft_tool": draft_tool}


def _check_precheck(raw, problems):
    """The optional `send.precheck:` block as a clean dict, or None."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        problems.append("send.precheck must be a mapping")
        return None
    start = len(problems)
    for key in raw:
        if key not in PRECHECK_KEYS:
            problems.append(f"send.precheck: unknown key '{key}'")
    argv = raw.get("argv")
    if (not isinstance(argv, list) or not argv
            or not all(isinstance(a, str) and a for a in argv)):
        problems.append("send.precheck.argv must be a non-empty list of "
                        "strings (no shell)")
    timeout = raw.get("timeout_s", DEFAULT_PRECHECK_TIMEOUT_S)
    if not _num(timeout) or not 1 <= timeout <= 30:
        problems.append("send.precheck.timeout_s must be 1 to 30")
    if len(problems) > start:
        return None
    return {"argv": list(argv), "timeout_s": float(timeout)}


def _check_react(raw, problems):
    """The `react:` block as a clean dict, or None (absent or invalid)."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        problems.append("react must be a mapping")
        return None
    start = len(problems)
    for key in raw:
        if key not in REACT_KEYS:
            problems.append(f"react: unknown key '{key}'")
    tool = raw.get("tool")
    if not isinstance(tool, str) or not TOOL_NAME.match(tool):
        problems.append("react.tool must be a connector tool name "
                        "(mcp__<server>__<tool>, letters, digits, _ . -)")
    names = _check_tool_args(raw.get("args"), "react.args", REACT_ARG_KEYS,
                             problems)
    emojis = raw.get("emojis", list(DEFAULT_REACT_EMOJIS))
    if (not isinstance(emojis, list) or not 1 <= len(emojis) <= MAX_REACT_EMOJIS
            or not all(isinstance(e, str) and EMOJI_NAME.match(e)
                       for e in emojis)):
        problems.append(
            f"react.emojis must be a list of 1 to {MAX_REACT_EMOJIS} emoji "
            "names (a-z, 0-9, _ + -, no colons, up to 64 characters)")
    elif len(set(emojis)) != len(emojis):
        problems.append("react.emojis has a name twice")
    timeout = raw.get("timeout_s", DEFAULT_REACT_TIMEOUT_S)
    if not _num(timeout) or not 30 <= timeout <= 300:
        problems.append("react.timeout_s must be 30 to 300")
    model = raw.get("model", "haiku")
    if not isinstance(model, str) or not MODEL_NAME.match(model):
        problems.append("react.model must be a model name (default haiku)")
    mark_done = raw.get("mark_done", True)
    if not isinstance(mark_done, bool):
        problems.append("react.mark_done must be true or false")
    allow_suggested = raw.get("allow_suggested", False)
    if not isinstance(allow_suggested, bool):
        problems.append("react.allow_suggested must be true or false")
    if len(problems) > start:
        return None
    return {"tool": tool, "args": names, "emojis": list(emojis),
            "timeout_s": float(timeout), "model": model,
            "mark_done": mark_done, "allow_suggested": allow_suggested}


def _check_polish(raw, problems):
    """The `polish:` block as a clean dict, or None (absent or invalid)."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        problems.append("polish must be a mapping")
        return None
    start = len(problems)
    for key in raw:
        if key not in POLISH_KEYS:
            problems.append(f"polish: unknown key '{key}'")
    path = raw.get("mcp_config")
    if (not isinstance(path, str) or not path.strip() or "\0" in path
            or not os.path.isabs(os.path.expanduser(path.strip()))):
        problems.append("polish.mcp_config must be an absolute path to a "
                        "JSON file of MCP servers (a leading ~ is fine)")
        path = None
    else:
        path = os.path.expanduser(path.strip())
    tool = raw.get("tone_tool")
    if not isinstance(tool, str) or not TOOL_NAME.match(tool):
        problems.append("polish.tone_tool must be a connector tool name "
                        "(mcp__<server>__<tool>, letters, digits, _ . -)")
    args = raw.get("tone_args", {})
    try:
        size = len(json.dumps(args, sort_keys=True)) \
            if isinstance(args, dict) else None
    except (TypeError, ValueError):
        size = None
    if (size is None or size > MAX_TONE_ARGS_CHARS
            or not all(isinstance(k, str) and PARAM_NAME.match(k)
                       for k in args)):
        problems.append(
            "polish.tone_args must be a mapping of parameter names to JSON "
            f"values (up to {MAX_TONE_ARGS_CHARS} characters)")
        args = {}
    model = raw.get("model", "sonnet")
    if not isinstance(model, str) or not MODEL_NAME.match(model):
        problems.append("polish.model must be a model name (default sonnet)")
    timeout = raw.get("timeout_s", DEFAULT_POLISH_TIMEOUT_S)
    if not _num(timeout) or not 30 <= timeout <= 300:
        problems.append("polish.timeout_s must be 30 to 300")
    budget = raw.get("max_budget_usd", DEFAULT_POLISH_BUDGET_USD)
    if not _num(budget) or not 0.005 <= budget <= 2:
        problems.append("polish.max_budget_usd must be a number from "
                        "0.005 to 2")
    cache_h = raw.get("cache_h", DEFAULT_POLISH_CACHE_H)
    if not _num(cache_h) or not 0 <= cache_h <= 720:
        problems.append("polish.cache_h must be a number from 0 (no cache) "
                        "to 720")
    if len(problems) > start:
        return None
    return {"mcp_config": path, "tone_tool": tool, "tone_args": dict(args),
            "model": model, "timeout_s": float(timeout),
            "max_budget_usd": float(budget), "cache_h": float(cache_h)}


def _check_chips(raw, label, default, limit, problems, required=False):
    """A `task_launcher` chip list (roles, models, efforts) as a tuple of
    unique lowercase words. Absent means `default`; `[]` is allowed unless
    `required`."""
    if raw is None:
        if required:
            problems.append(f"{label} is required: a non-empty list of "
                            "role names")
        return tuple(default or ())
    if (not isinstance(raw, list) or len(raw) > limit
            or not all(isinstance(c, str) and CHIP_NAME.match(c)
                       for c in raw)
            or len(set(raw)) != len(raw)
            or (required and not raw)):
        problems.append(
            f"{label} must be a{' non-empty' if required else ''} list of "
            f"up to {limit} different lowercase words (a-z, 0-9, _ . -)")
        return tuple(default or ())
    return tuple(raw)


def _check_task_launcher(raw, problems):
    """The `task_launcher:` block as a clean dict, or None (absent or
    invalid): one command that drafts and launches a task session from a row
    (docs/inbox.md, "Start a task")."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        problems.append("task_launcher must be a mapping")
        return None
    start = len(problems)
    for key in raw:
        if key not in TASK_LAUNCHER_KEYS:
            problems.append(f"task_launcher: unknown key '{key}'")
    argv = raw.get("argv")
    if (not isinstance(argv, list) or not argv
            or not all(isinstance(a, str) and a for a in argv)):
        problems.append("task_launcher.argv must be a non-empty list of "
                        "strings (no shell)")
    timeout = raw.get("timeout_s", DEFAULT_TASK_TIMEOUT_S)
    if not _num(timeout) or not 5 <= timeout <= 300:
        problems.append("task_launcher.timeout_s must be 5 to 300")
    draft_timeout = raw.get("draft_timeout_s", DEFAULT_TASK_DRAFT_TIMEOUT_S)
    if not _num(draft_timeout) or not 5 <= draft_timeout <= 300:
        problems.append("task_launcher.draft_timeout_s must be 5 to 300")
    roles = _check_chips(raw.get("roles"), "task_launcher.roles", (),
                         MAX_ROLE_CHIPS, problems, required=True)
    models = _check_chips(raw.get("models"), "task_launcher.models",
                          DEFAULT_TASK_MODELS, MAX_PICK_CHIPS, problems)
    efforts = _check_chips(raw.get("efforts"), "task_launcher.efforts",
                           DEFAULT_TASK_EFFORTS, MAX_PICK_CHIPS, problems)
    if len(problems) > start:
        return None
    return {"argv": list(argv), "timeout_s": float(timeout),
            "draft_timeout_s": float(draft_timeout), "roles": list(roles),
            "models": list(models), "efforts": list(efforts)}


def _check_actions(raw, problems):
    """The `actions:` list as clean dicts (empty when absent or invalid)."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        problems.append("actions must be a list")
        return []
    if len(raw) > MAX_ACTIONS:
        problems.append(f"actions has more than {MAX_ACTIONS} entries")
        return []
    clean, keys, labels = [], set(), set()
    for i, entry in enumerate(raw):
        where = f"actions[{i}]"
        start = len(problems)
        if not isinstance(entry, dict):
            problems.append(f"{where} must be a mapping")
            continue
        for k in entry:
            if k not in ACTION_KEYS:
                problems.append(f"{where}: unknown key '{k}'")
        key = entry.get("key")
        if not isinstance(key, str) or len(key) != 1 \
                or not key.isascii() or not key.isalpha():
            problems.append(f"{where}.key must be one letter (a-z, A-Z)")
        elif key == "t":
            problems.append(
                f"{where}.key 't' is already used by the inbox: it is "
                "reserved since 0.13.3 to start a task from a row "
                "(task_launcher:). Give this action another key (free keys "
                f"are {''.join(ACTION_KEY_CHOICES)}); it stays in the row "
                "menu (enter)")
        elif key in RESERVED_KEYS:
            problems.append(
                f"{where}.key '{key}' is already used by the inbox; free "
                f"keys are {''.join(ACTION_KEY_CHOICES)}")
        elif key in keys:
            problems.append(f"{where}.key '{key}' is used twice")
        else:
            keys.add(key)
        label = entry.get("label")
        if (not isinstance(label, str) or not label.strip()
                or len(label.strip()) > ACTION_LABEL_MAX
                or re.search(r"[\x00-\x1f\x7f]", label)):
            problems.append(f"{where}.label must be one line of 1 to "
                            f"{ACTION_LABEL_MAX} characters")
        elif label.strip() in labels:
            problems.append(f"{where}.label is used twice")
        else:
            labels.add(label.strip())
        argv = entry.get("argv")
        if (not isinstance(argv, list) or not argv
                or not all(isinstance(a, str) and a for a in argv)):
            problems.append(f"{where}.argv must be a non-empty list of "
                            "strings (no shell)")
        timeout = entry.get("timeout_s", DEFAULT_ACTION_TIMEOUT_S)
        if not _num(timeout) or not 5 <= timeout <= 300:
            problems.append(f"{where}.timeout_s must be 5 to 300")
        mark_done = entry.get("mark_done", True)
        if not isinstance(mark_done, bool):
            problems.append(f"{where}.mark_done must be true or false")
        if len(problems) == start:
            clean.append({"key": key, "label": label.strip(),
                          "argv": list(argv), "timeout_s": float(timeout),
                          "mark_done": mark_done})
    return clean


def _check_rules(rules, label, problems):
    if not isinstance(rules, list):
        problems.append(f"{label} must be a list")
        return []
    clean = []
    for i, rule in enumerate(rules):
        where = f"{label}[{i}]"
        if not isinstance(rule, dict) or not rule:
            problems.append(f"{where} must be a non-empty mapping")
            continue
        ok = True
        for key, val in rule.items():
            if key not in URGENT_RULE_KEYS:
                problems.append(f"{where}: unknown key '{key}'")
                ok = False
            elif key == "starts_within_h":
                if not _num(val) or val <= 0:
                    problems.append(f"{where}.starts_within_h must be > 0")
                    ok = False
            elif not isinstance(val, str) or not val:
                problems.append(f"{where}.{key} must be a string")
                ok = False
            elif key == "title_regex":
                try:
                    re.compile(val)
                except re.error as exc:
                    problems.append(f"{where}.title_regex: {exc}")
                    ok = False
        if ok:
            clean.append(dict(rule))
    return clean
